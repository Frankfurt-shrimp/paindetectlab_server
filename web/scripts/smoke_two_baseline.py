"""
smoke_two_baseline.py — 驗證兩個 session 的 baseline 互相獨立。
A session：校準 baseline。B session：不校準。
確認 A 的 baseline active=True，B 仍 active=False（不連動）。
"""
import asyncio, base64, json
import cv2, httpx, websockets

VIDEO = r"C:\Users\user\Desktop\專題\test dadaset\彭志筠\P007.mp4"

async def open_session(name):
    ws = await websockets.connect("ws://localhost:8765/ws/au", max_size=None)
    hello = json.loads(await ws.recv())
    print(f"[{name}] session_id = {hello['session_id'][:8]}")
    return ws, hello["session_id"]

async def send_frames(ws, sid, frames, n):
    for i in range(n):
        await ws.send(json.dumps({"type":"frame","session_id":sid,"frame_index":i,
                                  "client_ts":0,"width":640,"height":480,"image_b64":frames[i%len(frames)]}))
        await ws.recv()

async def main():
    cap = cv2.VideoCapture(VIDEO); frames=[]
    while len(frames) < 35:
        ok, fr = cap.read()
        if not ok: break
        ok2, buf = cv2.imencode(".jpg", fr, [cv2.IMWRITE_JPEG_QUALITY, 70])
        frames.append(base64.b64encode(buf).decode())
    cap.release()

    wsA, sidA = await open_session("A")
    wsB, sidB = await open_session("B")

    async with httpx.AsyncClient() as client:
        # A 開始校準（30 樣本）
        r = await client.post("http://localhost:8765/api/baseline/start",
                              json={"sample_count": 30, "session_id": sidA})
        print(f"[A] 校準啟動: calibrating={r.json()['calibrating']}")

        # A 串流 35 幀（餵滿校準）、B 也串流 35 幀（但沒校準）
        await send_frames(wsA, sidA, frames, 35)
        await send_frames(wsB, sidB, frames, 35)

        # 查兩邊 baseline 狀態
        ra = (await client.get(f"http://localhost:8765/api/baseline?session_id={sidA}")).json()
        rb = (await client.get(f"http://localhost:8765/api/baseline?session_id={sidB}")).json()
        print()
        print(f"[A] baseline active={ra['active']}  calibrating={ra['calibrating']}  samples={ra['samples_collected']}")
        print(f"[B] baseline active={rb['active']}  calibrating={rb['calibrating']}  samples={rb['samples_collected']}")
        print()
        if ra['active'] and not rb['active']:
            print("結果：A 有 baseline、B 沒有 → 獨立，不連動")
        else:
            print(f"結果：!! 異常 — A.active={ra['active']} B.active={rb['active']}")

    await wsA.close(); await wsB.close()

asyncio.run(main())
