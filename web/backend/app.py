"""
app.py — FastAPI application entry point for the OF2 Web wrapper
(Openface2server/web/backend/).

Drop-in replacement for OpenFace3LiteWeb's app.py: same routes, same response
shapes, same WebSocket protocol. The only architectural difference is that
inference is forwarded over ZMQ to a long-lived OpenFace2Server.exe process
(which must be running on cfg.OPENFACE2_SERVER_BIND before this app starts).

Run (from within shared OpenFace3 venv):
    cd <repo>/AFER/Openface2server/web
    ..\..\OpenFace3\.venv\Scripts\python.exe -m uvicorn backend.app:app `
        --host 0.0.0.0 --port 8765

Or use the PowerShell helper scripts in scripts/.
"""
from __future__ import annotations

import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

# ── make sibling modules importable ─────────────────────────────────────────
_BACKEND_DIR = Path(__file__).resolve().parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import asyncio

import config as cfg
import db
from inference_service import service
from emotion_service import service as emotion_service
from pain_tcn_service import service as pain_service
from recording_service import service as recording_service
from schemas import (
    BaselineResponse,
    CalibrationRequest,
    ConfigResponse,
    EnrollRequest,
    HealthResponse,
    LoginRequest,
    RecordResponse,
    RecordStartRequest,
    RecordStopRequest,
)
from websocket_server import (
    handle_au_websocket,
    handle_camera_websocket,
    handle_monitor_websocket,
    latest_active_session,
    session_count,
)
import auth
from camera_registry import registry
from hub import hub


# ── lifespan ────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    cfg.LOGS_DIR.mkdir(parents=True, exist_ok=True)

    # 1) ZMQ client to OpenFace2Server.exe
    print(f"[startup] OF2 Web wrapper. Connecting to OpenFace2Server at "
          f"{cfg.OPENFACE2_SERVER_BIND} ...", flush=True)
    t0 = time.perf_counter()
    service.load(device=cfg.DEVICE)
    elapsed = round((time.perf_counter() - t0) * 1000)
    print(f"[startup] inference_service ready in {elapsed} ms  "
          f"device={service.device}", flush=True)

    # 2) HSEmotion classifier (Phase 3.5)
    print("[startup] Loading HSEmotion classifier ...", flush=True)
    t0 = time.perf_counter()
    try:
        emotion_service.load()
        elapsed = round((time.perf_counter() - t0) * 1000)
        print(f"[startup] emotion_service ready in {elapsed} ms  "
              f"(model=enet_b0_8_best_afew, cpu)", flush=True)
    except Exception as exc:
        # Don't block startup if HSEmotion fails to load — wrapper will just
        # emit emotion=null for every frame. Surface the error in logs.
        print(f"[startup] WARNING: emotion_service failed to load: {exc}",
              flush=True)

    # 3) TCN 即時疼痛偵測（BioVid TCN-lagged）
    print("[startup] Loading TCN pain detector ...", flush=True)
    t0 = time.perf_counter()
    try:
        pain_service.load(device="cpu")
        elapsed = round((time.perf_counter() - t0) * 1000)
        print(f"[startup] pain_tcn_service ready in {elapsed} ms  "
              f"(loaded={pain_service.loaded})", flush=True)
    except Exception as exc:
        # 非致命：載入失敗時 pain 欄位全部 null
        print(f"[startup] WARNING: pain_tcn_service failed to load: {exc}",
              flush=True)

    # 4) 錄製資料庫（SQLite）
    try:
        db.init_db()
        cfg.RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
        print(f"[startup] recordings DB ready ({db.count_recordings()} existing)", flush=True)
    except Exception as exc:
        print(f"[startup] WARNING: recordings DB init failed: {exc}", flush=True)

    # 5) 多鏡頭監控：CameraRegistry 事件 → Hub 廣播 roster 給護理站
    registry.add_listener(lambda ev, payload: hub.broadcast_event(ev, payload))
    try:
        restored = auth.load_sessions()         # 跨重啟還原護理站登入
        print(f"[startup] auth: restored {restored} session(s) from DB", flush=True)
    except Exception as exc:
        print(f"[startup] WARNING: auth.load_sessions failed: {exc}", flush=True)
    if cfg.APP_PASSWORD_IS_DEFAULT:
        print("[startup] WARNING: 使用 dev 預設系統密碼；上線請設環境變數 "
              "PAIN_APP_PASSWORD", flush=True)
    print("[startup] multicam ready (camera_registry + hub)", flush=True)

    yield

    emotion_service.unload()
    service.unload()
    print("[shutdown] services unloaded.", flush=True)


# ── app ─────────────────────────────────────────────────────────────────────

app = FastAPI(title="OpenFace 2.2 AU Server (Openface2server/web)",
              version="2.0.0", lifespan=lifespan)

# Open CORS (same as OF3 — restrict in prod if/when needed)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── HTTP routes ─────────────────────────────────────────────────────────────

@app.get("/api/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(
        status="ok" if service.loaded else "loading",
        device=service.device,
        gpu_name=service.gpu_name,
        model_loaded=service.loaded,
        session_count=session_count(),
    )


@app.get("/api/config", response_model=ConfigResponse)
async def get_config() -> ConfigResponse:
    return ConfigResponse(
        au_labels=cfg.AU_LABELS,
        default_au_hz=1.0,          # fixed at 1 Hz (frontend has no slider)
        default_jpeg_quality=cfg.JPEG_QUALITY,
        default_width=640,
        default_height=480,
    )


@app.get("/api/session/{session_id}")
async def get_session(session_id: str) -> JSONResponse:
    return JSONResponse({
        "session_id": session_id,
        "backend": "openface_2.2",
        "note": "session log not yet implemented",
    })


# ── Baseline calibration ────────────────────────────────────────────────────
# How it works:
#   1. POST /api/baseline/start  with {"sample_count": 30}
#      → starts collecting up to 30 frames where face_found=True.
#        At ~10 Hz that's 3 seconds. Cap is 600 (~60 s).
#   2. While calibrating, GET /api/baseline reports
#      {"calibrating": true, "samples_collected": N, ...}.
#      Tell your user to hold a neutral face.
#   3. Once N samples are reached, server computes per-AU median and switches
#      to "active" mode. From then on every AU value emitted via WebSocket
#      is (raw - baseline) clamped at 0. PSPI naturally becomes "delta PSPI".
#   4. DELETE /api/baseline clears baseline and returns to raw output.
#
# Sub-note: calibration / baseline state is shared across all WS clients
# (single-user assumption). If you want per-session baselines, we'd need
# to key the state on session_id.

def _resolve_session(session_id: str) -> str:
    """把未帶 / "default" 的 session_id 自動解析成當前的 WS session。

    向後相容：舊前端（依舊版 API.md）不帶 session_id 時，校準會自動綁到
    目前最近建立的 WS 串流 session（單裝置情境）。多裝置請明確帶 session_id。
    """
    if session_id and session_id != "default":
        return session_id
    from websocket_server import latest_active_session
    resolved = latest_active_session()
    return resolved if resolved else "default"


@app.post("/api/baseline/start", response_model=BaselineResponse)
async def baseline_start(req: CalibrationRequest, request: Request):
    if not _control_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    sid = (registry.session_for(req.camera_id) if req.camera_id else None) \
        or _resolve_session(req.session_id)
    return BaselineResponse(**service.start_calibration(req.sample_count, session_id=sid))


@app.get("/api/baseline", response_model=BaselineResponse)
async def baseline_get(request: Request, session_id: str = "default", camera_id: str = None):
    if not _control_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    sid = (registry.session_for(camera_id) if camera_id else None) or _resolve_session(session_id)
    return BaselineResponse(**service.get_baseline_status(sid))


@app.delete("/api/baseline", response_model=BaselineResponse)
async def baseline_delete(request: Request, session_id: str = "default", camera_id: str = None):
    if not _control_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    sid = (registry.session_for(camera_id) if camera_id else None) or _resolve_session(session_id)
    return BaselineResponse(**service.clear_baseline(sid))


# ── 一鍵錄製（落地資料收集）──────────────────────────────────────────────────
# 流程：start（倒出 pre-roll + 開始）→ 持續 push（在 WS handler）→ stop（編碼 mp4 + 寫 DB）
# 單段上限 cfg.MAX_RECORD_SECONDS，超過由背景 timer 自動 stop。

async def _auto_stop_after_max(session_id: str, recording_uid: str) -> None:
    """背景計時：滿 MAX_RECORD_SECONDS 後若還在錄同一段，自動停止。"""
    try:
        await asyncio.sleep(cfg.MAX_RECORD_SECONDS + 1.0)
    except asyncio.CancelledError:
        return
    # 仍在錄、且是同一段（uid 沒換）才自動停
    if recording_service.is_recording(session_id):
        cur = recording_service.status(session_id)
        if cur.get("recording_uid") == recording_uid:
            await asyncio.to_thread(recording_service.stop, session_id, "max_duration")
            print(f"[record] auto-stopped {recording_uid} (max_duration)", flush=True)


@app.post("/api/record/start", response_model=RecordResponse)
async def record_start(req: RecordStartRequest, request: Request):
    if not _control_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    sid = (registry.session_for(req.camera_id) if req.camera_id else None) \
        or _resolve_session(req.session_id)
    # 驗證標籤（不在清單也允許，但記 log 提醒）
    ev = (req.event_type or cfg.RECORD_DEFAULT_EVENT).strip().lower()
    if ev not in cfg.RECORD_EVENT_TYPES:
        print(f"[record] WARNING: 未知 event_type '{ev}'（仍照收）", flush=True)
    baseline_active = service.get_baseline_status(sid).get("active", False)
    res = recording_service.start(sid, event_type=ev, notes=req.notes,
                                  baseline_active=baseline_active)
    if res.get("ok") and res.get("recording_uid"):
        asyncio.create_task(_auto_stop_after_max(sid, res["recording_uid"]))
    return RecordResponse(recording=res.get("ok", False), **{
        k: res.get(k) for k in
        ("recording_uid", "event_type", "button_pressed_at", "preroll_start_at", "error")})


@app.post("/api/record/stop", response_model=RecordResponse)
async def record_stop(req: RecordStopRequest, request: Request):
    if not _control_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    sid = (registry.session_for(req.camera_id) if req.camera_id else None) \
        or _resolve_session(req.session_id)
    # 編碼 mp4 較重 → 丟 thread
    res = await asyncio.to_thread(recording_service.stop, sid, "manual")
    return RecordResponse(recording=False, **{
        k: res.get(k) for k in
        ("recording_uid", "event_type", "stopped_at", "duration_sec",
         "frame_count", "video_path", "error")})


@app.get("/api/record/status", response_model=RecordResponse)
async def record_status(request: Request, session_id: str = "default", camera_id: str = None):
    if not _control_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    sid = (registry.session_for(camera_id) if camera_id else None) \
        or _resolve_session(session_id)
    st = recording_service.status(sid)
    return RecordResponse(**{
        "recording": st.get("recording", False),
        "recording_uid": st.get("recording_uid"),
        "event_type": st.get("event_type"),
        "elapsed_sec": st.get("elapsed_sec"),
        "frame_count": st.get("frame_count"),
        "max_seconds": st.get("max_seconds"),
    })


@app.get("/api/recordings")
async def recordings_list(request: Request, limit: int = 100, offset: int = 0,
                          event_type: str = None) -> JSONResponse:
    if not _session_ok(request):   # 已存的病患影片：一律需登入（與 CONTROL_REQUIRE_SESSION 脫鉤）
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    rows = db.list_recordings(limit=limit, offset=offset, event_type=event_type)
    return JSONResponse({"count": db.count_recordings(), "recordings": rows})


@app.get("/api/recordings/{recording_uid}")
async def recordings_detail(recording_uid: str, request: Request) -> JSONResponse:
    if not _session_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    row = db.get_recording(recording_uid)
    if not row:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return JSONResponse(row)


def _safe_video_path(row: dict):
    """把 DB 的 video_path 轉成絕對路徑，並確認落在 RECORDINGS_DIR 內（防路徑穿越）。"""
    video_abs = (cfg.OUTPUT_DIR / row["video_path"]).resolve()
    recordings_root = cfg.RECORDINGS_DIR.resolve()
    if not str(video_abs).startswith(str(recordings_root)):
        return None
    return video_abs


@app.get("/api/recordings/{recording_uid}/video")
async def recordings_video(recording_uid: str, request: Request):
    """串流 mp4 供前端 <video> 預覽（FileResponse 支援 Range，可拖曳）。"""
    if not _session_ok(request):   # 吐病患影片：一律需登入
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    row = db.get_recording(recording_uid)
    if not row:
        return JSONResponse({"error": "not_found"}, status_code=404)
    video_abs = _safe_video_path(row)
    if video_abs is None:
        return JSONResponse({"error": "invalid_path"}, status_code=400)
    if not video_abs.is_file():
        return JSONResponse({"error": "file_missing"}, status_code=404)
    return FileResponse(str(video_abs), media_type="video/mp4",
                        filename=f"{recording_uid}.mp4")


@app.delete("/api/recordings/{recording_uid}")
async def recordings_delete(recording_uid: str, request: Request) -> JSONResponse:
    """刪除一筆錄影：先刪 DB 紀錄，再刪 mp4 檔。"""
    if not _session_ok(request):   # 刪病患影片：一律需登入
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    row = db.delete_recording(recording_uid)   # 回傳被刪的 row（含 video_path）
    if not row:
        return JSONResponse({"error": "not_found"}, status_code=404)
    file_deleted = False
    warn = None
    try:
        video_abs = _safe_video_path(row)
        if video_abs and video_abs.is_file():
            video_abs.unlink()
            file_deleted = True
    except Exception as exc:
        warn = str(exc)
    out = {"ok": True, "recording_uid": recording_uid,
           "db_deleted": True, "file_deleted": file_deleted}
    if warn:
        out["warn"] = warn
    return JSONResponse(out)


# ── WebSocket ───────────────────────────────────────────────────────────────

@app.websocket("/ws/au")
async def ws_au(websocket: WebSocket) -> None:
    await handle_au_websocket(websocket)


# ── 多鏡頭監控：認證（手機 enroll + 護理站 login）────────────────────────────

def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _session_ok(request: Request) -> bool:
    return auth.validate_session(request.cookies.get(cfg.SESSION_COOKIE_NAME))


def _control_ok(request: Request) -> bool:
    """錄製 / 校準 / 錄影管理的授權：未開 CONTROL_REQUIRE_SESSION 時放行（相容既有
    inspector）；開了則需有效 session（上線建議開）。"""
    return (not cfg.CONTROL_REQUIRE_SESSION) or _session_ok(request)


@app.post("/api/auth/device/enroll")
async def auth_device_enroll(req: EnrollRequest, request: Request) -> JSONResponse:
    """手機一次輸入系統密碼 → 換長期 device token（之後 /ws/camera 帶 token）。"""
    res = auth.enroll_device(req.password, req.camera_id, req.label, _client_ip(request))
    if not res.get("ok"):
        code = 429 if res.get("error") == "rate_limited" else 401
        return JSONResponse(res, status_code=code)
    return JSONResponse(res)


@app.post("/api/auth/login")
async def auth_login(req: LoginRequest, request: Request) -> JSONResponse:
    """護理站密碼登入 → 設 httpOnly session cookie（sliding idle timeout，活動續命）。"""
    res = auth.login(req.password, _client_ip(request))
    if not res.get("ok"):
        code = 429 if res.get("error") == "rate_limited" else 401
        return JSONResponse(res, status_code=code)
    resp = JSONResponse({"ok": True})
    # 注意：上線（HTTPS tunnel）應加 secure=True；dev http 為了能測先不設。
    resp.set_cookie(
        key=cfg.SESSION_COOKIE_NAME, value=res["session_id"],
        httponly=True, samesite="lax", secure=cfg.SESSION_COOKIE_SECURE,
        max_age=int(cfg.SESSION_IDLE_TIMEOUT_SEC))
    return resp


@app.post("/api/auth/logout")
async def auth_logout(request: Request) -> JSONResponse:
    auth.logout(request.cookies.get(cfg.SESSION_COOKIE_NAME))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(cfg.SESSION_COOKIE_NAME)
    return resp


@app.get("/api/auth/session")
async def auth_session(request: Request) -> JSONResponse:
    return JSONResponse({"authenticated": _session_ok(request)})


@app.get("/api/auth/devices")
async def auth_devices(request: Request) -> JSONResponse:
    if not _session_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse({"devices": auth.list_devices()})


@app.post("/api/auth/devices/{camera_id}/revoke")
async def auth_device_revoke(camera_id: str, request: Request) -> JSONResponse:
    if not _session_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    n = auth.revoke_device(camera_id)
    return JSONResponse({"ok": True, "revoked": n})


# ── 多鏡頭監控：鏡頭清單 / snapshot（grid 用；皆需 session）──────────────────

@app.get("/api/cameras")
async def cameras_list(request: Request) -> JSONResponse:
    if not _session_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    # presence-based：只列目前在線的鏡頭（無離線佔位）
    return JSONResponse({"cameras": registry.list_online()})


@app.get("/api/cameras/{camera_id}")
async def cameras_detail(camera_id: str, request: Request) -> JSONResponse:
    if not _session_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    info = registry.get(camera_id)
    if info is None:
        return JSONResponse({"error": "not_found_or_offline"}, status_code=404)
    return JSONResponse(info)


@app.get("/api/cameras/{camera_id}/snapshot.jpg")
async def cameras_snapshot(camera_id: str, request: Request, w: int = 0):
    if not _session_ok(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    jpeg = registry.get_jpeg(camera_id)
    if jpeg is None:
        return JSONResponse({"error": "no_frame"}, status_code=404)
    width = w or cfg.SNAPSHOT_DEFAULT_W
    if width and width > 0:
        try:
            import cv2
            import numpy as np
            arr = np.frombuffer(jpeg, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if img is not None and img.shape[1] > width:
                hh = int(img.shape[0] * width / img.shape[1])
                img = cv2.resize(img, (width, hh))
                ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70])
                if ok:
                    jpeg = buf.tobytes()
        except Exception:
            pass   # 縮圖失敗 → 回原圖
    return Response(content=jpeg, media_type="image/jpeg")


# ── WebSocket：camera publisher / monitor subscriber ─────────────────────────

@app.websocket("/ws/camera/{camera_id}")
async def ws_camera(websocket: WebSocket, camera_id: str) -> None:
    await handle_camera_websocket(websocket, camera_id)


@app.websocket("/ws/monitor")
async def ws_monitor(websocket: WebSocket) -> None:
    await handle_monitor_websocket(websocket)


# ── Static frontend ─────────────────────────────────────────────────────────
# Must be mounted last so API routes take priority

if cfg.FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(cfg.FRONTEND_DIR), html=True),
              name="frontend")
