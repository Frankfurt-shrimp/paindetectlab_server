"""
inference_service.py — OF2Server 池管理（多鏡頭監控 Phase B）+ 既有推論包裝。

兩種模式（cfg.OF2_POOL_MANAGED）：
  - managed（預設）：本服務**自己 spawn K 隻 `OpenFace2Server.exe`**（各綁不同 ZMQ port），
    依 stream（session_id）**黏定指派**一隻；租用時**重啟該隻**確保乾淨的追蹤/正規化狀態
    （OF2 是有狀態的 video tracker，不同人臉共用會互相污染 → 每 stream 專屬一隻）。
    容量 = K；滿了 acquire() 回 False（呼叫端拒絕連線）。per-worker lock → 真正並行。
  - connect（OF2_POOL_MANAGED=0）：連到單一外部 `OPENFACE2_SERVER_BIND`（舊行為，向後相容）；
    所有 stream 共用同一隻，acquire 永遠成功（不重啟、不殺外部 process）。

為何 sync ZMQ + thread：zmq.asyncio 在 Windows ProactorEventLoop 不相容（add_reader）；
改 sync zmq + asyncio.to_thread，per-worker lock 序列化單隻的 REQ/REP。

公開介面（給 app.py / websocket_server.py）：
  load / unload / loaded / device / gpu_name
  acquire(session_id)->bool / release(session_id) / capacity() / active_count()
  infer(image_bytes, session_id) -> {face_found, emotion, au, pain_*, latency_ms, ...}
  start_calibration / clear_baseline / get_baseline_status / get_baseline_stats / end_baseline_session
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
import time
from typing import Any, Optional

import cv2
import numpy as np
import zmq

import config as cfg
from au_translation import translate_intensity
from emotion_service import service as emotion_service
from pain_tcn_service import service as pain_service


_READY_MARKER = "ready (send a JPEG"


class _BaselineState:
    """單一 session 的 baseline 校準狀態。"""
    def __init__(self) -> None:
        self.baseline: dict[str, float] = {}        # auN → median（PSPI 用）
        self.baseline_mean: dict[str, float] = {}   # auN → mean（TCN 用）
        self.baseline_std: dict[str, float] = {}    # auN → std（TCN 用）
        self.calibrating: bool = False
        self.cal_samples: list[dict[str, float]] = []
        self.cal_target: int = 0
        self.cal_started_at: float = 0.0


class _Worker:
    """池中一個推論實例：一隻 OF2Server.exe + 一條 REQ socket + 一把鎖。"""
    def __init__(self, index: int, bind: str) -> None:
        self.index = index
        self.bind = bind
        self.proc: Optional[subprocess.Popen] = None
        self.sock: Optional[zmq.Socket] = None
        self.lock = threading.Lock()        # 序列化這隻的 REQ/REP（send+recv 成對）
        self.session_id: Optional[str] = None   # 指派給哪個 stream（None = 空閒）


class InferenceService:
    def __init__(self) -> None:
        self._ctx: Optional[zmq.Context] = None
        self._loaded = False
        self._managed = True

        self._workers: list[_Worker] = []
        self._assignments: dict[str, _Worker] = {}      # session_id → worker
        self._assign_lock = threading.Lock()

        # baseline calibration（per-session）
        self._bl_sessions: dict[str, _BaselineState] = {}
        self._bl_lock = threading.Lock()

    # ── 啟動 / 關閉 ──────────────────────────────────────────────────
    def load(self, device: str = "cpu") -> None:
        self._ctx = zmq.Context.instance()
        self._managed = bool(cfg.OF2_POOL_MANAGED)

        if self._managed:
            k = max(1, int(cfg.OF2_POOL_SIZE))
            base = int(cfg.OF2_POOL_BASE_PORT)
            self._workers = [
                _Worker(i, f"tcp://127.0.0.1:{base + i}") for i in range(k)
            ]
            print(f"[infer] OF2 pool MANAGED: {k} workers, base port {base} "
                  f"(spawn on demand)", flush=True)
        else:
            # connect-mode：單一外部 OF2Server（舊行為）
            w = _Worker(0, cfg.OPENFACE2_SERVER_BIND)
            w.sock = self._new_socket(w.bind)
            self._workers = [w]
            print(f"[infer] OF2 connect-mode → {w.bind} (external, shared)", flush=True)

        self._loaded = True

    def unload(self) -> None:
        with self._assign_lock:
            for w in self._workers:
                self._stop_worker(w, kill_proc=self._managed)
            self._assignments.clear()
        self._loaded = False

    @property
    def loaded(self) -> bool:
        return self._loaded

    @property
    def device(self) -> str:
        return cfg.DEVICE

    @property
    def gpu_name(self) -> Optional[str]:
        return None

    def capacity(self) -> int:
        return len(self._workers) if self._managed else 9999

    def active_count(self) -> int:
        with self._assign_lock:
            return len(self._assignments)

    # ── socket / process 管理 ────────────────────────────────────────
    def _new_socket(self, bind: str) -> zmq.Socket:
        assert self._ctx is not None
        s = self._ctx.socket(zmq.REQ)
        s.setsockopt(zmq.LINGER, 0)
        s.setsockopt(zmq.RCVTIMEO, cfg.ZMQ_RECV_TIMEOUT_MS)
        s.setsockopt(zmq.SNDTIMEO, cfg.ZMQ_RECV_TIMEOUT_MS)
        s.connect(bind)
        return s

    def _spawn_worker(self, w: _Worker) -> None:
        """（重）啟動一隻 managed OF2Server.exe + 連 socket。清掉舊的確保乾淨狀態。"""
        self._stop_worker(w, kill_proc=True)
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW       # 不彈黑窗
        w.proc = subprocess.Popen(
            [str(cfg.OF2_SERVER_EXE), str(cfg.OF2_BIN_DIR), "--zmq", w.bind],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, bufsize=1, creationflags=flags)

        ready = threading.Event()

        def _drain(proc: subprocess.Popen, ev: threading.Event) -> None:
            # 讀乾 stderr（避免管線塞滿死結）；看到 ready 標記就 set
            try:
                assert proc.stderr is not None
                for line in proc.stderr:
                    if _READY_MARKER in line:
                        ev.set()
            except Exception:
                pass

        threading.Thread(target=_drain, args=(w.proc, ready), daemon=True).start()
        if not ready.wait(timeout=cfg.OF2_WORKER_READY_TIMEOUT_SEC):
            self._stop_worker(w, kill_proc=True)
            raise RuntimeError(f"OF2 worker {w.index} not ready within timeout")
        w.sock = self._new_socket(w.bind)
        print(f"[pool] worker {w.index} up @ {w.bind} (pid={w.proc.pid})", flush=True)

    def _stop_worker(self, w: _Worker, kill_proc: bool) -> None:
        if w.sock is not None:
            try:
                w.sock.close(linger=0)
            except Exception:
                pass
            w.sock = None
        if kill_proc and w.proc is not None:
            try:
                w.proc.terminate()
                try:
                    w.proc.wait(timeout=3)
                except Exception:
                    w.proc.kill()
            except Exception:
                pass
            w.proc = None

    def _reset_worker_socket(self, w: _Worker) -> None:
        """REQ socket 逾時後會卡住；重建。"""
        if w.sock is not None:
            try:
                w.sock.close(linger=0)
            except Exception:
                pass
        try:
            w.sock = self._new_socket(w.bind)
        except Exception:
            w.sock = None

    def _recover_worker(self, w: _Worker) -> None:
        """推論出錯後復原。managed 且 process 已死 → **重啟整隻**（crash 自癒）；
        否則（外部/還活著）只重建 socket。當前這幀仍回 error，下一幀就恢復。"""
        if self._managed:
            proc_dead = (w.proc is None) or (w.proc.poll() is not None)
            if proc_dead:
                try:
                    self._spawn_worker(w)        # 收殘骸 + 重起 + 連 socket
                except Exception as exc:
                    print(f"[pool] worker {w.index} respawn failed: {exc}", flush=True)
                return
        self._reset_worker_socket(w)

    # ── 租用 / 釋放（每個 WS 連線一個 stream）─────────────────────────
    def acquire(self, session_id: str) -> bool:
        """指派一隻 worker 給此 stream。managed：找空閒隻並重啟（乾淨狀態）；滿了回 False。
        connect-mode：共用唯一一隻，永遠 True。"""
        if not self._loaded:
            return False
        with self._assign_lock:
            if session_id in self._assignments:
                return True
            if not self._managed:
                self._assignments[session_id] = self._workers[0]
                return True
            w = next((x for x in self._workers if x.session_id is None), None)
            if w is None:
                return False                    # 容量已滿（K 台鏡頭上限）
            w.session_id = session_id
            self._assignments[session_id] = w
        # managed：在 assign_lock 外重啟該隻（較慢，~1s 載模型）
        try:
            with w.lock:
                self._spawn_worker(w)
        except Exception as exc:
            with self._assign_lock:
                w.session_id = None
                self._assignments.pop(session_id, None)
            print(f"[pool] acquire failed for {session_id}: {exc}", flush=True)
            return False
        return True

    def release(self, session_id: str) -> None:
        with self._assign_lock:
            w = self._assignments.pop(session_id, None)
            if w is None:
                return
            if not self._managed:
                return                          # 共用外部 process，不關
            w.session_id = None
        with w.lock:
            self._stop_worker(w, kill_proc=True)

    def _get_worker(self, session_id: str) -> Optional[_Worker]:
        with self._assign_lock:
            return self._assignments.get(session_id)

    # ── baseline state ───────────────────────────────────────────────
    def _get_bl_state(self, session_id: str) -> "_BaselineState":
        st = self._bl_sessions.get(session_id)
        if st is None:
            st = _BaselineState()
            self._bl_sessions[session_id] = st
        return st

    # ── 推論（async wrapper around sync ZMQ in a worker thread）────────
    async def infer(self, image_bytes: bytes, session_id: str = "default") -> dict[str, Any]:
        if not self._loaded:
            raise RuntimeError("InferenceService not loaded.")
        worker = self._get_worker(session_id)
        if worker is None:
            # 未 acquire（理論上不會發生）→ 嘗試臨時指派
            if not self.acquire(session_id):
                return self._null_result(error="no_worker_capacity")
            worker = self._get_worker(session_id)
            if worker is None:
                return self._null_result(error="no_worker")
        return await asyncio.to_thread(self._sync_infer, worker, image_bytes, session_id)

    def _sync_infer(self, worker: _Worker, image_bytes: bytes,
                    session_id: str = "default") -> dict[str, Any]:
        t0 = time.perf_counter()

        # ── 只在 send+recv 期間持鎖（成對，REQ/REP 要求）──
        with worker.lock:
            sock = worker.sock
            if sock is None:
                return self._null_result(
                    latency_ms=(time.perf_counter() - t0) * 1000, error="no_socket")
            try:
                sock.send(image_bytes)
                reply_raw = sock.recv()
            except zmq.error.Again:
                self._recover_worker(worker)
                return self._null_result(
                    latency_ms=(time.perf_counter() - t0) * 1000, error="zmq_timeout")
            except Exception as exc:
                self._recover_worker(worker)
                return self._null_result(
                    latency_ms=(time.perf_counter() - t0) * 1000, error=f"zmq_error:{exc}")

        try:
            data = json.loads(reply_raw.decode("utf-8"))
        except Exception as exc:
            return self._null_result(
                latency_ms=(time.perf_counter() - t0) * 1000, error=f"parse_error:{exc}")

        face_found = bool(data.get("face_found", False))
        au_int_raw = data.get("au_intensity") or {}
        bbox = data.get("bbox")
        au = translate_intensity(au_int_raw)
        of2_ms = float(data.get("latency_ms", 0.0))

        # 保留未扣 baseline 的原始 AU 給 TCN
        raw_au_for_tcn = {k: (float(v) if v is not None else 0.0) for k, v in au.items()}

        # Baseline calibration（per-session）：收集樣本 + 扣除
        with self._bl_lock:
            bl = self._get_bl_state(session_id)
            if bl.calibrating and face_found:
                sample = {k: v for k, v in au.items() if v is not None}
                if sample:
                    bl.cal_samples.append(sample)
                if len(bl.cal_samples) >= bl.cal_target:
                    self._finalize_baseline_unlocked(bl)
            if bl.baseline:
                au = {
                    k: (max(0.0, v - bl.baseline.get(k, 0.0)) if v is not None else None)
                    for k, v in au.items()
                }

        # HSEmotion（face + bbox 才跑）
        emotion_label: Optional[str] = None
        emotion_conf: Optional[float] = None
        emotion_scores: Optional[dict[str, float]] = None
        emotion_ms = 0.0
        if face_found and bbox and emotion_service.loaded:
            t_emo = time.perf_counter()
            try:
                arr = np.frombuffer(image_bytes, dtype=np.uint8)
                frame_bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if frame_bgr is not None:
                    emotion_label, emotion_conf, emotion_scores = \
                        emotion_service.predict(frame_bgr, bbox)
            except Exception as exc:
                data.setdefault("_emotion_error", str(exc))
            emotion_ms = (time.perf_counter() - t_emo) * 1000

        # TCN 即時疼痛偵測
        pain_result = {"pain_prob": None, "pain_prob_smoothed": None,
                       "pain_flag": False, "pain_ready": False, "pain_frames": 0}
        pain_ms = 0.0
        if pain_service.loaded:
            t_pain = time.perf_counter()
            try:
                with self._bl_lock:
                    _bl = self._get_bl_state(session_id)
                    bmean = dict(_bl.baseline_mean)
                    bstd = dict(_bl.baseline_std)
                pain_result = pain_service.update(
                    session_id=session_id, face_found=face_found,
                    raw_au_contract=raw_au_for_tcn,
                    baseline_mean=bmean, baseline_std=bstd)
            except Exception as exc:
                data.setdefault("_pain_error", str(exc))
            pain_ms = (time.perf_counter() - t_pain) * 1000

        total_ms = of2_ms + emotion_ms + pain_ms
        result: dict[str, Any] = {
            "face_found": face_found,
            "emotion": emotion_label,
            "emotion_conf": emotion_conf,
            "emotion_scores": emotion_scores,
            "au": au,
            "latency_ms": total_ms,
            "of2_ms": of2_ms,
            "emotion_ms": emotion_ms,
            "pain_ms": pain_ms,
            "pain_prob": pain_result["pain_prob"],
            "pain_prob_smoothed": pain_result["pain_prob_smoothed"],
            "pain_flag": pain_result["pain_flag"],
            "pain_ready": pain_result["pain_ready"],
            "pain_frames": pain_result["pain_frames"],
        }
        if data.get("_pain_error"):
            result["pain_error"] = data["_pain_error"]
        if data.get("error"):
            result["error"] = data["error"]
        if data.get("_emotion_error"):
            result["emotion_error"] = data["_emotion_error"]
        return result

    # ── Baseline calibration API（HTTP 端點呼叫）─────────────────────
    def start_calibration(self, sample_count: int, session_id: str = "default") -> dict[str, Any]:
        sample_count = max(1, min(int(sample_count), 600))
        with self._bl_lock:
            bl = self._get_bl_state(session_id)
            bl.baseline = {}
            bl.baseline_mean = {}
            bl.baseline_std = {}
            bl.cal_samples = []
            bl.cal_target = sample_count
            bl.calibrating = True
            bl.cal_started_at = time.time()
        try:
            pain_service.reset(session_id)
        except Exception:
            pass
        return self.get_baseline_status(session_id)

    def clear_baseline(self, session_id: str = "default") -> dict[str, Any]:
        with self._bl_lock:
            bl = self._get_bl_state(session_id)
            bl.baseline = {}
            bl.baseline_mean = {}
            bl.baseline_std = {}
            bl.calibrating = False
            bl.cal_samples = []
            bl.cal_target = 0
        try:
            pain_service.reset(session_id)
        except Exception:
            pass
        return self.get_baseline_status(session_id)

    def get_baseline_status(self, session_id: str = "default") -> dict[str, Any]:
        with self._bl_lock:
            bl = self._get_bl_state(session_id)
            return {
                "active": bool(bl.baseline),
                "calibrating": bl.calibrating,
                "samples_collected": len(bl.cal_samples),
                "samples_target": bl.cal_target,
                "started_at": bl.cal_started_at if bl.calibrating else None,
                "values": dict(bl.baseline),
            }

    def _finalize_baseline_unlocked(self, bl: "_BaselineState") -> None:
        if not bl.cal_samples:
            bl.calibrating = False
            return
        import statistics
        all_keys: set[str] = set()
        for s in bl.cal_samples:
            all_keys.update(s.keys())
        baseline: dict[str, float] = {}
        bmean: dict[str, float] = {}
        bstd: dict[str, float] = {}
        for k in all_keys:
            vals = [s[k] for s in bl.cal_samples if k in s]
            if vals:
                vals_sorted = sorted(vals)
                baseline[k] = vals_sorted[len(vals_sorted) // 2]
                bmean[k] = statistics.mean(vals)
                bstd[k] = statistics.pstdev(vals) if len(vals) > 1 else 0.0
        bl.baseline = baseline
        bl.baseline_mean = bmean
        bl.baseline_std = bstd
        bl.calibrating = False
        print(f"[infer] baseline finalized from {len(bl.cal_samples)} samples "
              f"(median+mean+std for {len(bmean)} AUs)", flush=True)

    def get_baseline_stats(self, session_id: str = "default") -> dict[str, dict[str, float]]:
        with self._bl_lock:
            bl = self._get_bl_state(session_id)
            return {"mean": dict(bl.baseline_mean), "std": dict(bl.baseline_std)}

    def end_baseline_session(self, session_id: str) -> None:
        with self._bl_lock:
            self._bl_sessions.pop(session_id, None)

    def _null_result(self, latency_ms: float = 0.0,
                     error: Optional[str] = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "face_found": False,
            "emotion": None,
            "emotion_conf": None,
            "emotion_scores": None,
            "au": {label: None for label in cfg.AU_LABELS},
            "latency_ms": latency_ms,
            "of2_ms": 0.0,
            "emotion_ms": 0.0,
            "pain_prob": None,
            "pain_prob_smoothed": None,
            "pain_flag": False,
            "pain_ready": False,
            "pain_frames": 0,
        }
        if error:
            out["error"] = error
        return out


# Module-level singleton — mirrors OF3
service = InferenceService()
