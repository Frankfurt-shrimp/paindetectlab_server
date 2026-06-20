# paindetectlab_server

Real-time facial **pain-detection backend** for a webcam stream, built on **OpenFace 2.2**.

A browser sends webcam frames over a WebSocket; this server runs them through a long-lived OpenFace 2.2 C++ engine to extract **17 Action Unit (AU) intensities**, computes the **PSPI** pain index, and layers on two learned models: an **8-class facial-emotion** classifier (HSEmotion) and a **TCN deep-learning pain probability** trained on the BioVid Heat Pain dataset. It also supports one-click clinical-session recording.

> ⚠️ **This repository is the backend server only.**
> It contains the inference server (Python **FastAPI** + a **C++ OpenFace 2.2 ZeroMQ daemon**) plus a built-in browser **inspector dashboard** (`web/frontend/`) used for testing. The patient-facing production frontend, the datasets, the model-training research code, and the OpenFace / third-party **binaries are not part of this repo** — see [External dependencies](#external-dependencies-not-in-this-repo). It is one component of a larger undergraduate capstone project on elderly facial-pain monitoring.

---

## Why this exists

The original pipeline spawned `FaceLandmarkImg.exe` **once per frame** (~600 ms cold start). This server instead links the OpenFace 2.2 static libraries into a **long-lived process** that loads models once and answers over ZeroMQ:

**~14.8 ms/frame, ~67.6 FPS sustained on CPU.**

It is also API-compatible with the project's OpenFace 3 stack, so the frontend can swap backends with zero code change.

## Architecture

```
 Browser (getUserMedia → JPEG frames)
        │  WSS  /ws/au
        ▼
 FastAPI  (web/backend/app.py, port 8765)
   ├─ ZMQ REQ ──► OpenFace2Server.exe   (C++ OF2.2 daemon @ tcp://127.0.0.1:5555)
   │                 └─ 17 AU intensities + AU presence + face bbox + landmarks
   ├─ PSPI           AU4 + max(AU6,AU7) + max(AU9,AU10) + AU43   (AU43 ← AU45 proxy)
   ├─ HSEmotion      8-class emotion, run on the OF2-detected face crop
   ├─ TCN pain model BioVid-trained, 119-dim v4 features, rolling window + smoothing
   └─ Recording      pre-roll buffer → H.264 mp4 + SQLite metadata
```

## Features

- **17 AU intensities** (OF2.2) — enough for the full PSPI pain index (vs OF3's 8 AUs).
- **TCN real-time pain probability** — BioVid PartA (BL1 vs PA4), test AUROC 0.849; per-user baseline calibration + 8-frame smoothing with hysteresis.
- **HSEmotion** 8-class emotion (AffectNet, `enet_b0_8`).
- **One-click recording** — 60 s pre-roll, 5-min cap, **H.264** (browser-previewable) + SQLite metadata; list / preview (HTTP Range) / delete API.
- **OF3-compatible contract** — same `/api/*` routes and `/ws/au` payload shape.

## Repository layout

```
Openface2server/
├── README.md  CLAUDE.md  API.md  規劃報告.md   ← docs (CLAUDE.md = full dev log)
├── OpenFace2Server.cpp   probe.cpp             ← C++ ZMQ daemon source (+ ABI probe)
├── build.ps1                                   ← compiles build/OpenFace2Server.exe
├── switch-to-of2.ps1   switch-to-of3.ps1       ← backend switchers (same port 8765)
├── client_test.py  process_video.py  *_probe.py ← direct-ZMQ tooling
└── web/
    ├── backend/        ← FastAPI app, ZMQ client, HSEmotion, TCN, recording, SQLite
    │   └── tcn_artifacts/   ← the TCN pain model (tcn_lagged.pth + scaler + whitelist)
    ├── frontend/       ← built-in inspector dashboard (static, served by FastAPI)
    └── scripts/        ← run_dev / run_tunnel / run_https + smoke tests
```

Not committed (see `.gitignore`): `third_party/`, `build/`, `web/output/` (recordings, DB, logs), `pain-tunnel.yml`, secrets.

## External dependencies (NOT in this repo)

You must provide these yourself; the repo is **not** runnable from a bare clone:

1. **OpenFace 2.2 Windows release** — binaries + models, placed at `../OpenFace/bin/OpenFace_2.2.0_win_x64/` (sibling of this repo). Download from the [OpenFace releases](https://github.com/TadasBaltrusaitis/OpenFace/releases) (2.2.0, win x64). *Academic / non-commercial license — not redistributed here.*
2. **C++ build dependencies** under `third_party/`, then compile:
   ```powershell
   cd third_party
   git clone --depth=1 https://github.com/TadasBaltrusaitis/OpenFace.git
   git clone --depth=1 --branch v19.13 https://github.com/davisking/dlib.git
   # OpenCV 4.1.0 (vc14_vc15) → extract into third_party/opencv
   # nlohmann/json single header → third_party/json/json.hpp
   # cppzmq (zmq.hpp + zmq.h)   → third_party/cppzmq/
   cd ..
   powershell -ExecutionPolicy Bypass -File .\build.ps1
   ```
   Exact pinned versions and the (many) build gotchas are documented in **`CLAUDE.md`**.
3. **TLS certs** (`key.pem` / `cert.pem`) for HTTPS/WSS — self-signed is fine on a LAN. `config.py` currently points at a sibling `../OpenFace3LiteWeb/certs/`; change it to your own path.
4. **Cloudflare tunnel** config — `web/scripts/pain-tunnel.yml` is git-ignored (holds a tunnel UUID + a local credentials path). Create your own if deploying via `cloudflared`.
5. **HSEmotion weights** — auto-downloaded on first run (`enet_b0_8_best_afew.pt`, ~16 MB); manual fallback noted in `CLAUDE.md`.

## Python dependencies

No `requirements.txt` yet. Key packages:

```
fastapi  uvicorn  pyzmq  opencv-python  numpy  pillow  torch
hsemotion==0.3.0  timm==0.9.16  pydantic
```

> `timm` **must** be pinned to `0.9.16` — newer versions break the HSEmotion checkpoint.

## Build & run (Windows)

```powershell
# 1) Build the C++ OF2.2 ZMQ daemon (one-time)
powershell -ExecutionPolicy Bypass -File .\build.ps1

# 2) Local HTTPS dev — starts OpenFace2Server.exe + uvicorn on :8765
.\web\scripts\run_dev.ps1
#    → open https://localhost:8765/   (inspector dashboard)

# 3) Public deploy via cloudflared (after creating your pain-tunnel.yml)
.\web\scripts\run_tunnel.ps1
```

OpenFace 2.2 is **CPU-only**. It binds the same port (8765) as the optional OF3 stack — they take turns via `switch-to-of2.ps1` / `switch-to-of3.ps1`, **never both at once**.

## API

Full reference: **`API.md`**. Summary:

| Method | Route | Purpose |
|---|---|---|
| GET | `/api/health` | liveness + which services loaded |
| GET | `/api/config` | AU labels, device, settings |
| WS  | `/ws/au` | per-frame inference: AUs + PSPI + emotion + pain probability |
| POST/GET/DELETE | `/api/baseline*` | per-user baseline calibration |
| POST/GET | `/api/record/{start,stop,status}` | recording control |
| GET/DELETE | `/api/recordings[/{uid}[/video]]` | list / preview (Range) / delete clips |

## Limitations & caveats

- **Windows-only build** — links the OpenFace 2.2 Windows release `.lib` files (VS 2022+ v143, `/MD`, C++17).
- **TCN domain gap** — trained on BioVid young adults; absolute pain numbers are unreliable on the elderly target population without fine-tuning. Baseline calibration is required (uncalibrated → degraded mode).
- **Single-session rolling state** for the TCN buffer (demo / single-client grade).
- **In-browser-Babel dashboard** depends on pinned CDNs; it will not render on a CDN-blocked network (vendor assets locally for a clinical deployment).
- Trained research models, datasets, and patient recordings are intentionally excluded.

## License & attribution

This is academic capstone work. No open-source license file is included yet — add one if you intend others to reuse the code. Third-party components keep their own licenses and are **not** redistributed here:

- **OpenFace 2.2** — Baltrušaitis et al. (academic / non-commercial)
- **HSEmotion** — Savchenko (`enet_b0_8` / AffectNet)
- **BioVid Heat Pain Database** — TCN training data
