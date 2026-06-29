"""
smoke_e2e_multicam.py — 多鏡頭監控「端到端」測試（假裝手機端 + 護理站端去 call API）。

自含：本腳本會**自己啟動一個測試用 server**（uvicorn，managed pool K=2，
測試 port，輸出導到暫存目錄），跑完整 E2E，最後把整棵 process tree 殺乾淨。
不碰正式的 8765/5555 server，也不汙染正式 recordings.db。

模擬：
  手機端 = 連 WSS /ws/camera/{id}（帶 device token）送真實人臉影格（D01/C001.mp4）。
  護理站端 = login 拿 cookie → 連 WSS /ws/monitor 訂閱 → 收 roster + monitor_frame；
            並輪詢 GET /api/cameras。

驗的點：認證（login/enroll + 拒絕）、鏡頭上線即時 roster、focus 影像+AU+pain fan-out、
        /api/cameras presence、池 2 worker 並行、容量(K=2 第 3 台被拒)、下線即移除(無佔位)。

跑法：<OF3 venv python> web/scripts/smoke_e2e_multicam.py
"""
import asyncio
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import cv2
import httpx
import websockets

WEB = Path(__file__).resolve().parent.parent          # .../web
SCRATCH = Path(os.environ.get("MC_SCRATCH",
          r"C:\Users\user\AppData\Local\Temp\claude\C--Users-user-Desktop---\ecec40dc-358d-44fd-bbbd-f0a987c2993a\scratchpad"))

PORT = 8770
URL = f"http://127.0.0.1:{PORT}"
WS = f"ws://127.0.0.1:{PORT}"
PW = "e2e-secret-pw"
COOKIE = "painsid"

ROOT = r"C:\Users\user\Desktop\專題\test dadaset"
VIDEO_A = rf"{ROOT}\hsz\D01.mp4"            # 床A：受試者 hsz
VIDEO_B = rf"{ROOT}\陳婉榕\C001.mp4"          # 床B：不同人臉

_fail = 0
def check(name, cond):
    global _fail
    print(("  PASS " if cond else "  FAIL ") + name, flush=True)
    if not cond:
        _fail += 1


def load_frames(video, n):
    cap = cv2.VideoCapture(video)
    out = []
    for _ in range(n):
        ok, f = cap.read()
        if not ok:
            break
        ok2, buf = cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok2:
            out.append((buf.tobytes(), int(f.shape[1]), int(f.shape[0])))
    cap.release()
    return out


# ── server 生命週期 ───────────────────────────────────────────────────
def start_server():
    env = dict(os.environ)
    env.update({
        "PAIN_APP_PASSWORD": PW,
        "OF2_POOL_MANAGED": "1",
        "OF2_POOL_SIZE": "2",                 # K=2 → 可測容量
        "OF2_POOL_BASE_PORT": "5570",
        # 用預設 CONTROL_REQUIRE_SESSION=0（真實預設）→ 驗證 recordings 即使旗標關閉仍需登入
        "PAIN_OUTPUT_DIR": str(SCRATCH / "e2e_output"),
    })
    (SCRATCH / "e2e_output").mkdir(parents=True, exist_ok=True)
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.app:app",
         "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
        cwd=str(WEB), env=env)


def teardown(proc):
    if proc is None:
        return
    try:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


async def wait_health(timeout=120):
    async with httpx.AsyncClient() as c:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                r = await c.get(f"{URL}/api/health", timeout=3)
                if r.status_code == 200 and r.json().get("model_loaded"):
                    return True
            except Exception:
                pass
            await asyncio.sleep(1.5)
    return False


# ── WS helpers（cookie header 版本相容）───────────────────────────────
async def ws_open(url, cookie_sid=None):
    if not cookie_sid:
        return await websockets.connect(url, max_size=12_000_000)
    hdr = {"Cookie": f"{COOKIE}={cookie_sid}"}
    try:
        return await websockets.connect(url, additional_headers=hdr, max_size=12_000_000)
    except TypeError:
        return await websockets.connect(url, extra_headers=hdr, max_size=12_000_000)


async def expect_ws_rejected(url, cookie_sid=None):
    """連線應被拒：connect 直接拋例外，或收到 error frame 後關閉。"""
    try:
        ws = await ws_open(url, cookie_sid)
    except Exception:
        return True
    try:
        msg = await asyncio.wait_for(ws.recv(), timeout=4)
        return json.loads(msg).get("type") == "error"
    except Exception:
        return True
    finally:
        try:
            await ws.close()
        except Exception:
            pass


# ── 模擬手機鏡頭：持續送影格 ──────────────────────────────────────────
async def camera_task(camera_id, token, frames, stop: asyncio.Event):
    ws = await ws_open(f"{WS}/ws/camera/{camera_id}?token={token}")
    try:
        ss = json.loads(await ws.recv())     # session_start
        sid = ss.get("session_id", "x")
        i = 0
        while not stop.is_set():
            jpeg, w, h = frames[i % len(frames)]
            await ws.send(json.dumps({
                "type": "frame", "session_id": sid, "frame_index": i,
                "client_ts": int(time.time() * 1000), "width": w, "height": h,
                "image_b64": base64.b64encode(jpeg).decode("ascii"),
            }))
            try:
                await asyncio.wait_for(ws.recv(), timeout=10)   # au_result（手機端忽略）
            except Exception:
                break
            i += 1
            await asyncio.sleep(0.06)
    finally:
        try:
            await ws.close()
        except Exception:
            pass


# ── 模擬護理站：訂閱所有鏡頭，收集訊息 ────────────────────────────────
async def monitor_task(cookie_sid, msgs: list, stop: asyncio.Event):
    ws = await ws_open(f"{WS}/ws/monitor", cookie_sid)
    try:
        msgs.append(json.loads(await ws.recv()))      # 初始 roster
        await ws.send(json.dumps({"type": "subscribe", "camera_ids": "all", "mode": "focus"}))
        while not stop.is_set():
            try:
                msgs.append(json.loads(await asyncio.wait_for(ws.recv(), timeout=0.5)))
            except asyncio.TimeoutError:
                continue
            except Exception:
                break
    finally:
        try:
            await ws.close()
        except Exception:
            pass


async def cameras_list(sid):
    async with httpx.AsyncClient() as c:
        r = await c.get(f"{URL}/api/cameras", cookies={COOKIE: sid}, timeout=5)
        return {x["camera_id"] for x in r.json().get("cameras", [])}


async def run_e2e():
    framesA = load_frames(VIDEO_A, 25)
    framesB = load_frames(VIDEO_B, 25)
    check("video A frames loaded", len(framesA) > 0)
    check("video B frames loaded", len(framesB) > 0)
    if not framesA or not framesB:
        return

    # ── 認證 ──
    print("[1] auth (login / enroll / 拒絕)")
    async with httpx.AsyncClient() as c:
        check("login wrong pw -> 401",
              (await c.post(f"{URL}/api/auth/login", json={"password": "WRONG"})).status_code == 401)
        r = await c.post(f"{URL}/api/auth/login", json={"password": PW})
        check("login ok -> 200", r.status_code == 200)
        sid = r.cookies.get(COOKIE)
        check("got session cookie", bool(sid))
        check("session authenticated",
              (await c.get(f"{URL}/api/auth/session", cookies={COOKIE: sid})).json().get("authenticated") is True)
        async with httpx.AsyncClient() as nc:   # 全新 client（無 cookie jar）才是真正「未帶 cookie」
            check("no-cookie session not auth",
                  (await nc.get(f"{URL}/api/auth/session")).json().get("authenticated") is False)
            check("/api/cameras without cookie -> 401",
                  (await nc.get(f"{URL}/api/cameras")).status_code == 401)
        tokA = (await c.post(f"{URL}/api/auth/device/enroll", json={"password": PW, "camera_id": "bed-A", "label": "A床"})).json().get("device_token")
        tokB = (await c.post(f"{URL}/api/auth/device/enroll", json={"password": PW, "camera_id": "bed-B", "label": "B床"})).json().get("device_token")
        tokC = (await c.post(f"{URL}/api/auth/device/enroll", json={"password": PW, "camera_id": "bed-C", "label": "C床"})).json().get("device_token")
        check("enroll A/B/C -> tokens", all([tokA, tokB, tokC]))
        check("enroll wrong pw -> 401",
              (await c.post(f"{URL}/api/auth/device/enroll", json={"password": "X", "camera_id": "bed-Z"})).status_code == 401)

    # ── 護理站連線 ──
    print("[2] monitor connects + roster")
    msgs = []
    stop_all = asyncio.Event()
    montask = asyncio.create_task(monitor_task(sid, msgs, stop_all))
    await asyncio.sleep(1.2)
    check("monitor got initial roster (empty)",
          any(m.get("type") == "roster" for m in msgs))

    # ── 床A 手機上線 ──
    print("[3] camera bed-A publishes (real face)")
    stopA = asyncio.Event()
    camA = asyncio.create_task(camera_task("bed-A", tokA, framesA, stopA))
    await asyncio.sleep(5.0)        # 等 worker spawn(~1s) + 影格流動
    fa = [m for m in msgs if m.get("type") == "monitor_frame" and m.get("camera_id") == "bed-A"]
    check("monitor got camera_online(bed-A)",
          any(m.get("type") == "camera_online" and m.get("camera", {}).get("camera_id") == "bed-A" for m in msgs))
    check("monitor got monitor_frame(bed-A)", len(fa) > 0)
    check("bed-A detected a face", any(m.get("result", {}).get("face_found") for m in fa))
    check("bed-A frames carry AU dict", any((m.get("result", {}).get("au") or {}) for m in fa))
    check("bed-A frames carry pain field", any("pain_prob" in (m.get("result") or {}) for m in fa))
    check("/api/cameras lists bed-A", "bed-A" in await cameras_list(sid))

    # ── 錄製：對 bed-A 一鍵錄一段（flag=0：record 本身免登入；camera_id 定位該床）──
    print("[3b] recording bed-A by camera_id")
    rec_uid = None
    async with httpx.AsyncClient() as c:
        rs = await c.post(f"{URL}/api/record/start",
                          json={"camera_id": "bed-A", "event_type": "pain"})
        check("record/start bed-A ok", rs.status_code == 200 and rs.json().get("recording") is True)
    await asyncio.sleep(3.0)        # 錄幾秒串流影格
    async with httpx.AsyncClient() as c:
        body = (await c.post(f"{URL}/api/record/stop", json={"camera_id": "bed-A"})).json()
    rec_uid = body.get("recording_uid")
    check("record/stop bed-A -> frames recorded", (body.get("frame_count") or 0) > 0)
    check("record/stop bed-A -> video_path set", bool(body.get("video_path")))

    # ── baseline 校準：用 camera_id 定位該床（B1）──
    print("[3c] baseline calibration bed-A by camera_id")
    async with httpx.AsyncClient() as c:
        rb = await c.post(f"{URL}/api/baseline/start",
                          json={"camera_id": "bed-A", "sample_count": 8})
        check("baseline/start bed-A ok", rb.status_code == 200)
    await asyncio.sleep(2.5)        # 串流中收滿樣本 → finalize
    async with httpx.AsyncClient() as c:
        bstat = (await c.get(f"{URL}/api/baseline", params={"camera_id": "bed-A"})).json()
    check("baseline bed-A active or calibrating", bool(bstat.get("active") or bstat.get("calibrating")))

    # ── 錄影管理 API 一律需登入（本次修的重點：即使 CONTROL_REQUIRE_SESSION=0 也擋）──
    print("[3d] recordings APIs require login (even with the flag OFF)")
    async with httpx.AsyncClient() as nc:        # 無 cookie → 應被擋
        check("GET /api/recordings without session -> 401",
              (await nc.get(f"{URL}/api/recordings")).status_code == 401)
    async with httpx.AsyncClient() as c:         # 有 cookie → OK
        rl = await c.get(f"{URL}/api/recordings", cookies={COOKIE: sid})
        check("GET /api/recordings with session -> 200", rl.status_code == 200)
        recs = rl.json().get("recordings", []) if rl.status_code == 200 else []
        check("recorded clip is listed",
              (any(r.get("recording_uid") == rec_uid for r in recs)) if rec_uid else (len(recs) > 0))
    if rec_uid:
        async with httpx.AsyncClient() as nc:
            check("GET recording VIDEO without session -> 401",
                  (await nc.get(f"{URL}/api/recordings/{rec_uid}/video")).status_code == 401)
        async with httpx.AsyncClient() as c:
            check("GET recording VIDEO with session -> 200",
                  (await c.get(f"{URL}/api/recordings/{rec_uid}/video", cookies={COOKIE: sid})).status_code == 200)

    # ── 床B 手機上線（第 2 個 worker 並行）──
    print("[4] camera bed-B publishes (different face) — 2 workers parallel")
    stopB = asyncio.Event()
    camB = asyncio.create_task(camera_task("bed-B", tokB, framesB, stopB))
    await asyncio.sleep(5.0)
    ids = await cameras_list(sid)
    check("both bed-A & bed-B online (pool 2 parallel)", "bed-A" in ids and "bed-B" in ids)
    fb = [m for m in msgs if m.get("type") == "monitor_frame" and m.get("camera_id") == "bed-B"]
    check("monitor got monitor_frame(bed-B)", len(fb) > 0)
    check("bed-B detected a face", any(m.get("result", {}).get("face_found") for m in fb))

    # ── 容量：第 3 台（K=2 已滿）被拒 ──
    print("[5] capacity: 3rd camera rejected (K=2)")
    check("3rd camera bed-C rejected at capacity",
          await expect_ws_rejected(f"{WS}/ws/camera/bed-C?token={tokC}"))

    # ── 認證負向 ──
    print("[6] auth negatives")
    check("monitor without cookie rejected",
          await expect_ws_rejected(f"{WS}/ws/monitor", cookie_sid=None))
    check("camera with bad token rejected",
          await expect_ws_rejected(f"{WS}/ws/camera/bed-A?token=BADTOKEN"))

    # ── presence：床A 下線 → 即時移除（無佔位）──
    print("[7] camera bed-A offline -> removed (presence, no placeholder)")
    n_off_before = len([m for m in msgs if m.get("type") == "camera_offline"])
    stopA.set()
    try:
        await asyncio.wait_for(camA, timeout=6)
    except Exception:
        pass
    await asyncio.sleep(2.5)
    check("monitor got camera_offline(bed-A)",
          any(m.get("type") == "camera_offline" and m.get("camera_id") == "bed-A" for m in msgs))
    ids2 = await cameras_list(sid)
    check("bed-A removed; bed-B still online", "bed-A" not in ids2 and "bed-B" in ids2)

    # ── 收尾 task ──
    stopB.set()
    stop_all.set()
    for t in (camB, montask):
        try:
            await asyncio.wait_for(t, timeout=6)
        except Exception:
            pass


async def main():
    server = start_server()
    print(f"[boot] test server pid={server.pid} starting on :{PORT} (managed pool K=2)…", flush=True)
    try:
        ok = await wait_health(150)
        check("test server healthy", ok)
        if ok:
            await run_e2e()
    finally:
        teardown(server)
        print("[boot] test server torn down (process tree killed).", flush=True)

    print()
    if _fail:
        print(f"E2E RESULT: {_fail} FAILED")
        return 1
    print("E2E RESULT: ALL PASS ***")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
