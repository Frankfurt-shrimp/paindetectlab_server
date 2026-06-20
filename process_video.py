"""
process_video.py — Step 0 sanity check.

Read a video file frame-by-frame, send each frame to OpenFace2Server (running
on tcp://127.0.0.1:5555), collect AU + PSPI per frame, write CSV + summary.

PSPI formula (Prkachin & Solomon Pain Index):
    PSPI = AU4 + max(AU6,AU7) + max(AU9,AU10) + AU43_proxy(AU45)

Usage:
    python process_video.py <video_path> [--out csv_path]
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
import time
from pathlib import Path

import cv2
import zmq


PSPI_AU_KEYS = ["AU04", "AU06", "AU07", "AU09", "AU10", "AU45"]


def compute_pspi(au: dict) -> float:
    au04 = au.get("AU04", 0.0) or 0.0
    au06 = au.get("AU06", 0.0) or 0.0
    au07 = au.get("AU07", 0.0) or 0.0
    au09 = au.get("AU09", 0.0) or 0.0
    au10 = au.get("AU10", 0.0) or 0.0
    au45 = au.get("AU45", 0.0) or 0.0
    return au04 + max(au06, au07) + max(au09, au10) + au45


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("video", help="path to .mp4 video file")
    ap.add_argument("--addr", default="tcp://127.0.0.1:5555")
    ap.add_argument("--out", default=None,
                    help="output CSV path; default = <video>.openface2.csv")
    ap.add_argument("--quality", type=int, default=80,
                    help="JPEG quality when re-encoding frames (default 80)")
    ap.add_argument("--max-frames", type=int, default=0,
                    help="cap frames to process (0 = entire video)")
    args = ap.parse_args()

    video_path = Path(args.video)
    if not video_path.is_file():
        print(f"[FATAL] video not found: {video_path}", file=sys.stderr)
        return 2

    out_path = Path(args.out) if args.out else \
        video_path.with_suffix(video_path.suffix + ".openface2.csv")

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        print(f"[FATAL] cv2.VideoCapture failed: {video_path}", file=sys.stderr)
        return 3
    fps_in = cap.get(cv2.CAP_PROP_FPS) or 30.0
    n_in = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    print(f"[INFO] video : {video_path.name}  in_fps={fps_in:.1f}  total_frames={n_in}")

    ctx = zmq.Context.instance()
    sock = ctx.socket(zmq.REQ)
    sock.setsockopt(zmq.LINGER, 0)
    sock.setsockopt(zmq.RCVTIMEO, 10000)
    print(f"[INFO] connecting OF2Server at {args.addr}")
    sock.connect(args.addr)

    rtt_list: list[float] = []
    server_ms_list: list[float] = []
    pspi_list: list[float] = []
    face_found_count = 0

    csv_fields = (
        ["frame", "t_sec", "face_found", "confidence", "pspi"]
        + [f"AU{n:02d}" for n in (1, 2, 4, 5, 6, 7, 9, 10, 12, 14, 15, 17, 20, 23, 25, 26, 45)]
        + ["server_ms", "rtt_ms"]
    )
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=csv_fields)
        w.writeheader()

        idx = 0
        t_start = time.perf_counter()
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if args.max_frames and idx >= args.max_frames:
                break

            ok_enc, jpeg = cv2.imencode(
                ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, args.quality])
            if not ok_enc:
                idx += 1
                continue

            t0 = time.perf_counter()
            sock.send(jpeg.tobytes())
            try:
                reply = sock.recv()
            except zmq.error.Again:
                print(f"[FATAL] timeout at frame {idx}")
                return 4
            t1 = time.perf_counter()
            rtt = (t1 - t0) * 1000
            rtt_list.append(rtt)

            data = json.loads(reply.decode("utf-8"))
            au = data.get("au_intensity") or {}
            face_found = bool(data.get("face_found"))
            if face_found:
                face_found_count += 1
            pspi = compute_pspi(au) if face_found else 0.0
            pspi_list.append(pspi)
            server_ms_list.append(float(data.get("latency_ms", 0)))

            row = {
                "frame": idx,
                "t_sec": round(idx / fps_in, 4),
                "face_found": int(face_found),
                "confidence": round(float(data.get("confidence", 0.0)), 4),
                "pspi": round(pspi, 3),
                "server_ms": data.get("latency_ms", 0),
                "rtt_ms": round(rtt, 1),
            }
            for k in PSPI_AU_KEYS + ["AU01", "AU02", "AU05", "AU12", "AU14",
                                     "AU15", "AU17", "AU20", "AU23", "AU25", "AU26"]:
                row[k] = round(float(au.get(k, 0.0) or 0.0), 3)
            w.writerow(row)

            if idx < 5 or idx % 50 == 0:
                print(f"  frame {idx:4d} t={row['t_sec']:6.2f}s "
                      f"face={face_found} conf={row['confidence']:.3f} "
                      f"PSPI={pspi:.2f}  AU04={row['AU04']:.2f} AU45={row['AU45']:.2f} "
                      f"srv={row['server_ms']}ms rtt={rtt:.1f}ms")
            idx += 1

        wall = time.perf_counter() - t_start

    cap.release()
    sock.close()
    ctx.term()

    print()
    print("=" * 60)
    print(f"  total frames    : {idx}")
    print(f"  face found      : {face_found_count}/{idx} ({100*face_found_count/max(idx,1):.1f}%)")
    if rtt_list:
        print(f"  RTT mean/p95/max ms = {statistics.mean(rtt_list):.1f} / "
              f"{sorted(rtt_list)[int(len(rtt_list)*0.95)]:.1f} / "
              f"{max(rtt_list):.1f}")
        print(f"  srv mean/p95/max ms = {statistics.mean(server_ms_list):.1f} / "
              f"{sorted(server_ms_list)[int(len(server_ms_list)*0.95)]:.1f} / "
              f"{max(server_ms_list):.1f}")
        print(f"  effective FPS   : {idx/wall:.1f}  (wall = {wall:.1f}s)")
    if pspi_list:
        non_zero = [p for p in pspi_list if p > 0.1]
        print(f"  PSPI mean / p50 / p95 / max = "
              f"{statistics.mean(pspi_list):.2f} / "
              f"{statistics.median(pspi_list):.2f} / "
              f"{sorted(pspi_list)[int(len(pspi_list)*0.95)]:.2f} / "
              f"{max(pspi_list):.2f}")
        print(f"  PSPI > 0.1 frames: {len(non_zero)}/{len(pspi_list)} "
              f"({100*len(non_zero)/len(pspi_list):.1f}%)")
    print(f"  CSV written     : {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
