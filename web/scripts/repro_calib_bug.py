"""
repro_calib_bug.py — 重現組員回報的 bug。
完全照組員方式：POST /api/baseline/start 不帶 session_id，
WS 串流（server 給 uuid session），GET /api/baseline 不帶 session_id。
預期（若診斷正確）：samples_collected 恆為 0。
"""
import asyncio, base64, json
import cv2, httpx, websockets

VIDEO = r"C:\Users\user\Desktop\專題\test dadaset\彭志筠\P007.mp4"

async def main():
    cap = cv2.VideoCapture(VIDEO); frames=[]
    while len(frames) < 12:
        ok, fr = cap.read()
        if not ok: break
        ok2, buf = cv2.imencode(".jpg", fr, [cv2.IMWRITE_JPEG_QUALITY, 70])
        frames.append(base64.b64encode(buf).decode())
    cap.release()

    # 先連 WS（組員 4.2：串流中才校準）
    ws = await websockets.connect("ws://localhost:8765/ws/au", max_size=None)
    hello = json.loads(await ws.recv())
    sid = hello["session_id"]
    print(f"WS session_id = {sid[:8]}")

    async with httpx.AsyncClient() as client:
        # POST 不帶 session_id（組員的做法）
        r = await client.post("http://localhost:8765/api/baseline/start",
                              json={"sample_count": 30})
        print(f"POST start (無 session_id) → calibrating={r.json()['calibrating']}")
        print("─" * 50)
        for i in range(10):
            await ws.send(json.dumps({"type":"frame","session_id":sid,"frame_index":i,
                          "client_ts":0,"width":640,"height":480,"image_b64":frames[i]}))
            res = json.loads(await ws.recv())
            # GET 不帶 session_id（組員的做法）
            poll = (await client.get("http://localhost:8765/api/baseline")).json()
            print(f"  幀{i}: au_result face={res.get('face_found')} qd={res.get('queue_depth')}"
                  f"  |  GET samples={poll['samples_collected']}/{poll['samples_target']}")
    await ws.close()

asyncio.run(main())
