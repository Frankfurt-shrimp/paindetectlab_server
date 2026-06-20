"""
inference_service.py — Async wrapper around a sync ZMQ client to OpenFace2Server.exe.

Why sync ZMQ + thread executor instead of zmq.asyncio?
  zmq.asyncio requires SelectorEventLoop on Windows. uvicorn defaults to
  ProactorEventLoop on Win32, which raises:
    RuntimeError: Proactor event loop does not implement add_reader ...
  Forcing SelectorEventLoop globally has its own issues. Cleaner: run sync
  zmq calls in a thread (asyncio.to_thread). The C++ server's request rate
  is bounded, and zmq REQ/REP is naturally serial — so a single dedicated
  thread is plenty.

Public surface mirrors OpenFace3LiteWeb's inference_service: load(), unload(),
infer(image_bytes) returning {face_found, emotion, emotion_conf, au, latency_ms}.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, Optional

import cv2
import numpy as np
import zmq

import config as cfg
from au_translation import translate_intensity
from emotion_service import service as emotion_service
from pain_tcn_service import service as pain_service


class _BaselineState:
    """單一 session 的 baseline 校準狀態。"""
    def __init__(self) -> None:
        self.baseline: dict[str, float] = {}        # auN → median（PSPI 用）
        self.baseline_mean: dict[str, float] = {}   # auN → mean（TCN 用）
        self.baseline_std: dict[str, float] = {}    # auN → std（TCN 用）
        self.calibrating: bool = False
        self.cal_samples: list[dict[str, float]] = []
        self.cal_target: int = 0
        self.cal_started_at: float = 0.0


class InferenceService:
    """Sync-ZMQ-via-thread wrapper. Single in-flight at a time (REQ socket)."""

    def __init__(self) -> None:
        self._ctx: Optional[zmq.Context] = None
        self._sock: Optional[zmq.Socket] = None
        self._lock = asyncio.Lock()
        self._loaded: bool = False

        # ── Baseline calibration state（per-session，每台設備各自一份）──
        # 每個 session_id 一份 _BaselineState；HTTP 校準端點帶 session_id。
        # in-memory，server 重啟即失。
        self._bl_sessions: dict[str, _BaselineState] = {}
        self._bl_lock = threading.Lock()             # protects _bl_sessions

    def _get_bl_state(self, session_id: str) -> "_BaselineState":
        """取得（或建立）某 session 的 baseline 狀態。caller 持有 _bl_lock。"""
        st = self._bl_sessions.get(session_id)
        if st is None:
            st = _BaselineState()
            self._bl_sessions[session_id] = st
        return st

    # ----------------------------------------------------------------
    # OF3-compatible startup / shutdown
    # ----------------------------------------------------------------

    def load(self, device: str = "cpu") -> None:
        self._ctx = zmq.Context.instance()
        self._sock = self._ctx.socket(zmq.REQ)
        self._sock.setsockopt(zmq.LINGER, 0)
        self._sock.setsockopt(zmq.RCVTIMEO, cfg.ZMQ_RECV_TIMEOUT_MS)
        self._sock.setsockopt(zmq.SNDTIMEO, cfg.ZMQ_RECV_TIMEOUT_MS)
        self._sock.connect(cfg.OPENFACE2_SERVER_BIND)
        self._loaded = True
        print(f"[infer] ZMQ REQ connected → {cfg.OPENFACE2_SERVER_BIND}", flush=True)

    def unload(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close(linger=0)
            except Exception:
                pass
            self._sock = None
        self._loaded = False

    # ----------------------------------------------------------------
    # OF3-compatible properties
    # ----------------------------------------------------------------

    @property
    def loaded(self) -> bool:
        return self._loaded

    @property
    def device(self) -> str:
        return cfg.DEVICE

    @property
    def gpu_name(self) -> Optional[str]:
        return None

    # ----------------------------------------------------------------
    # Inference (async wrapper around sync ZMQ in a worker thread)
    # ----------------------------------------------------------------

    async def infer(self, image_bytes: bytes, session_id: str = "default") -> dict[str, Any]:
        if not self._loaded or self._sock is None:
            raise RuntimeError("InferenceService not loaded.")
        async with self._lock:
            return await asyncio.to_thread(self._sync_infer, image_bytes, session_id)

    # ----------------------------------------------------------------
    # Internal sync implementation
    # ----------------------------------------------------------------

    def _sync_infer(self, image_bytes: bytes, session_id: str = "default") -> dict[str, Any]:
        t0 = time.perf_counter()
        assert self._sock is not None

        try:
            self._sock.send(image_bytes)
            reply_raw = self._sock.recv()
        except zmq.error.Again:
            self._reset_socket()
            return self._null_result(
                latency_ms=(time.perf_counter() - t0) * 1000,
                error="zmq_timeout")
        except Exception as exc:
            self._reset_socket()
            return self._null_result(
                latency_ms=(time.perf_counter() - t0) * 1000,
                error=f"zmq_error:{exc}")

        try:
            data = json.loads(reply_raw.decode("utf-8"))
        except Exception as exc:
            return self._null_result(
                latency_ms=(time.perf_counter() - t0) * 1000,
                error=f"parse_error:{exc}")

        face_found = bool(data.get("face_found", False))
        au_int_raw = data.get("au_intensity") or {}
        bbox       = data.get("bbox")        # {x, y, w, h} or None
        au         = translate_intensity(au_int_raw)
        of2_ms     = float(data.get("latency_ms", 0.0))

        # ── 保留「未扣 baseline」的原始 AU 給 TCN（TCN 自己做 baseline_delta/z）──
        raw_au_for_tcn = {k: (float(v) if v is not None else 0.0) for k, v in au.items()}

        # ── Baseline calibration（per-session）: 收集樣本 + 扣除 ──
        # Emotion 不扣 baseline（它是分類器輸出，不是連續量）。
        with self._bl_lock:
            bl = self._get_bl_state(session_id)
            if bl.calibrating and face_found:
                sample = {k: v for k, v in au.items() if v is not None}
                if sample:
                    bl.cal_samples.append(sample)
                if len(bl.cal_samples) >= bl.cal_target:
                    self._finalize_baseline_unlocked(bl)

            if bl.baseline:
                au = {
                    k: (max(0.0, v - bl.baseline.get(k, 0.0))
                        if v is not None else None)
                    for k, v in au.items()
                }

        # ── Phase 3.5: HSEmotion (only when face was found + bbox valid) ──
        emotion_label: Optional[str]   = None
        emotion_conf:  Optional[float] = None
        emotion_scores: Optional[dict[str, float]] = None
        emotion_ms = 0.0
        if face_found and bbox and emotion_service.loaded:
            t_emo = time.perf_counter()
            try:
                arr = np.frombuffer(image_bytes, dtype=np.uint8)
                frame_bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if frame_bgr is not None:
                    emotion_label, emotion_conf, emotion_scores = \
                        emotion_service.predict(frame_bgr, bbox)
            except Exception as exc:
                # Don't fail the whole inference on emotion error
                emotion_label = None
                emotion_conf = None
                emotion_scores = None
                # surface error to caller for debug
                data.setdefault("_emotion_error", str(exc))
            emotion_ms = (time.perf_counter() - t_emo) * 1000

        # ── TCN 即時疼痛偵測 ──────────────────────────────────────
        pain_result = {"pain_prob": None, "pain_prob_smoothed": None,
                       "pain_flag": False, "pain_ready": False, "pain_frames": 0}
        pain_ms = 0.0
        if pain_service.loaded:
            t_pain = time.perf_counter()
            try:
                with self._bl_lock:
                    _bl = self._get_bl_state(session_id)
                    bmean = dict(_bl.baseline_mean)
                    bstd = dict(_bl.baseline_std)
                pain_result = pain_service.update(
                    session_id=session_id,
                    face_found=face_found,
                    raw_au_contract=raw_au_for_tcn,
                    baseline_mean=bmean,
                    baseline_std=bstd,
                )
            except Exception as exc:
                data.setdefault("_pain_error", str(exc))
            pain_ms = (time.perf_counter() - t_pain) * 1000

        total_ms = of2_ms + emotion_ms + pain_ms

        result: dict[str, Any] = {
            "face_found":     face_found,
            "emotion":        emotion_label,
            "emotion_conf":   emotion_conf,
            "emotion_scores": emotion_scores,
            "au":             au,
            "latency_ms":     total_ms,
            "of2_ms":         of2_ms,        # for inspector breakdown
            "emotion_ms":     emotion_ms,
            "pain_ms":        pain_ms,
            # TCN 疼痛欄位
            "pain_prob":          pain_result["pain_prob"],
            "pain_prob_smoothed": pain_result["pain_prob_smoothed"],
            "pain_flag":          pain_result["pain_flag"],
            "pain_ready":         pain_result["pain_ready"],
            "pain_frames":        pain_result["pain_frames"],
        }
        if data.get("_pain_error"):
            result["pain_error"] = data["_pain_error"]
        if data.get("error"):
            result["error"] = data["error"]
        if data.get("_emotion_error"):
            result["emotion_error"] = data["_emotion_error"]
        return result

    # ----------------------------------------------------------------
    # Baseline calibration API (called by HTTP endpoints)
    # ----------------------------------------------------------------

    def start_calibration(self, sample_count: int, session_id: str = "default") -> dict[str, Any]:
        """對某個 session 開始收集 `sample_count` 筆 AU 樣本。收滿自動 finalize。
        開始時清掉該 session 既有 baseline。"""
        sample_count = max(1, min(int(sample_count), 600))   # cap @ 600 (~60s @ 10Hz)
        with self._bl_lock:
            bl = self._get_bl_state(session_id)
            bl.baseline = {}
            bl.baseline_mean = {}
            bl.baseline_std = {}
            bl.cal_samples = []
            bl.cal_target = sample_count
            bl.calibrating = True
            bl.cal_started_at = time.time()
        # 新校準開始 → 只重置「該 session」的 TCN rolling state
        try:
            pain_service.reset(session_id)
        except Exception:
            pass
        return self.get_baseline_status(session_id)

    def clear_baseline(self, session_id: str = "default") -> dict[str, Any]:
        with self._bl_lock:
            bl = self._get_bl_state(session_id)
            bl.baseline = {}
            bl.baseline_mean = {}
            bl.baseline_std = {}
            bl.calibrating = False
            bl.cal_samples = []
            bl.cal_target = 0
        try:
            pain_service.reset(session_id)
        except Exception:
            pass
        return self.get_baseline_status(session_id)

    def get_baseline_status(self, session_id: str = "default") -> dict[str, Any]:
        with self._bl_lock:
            bl = self._get_bl_state(session_id)
            return {
                "active": bool(bl.baseline),
                "calibrating": bl.calibrating,
                "samples_collected": len(bl.cal_samples),
                "samples_target": bl.cal_target,
                "started_at": bl.cal_started_at if bl.calibrating else None,
                "values": dict(bl.baseline),
            }

    def _finalize_baseline_unlocked(self, bl: "_BaselineState") -> None:
        """Compute per-AU median (PSPI) + mean/std (TCN) for one session. Caller holds bl_lock."""
        if not bl.cal_samples:
            bl.calibrating = False
            return
        import statistics
        all_keys: set[str] = set()
        for s in bl.cal_samples:
            all_keys.update(s.keys())
        baseline: dict[str, float] = {}
        bmean: dict[str, float] = {}
        bstd: dict[str, float] = {}
        for k in all_keys:
            vals = [s[k] for s in bl.cal_samples if k in s]
            if vals:
                vals_sorted = sorted(vals)
                baseline[k] = vals_sorted[len(vals_sorted) // 2]   # median（PSPI 用）
                bmean[k] = statistics.mean(vals)                   # mean（TCN 用）
                bstd[k] = statistics.pstdev(vals) if len(vals) > 1 else 0.0
        bl.baseline = baseline
        bl.baseline_mean = bmean
        bl.baseline_std = bstd
        bl.calibrating = False
        print(f"[infer] baseline finalized from {len(bl.cal_samples)} samples "
              f"(median+mean+std for {len(bmean)} AUs)", flush=True)

    def get_baseline_stats(self, session_id: str = "default") -> dict[str, dict[str, float]]:
        """回傳某 session 的 TCN baseline mean/std。"""
        with self._bl_lock:
            bl = self._get_bl_state(session_id)
            return {"mean": dict(bl.baseline_mean), "std": dict(bl.baseline_std)}

    def end_baseline_session(self, session_id: str) -> None:
        """連線結束時移除該 session 的 baseline 狀態。"""
        with self._bl_lock:
            self._bl_sessions.pop(session_id, None)

    def _null_result(self, latency_ms: float = 0.0,
                      error: Optional[str] = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "face_found": False,
            "emotion": None,
            "emotion_conf": None,
            "emotion_scores": None,
            "au": {label: None for label in cfg.AU_LABELS},
            "latency_ms": latency_ms,
            "of2_ms": 0.0,
            "emotion_ms": 0.0,
        }
        if error:
            out["error"] = error
        return out

    def _reset_socket(self) -> None:
        """ZMQ REQ socket gets stuck after a timeout; reset it."""
        if self._sock is not None:
            try:
                self._sock.close(linger=0)
            except Exception:
                pass
        if self._ctx is None:
            self._ctx = zmq.Context.instance()
        self._sock = self._ctx.socket(zmq.REQ)
        self._sock.setsockopt(zmq.LINGER, 0)
        self._sock.setsockopt(zmq.RCVTIMEO, cfg.ZMQ_RECV_TIMEOUT_MS)
        self._sock.setsockopt(zmq.SNDTIMEO, cfg.ZMQ_RECV_TIMEOUT_MS)
        self._sock.connect(cfg.OPENFACE2_SERVER_BIND)


# Module-level singleton — mirrors OF3
service = InferenceService()
