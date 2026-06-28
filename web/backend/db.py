"""
db.py — SQLite 資料庫（落地錄製資料的 metadata 索引）。

設計原則：影片檔存磁碟、DB 只存路徑 + metadata（不把 mp4 塞進 BLOB）。
單機部署用 SQLite 最合適：檔案式、零設定、Python 內建。

決策（依使用者確認 2026-06-04）：
  - 只存影片（不另存每幀 CSV）→ 但仍記錄少量「免費」的聚合 metadata
  - 標籤 event_type 由前端選單帶入（預設 pain）
  - 不做 consent / device / staff 欄位（先混在一起收）
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, Optional

import config as cfg

_lock = threading.Lock()           # SQLite 同檔寫入序列化
_DB_PATH: Optional[Path] = None


SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    recording_uid     TEXT UNIQUE,         -- 對外唯一碼（= 檔名）
    -- 時間
    button_pressed_at TEXT,                -- 醫護按下錄製（ISO8601）
    preroll_start_at  TEXT,                -- 實際起點（按下前 ~60 秒）
    stopped_at        TEXT,                -- 停止時間
    duration_sec      REAL,               -- 實際長度（秒）
    stop_reason       TEXT,               -- manual / max_duration / disconnect
    -- 來源
    session_id        TEXT,               -- WS session
    -- 標籤（前端選單：pain / 基礎情緒）
    event_type        TEXT,               -- 預設 'pain'
    -- 檔案
    video_path        TEXT,               -- mp4 相對路徑（相對 output/）
    frame_count       INTEGER,
    fps               REAL,
    width             INTEGER,
    height            INTEGER,
    -- 免費聚合 metadata（不額外存每幀，只記摘要）
    pain_score_hint   REAL,               -- 這段 TCN 平均疼痛機率
    face_found_ratio  REAL,               -- 有臉幀比例（資料品質）
    baseline_active   INTEGER,            -- 錄製時 baseline 是否已校準
    -- 雜項
    notes             TEXT,
    created_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_recordings_event ON recordings(event_type);
CREATE INDEX IF NOT EXISTS idx_recordings_time  ON recordings(button_pressed_at);

-- 多鏡頭監控：已註冊的手機鏡頭裝置（device enrollment）
-- 只存 token 的 sha256 雜湊（不存明文 token），DB 外洩也無法直接拿來用。
CREATE TABLE IF NOT EXISTS devices (
    token_hash   TEXT PRIMARY KEY,    -- sha256(device_token)
    camera_id    TEXT,                -- 綁定的床號
    label        TEXT,                -- 顯示名
    enrolled_at  TEXT,
    last_seen    TEXT,
    revoked      INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_devices_camera ON devices(camera_id);

-- 護理站 session（持久化：server 重啟後還原未過期的登入，不必重登）
CREATE TABLE IF NOT EXISTS sessions (
    sid          TEXT PRIMARY KEY,
    created_at   REAL,
    last_active  REAL
);
"""

# 寫入時允許的欄位（白名單，避免亂塞）
_FIELDS = [
    "recording_uid", "button_pressed_at", "preroll_start_at", "stopped_at",
    "duration_sec", "stop_reason", "session_id", "event_type",
    "video_path", "frame_count", "fps", "width", "height",
    "pain_score_hint", "face_found_ratio", "baseline_active",
    "notes", "created_at",
]


def init_db() -> None:
    """建立 DB 與表（冪等）。"""
    global _DB_PATH
    _DB_PATH = cfg.RECORDINGS_DB_PATH
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _lock, sqlite3.connect(_DB_PATH) as con:
        con.executescript(SCHEMA)
    print(f"[db] SQLite ready: {_DB_PATH}", flush=True)


def _conn() -> sqlite3.Connection:
    assert _DB_PATH is not None, "init_db() 尚未呼叫"
    con = sqlite3.connect(_DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def insert_recording(rec: dict[str, Any]) -> int:
    """寫入一筆錄影 metadata，回傳 row id。"""
    cols = [k for k in _FIELDS if k in rec]
    placeholders = ", ".join("?" for _ in cols)
    sql = f"INSERT INTO recordings ({', '.join(cols)}) VALUES ({placeholders})"
    vals = [rec[c] for c in cols]
    with _lock, _conn() as con:
        cur = con.execute(sql, vals)
        return int(cur.lastrowid)


def list_recordings(limit: int = 100, offset: int = 0,
                    event_type: Optional[str] = None) -> list[dict]:
    q = "SELECT * FROM recordings"
    args: list[Any] = []
    if event_type:
        q += " WHERE event_type = ?"
        args.append(event_type)
    q += " ORDER BY id DESC LIMIT ? OFFSET ?"
    args += [limit, offset]
    with _lock, _conn() as con:
        rows = con.execute(q, args).fetchall()
    return [dict(r) for r in rows]


def get_recording(recording_uid: str) -> Optional[dict]:
    with _lock, _conn() as con:
        row = con.execute(
            "SELECT * FROM recordings WHERE recording_uid = ?",
            (recording_uid,)).fetchone()
    return dict(row) if row else None


def count_recordings() -> int:
    with _lock, _conn() as con:
        return int(con.execute("SELECT COUNT(*) FROM recordings").fetchone()[0])


def delete_recording(recording_uid: str) -> Optional[dict]:
    """刪除一筆 DB 紀錄，回傳被刪的那筆（供呼叫端刪檔）；找不到回 None。"""
    row = get_recording(recording_uid)
    if not row:
        return None
    with _lock, _conn() as con:
        con.execute("DELETE FROM recordings WHERE recording_uid = ?", (recording_uid,))
    return row


# ── devices（多鏡頭監控的手機裝置 enrollment）─────────────────────────
def insert_device(token_hash: str, camera_id: str, label: str, enrolled_at: str) -> None:
    """新增（或覆蓋）一台裝置。同 token_hash 幾乎不會撞（隨機 token），用 REPLACE 保險。"""
    with _lock, _conn() as con:
        con.execute(
            "INSERT OR REPLACE INTO devices "
            "(token_hash, camera_id, label, enrolled_at, last_seen, revoked) "
            "VALUES (?, ?, ?, ?, ?, 0)",
            (token_hash, camera_id, label, enrolled_at, enrolled_at))


def get_active_device(token_hash: str) -> Optional[dict]:
    """回傳未撤銷的裝置 row；不存在或已撤銷回 None。"""
    with _lock, _conn() as con:
        row = con.execute(
            "SELECT * FROM devices WHERE token_hash = ? AND revoked = 0",
            (token_hash,)).fetchone()
    return dict(row) if row else None


def touch_device(token_hash: str, ts: str) -> None:
    with _lock, _conn() as con:
        con.execute("UPDATE devices SET last_seen = ? WHERE token_hash = ?",
                    (ts, token_hash))


def list_devices() -> list[dict]:
    with _lock, _conn() as con:
        rows = con.execute(
            "SELECT * FROM devices ORDER BY enrolled_at DESC").fetchall()
    return [dict(r) for r in rows]


def revoke_device(camera_id: Optional[str] = None,
                  token_hash: Optional[str] = None) -> int:
    """撤銷裝置（依 camera_id 或 token_hash）。回傳影響筆數。"""
    with _lock, _conn() as con:
        if token_hash:
            cur = con.execute(
                "UPDATE devices SET revoked = 1 WHERE token_hash = ?", (token_hash,))
        elif camera_id:
            cur = con.execute(
                "UPDATE devices SET revoked = 1 WHERE camera_id = ?", (camera_id,))
        else:
            return 0
        return int(cur.rowcount)


# ── sessions（護理站登入持久化）────────────────────────────────────────
def upsert_session(sid: str, created_at: float, last_active: float) -> None:
    with _lock, _conn() as con:
        con.execute(
            "INSERT OR REPLACE INTO sessions (sid, created_at, last_active) "
            "VALUES (?, ?, ?)", (sid, created_at, last_active))


def delete_session(sid: str) -> None:
    with _lock, _conn() as con:
        con.execute("DELETE FROM sessions WHERE sid = ?", (sid,))


def load_sessions() -> list[dict]:
    with _lock, _conn() as con:
        rows = con.execute(
            "SELECT sid, created_at, last_active FROM sessions").fetchall()
    return [dict(r) for r in rows]


def prune_sessions(older_than_epoch: float) -> int:
    """刪除 last_active 早於門檻（已過期）的 session。回傳刪除筆數。"""
    with _lock, _conn() as con:
        cur = con.execute(
            "DELETE FROM sessions WHERE last_active < ?", (older_than_epoch,))
        return int(cur.rowcount)
