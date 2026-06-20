"""
smoke_pain.py — 驗證 TCN 疼痛欄位端到端有輸出。
送 40 幀（>min_frames=20）並印出 pain 欄位。
"""
import asyncio, base64, json, sys
from pathlib import Path
import cv2, websockets

VIDEO = r"C:\Users\user\Desktop\專題\test dadaset\彭志筠\P007.mp4"  # 痛苦標注的影片
N = 45

async def main():
    cap = cv2.VideoCapture(VIDEO)
    frames = []
    while len(frames) < N:
        ok, fr = cap.read()
        if not ok: break
        ok2, buf = cv2.imencode(".jpg", fr, [cv2.IMWRITE_JPEG_QUALITY, 70])
        frames.append(base64.b64encode(buf).decode())
    cap.release()
    print(f"讀到 {len(frames)} 幀")

    async with websockets.connect("ws://localhost:8765/ws/au", max_size=None) as ws:
        hello = json.loads(await ws.recv())
        print("session_start:", hello.get("backend"), "au_labels=", len(hello.get("au_labels",[])))
        sid = hello["session_id"]
        first_pain_frame = None
        for i, b64 in enumerate(frames):
            await ws.send(json.dumps({
                "type":"frame","session_id":sid,"frame_index":i,
                "client_ts":0,"width":640,"height":480,"image_b64":b64}))
            r = json.loads(await ws.recv())
            if i % 10 == 0 or (r.get("pain_ready") and first_pain_frame is None):
                print(f"  幀{i:2d}: face={r.get('face_found')} "
                      f"pain_prob={r.get('pain_prob')} "
                      f"smoothed={r.get('pain_prob_smoothed')} "
                      f"flag={r.get('pain_flag')} ready={r.get('pain_ready')} "
                      f"frames={r.get('pain_frames')} lat={r.get('latency_ms'):.0f}ms")
            if r.get("pain_ready") and first_pain_frame is None:
                first_pain_frame = i
        print(f"\n第一次 pain_ready 在幀 {first_pain_frame}")
        print("最後一幀完整:", json.dumps({k:r.get(k) for k in
              ['face_found','pain_prob','pain_prob_smoothed','pain_flag','pain_ready','pain_frames','emotion']},
              ensure_ascii=False))

asyncio.run(main())
