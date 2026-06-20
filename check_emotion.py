"""Quick check: send one D01.mp4 frame, print full AuResult JSON."""
import asyncio, base64, json, time
from pathlib import Path
import cv2, websockets

async def main():
    cap = cv2.VideoCapture(r"C:\Users\user\Desktop\專題\test dadaset\hsz\D01.mp4")
    cap.read(); cap.read(); cap.read()       # skip first few warmup frames
    ok, frame = cap.read()
    _, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])

    async with websockets.connect("ws://localhost:8765/ws/au") as ws:
        sess = json.loads(await ws.recv())
        sid = sess["session_id"]
        await ws.send(json.dumps({
            "type": "frame", "session_id": sid, "frame_index": 0,
            "client_ts": int(time.time()*1000),
            "width": frame.shape[1], "height": frame.shape[0],
            "image_b64": base64.b64encode(jpeg.tobytes()).decode("ascii"),
        }))
        reply = json.loads(await ws.recv())

    # Print emotion-relevant fields
    print(f"  face_found     : {reply['face_found']}")
    print(f"  latency_ms     : {reply['latency_ms']:.2f}")
    print(f"  emotion        : {reply.get('emotion')}")
    print(f"  emotion_conf   : {reply.get('emotion_conf')}")
    print(f"  emotion_scores :")
    scores = reply.get("emotion_scores") or {}
    for cls, p in sorted(scores.items(), key=lambda x: -x[1]):
        bar = "█" * int(p * 30)
        print(f"    {cls:>10s}: {p*100:5.2f}%  {bar}")

asyncio.run(main())
