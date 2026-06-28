"""
config.py — backend configuration for the OF2 Web wrapper
(Openface2server/web/backend/).

Designed to be a drop-in replacement for OpenFace3LiteWeb's config.py: same
HOST / PORT / paths, same AU_LABELS naming convention. Differences:
  - DEVICE: always "cpu" (OF2.2 has no GPU code path)
  - AU_LABELS: 17 keys (superset of OF3's 8)
  - OPENFACE2_SERVER_*: address of the OpenFace2Server.exe ZMQ endpoint
"""
from __future__ import annotations

import os
from pathlib import Path

# ── Server ──────────────────────────────────────────────────────────
HOST: str = "0.0.0.0"
PORT: int = 8765                  # SAME port as OF3 — they take turns
DEVICE: str = "cpu"               # OF2.2 is CPU-only
LOG_LEVEL: str = "info"

# ── AU labels (superset of OF3 contract) ────────────────────────────
# OF3 emitted only 8: au1, au2, au4, au6, au9, au12, au25, au26.
# OF2.2 covers all 17 below; PSPI needs au4/au6/au7/au9/au10/au43.
# AU45 (Blink) is mapped to au43 (Eyes Closed) per literature convention.
AU_LABELS: list[str] = [
    "au1", "au2", "au4", "au5", "au6", "au7",
    "au9", "au10", "au12", "au14", "au15", "au17",
    "au20", "au23", "au25", "au26", "au43",
]

# ── OpenFace2Server (C++ ZMQ daemon) ────────────────────────────────
OPENFACE2_SERVER_BIND: str = "tcp://127.0.0.1:5555"

# Layout (after 2026-05-13 restructure):
#   <repo>/AFER/Openface2server/
#       ├── build/OpenFace2Server.exe       ← OF2_SERVER_EXE
#       └── web/
#           ├── backend/  ← BACKEND_ROOT (this file lives here)
#           ├── frontend/
#           └── output/
#   <repo>/AFER/OpenFace/bin/OpenFace_2.2.0_win_x64/  ← OF2_BIN_DIR
#   <repo>/AFER/OpenFace3LiteWeb/certs/                ← reused cert source
BACKEND_ROOT: Path = Path(__file__).resolve().parent     # …/web/backend
WEB_ROOT:     Path = BACKEND_ROOT.parent                 # …/web
OF2_ROOT:     Path = WEB_ROOT.parent                     # …/Openface2server
AFER_ROOT:    Path = OF2_ROOT.parent                     # …/AFER

FRONTEND_DIR: Path = WEB_ROOT / "frontend"
# OUTPUT_DIR 可由環境變數 PAIN_OUTPUT_DIR 覆寫（測試隔離用：讓 recordings.db / 錄影 / log
# 落到暫存目錄，不汙染正式 output/）。
OUTPUT_DIR:   Path = (Path(os.environ["PAIN_OUTPUT_DIR"])
                      if os.environ.get("PAIN_OUTPUT_DIR")
                      else WEB_ROOT / "output")
LOGS_DIR:     Path = OUTPUT_DIR / "logs"
SESSIONS_DIR: Path = OUTPUT_DIR / "sessions"

OF2_BIN_DIR:    Path = AFER_ROOT / "OpenFace" / "bin" / "OpenFace_2.2.0_win_x64"
OF2_SERVER_EXE: Path = OF2_ROOT  / "build" / "OpenFace2Server.exe"

# ── Inference settings ──────────────────────────────────────────────
JPEG_QUALITY: int = 70            # client hint; not used server-side
ZMQ_RECV_TIMEOUT_MS: int = 8000   # request timeout to OF2Server

# ── 落地錄製（一鍵錄製收集訓練資料）─────────────────────────────────
RECORDINGS_DIR:     Path = OUTPUT_DIR / "recordings"      # mp4 存這裡（依日期分子夾）
RECORDINGS_DB_PATH: Path = OUTPUT_DIR / "recordings.db"   # SQLite metadata
PREROLL_SECONDS:    float = 60.0      # 按下錄製前要回溯的秒數（往前錄）
MAX_RECORD_SECONDS: float = 300.0     # 單段上限 5 分鐘（超過自動停止）
RECORD_DEFAULT_EVENT: str = "pain"    # event_type 預設值（前端未帶時）
# 前端選單可用的標籤（pain + HSEmotion 8 基礎情緒）；後端僅驗證、不限制擴充
RECORD_EVENT_TYPES: list[str] = [
    "pain", "anger", "contempt", "disgust", "fear",
    "happy", "neutral", "sad", "surprise",
]
# 影片編碼（H.264 供瀏覽器 <video> 預覽；ffmpeg 不在時退回 cv2 mp4v）
RECORD_X264_PRESET:    str   = "veryfast"  # 速度/壓縮權衡（短片用 veryfast 即可）
RECORD_X264_CRF:       int   = 23          # 品質（越小越清晰/檔越大；18–28 常用）
RECORD_FFMPEG_TIMEOUT: float = 300.0       # 單段編碼逾時（秒；與 5 分上限同量級）

# ── Certs (reused from OF3 LiteWeb) ─────────────────────────────────
CERTS_DIR:    Path = AFER_ROOT / "OpenFace3LiteWeb" / "certs"
SSL_KEYFILE:  Path = CERTS_DIR / "key.pem"
SSL_CERTFILE: Path = CERTS_DIR / "cert.pem"

# ── 多鏡頭監控 + 認證（Phase A）─────────────────────────────────────
import hashlib as _hashlib
import os as _os

# 單一系統密碼（手機 enroll + 護理站 login 共用）。明文不落地，只存雜湊。
# 來源：環境變數 PAIN_APP_PASSWORD；未設時用 dev 預設（會在啟動時警告）。
_APP_PASSWORD_PLAINTEXT: str = _os.environ.get("PAIN_APP_PASSWORD", "")
APP_PASSWORD_IS_DEFAULT: bool = not _APP_PASSWORD_PLAINTEXT
if not _APP_PASSWORD_PLAINTEXT:
    _APP_PASSWORD_PLAINTEXT = "painlab-dev"      # dev 預設；上線務必設 PAIN_APP_PASSWORD
APP_PASSWORD_SHA256: str = _hashlib.sha256(
    _APP_PASSWORD_PLAINTEXT.encode("utf-8")).hexdigest()

SESSION_COOKIE_NAME: str = "painsid"             # 護理站 session cookie 名
SESSION_IDLE_TIMEOUT_SEC: float = 1800.0         # 閒置逾時 30 分；活動會續命（監控期間不過期）
SESSION_PERSIST_INTERVAL_SEC: float = 60.0       # sliding last_active 落地 DB 的節流（避免每次請求都寫）
SESSION_COOKIE_SECURE: bool = _os.environ.get("SESSION_COOKIE_SECURE", "0") == "1"   # 上線(HTTPS)設 1
# 錄製 / baseline / 錄影管理是否要求登入（預設 0 = 相容既有 inspector；上線設 1 才安全）
CONTROL_REQUIRE_SESSION: bool = _os.environ.get("CONTROL_REQUIRE_SESSION", "0") == "1"
DEVICE_TOKEN_BYTES: int = 32                     # device token 隨機長度
AUTH_MAX_FAILS: int = 8                          # 同 IP 連續失敗鎖定門檻
AUTH_LOCKOUT_SEC: float = 300.0                  # 鎖定 5 分鐘

# 護理站監控顯示
SNAPSHOT_DEFAULT_W: int = 0                       # grid 縮圖預設寬（0=原尺寸；>0 縮放）

# OF2Server 池（Phase B）
#   managed（預設）：inference_service 自己 spawn K 隻 OF2Server.exe（port base+i），
#                    依 stream 黏定指派、租用前重啟（乾淨追蹤/正規化狀態）。容量 = K。
#   connect（=0）：連單一外部 OPENFACE2_SERVER_BIND（舊行為，向後相容）。
OF2_POOL_MANAGED: bool = _os.environ.get("OF2_POOL_MANAGED", "1") != "0"
OF2_POOL_SIZE: int = int(_os.environ.get("OF2_POOL_SIZE", "4"))          # K = 同時最多鏡頭數
OF2_POOL_BASE_PORT: int = int(_os.environ.get("OF2_POOL_BASE_PORT", "5570"))
OF2_WORKER_READY_TIMEOUT_SEC: float = 30.0
