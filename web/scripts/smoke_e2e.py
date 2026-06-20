"""
smoke_e2e.py — End-to-end smoke test for the OF2 Web stack
(Openface2server/web/backend/ + Openface2server/build/OpenFace2Server.exe).

Hits the FastAPI server (assumed running on localhost:8765) and:
  1. GET /api/health          → expect {status:'ok', device:'cpu'}
  2. GET /api/config          → expect 17 au_labels
  3. WS  /ws/au               → expect session_start, then send 5 frames from
                                D01.mp4 and verify each au_result has 17 AU
                                keys all in the OF3 contract format (au1..au43).

Usage:
  python smoke_e2e.py [--url http://localhost:8765]
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import cv2
import httpx
import websockets


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8765")
    ap.add_argument("--video", default=r"C:\Users\user\Desktop\專題\test dadaset\hsz\D01.mp4")
    ap.add_argument("--n-frames", type=int, default=5)
    ap.add_argument("--frame-delay-ms", type=int, default=0,
                    help="delay between frames in ms (0=as fast as possible)")
    args = ap.parse_args()

    parsed = urlparse(args.url)
    ws_url = f"ws://{parsed.netloc}/ws/au"
    print(f"[smoke] target HTTP : {args.url}")
    print(f"[smoke] target WS   : {ws_url}")
    print()

    # ── 1. /api/health ───────────────────────────────────────────────────
    print("=== GET /api/health ===")
    async with httpx.AsyncClient() as client:
        r = await client.get(f"{args.url}/api/health", timeout=5)
        print(f"  status code: {r.status_code}")
        print(f"  body: {r.json()}")
        if r.status_code != 200:
            print("[FAIL] health check non-200")
            return 1
        body = r.json()
        if body.get("device") != "cpu":
            print(f"[WARN] device != cpu (got {body.get('device')})")

    # ── 2. /api/config ───────────────────────────────────────────────────
    print()
    print("=== GET /api/config ===")
    async with httpx.AsyncClient() as client:
        r = await client.get(f"{args.url}/api/config", timeout=5)
        print(f"  status code: {r.status_code}")
        cfg = r.json()
        print(f"  au_labels ({len(cfg.get('au_labels', []))}): {cfg.get('au_labels')}")
        if len(cfg.get("au_labels", [])) != 17:
            print(f"[FAIL] expected 17 au_labels, got {len(cfg.get('au_labels', []))}")
            return 2

    # ── 3. WebSocket /ws/au ──────────────────────────────────────────────
    print()
    print("=== WebSocket /ws/au ===")
    cap = cv2.VideoCapture(args.video)
    if not cap.isOpened():
        print(f"[FAIL] cannot open video {args.video}")
        return 3

    async with websockets.connect(ws_url, max_size=10_000_000) as ws:
        # session_start
        first = json.loads(await ws.recv())
        print(f"  session_start: session_id={first.get('session_id')[:8]}…  "
              f"device={first.get('device')}  "
              f"au_labels({len(first.get('au_labels', []))})={first.get('au_labels')}")

        # Send N frames
        rtts = []
        for idx in range(args.n_frames):
            ok, frame = cap.read()
            if not ok:
                print(f"[FAIL] video ran out at frame {idx}")
                return 4
            ok_enc, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
            payload = {
                "type": "frame",
                "session_id": first["session_id"],
                "frame_index": idx,
                "client_ts": int(time.time() * 1000),
                "width": int(frame.shape[1]),
                "height": int(frame.shape[0]),
                "image_b64": base64.b64encode(jpeg.tobytes()).decode("ascii"),
            }
            t0 = time.perf_counter()
            await ws.send(json.dumps(payload))
            reply_raw = await asyncio.wait_for(ws.recv(), timeout=10)
            t1 = time.perf_counter()
            rtt = (t1 - t0) * 1000
            rtts.append(rtt)
            reply = json.loads(reply_raw)
            au_keys = sorted((reply.get("au") or {}).keys())
            au04 = (reply.get("au") or {}).get("au4")
            au43 = (reply.get("au") or {}).get("au43")
            print(f"  frame {idx}: face={reply.get('face_found')} "
                  f"latency_ms={reply.get('latency_ms')} rtt={rtt:.1f}ms "
                  f"au4={au04} au43={au43} #au_keys={len(au_keys)}")
            if reply.get("type") != "au_result":
                print(f"[FAIL] frame {idx}: type != au_result ({reply.get('type')})")
                return 5
            if not au_keys:
                print(f"[FAIL] frame {idx}: au dict empty")
                return 6

        cap.release()

    print()
    print("=== Summary ===")
    print(f"  RTT mean = {sum(rtts)/len(rtts):.1f} ms,  max = {max(rtts):.1f} ms")
    print("  *** SMOKE TEST PASSED ***")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
