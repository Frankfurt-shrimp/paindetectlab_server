"""
smoke_record.py — 端到端測試一鍵錄製。
驗證：pre-roll（先串流數秒再按錄，開頭應含 pre-roll 幀）、event_type 標籤、
mp4 產出、DB 寫入、stop 回傳。
"""
import asyncio, base64, json, time
from pathlib import Path
import cv2, httpx, websockets

VIDEO = r"C:\Users\user\Desktop\專題\test dadaset\彭志筠\P007.mp4"

async def main():
    cap = cv2.VideoCapture(VIDEO); frames=[]
    while len(frames) < 60:
        ok, fr = cap.read()
        if not ok: break
        ok2, buf = cv2.imencode(".jpg", fr, [cv2.IMWRITE_JPEG_QUALITY, 70])
        frames.append(base64.b64encode(buf).decode())
    cap.release()
    print(f"讀到 {len(frames)} 幀測試素材")

    ws = await websockets.connect("ws://localhost:8765/ws/au", max_size=None)
    sid = json.loads(await ws.recv())["session_id"]
    print(f"WS session = {sid[:8]}")

    async def send(i):
        await ws.send(json.dumps({"type":"frame","session_id":sid,"frame_index":i,
                      "client_ts":0,"width":640,"height":480,"image_b64":frames[i%len(frames)]}))
        await ws.recv()

    async with httpx.AsyncClient() as client:
        # 1) 先串流 15 幀（模擬「按錄前已經在串流」→ 這些會進 pre-roll buffer）
        print("\n[1] 先串流 15 幀（按錄前）...")
        for i in range(15):
            await send(i); await asyncio.sleep(0.05)

        # 2) 按下錄製（event_type=pain）
        r = await client.post("http://localhost:8765/api/record/start",
                              json={"event_type": "pain", "notes": "smoke test"})
        st = r.json()
        print(f"[2] 按錄製：uid={st.get('recording_uid')} event={st.get('event_type')} "
              f"preroll_start={st.get('preroll_start_at','?')[-12:]} button={st.get('button_pressed_at','?')[-12:]}")
        uid = st["recording_uid"]

        # 3) 繼續串流 25 幀（錄製中）
        print("[3] 錄製中串流 25 幀...")
        for i in range(15, 40):
            await send(i); await asyncio.sleep(0.05)

        # 查狀態
        stat = (await client.get(f"http://localhost:8765/api/record/status?session_id={sid}")).json()
        print(f"[4] 狀態：recording={stat['recording']} elapsed={stat.get('elapsed_sec')}s "
              f"frames={stat.get('frame_count')}")

        # 4) 停止
        r = await client.post("http://localhost:8765/api/record/stop", json={"session_id": sid})
        stop = r.json()
        print(f"[5] 停止：uid={stop.get('recording_uid')} duration={stop.get('duration_sec')}s "
              f"frames={stop.get('frame_count')} video={stop.get('video_path')}")

        # 5) 查 DB
        det = (await client.get(f"http://localhost:8765/api/recordings/{uid}")).json()
        print(f"\n[6] DB 紀錄：")
        for k in ["recording_uid","event_type","duration_sec","frame_count","fps",
                  "width","height","pain_score_hint","face_found_ratio","baseline_active",
                  "stop_reason","video_path","notes"]:
            print(f"      {k}: {det.get(k)}")

        # 6) 確認 mp4 真的存在且可開（output/ = web/output/）
        OUTPUT_DIR = Path(__file__).resolve().parents[1] / "output"
        vp = OUTPUT_DIR / det["video_path"]
        print(f"\n[7] 影片檔: {vp}")
        print(f"      存在: {vp.is_file()}  大小: {vp.stat().st_size//1024 if vp.is_file() else 0} KB")
        if vp.is_file():
            cap2 = cv2.VideoCapture(str(vp))
            n = int(cap2.get(cv2.CAP_PROP_FRAME_COUNT))
            fps = cap2.get(cv2.CAP_PROP_FPS)
            cap2.release()
            print(f"      mp4 可讀：{n} 幀, {fps:.1f} fps")
            # pre-roll 驗證：錄到的幀數應 > 錄製中送的 25 幀（含 pre-roll 的 15 幀）
            print(f"\n[驗證] 錄製總幀 {det['frame_count']} 應 > 錄製中送的 25（含 pre-roll）: "
                  f"{'通過 ✓' if det['frame_count'] > 25 else '未含 pre-roll ✗'}")

    await ws.close()

asyncio.run(main())
