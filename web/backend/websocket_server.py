"""
websocket_server.py — WebSocket handlers for the OpenFace2 backend.

三個端點，共用同一條推論迴圈 `_stream_loop`：
  - `/ws/au`               既有：每連線自己照鏡子（inspector / 目前的手機）。行為**完全不變**。
  - `/ws/camera/{id}`      新：手機鏡頭 publisher。= /ws/au 的迴圈 + device-token 驗證
                           + 註冊進 CameraRegistry + 每幀 fan-out 給護理站。
  - `/ws/monitor`          新：護理站 subscriber。驗 session cookie；收初始 roster + 即時
                           roster delta；可訂閱某 camera 看 focus 全速影像。

Wire protocol（camera/au 相同）：FramePayload in, AuResult out, single-in-flight backpressure。
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from typing import Awaitable, Callable, Optional

from fastapi import WebSocket, WebSocketDisconnect

import auth
import config as cfg
from camera_registry import registry
from hub import hub
from inference_service import service
from pain_tcn_service import service as pain_service
from recording_service import service as recording_service
from schemas import AuResult, ErrorFrame, FramePayload


# session_id -> 連線建立時間（epoch）。baseline 端點未帶 session_id 時的 fallback。
_active_sessions: dict[str, float] = {}

# 每幀算完後的 callback 型別：(image_bytes, payload, result_dict, response) -> None
OnResult = Callable[[bytes, FramePayload, dict, AuResult], None]


def session_count() -> int:
    return len(_active_sessions)


def active_session_ids() -> list[str]:
    return list(_active_sessions.keys())


def latest_active_session() -> Optional[str]:
    """回傳最近建立的 active WS session（baseline 端點未帶 session_id 時的 fallback）。"""
    if not _active_sessions:
        return None
    return max(_active_sessions.items(), key=lambda kv: kv[1])[0]


# ─────────────────────────────────────────────────────────────────────────────
# 共用推論迴圈（/ws/au 與 /ws/camera 都用這條，確保行為一致）
# ─────────────────────────────────────────────────────────────────────────────

async def _stream_loop(websocket: WebSocket, session_id: str,
                       on_result: Optional[OnResult] = None) -> None:
    """接收 FramePayload → 推論 → 回 AuResult。single-in-flight backpressure。
    on_result（若給）在每幀算完、回送前呼叫（camera 用來更新 registry + fan-out）。"""
    in_flight = False
    while True:
        raw = await websocket.receive_text()

        try:
            payload_dict = json.loads(raw)
        except json.JSONDecodeError:
            await websocket.send_text(_error(session_id, -1, "invalid_json"))
            continue

        if payload_dict.get("type") != "frame":
            continue

        try:
            payload = FramePayload(**payload_dict)
        except Exception as exc:
            await websocket.send_text(
                _error(session_id, payload_dict.get("frame_index", -1), str(exc)))
            continue

        # ---- backpressure: drop if busy ----
        if in_flight:
            await websocket.send_text(_busy_result(payload, session_id))
            continue

        in_flight = True
        try:
            image_bytes = base64.b64decode(payload.image_b64)
            result = await service.infer(image_bytes, session_id=session_id)
            # 推進錄製環形緩衝（pre-roll 用；不論有無錄製都要收）
            try:
                recording_service.push(
                    session_id, image_bytes,
                    bool(result.get("face_found")),
                    result.get("pain_prob"))
            except Exception:
                pass   # 錄製緩衝失敗不影響主推論
        except Exception as exc:
            await websocket.send_text(
                _error(session_id, payload.frame_index, str(exc)))
            in_flight = False
            continue

        server_ts = int(time.time() * 1000)
        response = AuResult(
            session_id=session_id,
            frame_index=payload.frame_index,
            server_ts=server_ts,
            device=service.device,
            latency_ms=result["latency_ms"],
            queue_depth=0,
            face_found=result["face_found"],
            emotion=result.get("emotion"),
            emotion_conf=result.get("emotion_conf"),
            emotion_scores=result.get("emotion_scores"),
            au=result.get("au", {}),
            pain_prob=result.get("pain_prob"),
            pain_prob_smoothed=result.get("pain_prob_smoothed"),
            pain_flag=result.get("pain_flag", False),
            pain_ready=result.get("pain_ready", False),
            pain_frames=result.get("pain_frames", 0),
        )

        # camera 模式：更新 registry + fan-out 給護理站（在回送前，不阻塞——皆 put_nowait）
        if on_result is not None:
            try:
                on_result(image_bytes, payload, result, response)
            except Exception:
                pass

        await websocket.send_text(response.model_dump_json())
        in_flight = False


async def _reject(websocket: WebSocket, message: str = "server_at_capacity") -> None:
    """容量已滿 / 無法服務 → 通知並關閉（1013 = try again later）。"""
    try:
        await websocket.send_text(json.dumps({"type": "error", "message": message}))
    except Exception:
        pass
    try:
        await websocket.close(code=1013)
    except Exception:
        pass


async def _cleanup_session(session_id: str) -> None:
    """連線結束統一收尾：釋放 pool worker + 清推論/疼痛/baseline/錄製狀態。"""
    _active_sessions.pop(session_id, None)
    try:
        service.release(session_id)            # 還回 OF2 pool worker（managed 會關該隻 process）
    except Exception:
        pass
    try:
        pain_service.end_session(session_id)
    except Exception:
        pass
    try:
        service.end_baseline_session(session_id)
    except Exception:
        pass
    # 錄製收尾含 ffmpeg H.264 編碼（較重）→ 丟 thread，避免卡住 event loop。
    try:
        await asyncio.to_thread(recording_service.end_session, session_id)
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────────────────
# /ws/au — 既有端點（行為不變）
# ─────────────────────────────────────────────────────────────────────────────

async def handle_au_websocket(websocket: WebSocket) -> None:
    await websocket.accept()

    session_id = str(uuid.uuid4())
    _active_sessions[session_id] = time.time()

    if not service.acquire(session_id):        # OF2 pool 容量已滿
        _active_sessions.pop(session_id, None)
        await _reject(websocket)
        return

    try:
        pain_service.reset(session_id)
    except Exception:
        pass

    try:
        await websocket.send_text(json.dumps({
            "type": "session_start",
            "session_id": session_id,
            "device": service.device,
            "gpu_name": service.gpu_name,
            "au_labels": cfg.AU_LABELS,
            "backend": "openface_2.2",
        }))
        await _stream_loop(websocket, session_id)
    except WebSocketDisconnect:
        pass
    finally:
        await _cleanup_session(session_id)


# ─────────────────────────────────────────────────────────────────────────────
# /ws/camera/{camera_id} — 手機鏡頭 publisher（新）
# ─────────────────────────────────────────────────────────────────────────────

async def handle_camera_websocket(websocket: WebSocket, camera_id: str) -> None:
    # ── 認證：device token（連線前由 query param 帶）──
    token = websocket.query_params.get("token")
    dev = auth.verify_device_token(token)
    if not dev:
        await websocket.close(code=1008)          # policy violation
        return
    # token 綁定 camera_id：path 與 enrolled 的 camera_id 必須相符（防一台 token 冒充別床）
    if dev.get("camera_id") and dev["camera_id"] != camera_id:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    label = websocket.query_params.get("label") or dev.get("label") or camera_id

    session_id = str(uuid.uuid4())
    _active_sessions[session_id] = time.time()

    if not service.acquire(session_id):        # OF2 pool 容量已滿（K 台鏡頭上限）
        _active_sessions.pop(session_id, None)
        await _reject(websocket)
        return

    try:
        pain_service.reset(session_id)
    except Exception:
        pass

    # 註冊鏡頭（→ hub 廣播 camera_online）。同 camera_id 重連 → 取代舊的。
    registry.register(camera_id, label, session_id)

    def _on_result(image_bytes: bytes, payload: FramePayload,
                   result: dict, response: AuResult) -> None:
        try:
            baseline_active = bool(
                service.get_baseline_status(session_id).get("active", False))
        except Exception:
            baseline_active = False
        # registry：更新最新一幀 + 狀態（疼痛旗標翻轉才推 roster state）
        registry.update(
            camera_id, image_bytes,
            face_found=response.face_found,
            pain_flag=response.pain_flag,
            pain_prob_smoothed=response.pain_prob_smoothed,
            baseline_active=baseline_active,
        )
        # fan-out 給 focus 觀看者：直接重用 payload.image_b64（免重編），附精簡結果
        view_result = {
            "frame_index": response.frame_index,
            "server_ts": response.server_ts,
            "face_found": response.face_found,
            "au": response.au,
            "emotion": response.emotion,
            "emotion_conf": response.emotion_conf,
            "pain_prob": response.pain_prob,
            "pain_prob_smoothed": response.pain_prob_smoothed,
            "pain_flag": response.pain_flag,
            "pain_ready": response.pain_ready,
            "latency_ms": response.latency_ms,
        }
        hub.publish_frame(camera_id, payload.image_b64, view_result)

    try:
        await websocket.send_text(json.dumps({
            "type": "session_start",
            "session_id": session_id,
            "camera_id": camera_id,
            "label": label,
            "device": service.device,
            "au_labels": cfg.AU_LABELS,
            "backend": "openface_2.2",
        }))
        await _stream_loop(websocket, session_id, on_result=_on_result)
    except WebSocketDisconnect:
        pass
    finally:
        # presence-based：下線即移除（→ hub 廣播 camera_offline）。session_id 防呆：
        # 若已被同 camera_id 的新連線取代，這裡不會誤刪新的。
        registry.unregister(camera_id, session_id=session_id)
        await _cleanup_session(session_id)


# ─────────────────────────────────────────────────────────────────────────────
# /ws/monitor — 護理站 subscriber（新）
# ─────────────────────────────────────────────────────────────────────────────

async def handle_monitor_websocket(websocket: WebSocket) -> None:
    # ── 認證：session cookie（連線前可讀）──
    sid = websocket.cookies.get(cfg.SESSION_COOKIE_NAME)
    if not auth.validate_session(sid):
        await websocket.close(code=1008)
        return

    await websocket.accept()
    m = hub.add_monitor(websocket)
    try:
        # 初始 roster（只含目前在線的鏡頭；presence-based、無佔位）
        await websocket.send_text(json.dumps({
            "type": "roster",
            "cameras": registry.list_online(),
        }))
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            mtype = msg.get("type")
            if mtype == "subscribe":
                hub.set_subscription(
                    m, msg.get("camera_ids", []), msg.get("mode", "focus"))
            elif mtype == "ping":
                # 心跳：順手續命 session（WS 持有期間不過期）
                auth.validate_session(sid)
    except WebSocketDisconnect:
        pass
    finally:
        hub.remove_monitor(m)


# ─────────────────────────────────────────────────────────────────────────────
# helpers
# ─────────────────────────────────────────────────────────────────────────────

def _error(session_id: str, frame_index: int, message: str) -> str:
    return ErrorFrame(
        session_id=session_id,
        frame_index=frame_index,
        server_ts=int(time.time() * 1000),
        message=message,
    ).model_dump_json()


def _busy_result(payload: FramePayload, session_id: str) -> str:
    return AuResult(
        session_id=session_id,
        frame_index=payload.frame_index,
        server_ts=int(time.time() * 1000),
        device=service.device,
        latency_ms=0.0,
        queue_depth=1,
        face_found=False,
    ).model_dump_json()
