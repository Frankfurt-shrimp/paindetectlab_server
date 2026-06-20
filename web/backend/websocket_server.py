"""
websocket_server.py — /ws/au handler for OpenFace2 backend.

Mirrors OpenFace3LiteWeb's websocket_server.py except for the inference-service
import (now points to OF2's ZMQ-backed service). Wire protocol is identical:
FramePayload in, AuResult out, single-in-flight backpressure per session.
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from typing import Optional

from fastapi import WebSocket, WebSocketDisconnect

import config as cfg
from inference_service import service
from pain_tcn_service import service as pain_service
from recording_service import service as recording_service
from schemas import AuResult, ErrorFrame, FramePayload


# session_id -> 連線建立時間（epoch）。用於 baseline 端點未帶 session_id 時自動解析。
_active_sessions: dict[str, float] = {}


def session_count() -> int:
    return len(_active_sessions)


def active_session_ids() -> list[str]:
    return list(_active_sessions.keys())


def latest_active_session() -> Optional[str]:
    """回傳最近建立的 active WS session（baseline 端點未帶 session_id 時的 fallback）。"""
    if not _active_sessions:
        return None
    return max(_active_sessions.items(), key=lambda kv: kv[1])[0]


async def handle_au_websocket(websocket: WebSocket) -> None:
    await websocket.accept()

    session_id = str(uuid.uuid4())
    _active_sessions[session_id] = time.time()
    in_flight = False

    # 新串流 session → 建立/清空該 session 的 TCN rolling state（per-session）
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
            await websocket.send_text(response.model_dump_json())
            in_flight = False

    except WebSocketDisconnect:
        pass
    finally:
        _active_sessions.pop(session_id, None)
        # 清掉該 session 的 TCN rolling state + baseline state（避免記憶體累積）
        try:
            pain_service.end_session(session_id)
        except Exception:
            pass
        try:
            service.end_baseline_session(session_id)
        except Exception:
            pass
        # 錄製中斷線 → 自動收尾存檔（stop_reason='disconnect'），並清緩衝。
        # 收尾含 ffmpeg H.264 編碼（較重）→ 丟 thread，避免卡住整個 event loop。
        try:
            await asyncio.to_thread(recording_service.end_session, session_id)
        except Exception:
            pass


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
