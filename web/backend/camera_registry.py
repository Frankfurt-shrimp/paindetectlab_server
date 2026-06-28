"""
camera_registry.py — 線上鏡頭註冊表（多鏡頭監控 Phase A）。

presence-based、in-memory：**只保有目前連線中的鏡頭**，斷線即移除（不留離線佔位）。
對外用穩定的 `camera_id`（床號）識別；內部推論/狀態續用既有的 `session_id`（每連線 UUID）。

事件（給 hub 廣播 roster 給護理站，讓 grid 即時更新）：
  - camera_online  : 某床上線
  - camera_offline : 某床下線/斷線
  - camera_state   : 疼痛旗標翻轉（grid 燈號）

設計刻意輕量：focus 的逐幀影像走 hub.publish_frame，不經這裡；這裡只保留「最新一幀」給 snapshot。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional


class _Entry:
    def __init__(self, camera_id: str, label: str, session_id: str) -> None:
        self.camera_id = camera_id
        self.label = label
        self.session_id = session_id
        now = time.time()
        self.connected_at = now
        self.last_seen = now
        self.last_frame_jpeg: Optional[bytes] = None     # 最新一幀（snapshot 用）
        self.pain_flag: bool = False
        self.pain_prob_smoothed: Optional[float] = None
        self.baseline_active: bool = False
        self.frames: int = 0
        self.faces: int = 0

    def public(self) -> dict[str, Any]:
        ratio = (self.faces / self.frames) if self.frames else 0.0
        return {
            "camera_id": self.camera_id,
            "label": self.label,
            "status": "online",
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
            "pain_flag": self.pain_flag,
            "pain_prob_smoothed": self.pain_prob_smoothed,
            "face_found_ratio": round(ratio, 3),
            "frames": self.frames,
            "baseline_active": self.baseline_active,
        }


class CameraRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cams: dict[str, _Entry] = {}
        self._listeners: list[Callable[[str, dict], None]] = []

    def add_listener(self, fn: Callable[[str, dict], None]) -> None:
        """註冊事件監聽（hub 用）。fn(event_type, payload)。"""
        self._listeners.append(fn)

    def _emit(self, event_type: str, payload: dict) -> None:
        for fn in list(self._listeners):
            try:
                fn(event_type, payload)
            except Exception:
                pass

    # ── 上線 / 下線 ──────────────────────────────────────────────────
    def register(self, camera_id: str, label: str, session_id: str) -> Optional[str]:
        """註冊鏡頭。同 camera_id 已存在 → 取代（回傳舊 session_id 供呼叫端踢除）。"""
        with self._lock:
            old = self._cams.get(camera_id)
            old_sid = old.session_id if old else None
            self._cams[camera_id] = _Entry(camera_id, label, session_id)
            snap = self._cams[camera_id].public()
        self._emit("camera_online", {"camera": snap})
        return old_sid

    def unregister(self, camera_id: str, session_id: Optional[str] = None) -> None:
        """下線（presence-based：直接移除）。給 session_id 時做防呆：只有當前那條連線才移除
        （避免同 camera_id 重連後，舊連線的收尾誤刪掉新的）。"""
        with self._lock:
            cur = self._cams.get(camera_id)
            if cur is None:
                return
            if session_id is not None and cur.session_id != session_id:
                return
            self._cams.pop(camera_id, None)
        self._emit("camera_offline", {"camera_id": camera_id})

    # ── 每幀更新 ────────────────────────────────────────────────────
    def update(self, camera_id: str, jpeg: Optional[bytes], *,
               face_found: bool, pain_flag: bool,
               pain_prob_smoothed: Optional[float],
               baseline_active: bool = False) -> None:
        flipped = False
        with self._lock:
            e = self._cams.get(camera_id)
            if e is None:
                return
            e.last_seen = time.time()
            if jpeg is not None:
                e.last_frame_jpeg = jpeg
            e.frames += 1
            if face_found:
                e.faces += 1
            e.baseline_active = baseline_active
            if bool(pain_flag) != e.pain_flag:
                flipped = True
            e.pain_flag = bool(pain_flag)
            e.pain_prob_smoothed = pain_prob_smoothed
            snap = e.public()
        # 只在疼痛旗標翻轉時推 state（grid 燈號）；逐幀數值走 focus 串流，避免洗版
        if flipped:
            self._emit("camera_state", snap)

    # ── 查詢 ────────────────────────────────────────────────────────
    def get(self, camera_id: str) -> Optional[dict]:
        with self._lock:
            e = self._cams.get(camera_id)
            return e.public() if e else None

    def session_for(self, camera_id: str) -> Optional[str]:
        """回傳某 camera 目前連線的內部 session_id（給錄製/baseline 用 camera_id 定位）。"""
        with self._lock:
            e = self._cams.get(camera_id)
            return e.session_id if e else None

    def get_jpeg(self, camera_id: str) -> Optional[bytes]:
        with self._lock:
            e = self._cams.get(camera_id)
            return e.last_frame_jpeg if e else None

    def list_online(self) -> list[dict]:
        with self._lock:
            return [e.public() for e in self._cams.values()]

    def count(self) -> int:
        with self._lock:
            return len(self._cams)


# module-level singleton（比照 inference_service / pain_tcn_service）
registry = CameraRegistry()
