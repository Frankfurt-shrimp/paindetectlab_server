"""
recording_service.py — 一鍵錄製 + pre-roll 緩衝 + mp4 編碼。

設計重點（依使用者確認 2026-06-04）：
  - Pre-roll：每個 session 平常就一直緩存「最近 PREROLL_SECONDS 秒」的幀
    （環形緩衝，依時間戳修剪）。按下錄製時把這段倒出來當開頭。
  - 單段上限 MAX_RECORD_SECONDS（5 分鐘），超過自動停止。
  - 只存影片（mp4，用 cv2.VideoWriter，免外部 ffmpeg subprocess）。
  - 標籤 event_type 由前端帶入（預設 pain）。
  - 不存每幀 CSV；但收尾時算少量免費聚合 metadata（平均 pain、有臉比例）。

執行緒安全：push() 在 WS 處理執行緒高頻呼叫；start/stop 由 HTTP 端點呼叫。
用一把 lock 保護 per-session 狀態；mp4 編碼較重，由呼叫端用 to_thread 包起來。
"""
from __future__ import annotations

import collections
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Optional

import config as cfg
import db


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def _iso_from_epoch(ep: float) -> str:
    return datetime.fromtimestamp(ep, timezone.utc).astimezone().isoformat(timespec="milliseconds")


class _Frame:
    __slots__ = ("ts", "jpeg", "face_found", "pain")
    def __init__(self, ts: float, jpeg: bytes, face_found: bool, pain: Optional[float]):
        self.ts = ts                # epoch 秒
        self.jpeg = jpeg            # JPEG bytes（壓縮，省記憶體）
        self.face_found = face_found
        self.pain = pain            # pain_prob（可能 None）


class _SessionRec:
    """單一 session 的緩衝 + 錄製狀態。"""
    def __init__(self):
        # 環形緩衝：最近 PREROLL_SECONDS 秒（平常一直在收）
        self.buffer: collections.deque[_Frame] = collections.deque()
        # 錄製中才有值
        self.recording: bool = False
        self.uid: Optional[str] = None
        self.event_type: Optional[str] = None
        self.notes: Optional[str] = None
        self.button_pressed_at: float = 0.0
        self.preroll_start_at: float = 0.0
        self.frames: list[_Frame] = []      # 這段錄影累積的幀
        self.baseline_active: bool = False
        self.capped: bool = False           # 是否已達 5 分上限


def _encode_mp4v_cv2(frames, video_abs, fps, w, h):
    """後備編碼：cv2.VideoWriter + mp4v（codec=mpeg4）。

    可靠、免外部相依，但 mpeg4 瀏覽器 <video> 不支援（無法預覽，只能下載）。
    回傳 (ok, face_cnt, pain_vals)。
    """
    import cv2
    import numpy as np

    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(video_abs), fourcc, fps, (w, h))
    if not writer.isOpened():
        return (False, 0, [])

    pain_vals: list[float] = []
    face_cnt = 0
    for fr in frames:
        img = cv2.imdecode(np.frombuffer(fr.jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            continue
        if img.shape[0] != h or img.shape[1] != w:
            img = cv2.resize(img, (w, h))
        writer.write(img)
        if fr.face_found:
            face_cnt += 1
        if fr.pain is not None:
            pain_vals.append(fr.pain)
    writer.release()
    return (True, face_cnt, pain_vals)


def _encode_h264_ffmpeg(ffmpeg, frames, video_abs, fps, w, h):
    """主要編碼：把每幀 resize 成固定 w×h 的 BGR raw，pipe 給系統 ffmpeg 編 H.264。

    輸出 H.264 + yuv420p + faststart（moov 移到檔頭）→ 瀏覽器 <video> 可直接預覽、
    且可邊載邊播 / 拖曳。scale 濾鏡把寬高補到偶數（yuv420p 的硬性要求）。
    回傳 (ok, face_cnt, pain_vals)；失敗時刪掉半截檔並回 ok=False（交由呼叫端退回 mp4v）。
    """
    import cv2
    import numpy as np

    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostats", "-y",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}",
        "-r", f"{fps:.4f}", "-i", "-",
        "-an",
        "-vf", "scale=ceil(iw/2)*2:ceil(ih/2)*2:flags=neighbor",   # 補偶
        "-c:v", "libx264", "-preset", cfg.RECORD_X264_PRESET,
        "-crf", str(cfg.RECORD_X264_CRF),
        "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
        "-r", f"{fps:.4f}",
        str(video_abs),
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # Windows 不彈黑窗
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, creationflags=creationflags)
    except Exception as exc:
        print(f"[record] ffmpeg 啟動失敗: {exc}", flush=True)
        return (False, 0, [])

    # 背景把 stderr 讀乾，避免管線塞滿造成寫 stdin 死結
    stderr_buf: dict[str, bytes] = {}
    def _drain() -> None:
        try:
            stderr_buf["data"] = proc.stderr.read()
        except Exception:
            stderr_buf["data"] = b""
    drain_t = threading.Thread(target=_drain, daemon=True)
    drain_t.start()

    pain_vals: list[float] = []
    face_cnt = 0
    broken = False
    for fr in frames:
        img = cv2.imdecode(np.frombuffer(fr.jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            continue
        if img.shape[0] != h or img.shape[1] != w:
            img = cv2.resize(img, (w, h))
        try:
            proc.stdin.write(np.ascontiguousarray(img).tobytes())
        except (BrokenPipeError, OSError):
            broken = True            # ffmpeg 早退；停止餵幀
            break
        if fr.face_found:
            face_cnt += 1
        if fr.pain is not None:
            pain_vals.append(fr.pain)

    try:
        proc.stdin.close()
    except Exception:
        pass
    try:
        proc.wait(timeout=cfg.RECORD_FFMPEG_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5.0)
        except Exception:
            pass
        broken = True
    drain_t.join(timeout=5.0)

    ok = (not broken and proc.returncode == 0
          and video_abs.is_file() and video_abs.stat().st_size > 0)
    if not ok:
        err = (stderr_buf.get("data") or b"").decode("utf-8", "replace").strip()
        print(f"[record] ffmpeg H.264 編碼失敗 rc={proc.returncode}: {err[:500]}", flush=True)
        try:
            video_abs.unlink(missing_ok=True)   # 不留半截檔給端點服務
        except Exception:
            pass
        return (False, 0, [])
    return (True, face_cnt, pain_vals)


class RecordingService:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, _SessionRec] = {}

    def _get(self, session_id: str) -> _SessionRec:
        st = self._sessions.get(session_id)
        if st is None:
            st = _SessionRec()
            self._sessions[session_id] = st
        return st

    # ── 每幀呼叫（不論有無錄製，都推進環形緩衝）──────────────────
    def push(self, session_id: str, jpeg: bytes, face_found: bool,
             pain: Optional[float]) -> None:
        now = time.time()
        fr = _Frame(now, jpeg, face_found, pain)
        with self._lock:
            st = self._get(session_id)
            # 1) 環形緩衝：加新幀、修剪掉超過 PREROLL_SECONDS 的舊幀
            st.buffer.append(fr)
            cutoff = now - cfg.PREROLL_SECONDS
            while st.buffer and st.buffer[0].ts < cutoff:
                st.buffer.popleft()
            # 2) 錄製中：append（未達上限才收）
            if st.recording and not st.capped:
                st.frames.append(fr)
                elapsed = now - st.preroll_start_at
                if elapsed >= cfg.MAX_RECORD_SECONDS:
                    st.capped = True      # 標記滿了；實際 finalize 由 timer/前端觸發

    # ── 開始錄製（倒出 pre-roll）─────────────────────────────────
    def start(self, session_id: str, event_type: Optional[str] = None,
              notes: Optional[str] = None, baseline_active: bool = False) -> dict[str, Any]:
        ev = (event_type or cfg.RECORD_DEFAULT_EVENT).strip().lower()
        with self._lock:
            st = self._get(session_id)
            if st.recording:
                return {"ok": False, "error": "already_recording", "recording_uid": st.uid}
            st.recording = True
            st.capped = False
            st.uid = "rec_" + uuid.uuid4().hex[:12]
            st.event_type = ev
            st.notes = notes
            st.baseline_active = baseline_active
            st.button_pressed_at = time.time()
            # 倒出 pre-roll：複製目前緩衝（過去 ~60 秒）作為錄影開頭
            st.frames = list(st.buffer)
            st.preroll_start_at = st.frames[0].ts if st.frames else st.button_pressed_at
            return {
                "ok": True,
                "recording_uid": st.uid,
                "event_type": ev,
                "button_pressed_at": _iso_from_epoch(st.button_pressed_at),
                "preroll_start_at": _iso_from_epoch(st.preroll_start_at),
                "preroll_frames": len(st.frames),
            }

    def is_recording(self, session_id: str) -> bool:
        with self._lock:
            st = self._sessions.get(session_id)
            return bool(st and st.recording)

    def status(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            st = self._sessions.get(session_id)
            if not st or not st.recording:
                return {"recording": False}
            now = time.time()
            return {
                "recording": True,
                "recording_uid": st.uid,
                "event_type": st.event_type,
                "elapsed_sec": round(now - st.preroll_start_at, 1),
                "frame_count": len(st.frames),
                "capped": st.capped,
                "max_seconds": cfg.MAX_RECORD_SECONDS,
            }

    # ── 停止錄製 → 編碼 mp4 + 寫 DB（較重，呼叫端用 to_thread 包）──
    def stop(self, session_id: str, reason: str = "manual") -> dict[str, Any]:
        with self._lock:
            st = self._sessions.get(session_id)
            if not st or not st.recording:
                return {"ok": False, "error": "not_recording"}
            # 取出這段資料、立刻把 session 標記為非錄製（釋放，後面慢慢編碼）
            uid = st.uid
            event_type = st.event_type
            notes = st.notes
            frames = st.frames
            preroll_start = st.preroll_start_at
            button_at = st.button_pressed_at
            baseline_active = st.baseline_active
            st.recording = False
            st.uid = None
            st.frames = []
            st.capped = False

        stopped_at = time.time()
        return self._finalize(uid, event_type, notes, frames, preroll_start,
                              button_at, stopped_at, baseline_active, reason, session_id)

    # ── 收尾：寫 mp4 + 算 metadata + 寫 DB ──────────────────────
    def _finalize(self, uid, event_type, notes, frames, preroll_start,
                  button_at, stopped_at, baseline_active, reason, session_id) -> dict[str, Any]:
        import cv2
        import numpy as np

        if not frames:
            return {"ok": False, "error": "no_frames", "recording_uid": uid}

        duration = max(0.001, frames[-1].ts - frames[0].ts)
        fps = max(1.0, len(frames) / duration)

        # 解第一幀拿尺寸
        first = cv2.imdecode(np.frombuffer(frames[0].jpeg, np.uint8), cv2.IMREAD_COLOR)
        if first is None:
            return {"ok": False, "error": "decode_failed", "recording_uid": uid}
        h, w = first.shape[:2]
        w_even, h_even = w + (w & 1), h + (h & 1)   # H.264 yuv420p 需偶數寬高

        # 輸出路徑：recordings/YYYY-MM-DD/<uid>.mp4
        day = datetime.fromtimestamp(button_at).strftime("%Y-%m-%d")
        out_dir = cfg.RECORDINGS_DIR / day
        out_dir.mkdir(parents=True, exist_ok=True)
        video_abs = out_dir / f"{uid}.mp4"

        # 編碼：優先 H.264（瀏覽器可預覽）；ffmpeg 不在或失敗 → 退回 cv2 mp4v。
        # enc_w/enc_h = 實際寫進檔案的尺寸（H.264 補偶；mp4v 維持原尺寸）。
        ffmpeg = shutil.which("ffmpeg")
        enc_w, enc_h = w_even, h_even
        if ffmpeg:
            ok, face_cnt, pain_vals = _encode_h264_ffmpeg(ffmpeg, frames, video_abs, fps, w, h)
            if not ok:
                print(f"[record] WARNING: ffmpeg H.264 失敗 {uid}，退回 mp4v"
                      f"（此檔瀏覽器無法預覽）", flush=True)
                ffmpeg = None
        if not ffmpeg:
            ok, face_cnt, pain_vals = _encode_mp4v_cv2(frames, video_abs, fps, w, h)
            enc_w, enc_h = w, h
            if not ok:
                return {"ok": False, "error": "videowriter_open_failed", "recording_uid": uid}
            print(f"[record] NOTE: {uid} 存成 mp4v（ffmpeg 不在 PATH）；"
                  f"Chrome/Firefox <video> 無法預覽此檔", flush=True)

        rec = {
            "recording_uid":     uid,
            "button_pressed_at": _iso_from_epoch(button_at),
            "preroll_start_at":  _iso_from_epoch(preroll_start),
            "stopped_at":        _iso_from_epoch(stopped_at),
            "duration_sec":      round(duration, 2),
            "stop_reason":       reason,
            "session_id":        session_id,
            "event_type":        event_type,
            "video_path":        str(video_abs.relative_to(cfg.OUTPUT_DIR)).replace("\\", "/"),
            "frame_count":       len(frames),
            "fps":               round(fps, 2),
            "width":             enc_w,
            "height":            enc_h,
            "pain_score_hint":   round(float(sum(pain_vals) / len(pain_vals)), 4) if pain_vals else None,
            "face_found_ratio":  round(face_cnt / len(frames), 3),
            "baseline_active":   1 if baseline_active else 0,
            "notes":             notes,
            "created_at":        _now_iso(),
        }
        try:
            db.insert_recording(rec)
        except Exception as exc:
            return {"ok": False, "error": f"db_insert_failed:{exc}",
                    "recording_uid": uid, "video_path": rec["video_path"]}

        print(f"[record] saved {uid}: {len(frames)} frames, {duration:.1f}s, "
              f"event={event_type}, reason={reason} → {rec['video_path']}", flush=True)
        return {"ok": True, **rec}

    # ── 連線結束清理（若錄製中，自動收尾存檔）────────────────────
    def end_session(self, session_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            st = self._sessions.get(session_id)
            was_recording = bool(st and st.recording)
        result = None
        if was_recording:
            result = self.stop(session_id, reason="disconnect")
        with self._lock:
            self._sessions.pop(session_id, None)
        return result


# module-level singleton
service = RecordingService()
