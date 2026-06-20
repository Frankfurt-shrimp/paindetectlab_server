"""
hsemotion_probe.py — first-run model download + sanity check.

Verifies:
  1. hsemotion package can be imported
  2. model `enet_b0_8_best_afew` downloads + loads
  3. predict_emotions() runs on a test image and returns 8 scores

Run:
  python hsemotion_probe.py [path/to/face.jpg]
"""
import sys
import time
from pathlib import Path

import cv2
import numpy as np


def main():
    print("=== HSEmotion probe ===")
    # torch 2.6+ defaults weights_only=True; HSEmotion ships full models
    import torch
    _orig = torch.load
    torch.load = lambda *a, **kw: (kw.setdefault("weights_only", False), _orig(*a, **kw))[1]

    t0 = time.perf_counter()
    from hsemotion.facial_emotions import HSEmotionRecognizer
    print(f"[1] hsemotion imported in {(time.perf_counter()-t0)*1000:.0f} ms")

    t0 = time.perf_counter()
    rec = HSEmotionRecognizer(model_name="enet_b0_8_best_afew", device="cpu")
    print(f"[2] Model loaded in {(time.perf_counter()-t0)*1000:.0f} ms")

    # Locate test image
    if len(sys.argv) > 1:
        img_path = Path(sys.argv[1])
    else:
        # Use a bundled OpenFace sample
        img_path = Path(r"C:\Users\user\Desktop\專題\AFER\OpenFace\bin\OpenFace_2.2.0_win_x64\samples\image_sequence\015.jpg")
    print(f"[3] Loading test image: {img_path}")
    # cv2.imread can't handle UTF-8 paths on Windows ("專題" mojibake);
    # read raw bytes ourselves and feed cv2.imdecode (same as production).
    raw = img_path.read_bytes()
    img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        print("[FATAL] cv2.imdecode returned None"); sys.exit(2)
    rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)

    # Run inference 3 times (first is warmup; later are real perf)
    for i in range(3):
        t0 = time.perf_counter()
        label, scores = rec.predict_emotions(rgb, logits=False)
        dt = (time.perf_counter() - t0) * 1000
        print(f"[4.{i}] label='{label}'  inference={dt:.1f} ms  scores_shape={getattr(scores, 'shape', type(scores))}")

    # Show all 8 scores
    print("\n[5] All-class probabilities:")
    if hasattr(rec, "idx_to_class"):
        for idx, cls in rec.idx_to_class.items():
            print(f"    {cls:>10s}: {float(scores[idx])*100:5.2f}%")
    else:
        print(f"    raw scores: {scores}")

    # Print model cache location
    try:
        import torch
        cache = Path(torch.hub.get_dir())
        print(f"\n[6] Torch hub cache dir: {cache}")
        if cache.exists():
            for p in cache.rglob("*"):
                if p.is_file() and p.stat().st_size > 1_000_000:
                    print(f"    {p}  ({p.stat().st_size/1e6:.1f} MB)")
    except Exception as e:
        print(f"[6] (cache enumeration skipped: {e})")

    print("\n*** PROBE PASSED ***")


if __name__ == "__main__":
    main()
