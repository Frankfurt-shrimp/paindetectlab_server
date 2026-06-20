"""
client_test.py — Phase 2 ZMQ client smoke test.

Sends a sequence of JPEG frames to OpenFace2Server.exe (running with
--zmq tcp://127.0.0.1:5555) and reports per-frame latency + AU summary.

Usage:
    python client_test.py [--n 30] [--addr tcp://127.0.0.1:5555]
"""
import argparse
import json
import statistics
import sys
import time
from pathlib import Path

import cv2
import zmq


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--addr", default="tcp://127.0.0.1:5555")
    ap.add_argument("--n", type=int, default=30,
                    help="number of frames to send (cycles through sample dir)")
    ap.add_argument("--samples", default=None,
                    help="path to image_sequence dir (default: OF bin samples)")
    args = ap.parse_args()

    of_bin = Path(r"C:\Users\user\Desktop\專題\AFER\OpenFace\bin\OpenFace_2.2.0_win_x64")
    sample_dir = Path(args.samples) if args.samples else (of_bin / "samples" / "image_sequence")
    images = sorted(sample_dir.glob("*.jpg"))
    if not images:
        print(f"[FATAL] no .jpg under {sample_dir}", file=sys.stderr)
        sys.exit(2)
    print(f"[INFO] using {len(images)} sample images from {sample_dir}")

    ctx = zmq.Context.instance()
    sock = ctx.socket(zmq.REQ)
    sock.setsockopt(zmq.LINGER, 0)
    sock.setsockopt(zmq.RCVTIMEO, 10000)   # 10s timeout
    print(f"[INFO] connecting to {args.addr}")
    sock.connect(args.addr)

    latencies = []
    server_latencies = []
    au04_series = []
    au_keys_seen = None

    for i in range(args.n):
        img_path = images[i % len(images)]
        jpeg_bytes = img_path.read_bytes()

        t0 = time.perf_counter()
        sock.send(jpeg_bytes)
        try:
            reply = sock.recv()
        except zmq.error.Again:
            print(f"[FATAL] timeout waiting for frame {i}")
            sys.exit(3)
        t1 = time.perf_counter()

        rtt_ms = (t1 - t0) * 1000.0
        latencies.append(rtt_ms)

        try:
            data = json.loads(reply.decode("utf-8"))
        except json.JSONDecodeError:
            print(f"[FATAL] frame {i}: invalid JSON: {reply[:200]}")
            sys.exit(4)

        server_lat = data.get("latency_ms", 0)
        server_latencies.append(server_lat)
        au_int = data.get("au_intensity") or {}
        au04 = au_int.get("AU04")
        au04_series.append(au04)

        if au_keys_seen is None and au_int:
            au_keys_seen = sorted(au_int.keys())

        if i < 5 or i == args.n - 1:
            face_found = data.get("face_found")
            conf = data.get("confidence") or 0.0
            au04_str = f"{au04:.2f}" if au04 is not None else "None"
            print(f"  frame {i:3d} {img_path.name}: face={face_found} "
                  f"conf={conf:.3f} AU04={au04_str} "
                  f"rtt={rtt_ms:.1f}ms server={server_lat}ms")

    print("\n=== Summary ===")
    print(f"  frames sent       : {len(latencies)}")
    print(f"  RTT  mean / p50 / p95 / max  ms = "
          f"{statistics.mean(latencies):.1f} / "
          f"{statistics.median(latencies):.1f} / "
          f"{sorted(latencies)[int(len(latencies)*0.95)]:.1f} / "
          f"{max(latencies):.1f}")
    print(f"  srv  mean / p50 / p95 / max  ms = "
          f"{statistics.mean(server_latencies):.1f} / "
          f"{statistics.median(server_latencies):.1f} / "
          f"{sorted(server_latencies)[int(len(server_latencies)*0.95)]:.1f} / "
          f"{max(server_latencies):.1f}")
    print(f"  effective FPS    = "
          f"{1000.0 / statistics.mean(latencies):.1f}")
    print(f"  AU keys returned : {au_keys_seen}")
    print(f"  AU04 trace       : "
          f"{[f'{v:.2f}' if v is not None else 'None' for v in au04_series]}")

    sock.close()
    ctx.term()


if __name__ == "__main__":
    main()
