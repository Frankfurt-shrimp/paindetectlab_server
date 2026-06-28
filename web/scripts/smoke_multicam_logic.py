"""
smoke_multicam_logic.py — Phase A 離線邏輯測試（不需 OF2Server / GPU / 開 port）。

只測純邏輯模組：auth（密碼/enroll/session/限速）、camera_registry（presence + 事件）、
hub（fan-out + roster 廣播 + drop-oldest）。用暫存 SQLite，不碰正式 recordings.db。

跑法：
  <OF3 venv python> web/scripts/smoke_multicam_logic.py
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

# backend 在 sys.path
_BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(_BACKEND))

# 設定已知密碼（config 在 import 時讀 env）
os.environ["PAIN_APP_PASSWORD"] = "testpw123"

import config as cfg                                    # noqa: E402

# 把 DB 導到暫存，避免汙染正式 recordings.db
_TMP = tempfile.mkdtemp(prefix="mc_smoke_")
cfg.RECORDINGS_DB_PATH = Path(_TMP) / "test.db"
cfg.AUTH_MAX_FAILS = 3                                  # 加速限速測試

import db                                               # noqa: E402
db.init_db()

import auth                                             # noqa: E402
from camera_registry import registry                   # noqa: E402
from hub import hub, MonitorConn                        # noqa: E402

_fail = 0


def check(name, cond):
    global _fail
    print(("  PASS " if cond else "  FAIL ") + name)
    if not cond:
        _fail += 1


# ── A. 認證 ───────────────────────────────────────────────────────────
def test_auth():
    print("[A] auth")
    check("wrong password rejected", auth.verify_password("nope") is False)
    check("right password ok", auth.verify_password("testpw123") is True)

    # device enroll（對的密碼）→ token → verify
    r = auth.enroll_device("testpw123", "bed-1", "1床", "10.0.0.1")
    check("enroll ok", r.get("ok") is True and bool(r.get("device_token")))
    token = r.get("device_token")
    dev = auth.verify_device_token(token)
    check("device token verifies → camera_id", dev is not None and dev["camera_id"] == "bed-1")

    # enroll（錯的密碼）被拒
    bad = auth.enroll_device("WRONG", "bed-2", None, "10.0.0.2")
    check("enroll bad password rejected", bad.get("ok") is False)

    # 撤銷後 token 失效
    auth.revoke_device("bed-1")
    check("revoked token rejected", auth.verify_device_token(token) is None)

    # login → session → validate → logout
    lg = auth.login("testpw123", "10.0.0.3")
    sid = lg.get("session_id")
    check("login ok", lg.get("ok") is True and bool(sid))
    check("session validates", auth.validate_session(sid) is True)
    auth.logout(sid)
    check("session invalid after logout", auth.validate_session(sid) is False)
    check("None session invalid", auth.validate_session(None) is False)

    # 限速：同 IP 連續錯 N 次 → 鎖定（AUTH_MAX_FAILS=3）
    ip = "10.9.9.9"
    for _ in range(3):
        auth.login("WRONG", ip)
    check("rate-limited after N fails", auth.is_locked(ip) is True)
    check("login blocked while locked",
          auth.login("testpw123", ip).get("error") == "rate_limited")


# ── B. camera_registry（presence + 事件）──────────────────────────────
def test_registry():
    print("[B] camera_registry")
    events = []
    registry.add_listener(lambda ev, pl: events.append((ev, pl)))

    registry.register("bed-7", "7床", "sess-A")
    check("register → camera_online", events and events[-1][0] == "camera_online")
    check("list_online has bed-7", any(c["camera_id"] == "bed-7" for c in registry.list_online()))

    # 疼痛旗標翻轉 → camera_state
    events.clear()
    registry.update("bed-7", b"\xff\xd8jpeg", face_found=True,
                    pain_flag=False, pain_prob_smoothed=0.1)
    check("no state event when flag unchanged (false→false)", len(events) == 0)
    registry.update("bed-7", b"\xff\xd8jpeg2", face_found=True,
                    pain_flag=True, pain_prob_smoothed=0.8)
    check("flag flip → camera_state", events and events[-1][0] == "camera_state")
    check("snapshot jpeg stored", registry.get_jpeg("bed-7") == b"\xff\xd8jpeg2")

    info = registry.get("bed-7")
    check("face_found_ratio computed", info and info["face_found_ratio"] == 1.0)

    # presence：下線即移除（無佔位）
    events.clear()
    registry.unregister("bed-7", session_id="sess-A")
    check("unregister → camera_offline", events and events[-1][0] == "camera_offline")
    check("offline camera removed from list (no placeholder)",
          registry.get("bed-7") is None and registry.count() == 0)

    # session_id 防呆：舊連線收尾不可刪掉同 camera_id 的新連線
    registry.register("bed-8", "8床", "sess-new")
    registry.unregister("bed-8", session_id="sess-OLD")   # 舊的，應被忽略
    check("stale unregister ignored", registry.get("bed-8") is not None)
    registry.unregister("bed-8", session_id="sess-new")


# ── C. hub（fan-out + roster + drop-oldest）───────────────────────────
class _FakeWS:
    def __init__(self):
        self.sent = []
    async def send_text(self, s):
        self.sent.append(s)


async def test_hub():
    print("[C] hub")
    ws = _FakeWS()
    m = hub.add_monitor(ws)
    hub.set_subscription(m, ["bed-1"], "focus")

    # 訂閱的 camera → 收到 monitor_frame
    hub.publish_frame("bed-1", "BASE64JPEG", {"frame_index": 5, "server_ts": 1, "pain_flag": True})
    # 未訂閱的 camera → 不收
    hub.publish_frame("bed-2", "OTHER", {"frame_index": 6})
    # roster 廣播 → 收到
    hub.broadcast_event("camera_online", {"camera": {"camera_id": "bed-9"}})
    await asyncio.sleep(0.05)   # 讓 sender task 排空

    got = " ".join(ws.sent)
    check("focus frame delivered", '"type": "monitor_frame"' in got and '"camera_id": "bed-1"' in got)
    check("unsubscribed camera not delivered", '"camera_id": "bed-2"' not in got)
    check("roster event delivered", '"camera_online"' in got and "bed-9" in got)
    hub.remove_monitor(m)

    # drop-oldest：佔滿小 queue 不會無限長大
    m2 = MonitorConn(_FakeWS(), maxsize=2)
    for i in range(6):
        hub._enqueue(m2, f"msg{i}")
    check("drop-oldest caps queue at maxsize", m2.queue.qsize() == 2)


def test_session_persistence():
    print("[D] session persistence (跨重啟)")
    sid = auth.login("testpw123", "10.0.0.50").get("session_id")
    check("session valid before restart", auth.validate_session(sid) is True)
    # 模擬 server 重啟：清掉 in-memory，再從 DB 還原
    auth._sessions.clear(); auth._last_persist.clear()
    check("not valid before reload (memory cleared)", auth.validate_session(sid) is False)
    n = auth.load_sessions()
    check("load_sessions restored >= 1", n >= 1)
    check("session valid after restart + reload", auth.validate_session(sid) is True)
    # logout → DB 刪除 → 重啟後不應還原
    auth.logout(sid)
    auth._sessions.clear(); auth._last_persist.clear()
    auth.load_sessions()
    check("logged-out session not restored", auth.validate_session(sid) is False)


def main():
    test_auth()
    test_registry()
    test_session_persistence()
    asyncio.run(test_hub())
    print()
    if _fail:
        print(f"RESULT: {_fail} FAILED")
        sys.exit(1)
    print("RESULT: ALL PASS")


if __name__ == "__main__":
    main()
