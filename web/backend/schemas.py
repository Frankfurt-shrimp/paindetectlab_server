"""
schemas.py — Pydantic models for the OpenFace2 backend.

Schema is identical to OpenFace3LiteWeb/backend/schemas.py so that the
existing frontend works unchanged. The only differences in actual values:
  - device:       always "cpu" (OF2.2 has no GPU path)
  - emotion / emotion_conf: filled by HSEmotion classifier (Phase 3.5)
  - emotion_scores: full 8-way distribution — superset extension over OF3
  - au:           17 keys instead of 8 — superset of OF3's contract
"""
from __future__ import annotations

from typing import Optional
from pydantic import BaseModel


class FramePayload(BaseModel):
    type: str                       # must be "frame"
    session_id: str
    frame_index: int
    client_ts: int                  # epoch ms from browser
    width: int
    height: int
    image_b64: str                  # base64-encoded JPEG


class AuResult(BaseModel):
    type: str = "au_result"
    session_id: str
    frame_index: int
    server_ts: int                  # epoch ms when result was produced
    device: str                     # "cpu" — OF2.2 is CPU-only
    latency_ms: float               # total wall-clock ms (OF2 + emotion)
    queue_depth: int                # 0 = idle, 1 = one frame in-flight
    face_found: bool
    # Emotion (HSEmotion, Phase 3.5). null when face_found=false or model
    # not loaded. `emotion_scores` is a superset extension over OF3's
    # contract: full 8-way probability distribution, useful for the
    # Backend Inspector UI.
    emotion: Optional[str] = None
    emotion_conf: Optional[float] = None
    emotion_scores: Optional[dict[str, float]] = None
    au: dict[str, Optional[float]] = {}
    # ── TCN 即時疼痛偵測（BioVid TCN-lagged）──
    # pain_prob:          單幀原始 TCN 機率（0~1）
    # pain_prob_smoothed: temporal smoothing（滑動平均）後的機率
    # pain_flag:          遲滯後的痛/不痛狀態（穩定輸出）
    # pain_ready:         是否已累積足夠幀（暖機完成）
    # pain_frames:        目前 rolling window 幀數
    pain_prob: Optional[float] = None
    pain_prob_smoothed: Optional[float] = None
    pain_flag: bool = False
    pain_ready: bool = False
    pain_frames: int = 0


class ErrorFrame(BaseModel):
    type: str = "error"
    session_id: str
    frame_index: int
    server_ts: int
    message: str


class HealthResponse(BaseModel):
    status: str
    device: str
    gpu_name: Optional[str]
    model_loaded: bool
    session_count: int


class ConfigResponse(BaseModel):
    au_labels: list[str]
    default_au_hz: float
    default_jpeg_quality: int
    default_width: int
    default_height: int


# ── 一鍵錄製（落地資料收集）──────────────────────────────────────────
class RecordStartRequest(BaseModel):
    session_id: str = "default"      # 哪個 WS session 要錄（未帶則自動解析）
    camera_id: Optional[str] = None  # 多鏡頭：指定錄哪一床（優先於 session_id）
    event_type: Optional[str] = None # 前端選單標籤（pain / 基礎情緒）；預設 pain
    notes: Optional[str] = None      # 自由備註（選填）


class RecordStopRequest(BaseModel):
    session_id: str = "default"
    camera_id: Optional[str] = None  # 多鏡頭：指定停哪一床


class RecordResponse(BaseModel):
    ok: bool = True
    recording: bool = False
    recording_uid: Optional[str] = None
    event_type: Optional[str] = None
    button_pressed_at: Optional[str] = None
    preroll_start_at: Optional[str] = None
    stopped_at: Optional[str] = None
    duration_sec: Optional[float] = None
    frame_count: Optional[int] = None
    video_path: Optional[str] = None
    elapsed_sec: Optional[float] = None
    max_seconds: Optional[float] = None
    error: Optional[str] = None


# ── Baseline calibration ──────────────────────────────────────────────
class CalibrationRequest(BaseModel):
    sample_count: int = 30           # ~3 s at 10 Hz
    session_id: str = "default"      # 哪台設備校準（per-session baseline）
    camera_id: Optional[str] = None  # 多鏡頭：指定校準哪一床（優先於 session_id）


class BaselineResponse(BaseModel):
    active: bool                     # baseline is set & being applied
    calibrating: bool                # sample collection in progress
    samples_collected: int
    samples_target: int
    started_at: Optional[float] = None    # epoch seconds when calibration started
    values: dict[str, float] = {}    # auN → baseline median


# ── 多鏡頭監控：認證（Phase A）──────────────────────────────────────────
class EnrollRequest(BaseModel):
    password: str                    # 系統共用密碼
    camera_id: str                   # 要綁定的床號（穩定識別）
    label: Optional[str] = None      # 顯示名（未帶則用 camera_id）


class LoginRequest(BaseModel):
    password: str                    # 系統共用密碼
