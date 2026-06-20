"""
pain_tcn_service.py — TCN 即時疼痛偵測服務（接 BioVid 訓練的 TCN-lagged）
=========================================================================

把離線訓練好的 TCN-lagged 模型接到即時串流，做疼痛機率輸出。

完整重現訓練時的前處理（deployment_preprocessing.md 規定）：
  raw AU (OF2)
    → 計算 v4 特徵（clean / baseline_delta / baseline_z / diff / abs_diff / diff_5 / diff_10）
    → 套訓練 scaler（z-score，用 train mean/std）
    → 依 v4 whitelist 欄位順序排列
    → 維護 rolling window（最近 max_len 幀）
    → TCN 推論 → 疼痛機率
    → temporal smoothing（滑動平均 + 遲滯）→ 穩定的痛/不痛狀態

注意：
  - 單一串流 session（rolling state 是全域，連線開始時 reset()）
  - baseline mean/std 由 inference_service 的校準提供（get_baseline_stats）
  - 沒校準時 baseline_delta/z 用全 0（degraded 模式，會降低準確度）
"""
from __future__ import annotations

import collections
import json
import threading
from pathlib import Path
from typing import Optional

import numpy as np
import torch
import torch.nn as nn
from torch.nn.utils import weight_norm

import config as cfg

# ── artifacts 路徑 ──────────────────────────────────────────────────
ARTIFACT_DIR  = Path(__file__).resolve().parent / "tcn_artifacts"
MODEL_PATH    = ARTIFACT_DIR / "tcn_lagged.pth"
SCALER_PATH   = ARTIFACT_DIR / "scaler_metadata.json"
WHITELIST_PATH = ARTIFACT_DIR / "v4_feature_whitelist.txt"

# contract AU key（au1, au4, ... au43）→ 訓練時 OF2 欄位前綴（AU01, AU04, ... AU45）
CONTRACT_TO_OF2 = {
    "au1": "AU01", "au2": "AU02", "au4": "AU04", "au5": "AU05", "au6": "AU06",
    "au7": "AU07", "au9": "AU09", "au10": "AU10", "au12": "AU12", "au14": "AU14",
    "au15": "AU15", "au17": "AU17", "au20": "AU20", "au23": "AU23", "au25": "AU25",
    "au26": "AU26", "au43": "AU45",
}
# 反向：OF2 數字（"01"）→ contract key
OF2NUM_TO_CONTRACT = {v[2:]: k for k, v in CONTRACT_TO_OF2.items()}  # "01"→au1, "45"→au43

# 訓練用的 17 個 AU（依 OF2 欄位）
AU_OF2_LIST = ["AU01", "AU02", "AU04", "AU05", "AU06", "AU07", "AU09", "AU10",
               "AU12", "AU14", "AU15", "AU17", "AU20", "AU23", "AU25", "AU26", "AU45"]

BASELINE_Z_EPS = 1e-6        # 跟 preprocess.yaml 一致

# ── TCN 模型定義（跟 ML/tcn/scripts/model.py 一致）─────────────────
class Chomp1d(nn.Module):
    def __init__(self, chomp_size):
        super().__init__()
        self.chomp_size = chomp_size
    def forward(self, x):
        return x[:, :, :-self.chomp_size].contiguous() if self.chomp_size > 0 else x


class TemporalBlock(nn.Module):
    def __init__(self, n_in, n_out, kernel_size, dilation, dropout=0.2):
        super().__init__()
        pad = (kernel_size - 1) * dilation
        self.conv1 = weight_norm(nn.Conv1d(n_in, n_out, kernel_size, padding=pad, dilation=dilation))
        self.chomp1 = Chomp1d(pad); self.relu1 = nn.ReLU(); self.drop1 = nn.Dropout(dropout)
        self.conv2 = weight_norm(nn.Conv1d(n_out, n_out, kernel_size, padding=pad, dilation=dilation))
        self.chomp2 = Chomp1d(pad); self.relu2 = nn.ReLU(); self.drop2 = nn.Dropout(dropout)
        self.net = nn.Sequential(self.conv1, self.chomp1, self.relu1, self.drop1,
                                 self.conv2, self.chomp2, self.relu2, self.drop2)
        self.downsample = nn.Conv1d(n_in, n_out, 1) if n_in != n_out else None
        self.relu_out = nn.ReLU()
    def forward(self, x):
        out = self.net(x)
        res = x if self.downsample is None else self.downsample(x)
        return self.relu_out(out + res)


class TCN(nn.Module):
    def __init__(self, n_features, n_classes=2, channels=(64, 64, 64, 64),
                 kernel_size=3, dropout=0.2, head_hidden=64):
        super().__init__()
        layers = []; prev = n_features
        for i, ch in enumerate(channels):
            layers.append(TemporalBlock(prev, ch, kernel_size, 2 ** i, dropout)); prev = ch
        self.tcn = nn.Sequential(*layers)
        self.head = nn.Sequential(nn.Linear(prev, head_hidden), nn.ReLU(),
                                  nn.Dropout(dropout), nn.Linear(head_hidden, n_classes))
    def forward(self, x, mask=None):
        h = x.transpose(1, 2); h = self.tcn(h); h = h.transpose(1, 2)
        if mask is not None:
            m = mask.unsqueeze(-1)
            pooled = (h * m).sum(1) / m.sum(1).clamp(min=1.0)
        else:
            pooled = h.mean(1)
        return self.head(pooled)


# ── 單一串流 session 的 rolling 狀態（方案3：per-session，多台不互相污染）──
class _SessionState:
    def __init__(self, max_len: int):
        self.raw_hist  = collections.deque(maxlen=64)        # 最近原始 AU（算 diff_5/10）
        self.feat_buf  = collections.deque(maxlen=max_len)   # 已 scale 的特徵向量
        self.prob_hist = collections.deque(maxlen=15)        # 最近疼痛機率（smoothing）
        self.pain_state = False                              # 遲滯後的痛/不痛狀態


# ── 主服務 ──────────────────────────────────────────────────────────
class PainTCNService:
    def __init__(self) -> None:
        self._model: Optional[TCN] = None
        self._device = "cpu"
        self._whitelist: list[str] = []
        self._scaler: dict[str, dict] = {}
        self._loaded = False

        # 每個 session 一份 rolling 狀態（key = session_id）
        self._lock = threading.Lock()
        self._max_len = 138                       # 跟訓練一致
        self._sessions: dict[str, _SessionState] = {}

        # temporal smoothing 參數（所有 session 共用同一組設定）
        self._smooth_window = 8                   # 滑動平均視窗（@15Hz ≈ 0.5 秒）
        self._enter_thresh = 0.55                 # 進入痛苦的門檻
        self._exit_thresh = 0.40                  # 離開痛苦的門檻（遲滯，避免邊界抖動）
        self._min_frames = 20                     # 至少累積幾幀才開始判斷

    def _get_state(self, session_id: str) -> "_SessionState":
        """取得（或建立）某 session 的狀態。caller 持有 _lock。"""
        st = self._sessions.get(session_id)
        if st is None:
            st = _SessionState(self._max_len)
            self._sessions[session_id] = st
        return st

    # ── 載入 ──
    def load(self, device: str = "cpu") -> None:
        if not MODEL_PATH.is_file():
            print(f"[pain-tcn] 模型不存在: {MODEL_PATH}（疼痛 TCN 停用）", flush=True)
            return
        self._device = device
        self._whitelist = [c.strip() for c in WHITELIST_PATH.read_text(encoding="utf-8").splitlines() if c.strip()]
        meta = json.load(open(SCALER_PATH, encoding="utf-8"))
        self._scaler = meta.get("scaler", {})

        n_feat = len(self._whitelist)              # 119
        self._model = TCN(n_features=n_feat, channels=(64, 64, 64, 64),
                          kernel_size=3, dropout=0.3)
        state = torch.load(MODEL_PATH, map_location=device)
        self._model.load_state_dict(state)
        self._model.eval().to(device)
        self._loaded = True
        print(f"[pain-tcn] 載入完成: {n_feat} 特徵, max_len={self._max_len}, "
              f"smooth_win={self._smooth_window}, enter={self._enter_thresh}, "
              f"exit={self._exit_thresh}", flush=True)

    @property
    def loaded(self) -> bool:
        return self._loaded

    def reset(self, session_id: Optional[str] = None) -> None:
        """清空 rolling state。給 session_id 只清那一個；None 清全部。"""
        with self._lock:
            if session_id is None:
                self._sessions.clear()
            else:
                self._sessions.pop(session_id, None)

    def end_session(self, session_id: str) -> None:
        """連線結束時移除該 session 狀態（避免記憶體累積）。"""
        with self._lock:
            self._sessions.pop(session_id, None)

    # ── 計算單幀 v4 特徵（contract-key 空間）──
    def _compute_features(self, state: "_SessionState",
                          raw_au_contract: dict[str, float],
                          baseline_mean: dict[str, float],
                          baseline_std: dict[str, float]) -> np.ndarray:
        """回傳依 whitelist 順序、已 scale 的 (n_feat,) 向量。"""
        # 取目前幀的 17 個 AU（contract → 值）
        cur = {of2: float(raw_au_contract.get(OF2NUM_TO_CONTRACT[of2[2:]], 0.0) or 0.0)
               for of2 in AU_OF2_LIST}

        # 過去幀（算 diff）— 從該 session 的歷史取
        rh = state.raw_hist
        prev   = rh[-1]  if len(rh) >= 1  else cur
        prev5  = rh[-5]  if len(rh) >= 5  else cur
        prev10 = rh[-10] if len(rh) >= 10 else cur

        # 是否已校準 baseline（沒校準時 baseline_delta/z 歸零，避免 z = x/eps 爆炸）
        has_baseline = bool(baseline_mean)

        feat: dict[str, float] = {}
        for of2 in AU_OF2_LIST:
            ck = OF2NUM_TO_CONTRACT[of2[2:]]
            x = cur[of2]
            d  = x - prev[of2]
            feat[f"{of2}_r_clean"]          = x
            feat[f"diff_{of2}_r"]           = d
            feat[f"abs_diff_{of2}_r"]       = abs(d)
            feat[f"diff_5_{of2}_r"]         = x - prev5[of2]
            feat[f"diff_10_{of2}_r"]        = x - prev10[of2]
            if has_baseline:
                bm = float(baseline_mean.get(ck, 0.0))
                bs = float(baseline_std.get(ck, 0.0))
                feat[f"baseline_delta_{of2}_r"] = x - bm
                feat[f"baseline_z_{of2}_r"]     = (x - bm) / (bs + BASELINE_Z_EPS)
            else:
                # 未校準：視為「與 baseline 無偏差」，避免除以極小值爆炸
                feat[f"baseline_delta_{of2}_r"] = 0.0
                feat[f"baseline_z_{of2}_r"]     = 0.0

        # 依 whitelist 順序 + 套 scaler
        vec = np.zeros(len(self._whitelist), dtype=np.float32)
        for i, col in enumerate(self._whitelist):
            raw = feat.get(col, 0.0)
            sc = self._scaler.get(col)
            if sc and not sc.get("zero_variance", False):
                vec[i] = (raw - sc["mean"]) / (sc["scale"] + 1e-8)
            else:
                vec[i] = raw

        # 更新該 session 的 raw 歷史（給下一幀算 diff）
        state.raw_hist.append(cur)
        return vec

    # ── 主入口：每幀呼叫 ──
    def update(self, session_id: str, face_found: bool,
               raw_au_contract: dict[str, float],
               baseline_mean: dict[str, float], baseline_std: dict[str, float]) -> dict:
        """
        對某個 session 跑一幀。回傳：
          { pain_prob, pain_prob_smoothed, pain_flag, pain_ready, pain_frames }
        """
        if not self._loaded:
            return {"pain_prob": None, "pain_prob_smoothed": None,
                    "pain_flag": False, "pain_ready": False, "pain_frames": 0}

        with self._lock:
            state = self._get_state(session_id)

            if not face_found:
                # 無臉：不更新 buffer，維持上一個狀態
                return {"pain_prob": None,
                        "pain_prob_smoothed": (state.prob_hist[-1] if state.prob_hist else None),
                        "pain_flag": state.pain_state,
                        "pain_ready": len(state.feat_buf) >= self._min_frames,
                        "pain_frames": len(state.feat_buf)}

            vec = self._compute_features(state, raw_au_contract, baseline_mean, baseline_std)
            state.feat_buf.append(vec)
            n = len(state.feat_buf)

            if n < self._min_frames:
                return {"pain_prob": None, "pain_prob_smoothed": None,
                        "pain_flag": False, "pain_ready": False, "pain_frames": n}

            # 組 window → TCN 推論
            arr = np.stack(list(state.feat_buf), axis=0)          # (n, F)
            x = torch.from_numpy(arr).unsqueeze(0).to(self._device)  # (1, n, F)
            mask = torch.ones(1, arr.shape[0], device=self._device)
            with torch.no_grad():
                logits = self._model(x, mask)
                prob = float(torch.softmax(logits, dim=1)[0, 1].item())

            # temporal smoothing：滑動平均
            state.prob_hist.append(prob)
            recent = list(state.prob_hist)[-self._smooth_window:]
            prob_smooth = float(np.mean(recent))

            # 遲滯（hysteresis）：避免在門檻邊界抖動
            if state.pain_state:
                if prob_smooth < self._exit_thresh:
                    state.pain_state = False
            else:
                if prob_smooth >= self._enter_thresh:
                    state.pain_state = True

            return {"pain_prob": round(prob, 4),
                    "pain_prob_smoothed": round(prob_smooth, 4),
                    "pain_flag": state.pain_state,
                    "pain_ready": True,
                    "pain_frames": n}


# module-level singleton
service = PainTCNService()
