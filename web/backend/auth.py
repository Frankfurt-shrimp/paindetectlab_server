"""
auth.py — 多鏡頭監控的認證（Phase A）。

依使用者決策：**手機與護理站共用同一組系統密碼**（雜湊存於 config，明文不落地）。

兩種模式：
  - 手機（鏡頭）：一次輸入密碼 enroll → 簽發長期 device token（雜湊存 SQLite，可撤銷），
    之後 `/ws/camera` 帶 token，不再輸密碼。
  - 護理站（web）：密碼 login → 簽發 session（in-memory），sliding idle timeout，
    靠監控活動（/api/cameras 輪詢、/ws/monitor）續命 → 監控期間不過期。

防爆破：對 enroll / login 做同 IP 連續失敗鎖定（公開端點 + 共用密碼）。

注意（Phase A）：session 為 in-memory，server 重啟需重登（頻率低、可接受）；
要跨重啟存活再改 SQLite-backed（Phase C）。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Optional

import config as cfg
import db


# ── 密碼 ──────────────────────────────────────────────────────────────
def verify_password(password: Optional[str]) -> bool:
    if not password:
        return False
    h = hashlib.sha256(password.encode("utf-8")).hexdigest()
    return hmac.compare_digest(h, cfg.APP_PASSWORD_SHA256)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


# ── 速率限制（同 IP 連續失敗鎖定）────────────────────────────────────
_fail_lock = threading.Lock()
_fails: dict[str, tuple[int, float]] = {}   # ip -> (fail_count, lock_until_epoch)


def is_locked(ip: str) -> bool:
    with _fail_lock:
        rec = _fails.get(ip)
        if not rec:
            return False
        _count, lock_until = rec
        return time.time() < lock_until


def _record_fail(ip: str) -> None:
    with _fail_lock:
        count, lock_until = _fails.get(ip, (0, 0.0))
        count += 1
        if count >= cfg.AUTH_MAX_FAILS:
            lock_until = time.time() + cfg.AUTH_LOCKOUT_SEC
        _fails[ip] = (count, lock_until)


def _clear_fails(ip: str) -> None:
    with _fail_lock:
        _fails.pop(ip, None)


# ── 手機裝置 enrollment ───────────────────────────────────────────────
def enroll_device(password: str, camera_id: str, label: Optional[str], ip: str) -> dict:
    if is_locked(ip):
        return {"ok": False, "error": "rate_limited"}
    if not camera_id:
        return {"ok": False, "error": "camera_id_required"}
    if not verify_password(password):
        _record_fail(ip)
        return {"ok": False, "error": "bad_password"}
    _clear_fails(ip)
    token = secrets.token_urlsafe(cfg.DEVICE_TOKEN_BYTES)
    now = _iso_now()
    db.insert_device(_hash_token(token), camera_id, label or camera_id, now)
    return {"ok": True, "device_token": token, "camera_id": camera_id,
            "label": label or camera_id}


def verify_device_token(token: Optional[str]) -> Optional[dict]:
    """有效（存在且未撤銷）回傳裝置 row（含 camera_id/label），否則 None。"""
    if not token:
        return None
    th = _hash_token(token)
    row = db.get_active_device(th)
    if row:
        try:
            db.touch_device(th, _iso_now())
        except Exception:
            pass
    return row


def list_devices() -> list[dict]:
    # 不外露 token_hash
    return [{k: v for k, v in d.items() if k != "token_hash"} for d in db.list_devices()]


def revoke_device(camera_id: str) -> int:
    return db.revoke_device(camera_id=camera_id)


# ── 護理站 session（sliding idle timeout + SQLite 持久化，跨重啟存活）──────
# 熱路徑用 in-memory dict（快）；DB 只在 login / logout / 節流 flush 時寫。
_sess_lock = threading.Lock()
_sessions: dict[str, float] = {}        # session_id -> last_active_epoch
_last_persist: dict[str, float] = {}    # session_id -> 上次寫 DB 的時間（節流）


def load_sessions() -> int:
    """server 啟動時從 SQLite 還原未過期的 session（跨重啟不必重登）。回傳還原筆數。"""
    now = time.time()
    restored = 0
    try:
        db.prune_sessions(now - cfg.SESSION_IDLE_TIMEOUT_SEC)   # 先清掉已過期的
        rows = db.load_sessions()
    except Exception as exc:
        print(f"[auth] load_sessions failed: {exc}", flush=True)
        return 0
    with _sess_lock:
        for row in rows:
            la = float(row.get("last_active") or 0.0)
            if now - la <= cfg.SESSION_IDLE_TIMEOUT_SEC:
                _sessions[row["sid"]] = la
                _last_persist[row["sid"]] = la
                restored += 1
    return restored


def login(password: str, ip: str) -> dict:
    if is_locked(ip):
        return {"ok": False, "error": "rate_limited"}
    if not verify_password(password):
        _record_fail(ip)
        return {"ok": False, "error": "bad_password"}
    _clear_fails(ip)
    sid = secrets.token_urlsafe(32)
    now = time.time()
    with _sess_lock:
        _sessions[sid] = now
        _last_persist[sid] = now
    try:
        db.upsert_session(sid, now, now)        # 立即落地：剛登入就重啟也保得住
    except Exception:
        pass
    return {"ok": True, "session_id": sid}


def validate_session(sid: Optional[str]) -> bool:
    """檢查 session 是否有效；有效則續命（sliding）。last_active 節流落地 DB。"""
    if not sid:
        return False
    now = time.time()
    expired = False
    persist = False
    with _sess_lock:
        last = _sessions.get(sid)
        if last is None:
            return False
        if now - last > cfg.SESSION_IDLE_TIMEOUT_SEC:
            _sessions.pop(sid, None)
            _last_persist.pop(sid, None)
            expired = True
        else:
            _sessions[sid] = now                # 活動續命
            if now - _last_persist.get(sid, 0.0) > cfg.SESSION_PERSIST_INTERVAL_SEC:
                _last_persist[sid] = now
                persist = True
    # DB I/O 放鎖外
    if expired:
        try:
            db.delete_session(sid)
        except Exception:
            pass
        return False
    if persist:
        try:
            db.upsert_session(sid, now, now)
        except Exception:
            pass
    return True


def logout(sid: Optional[str]) -> None:
    if not sid:
        return
    with _sess_lock:
        _sessions.pop(sid, None)
        _last_persist.pop(sid, None)
    try:
        db.delete_session(sid)
    except Exception:
        pass


def session_count() -> int:
    with _sess_lock:
        return len(_sessions)
