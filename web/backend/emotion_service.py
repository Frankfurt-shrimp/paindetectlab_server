"""
emotion_service.py — HSEmotion classifier as Phase 3.5 add-on.

We don't run a separate face detector — OF2Server already returns the face
bbox in its ZMQ reply, so we just crop and classify. Net latency overhead
per face-found frame: ~3 ms cv::imdecode (already needed) + ~12 ms emotion
inference. No-face frames pay ~0 ms.

Output schema additions (already declared in schemas.py):
  emotion        : str  (one of 8 AffectNet labels)
  emotion_conf   : float in [0, 1]
  emotion_scores : dict[str, float]  full 8-way distribution
"""
from __future__ import annotations

import time
from typing import Optional

import cv2
import numpy as np


# Stable order matches HSEmotionRecognizer.idx_to_class for `_8` models.
# Source: hsemotion/facial_emotions.py line ~38 — exact strings, casing
# preserved. Note "Happiness" / "Sadness" not "happy" / "sad".
HSEMOTION_LABELS = (
    "Anger", "Contempt", "Disgust", "Fear",
    "Happiness", "Neutral", "Sadness", "Surprise",
)


class EmotionService:
    """HSEmotion wrapper — load once at startup, then predict(frame, bbox)."""

    def __init__(self) -> None:
        self._recognizer = None
        self._loaded: bool = False
        self._load_ms: float = 0.0
        self._idx_to_class: dict[int, str] = {}
        self._infer_count: int = 0
        self._device: str = "cpu"

    # ----------------------------------------------------------------
    # Lifecycle
    # ----------------------------------------------------------------

    def load(self, model_name: str = "enet_b0_8_best_afew",
             device: str = "auto") -> None:
        # PyTorch 2.6+ defaults torch.load(weights_only=True); HSEmotion's .pt
        # contains a full EfficientNet object (not just state_dict), so the
        # safety check blocks it. Patch torch.load BEFORE importing HSEmotion
        # to override the default. Safe here because the model file comes
        # from the official HSE-asavchenko/face-emotion-recognition GitHub repo.
        import torch
        if not getattr(torch.load, "_hsemotion_patched", False):
            _orig_load = torch.load
            def _patched_load(*a, **kw):
                kw.setdefault("weights_only", False)
                return _orig_load(*a, **kw)
            _patched_load._hsemotion_patched = True            # type: ignore[attr-defined]
            torch.load = _patched_load                          # type: ignore[assignment]

        # 方案1：HSEmotion 是 PyTorch CNN，可吃 GPU。auto = 有 CUDA 就用。
        # 這是整條鏈唯一能用 GPU 的部分（OF2.2 是 CPU-only C++），
        # 把最大宗的 ~25ms 砍到 ~5ms，釋放 CPU 給 OF2 多台連線用。
        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "cpu"
        self._device = device

        from hsemotion.facial_emotions import HSEmotionRecognizer

        t0 = time.perf_counter()
        self._recognizer = HSEmotionRecognizer(
            model_name=model_name, device=device)
        self._load_ms = (time.perf_counter() - t0) * 1000
        print(f"[emotion] HSEmotion loaded on device={device}", flush=True)

        # Resolve label order — recognizer exposes idx_to_class for indexed
        # access into the scores array.
        idx_to_class = getattr(self._recognizer, "idx_to_class", None)
        if isinstance(idx_to_class, dict):
            self._idx_to_class = {int(k): str(v) for k, v in idx_to_class.items()}
        else:
            # Fall back to known order for the 8-class AffectNet checkpoints.
            self._idx_to_class = {i: l for i, l in enumerate(HSEMOTION_LABELS)}

        self._loaded = True

    def unload(self) -> None:
        self._recognizer = None
        self._loaded = False

    @property
    def loaded(self) -> bool:
        return self._loaded

    @property
    def load_ms(self) -> float:
        return self._load_ms

    @property
    def infer_count(self) -> int:
        return self._infer_count

    # ----------------------------------------------------------------
    # Inference
    # ----------------------------------------------------------------

    def predict(
        self,
        frame_bgr: np.ndarray,
        bbox: dict,
    ) -> tuple[Optional[str], Optional[float], Optional[dict[str, float]]]:
        """Predict emotion for a face inside frame_bgr.

        Args:
            frame_bgr: H×W×3 BGR image (already decoded).
            bbox: {x, y, w, h} in image coordinates (from OF2Server).

        Returns:
            (label, confidence, scores_dict) or (None, None, None) if anything
            goes wrong (model not loaded, bbox empty, crop invalid…).
        """
        if not self._loaded or self._recognizer is None:
            return None, None, None
        if not bbox:
            return None, None, None

        try:
            x = int(bbox.get("x", 0))
            y = int(bbox.get("y", 0))
            w = int(bbox.get("w", 0))
            h = int(bbox.get("h", 0))
        except (TypeError, ValueError):
            return None, None, None

        h_img, w_img = frame_bgr.shape[:2]
        # Clamp + sanity
        x = max(0, min(x, w_img - 1))
        y = max(0, min(y, h_img - 1))
        x2 = max(x + 1, min(x + w, w_img))
        y2 = max(y + 1, min(y + h, h_img))
        if x2 - x < 8 or y2 - y < 8:   # too tiny → skip
            return None, None, None

        crop_bgr = frame_bgr[y:y2, x:x2]
        crop_rgb = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB)

        try:
            label, scores = self._recognizer.predict_emotions(
                crop_rgb, logits=False)
        except Exception:
            return None, None, None

        scores_arr = np.asarray(scores).flatten()
        scores_dict = {
            self._idx_to_class.get(i, f"cls{i}"): float(scores_arr[i])
            for i in range(len(scores_arr))
        }

        # confidence = probability of the predicted class
        conf = float(scores_dict.get(label, float(np.max(scores_arr))))

        self._infer_count += 1
        return str(label), conf, scores_dict


# Module-level singleton (mirrors inference_service)
service = EmotionService()
