"""
smoke_calib_progress.py — 確認校準時 API 真的回傳遞增的 N/30。
開 WS → 啟動校準(target=30) → 邊串流邊輪詢 GET /api/baseline，印出 samples_collected。
"""
import asyncio, base64, json
import cv2, httpx, websockets

VIDEO = r"C:\Users\user\Desktop\專題\test dadaset\彭志筠\P007.mp4"
TARGET = 30

async def main():
    cap = cv2.VideoCapture(VIDEO); frames=[]
    while len(frames) < 60:
        ok, fr = cap.read()
        if not ok: break
        ok2, buf = cv2.imencode(".jpg", fr, [cv2.IMWRITE_JPEG_QUALITY, 70])
        frames.append(base64.b64encode(buf).decode())
    cap.release()

    ws = await websockets.connect("ws://localhost:8765/ws/au", max_size=None)
    hello = json.loads(await ws.recv())
    sid = hello["session_id"]
    print(f"WS session_id = {sid[:8]}")

    async with httpx.AsyncClient() as client:
        # 啟動校準
        r = await client.post("http://localhost:8765/api/baseline/start",
                              json={"sample_count": TARGET, "session_id": sid})
        st = r.json()
        print(f"啟動校準回傳: calibrating={st['calibrating']}  "
              f"samples={st['samples_collected']}/{st['samples_target']}")
        print("─" * 50)

        # 邊串流邊輪詢
        seen = set()
        for i in range(60):
            await ws.send(json.dumps({"type":"frame","session_id":sid,"frame_index":i,
                          "client_ts":0,"width":640,"height":480,"image_b64":frames[i]}))
            await ws.recv()
            poll = (await client.get(f"http://localhost:8765/api/baseline?session_id={sid}")).json()
            n = poll["samples_collected"]; tgt = poll["samples_target"]
            cal = poll["calibrating"]; act = poll["active"]
            # 只印有變化的點，避免洗版
            key = (n, cal, act)
            if key not in seen:
                seen.add(key)
                print(f"  幀{i:2d}: API 回傳 {n}/{tgt}  calibrating={cal}  active={act}")
            if act and not cal:
                print("─" * 50)
                print(f"校準完成：active=True, calibrating=False, 共收 {n} 樣本")
                break

    await ws.close()

asyncio.run(main())
