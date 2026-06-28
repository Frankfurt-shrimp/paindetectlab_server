"""
hub.py — fan-out broker（多鏡頭監控 Phase A）。

職責：把 camera 的影像+結果送給「訂閱該 camera 的護理站(monitor)」，並廣播 roster 事件。

兩種輸出：
  1. roster 事件（camera_online / camera_offline / camera_state）→ 廣播給**所有** monitor，
     讓 grid 即時加/移格與燈號（不靠輪詢）。
  2. monitor_frame（focus 影像+overlay）→ 只送給**訂閱該 camera** 的 monitor。

抗壓：每個 monitor 一個有界 queue + 專屬 sender task；publish 只做 put_nowait，
滿了**丟最舊一張**（drop-oldest）→ 慢的觀看者不會拖垮鏡頭或其他觀看者。

注意：所有 publish/broadcast 都從 event-loop thread 呼叫（camera handler await 之後、
monitor handler 內），asyncio.Queue.put_nowait 才安全。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Optional


class MonitorConn:
    def __init__(self, ws: Any, maxsize: int = 8) -> None:
        self.ws = ws
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=maxsize)
        self.subscribed: set[str] = set()   # focus 訂閱的 camera_id
        self.sub_all: bool = False
        self.sender_task: Optional[asyncio.Task] = None


class Hub:
    def __init__(self) -> None:
        self._monitors: set[MonitorConn] = set()

    # ── monitor 連線管理 ──────────────────────────────────────────────
    def add_monitor(self, ws: Any) -> MonitorConn:
        m = MonitorConn(ws)
        self._monitors.add(m)
        m.sender_task = asyncio.create_task(self._sender(m))
        return m

    def remove_monitor(self, m: MonitorConn) -> None:
        self._monitors.discard(m)
        if m.sender_task is not None:
            m.sender_task.cancel()

    def set_subscription(self, m: MonitorConn, camera_ids: Any, mode: str = "focus") -> None:
        if camera_ids == "all":
            m.sub_all = True
            m.subscribed = set()
        else:
            m.sub_all = False
            m.subscribed = set(camera_ids or [])

    def monitor_count(self) -> int:
        return len(self._monitors)

    async def _sender(self, m: MonitorConn) -> None:
        try:
            while True:
                msg = await m.queue.get()
                await m.ws.send_text(msg)
        except asyncio.CancelledError:
            pass
        except Exception:
            # 連線壞了 → 交給 monitor handler 的 finally 收尾（remove_monitor）
            pass

    def _enqueue(self, m: MonitorConn, msg: str) -> None:
        try:
            m.queue.put_nowait(msg)
        except asyncio.QueueFull:
            # drop-oldest：丟最舊一筆再放新
            try:
                m.queue.get_nowait()
            except Exception:
                pass
            try:
                m.queue.put_nowait(msg)
            except Exception:
                pass

    # ── focus 影像 fan-out ────────────────────────────────────────────
    def publish_frame(self, camera_id: str, image_b64: str, result: dict) -> None:
        if not self._monitors:
            return
        msg: Optional[str] = None
        for m in list(self._monitors):
            if m.sub_all or camera_id in m.subscribed:
                if msg is None:
                    msg = json.dumps({
                        "type": "monitor_frame",
                        "camera_id": camera_id,
                        "frame_index": result.get("frame_index"),
                        "server_ts": result.get("server_ts"),
                        "image_b64": image_b64,
                        "result": result,
                    })
                self._enqueue(m, msg)

    # ── roster 廣播（所有 monitor）────────────────────────────────────
    def broadcast_event(self, event_type: str, payload: dict) -> None:
        if not self._monitors:
            return
        msg = json.dumps({"type": event_type, **payload})
        for m in list(self._monitors):
            self._enqueue(m, msg)


# module-level singleton
hub = Hub()
