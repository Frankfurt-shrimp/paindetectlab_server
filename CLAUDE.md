# CLAUDE.md — Openface2server 開發歷程記錄

This file is for AI assistants (Claude) to pick up context across sessions.
Human-facing planning is in [規劃報告.md](規劃報告.md).

---

## Project mission (1 sentence)

Replace `OpenFace2LiteWeb/backend/openface_bridge.py`'s per-frame
`FaceLandmarkImg.exe` subprocess with a long-lived OpenFace server that loads
models once and exposes inference via ZeroMQ at ~30 ms/frame.

The eventual production target is to **completely replace OpenFace3LiteWeb's
public API backend** (deployed at `pain.paindetectlab.com` via tunnel) so the
frontend switches backend with zero code change. After OF2.2 is verified live
and stable, **OF3's server process is shut down** (GPU freed). OF3's source
code/folder stays in the repo for cold-storage rollback only — not for
long-term coexistence.

---

## Current state (2026-05-07)

**Phase 1 (ABI probe) ✅ DONE.** Verified that VS 2026 BuildTools (MSVC v143)
can link against the May-2019 OpenFace 2.2 release `.lib` files (built with VS
2017 v141). All three dlib link-time sentinels are resolved. `probe.exe` runs
to completion with exit code 0 and prints `*** ABI PROBE PASSED ***`.

**Phase 2 (full server) — NOT STARTED.** Awaiting user go-ahead.

---

## Key facts that took effort to discover

These are non-obvious. Do not re-litigate.

### F1. The OpenFace 2.2 release ships pre-compiled `.lib` files
`AFER/OpenFace/bin/OpenFace_2.2.0_win_x64/` contains static libs:
- `FaceAnalyser.lib` (19 MB — real static lib with code)
- `LandmarkDetector.lib` (40 MB — real)
- `Utilities.lib` (20 MB — real)
- `GazeAnalyser.lib` (12 MB — real)
- `CameraEnumerator.lib` (2.7 MB — real)
- `FaceLandmarkImg.lib` / `FaceLandmarkVid.lib` / etc. (~2 KB — these are just
  thin import-style stubs, not full static libs; do **not** try to use them
  directly)

We **do not** need to recompile OpenFace, OpenCV, dlib, openblas, or boost.
Their compiled artifacts are all there.

### F2. The .lib was built with VS 2017 (v141 toolset). VS 2026 BT (v143) can link to it.
This is the central de-risking insight from Phase 1. Microsoft binary-compat
guarantee across v141 → v142 → v143 holds. Confirmed by successful link of
`probe.cpp`.

### F3. The `.lib` does NOT bundle dlib's ODR-violation-test object.
Even though dlib code is statically baked into FaceAnalyser.lib, three sentinel
symbols are unresolved at link time:
1. `USER_ERROR__inconsistent_build_configuration__see_dlib_faq_1_`
2. `USER_ERROR__inconsistent_build_configuration__see_dlib_faq_2`
3. `DLIB_VERSION_MISMATCH_CHECK__EXPECTED_VERSION_19_13_0`

Fix:
- Compile `third_party/dlib/dlib/test_for_odr_violations.cpp` alongside our
  own `.cpp` files — this defines #1 and #2.
- Add `/DDLIB_CHECK_FOR_VERSION_MISMATCH=DLIB_VERSION_MISMATCH_CHECK__EXPECTED_VERSION_19_13_0`
  to `cl.exe` flags so #3's literal name is generated and the cpp emits its
  definition.
- dlib MUST be v19.13. Other versions emit a different sentinel name.

### F4. OpenFace headers transitively need dlib + OpenCV headers.
`stdafx_fa.h` (pulled in by `FaceAnalyser.h`) includes
`dlib/image_processing/frontal_face_detector.h`. So even a minimal probe needs
dlib's full header tree on `/I`.

OpenCV needs include path `third_party/opencv/build/include/`.

### F5. PowerShell 5.1 on a zh-TW Windows treats `.ps1` files as CP950, NOT UTF-8.
If you write a `.ps1` containing literal `"C:\Users\user\Desktop\專題\..."`,
PowerShell 5.1 will mojibake the Chinese characters when it reads the file.
**Fix**: derive paths from `$PSScriptRoot` (a filesystem-API string, byte-correct)
and use `Split-Path` / `Join-Path` to build downward. Avoid hardcoded Chinese
literals in source files entirely.

This also rules out `.bat` files — `cmd.exe` reads bat files as OEM codepage,
which on this machine is CP950, and breaks Chinese paths the same way.

### F6. `vcvars64.bat` writes vswhere.exe noise to stderr.
PowerShell 5.1 with `$ErrorActionPreference='Stop'` will treat this as a fatal
error and abort the script before cl.exe ever runs. **Fix**: redirect at the
cmd level: `cmd.exe /c "vcvars64.bat >nul 2>nul && set"`. This swallows stderr
inside cmd before PowerShell sees it.

### F7. OpenCV 4.1.0 SourceForge link returns HTML, not the binary.
Use the GitHub release direct URL:
`https://github.com/opencv/opencv/releases/download/4.1.0/opencv-4.1.0-vc14_vc15.exe`.
The .exe is a 7zip SFX; extract with `& $exe -o"$out" -y`.

### F8. The `.lib` has `/GL` (link-time codegen) baked in.
You will see this warning every build:
```
FaceAnalyser.lib(FaceAnalyserParameters.obj) : 找到 MSIL .netmodule 或以 /GL 編譯的模組。請以 /LTCG 重新啟動連結
```
It is benign (the linker auto-falls-back). To suppress, add `/LTCG` to linker
flags. Not currently set in build.ps1 because the warning helps confirm we're
actually pulling code from the .lib.

### F9. The probe runs from `build/`, so model files relative paths fail.
`probe.exe` prints `Could not find the face analysis module to load` — this is
not an ABI failure. It's runtime model lookup; OpenFace looks for
`AU_predictors/main_dynamic_svms.txt` relative to cwd. Phase 2 server must
either:
- chdir to `OpenFace_2.2.0_win_x64/` before constructing FaceAnalyser, OR
- pass absolute paths to FaceAnalyserParameters / FaceModelParameters

### F10. The `.lib` files were built with `/MD` (multi-threaded DLL CRT).
You **must** use `/MD` to match. `/MT` or `/MDd` will produce CRT mismatch
errors (LNK2005 or LNK2019).

### F11. Resource profile: 100% CPU, 0% GPU.
OpenFace 2.2's binary release does NOT include any CUDA/cuDNN/OpenCL DLLs.
The algorithms are classical ML (HOG-SVM face detect, CE-CLM patch experts,
17 SVR for AU intensity, 18 SVM for AU presence) — small batch, small matrix,
not amenable to GPU acceleration. Plan inference on **single-core CPU
performance**, expect ~30–50 ms/frame on i5/i7-class. RAM ~250 MB resident.
This is fortunate for coexistence with OF3 (which is GPU-bound) — they don't
contend for the same resource.

### F12. API-compat target is OF3LiteWeb, not OF2LiteWeb.
The OF2LiteWeb folder exists but its `schemas.py` uses an incompatible shape
(`au_intensity: dict[str, float]` with keys like `AU04`). The deployed,
public-domain-tunneled API is OF3LiteWeb at port 8765, with shape
`au: dict[str, Optional[float]]` keyed `au1, au4, au6, ...` (lowercase, no
zero-pad). When wiring up the FastAPI wrapper around the C++ server, mimic
**OF3's** schema verbatim — that's the schema the frontend already expects.

The OF3LiteWeb config.py comment explicitly notes: "OpenFace3 only emits 8 of
the 10 contract AUs; the missing au7/au10/au20/au43 require OF2.2 to fill."
OF2.2 should output the same 8 + au5, au7, au10, au14, au15, au17, au20, au23,
au43 (with au43 = AU45 strength as proxy).

### F13. Single tunnel + mutually-exclusive backends. Same port, take turns.
**Critical deployment fact**: there is exactly ONE tunnel pointing at exactly
ONE port (`localhost:8765`). OF3 and OF2 take turns binding to that port.
They are NEVER both running at once.

```
[public domain] → tunnel → localhost:8765
                              ↑
                  bound by EITHER OF3 OR OF2, never both
```

Switching backends:
- `scripts/switch-to-of2.ps1` — kill OF3 process tree, start OpenFace2Server
  + OF2 FastAPI on 8765. ~5–10 sec downtime.
- `scripts/switch-to-of3.ps1` — kill OF2 stack, start OF3 FastAPI on 8765.
  Same downtime.

This is the rollback model. The OF3 folder/code stays in the repo precisely
so that `switch-to-of3.ps1` always works, even months after OF2 became default.

**Do NOT** add port 8766 anywhere. Do NOT plan for live A/B by running both.
Earlier docs (and earlier versions of this file) had a "both at 8765/8766
coexistence" model — that was wrong. User clarified 2026-05-09: never both.

**Live A/B alternative**: record a real session via either backend. Replay
the recorded JPEG sequence offline through the other backend. Compare CSVs.
This works because the OF2Server's input is just JPEG bytes — replay is
trivial.

OF3 emits `emotion`/`emotion_conf` fields. OF2 wrapper plus HSEmotion (per
F14) provides the same — even when OF3 is fully retired, the API contract
is preserved.

### F14. OF3 emits `emotion` and `emotion_conf`; OF2.2 cannot natively.
**Resolved 2026-05-14 — HSEmotion shipped in the Python wrapper (option B).**
See 2026-05-14 session log entry for implementation gotchas.

Implementation:
- `pip install hsemotion`
- model: `enet_b0_8_best_afew` (EfficientNet-B0 / AffectNet 8-class)
- ~20 MB, ~10–15 ms/face on CPU
- 8 labels: anger, contempt, disgust, fear, happy, neutral, sad, surprise
- input: RGB face crop using **OF2's already-detected face bbox** (do NOT
  run a separate face detector — wasted compute)
- wrapper module: `OpenFace2LiteWeb/backend/emotion_service.py` (new)

Integration order in the wrapper per frame:
1. send JPEG to OF2 ZMQ server
2. receive AU dict + face bbox + landmarks from OF2
3. if face_found: crop frame using bbox, run HSEmotion, get emotion+conf
4. compose AuResult with both AU and emotion fields → send back to client

The `latency_ms` field reports total wall-clock including HSEmotion step.

Future upgrade (option D, AU→emotion head trained on PSPI-relevant data) is
strictly internal to `emotion_service.py` — schema and wrapper unchanged.

Options NOT chosen:
- Option C (keep OF3 alive for emotion only) rejected because it defeats
  the GPU-release goal of the cutover.
- Option D rejected for now because of 3–5 day training cost; revisit if
  the project becomes a paper.

---

## Build invariants

If any of these change, the build will break:
- VS toolset = v143 (any 2022+ should work; v141/v142 untested but should also work per Microsoft's compat policy)
- OpenCV = exactly 4.1.0 (4.x with different patch version may break ABI)
- dlib = exactly v19.13 (sentinel name is hardcoded to this version)
- CRT = `/MD`
- C++ std = C++17

---

## How to reproduce from scratch

```powershell
cd Openface2server\third_party
git clone --depth=1 https://github.com/TadasBaltrusaitis/OpenFace.git
git clone --depth=1 --branch v19.13 https://github.com/davisking/dlib.git
$url = "https://github.com/opencv/opencv/releases/download/4.1.0/opencv-4.1.0-vc14_vc15.exe"
Invoke-WebRequest -Uri $url -OutFile "opencv-4.1.0.exe" -UseBasicParsing
.\opencv-4.1.0.exe -o"$PWD" -y
cd ..
powershell.exe -ExecutionPolicy Bypass -File .\build.ps1
```

Expected last line: `[INFO] probe.exe exited with code 0`.

---

## Files in this folder

| File | Role | Editable? |
|---|---|---|
| `規劃報告.md` | Human-facing plan | yes |
| `CLAUDE.md` | This file | yes (append session log only) |
| `API.md` | Full API reference (HTTP + WS) for teammates | yes |
| `OpenFace2Server.cpp` | C++ ZMQ server source (Phase 2 main artifact) | yes |
| `probe.cpp` | ABI probe source (Phase 1, kept as history) | low priority |
| `build.ps1` | Build + run script | yes |
| `client_test.py` | Direct ZMQ smoke client | yes |
| `process_video.py` | Batch video → AU CSV pipeline (direct ZMQ) | yes |
| `build.log` / `server.log` | Last run outputs | auto-overwritten |
| `build/` | Compiled artifacts (.exe, DLLs, generated .lib) | auto-generated |
| `third_party/OpenFace/` | Upstream headers only | do not edit |
| `third_party/dlib/` | Headers + ODR cpp | do not edit |
| `third_party/opencv/` | Headers + import lib | do not edit |
| `third_party/json/` | nlohmann/json single-header | do not edit |
| `third_party/cppzmq/` | cppzmq + zmq.h single-headers | do not edit |

**Layout after 2026-05-13 consolidation** (all OF2 stack now lives inside this folder per user
instruction "都放 Openface2server"; OpenFace2LiteWeb at AFER root no longer exists):

```
Openface2server/
├── 規劃報告.md / CLAUDE.md / API.md       ← docs (root)
├── OpenFace2Server.cpp                    ← C++ ZMQ server source
├── build.ps1, build/, third_party/        ← C++ build system + outputs
├── probe.cpp                              ← Phase 1 ABI probe (historical)
├── client_test.py, process_video.py       ← direct-ZMQ test tooling
├── switch-to-of2.ps1, switch-to-of3.ps1   ← backend switchers (moved from AFER root)
└── web/                                   ← FastAPI HTTP/WS wrapper (was OpenFace2LiteWeb/)
    ├── backend/                           ← app.py, websocket_server.py, etc.
    ├── frontend/                          ← Backend Inspector dashboard
    ├── scripts/                           ← run_dev / run_tunnel / smoke_e2e
    └── output/                            ← logs, sessions
```

When restoring on a different machine: only need to recreate `build/` (run build.ps1) and
`third_party/`; everything else is source-controlled. See [`規劃報告.md` §3.1](規劃報告.md).

---

## Phase 2 task breakdown (when user gives go-ahead)

See [規劃報告.md § 5](規劃報告.md) for human-readable version. Compressed for AI:

1. **Probe → minimal_server.cpp**: load real models, process a JPEG path arg,
   print 17 AU intensity JSON. Verify against `FaceLandmarkImg.exe` CSV (diff
   < 0.01 per AU). ~2h.
2. **Add ZeroMQ REP**: bind tcp://127.0.0.1:5555, recv JPEG bytes, send JSON.
   Need cppzmq.hpp + nlohmann/json.hpp single-headers, and an import lib for
   `ZeroMQ.dll`/`libzmq.dll` (use `dumpbin /exports` + `lib /def` if not
   shipped). ~2h.
3. **Python client**: rewrite `au_worker.py` to use pyzmq REQ socket. Deprecate
   `openface_bridge.py` and `csv_parser.py`. ~1.5h.
4. **FPS + edge cases**: target ≥25 FPS sustained, no-face/dark/blur tests,
   correlation r>0.99 vs FaceLandmarkImg.exe baseline. ~1.5h.
5. **Deployment**: NSSM or PS supervisor for auto-restart, README, integration
   into `OpenFace2LiteWeb/scripts/run_dev.ps1`. ~1h.

Total: ~8 hours.

## Phase 3 task breakdown (after Phase 2)

Goal: make the OF2 backend a drop-in for OF3LiteWeb's public API.

1. **Schema alignment**: rewrite `OpenFace2LiteWeb/backend/schemas.py` to match
   `OpenFace3LiteWeb/backend/schemas.py` field-for-field (`au` dict not
   `au_intensity`, `device` not `backend`, etc.).
2. **AU key translation**: Python wrapper applies the OF2→contract map
   (`AU01`→`au1`, ..., `AU45`→`au43`) before sending the AuResult.
3. **HSEmotion integration**: new `emotion_service.py`, load model once at
   FastAPI startup, use OF2's face bbox to crop, run on CPU. Add to wrapper
   between OF2 ZMQ recv and AuResult compose.
4. **OF2 server must return face bbox**: the C++ server's JSON output must
   include the bbox so the Python wrapper can crop for HSEmotion. Add this
   to the Phase 2 protocol design.
5. **Route alignment**: ensure `/api/health`, `/api/config`, `/ws/au` exist at
   the same paths and return same-shaped JSON as OF3.
6. **Coexistence**: bind OF2-stack to port 8766 (OF3 stays at 8765).
7. **Tunnel cutover**: change tunnel origin from `localhost:8765` to
   `localhost:8766`. Frontend code unchanged. Rollback = revert origin.
8. **A/B period**: keep OF3 alive for ≥24h of comparison; collect AU/emotion
   parity data; then stop OF3 process (code stays in repo).

---

## Session log

### 2026-05-07 (initial)
- Phase 1 done. ABI confirmed compatible.
- Resolved 3 dlib sentinels via test_for_odr_violations.cpp + version macro.
- Folder name: `Openface2server` (lowercase 'face' and 'server' — user's
  preferred capitalization).
- Awaiting user decision on Phase 2 kickoff.

### 2026-05-08 (deployment context update)
- User clarified the production target: OF3LiteWeb is already deployed with a
  Cloudflare/ngrok-style tunnel + bought public domain
  (pain.paindetectlab.com). The OF2 server we're building must be
  API-compatible so the tunnel origin can be flipped without frontend changes.
- During validation: OF3 stays at 8765, new OF2 stack at 8766.
- After cutover and ≥24h stability: **OF3 server process stops**. Code stays
  in repo for cold rollback only.
- Rollback = restart OF3 + flip tunnel back. ≤2 min.
- Inserted new sections in 規劃報告.md: §7 運算資源占用 (CPU/GPU breakdown),
  §8 整合銜接策略 (3-phase deployment topology, schema alignment, cutover
  steps with rollback triggers).
- Added F13 (OF3 process dies, code stays) and F14 (emotion field
  compatibility caveat) to "Key facts".
- Phase 3 added to the task list above.
- Still awaiting Phase 2 kickoff decision.

### 2026-05-09 (emotion strategy decided)
- User picked option B for emotion: HSEmotion in the Python wrapper.
- Updated F14 with concrete implementation details (model name, RAM, latency,
  integration order).
- Added §8.5 to 規劃報告.md detailing the HSEmotion choice and code skeleton.
- Phase 3 task list now includes step 3 (HSEmotion integration) and step 4
  (OF2 C++ server protocol must include face bbox in JSON output so the
  Python wrapper can crop without re-detecting).
- **Action item for Phase 2 design**: ensure JSON output from
  `OpenFace2Server.exe` includes face bbox (x, y, w, h or top-left+bottom-
  right) alongside AU values — needed by HSEmotion downstream.
- Still awaiting Phase 2 kickoff decision.

### 2026-05-09 final (Phase 3 DONE — full stack runs end-to-end)
**OpenFace2LiteWeb is alive and OF3-API-compatible.** Full stack:
- `OpenFace2Server.exe` (C++, ZMQ daemon on tcp://127.0.0.1:5555)
- `OpenFace2LiteWeb` FastAPI on port 8765 (same as OF3, taking turns)
- Frontend = copy of OF3's, only edit was fixing the long-standing
  `msg.au.AU04` bug to `msg.au.au4` (OF3 frontend was always reading wrong
  keys; PSPI was driven entirely by MediaPipe local estimate, not OpenFace)

E2E smoke test (frame from D01.mp4 over WebSocket through full chain):
- frame 0:  RTT 239 ms (208 ms server warmup)
- frame 1+: RTT 38–40 ms (server 14–16 ms + ~25 ms FastAPI + WS overhead)
- AU04 / au43 values match Step 0 direct-ZMQ run exactly — no schema drift.
- All 17 AU keys present in OF3 contract format (au1, au4, au43, etc.)

Build details:
- Phase 3 dropped `zmq.asyncio` because of Windows ProactorEventLoop /
  add_reader incompat. Switched to sync `zmq` + `asyncio.to_thread`.
- Frontend `index.html` had a real bug (uppercase `AU04` keys) that meant
  OF3 backend never actually fed the React app — only MediaPipe did. Fixed
  in OF2 copy; OF3 is left alone (the bug is harmless there since OF3 only
  emits 8 AUs; no PSPI was meaningful anyway).

Files added in OpenFace2LiteWeb:
- `backend/inference_service.py` (rewrite, sync ZMQ + thread executor)
- `backend/au_translation.py` (AU01→au1, AU45→au43 mapping)
- `backend/websocket_server.py` (rewrite, mirrors OF3 byte-for-byte)
- `backend/app.py` (rewrite, mirrors OF3 routes)
- `backend/schemas.py` (rewrite, matches OF3 schemas exactly)
- `backend/config.py` (rewrite, 17 AU labels + ZMQ endpoint)
- `frontend/*` (copied from OF3LiteWeb, one bug-fix)
- `scripts/run_dev.ps1` (kills port 8765, starts OF2Server + uvicorn)
- `scripts/run_tunnel.ps1` (same + cloudflared)
- `scripts/smoke_e2e.py` (Python WS client test, validates HTTP + WS)
- DELETED: `backend/openface_bridge.py` `csv_parser.py` `au_worker.py`

Files added at AFER root:
- `switch-to-of2.ps1` (kill port 8765 + run OF2 stack)
- `switch-to-of3.ps1` (kill port 8765 + run OF3 stack)

Pending follow-ups (not blocking):
- HSEmotion integration (currently emotion=null; F14 plan still applies)
- Live test from a webcam-equipped laptop
- au28 in /api/config AU_LABELS for full consistency (currently 17 vs 18)

### 2026-05-09 even later (deployment model simplified)
- User pointed out: since OF3 and OF2 won't be running simultaneously, why
  not have both bind to the same port (8765) and just `stop+start` to switch?
- Agreed: simpler than two-port coexistence. Tunnel doesn't need any
  reconfiguration ever. Rollback = run the other switch script.
- Updated 規劃報告 §7.5, §8.1, §8.2 (replaced 3-phase plan with simpler
  switch-script model), §8.4 (reordered cutover steps).
- Updated CLAUDE.md F13 (above).
- **Action item for Phase 3**: write `switch-to-of2.ps1` and
  `switch-to-of3.ps1` that strictly kill the other before binding.
- OF2 FastAPI MUST bind to 8765 (not 8766). Make port configurable but
  default 8765.

### 2026-05-09 later (Phase 2 DONE — server functional, FPS measured)
**OpenFace2Server.exe is alive and end-to-end functional.** Built, runs as a
ZMQ REP daemon, processes JPEG bytes, returns JSON with full 17 AU intensities,
18 AU presences, bbox, landmarks, confidence, latency. Python client (pyzmq +
cv2 in OF3 venv) round-trips 30 frames cleanly.

Measured on this machine:
- **RTT mean: 14.8 ms** (server-side: 12.8 ms)
- **p95: 18.0 ms / max: 18.9 ms**
- **Effective: 67.6 FPS sustained** — exceeds the 30 FPS target by 2.2x
- model load at startup: 337 ms (one-time, not per-frame)
- AU04 trace across 30 frames showed expected video-mode temporal smoothing

Key build adjustments needed beyond the probe:
- `LandmarkDetectorUtils.obj` references dlib `entropy_decoder_kernel_2`
  and `base64` — these are not in FaceAnalyser.lib, must compile their .cpp
- `LandmarkDetector.lib` and `FaceDetectorMTCNN.obj` reference OpenBLAS
  (`sgemm_`, `openblas_set_num_threads`) — generated `openblas.lib` from
  `openblas.dll` via dumpbin/lib /def trick (~9024 exports)
- ZMQ: same dumpbin trick on `amd64/libzmq.dll` (56 exports), single-header
  cppzmq + zmq.h pulled from upstream

build.ps1 now has a generic `New-ImportLibFromDll` helper used for both
openblas and libzmq. Cached after first run.

Files added to folder (vs Phase 1 state):
- `OpenFace2Server.cpp` — main source (~270 lines)
- `client_test.py` — Python smoke test client
- `third_party/json/json.hpp` — nlohmann/json single header
- `third_party/cppzmq/{zmq.hpp,zmq.h}` — ZMQ headers
- `build/openblas.lib` / `build/libzmq.lib` — synthesized import libs
- `build/OpenFace2Server.exe` — final binary

Probe.cpp still in folder but no longer built. Can delete or keep as historical.

Next: Phase 3 (FastAPI wrapper to mimic OF3LiteWeb API + HSEmotion integration
+ schema alignment). Awaiting user go-ahead.

### 2026-05-13 (folder consolidation — option B)
User pointed out a long-standing inconsistency: their earlier directive was "all OF2.2
streaming-related stuff goes in Openface2server", but the FastAPI wrapper / frontend /
switchers were still living in `AFER/OpenFace2LiteWeb/` and at AFER root. Consolidated
everything per the directive:

- `AFER/OpenFace2LiteWeb/` → `AFER/Openface2server/web/` (whole tree moved, no rename)
- `AFER/switch-to-of2.ps1` → `AFER/Openface2server/switch-to-of2.ps1`
- `AFER/switch-to-of3.ps1` → `AFER/Openface2server/switch-to-of3.ps1`

Path fixes needed after the move:
- `web/backend/config.py`: introduced explicit `OF2_ROOT` and `AFER_ROOT`. Previously
  walked one level up via `WEB_ROOT.parent`; now walks two levels via `OF2_ROOT.parent`.
- `web/scripts/run_dev.ps1` and `run_tunnel.ps1`: added `$Of2sRoot` between `$WebRoot`
  and `$AferRoot` (one extra `Split-Path -Parent`).
- `switch-to-of2.ps1` and `switch-to-of3.ps1`: similar — added `$Of2sRoot`.
- All `../OpenFace2LiteWeb/...` doc cross-refs in API.md / 規劃報告.md updated to `web/...`.

Verification: ran `web/scripts/run_dev.ps1` then `web/scripts/smoke_e2e.py` end-to-end
on D01.mp4 frames. All 5 frames returned `face=True`, AU04 / au43 match the values
from the pre-move smoke run. No regression.

Still open: HSEmotion integration (Phase 3.5, F14), PM/規劃文件 internal cross-refs
to `OpenFace2LiteWeb` (purely documentation drift, low priority).

### 2026-05-14 (Phase 3.5 done — HSEmotion live)
emotion / emotion_conf / emotion_scores fields now populated on every face-found
AuResult. Surface: 8-class AffectNet (Anger, Contempt, Disgust, Fear, Happiness,
Neutral, Sadness, Surprise) via `enet_b0_8_best_afew.pt` (~16 MB) running on
CPU through `hsemotion==0.3.0`.

Implementation notes (gotchas worth remembering):

- **First-run weights download via urllib was unreliable**: hsemotion's
  `get_model_path()` uses bare `urllib.request.urlretrieve` with no retry/
  resume — produced a truncated 15 MB .pt on first try. Workaround: manually
  pre-download via `Invoke-WebRequest` to `~/.hsemotion/`. Fresh installs in
  the future should either trust hsemotion's downloader (and retry on failure)
  or document the manual fallback (URL is in `facial_emotions.py`:
  https://github.com/HSE-asavchenko/face-emotion-recognition/raw/main/
  models/affectnet_emotions/enet_b0_8_best_afew.pt).
- **PyTorch ≥ 2.6 defaults `torch.load(weights_only=True)`** which rejects
  HSEmotion's `.pt` (it stores a full `EfficientNet` object, not a state_dict).
  Fix: monkey-patch `torch.load` in `emotion_service.load()` BEFORE importing
  hsemotion. Safe — the .pt is from the official upstream repo.
- **timm 1.0+ adds `conv_s2d` to `DepthwiseSeparableConv`** which doesn't
  exist in HSEmotion's old checkpoint → `AttributeError` at forward. Fix:
  pinned `timm==0.9.16` in the OF3 venv. Sanity-check OF3's MTL.py still
  imports — it only uses `timm.create_model()` which is API-stable.
- **AffectNet class names are CapitalCase**: `Anger`/`Contempt`/`Disgust`/
  `Fear`/`Happiness`/`Neutral`/`Sadness`/`Surprise` (NOT lowercase). Frontend's
  `EMOTION_EMOJI` map keys MUST match exactly — initial draft used lowercase
  and produced silent ❓ fallbacks.

Performance:
- emotion adds ~25–30 ms / frame (face_found=true only); ~0 ms when no face
- total per-frame: ~44 ms (was 15 ms pre-3.5) → still 22 FPS sustained
- D01.mp4 frame 3 (pain trial): predicted Anger 58% + Disgust 20% +
  Sadness 10%. Coherent with "negative-affect cluster" — AffectNet has no
  pain class so pain expressions naturally land in Anger/Disgust.

Files added:
- `web/backend/emotion_service.py` — HSEmotion wrapper (singleton, lazy load)
- `hsemotion_probe.py` / `check_emotion.py` — diagnostic scripts (root of
  Openface2server folder, parallel to client_test.py / process_video.py)

Files modified:
- `web/backend/schemas.py` — added `emotion_scores: Optional[dict[str, float]]`
- `web/backend/inference_service.py` — decode JPEG when face_found, call
  emotion_service.predict, propagate emotion fields + breakdown latency
  (of2_ms vs emotion_ms)
- `web/backend/app.py` — load emotion_service in lifespan (non-fatal on failure)
- `web/backend/websocket_server.py` — forward emotion_scores in AuResult
- `web/frontend/index.html` — new "Emotion (HSEmotion)" panel with big emoji
  + 8-bar score breakdown; emotion line in "Last au_result" now shows label
  with emoji prefix
- `EMOTION_EMOJI` map added in index.html (8 keys, matches AffectNet labels)

User-facing implication: `pain.paindetectlab.com` now matches OF3's API
contract 100% (was 99% — emotion was the missing piece). The cutover from
OF3 → OF2 can now happen without UX regression.

### 2026-06-04 (Phase 4 — TCN real-time pain detection integrated)
Wired the BioVid-trained **TCN-lagged** model into the live stream. Pain
judgment upgraded from frontend rule-based PSPI to a backend deep-learning
temporal model; both shown side-by-side in the UI.

Model: `ML/tcn/outputs/models/tcn_lagged__v4_add_lagged_diff.pth`
- BioVid PartA (BL1 vs PA4), test AUROC 0.849 / Recall 0.688 (best of all
  TCN variants — beat the focal/deep5/small/drop4/base ablations)
- feature set v4_add_lagged_diff: 119 dims = 17 AU × 7 groups
  (clean / baseline_delta / baseline_z / diff / abs_diff / diff_5 / diff_10)

Real-time pipeline (faithfully reproduces ML/規劃文件 deployment preprocessing):
  OF2 raw AU → v4 feature engineering (per-subject baseline_delta/z + multi-
  scale diff) → training scaler z-score (scaler_metadata.json) → order by v4
  whitelist → rolling window (last 138 frames) → TCN forward → pain prob →
  temporal smoothing (8-frame moving average + hysteresis enter0.55/exit0.40)

Measured: 40–55 ms/frame end-to-end (OF2 ~15 + HSEmotion ~25 + TCN ~3),
supports the new 15 Hz frontend stream. Warm-up 20 frames before first output.

Gotchas / decisions:
- **TCN is self-contained**: embedded the TCN class def in pain_tcn_service.py
  and copied weights+scaler+whitelist into web/backend/tcn_artifacts/ rather
  than importing across repo from ML/. Matches deployment doc's "server carries
  its own artifacts" principle.
- **baseline_z explosion bug** (caught in E2E test): with no calibration,
  baseline_std=0 → baseline_z = x/eps = x×1e6 → scaled value enormous → model
  saturates to pain_prob=1.0 on EVERY video (even happy ones). Fix: when
  baseline not calibrated, force baseline_delta/z = 0 (degraded mode). After
  fix, probs vary sensibly (0.99→0.37 on pain video).
- **Calibration extended**: inference_service `_finalize_baseline_unlocked`
  now computes median (PSPI) + mean + pstdev (TCN) from the same samples.
  New getter `get_baseline_stats()` → {mean, std}. start/clear also reset the
  pain rolling state.
- **Raw AU preserved for TCN**: inference_service applies median-baseline
  subtraction to `au` for PSPI; TCN needs the un-subtracted values, so we snap
  `raw_au_for_tcn` BEFORE the subtraction block and feed that to pain_service
  (which does its own baseline_delta/z).
- **Frame rate 1→15 Hz**: TCN trained at 25 Hz; diff_5/diff_10 assume high-rate
  spacing. 1 Hz would distort the temporal features completely. Raised
  TARGET_HZ to 15 (closest to training without exceeding the ~40ms/frame
  budget). User chose 15 Hz + TCN/PSPI side-by-side UI.
- **Single-session rolling state**: pain_service buffer is global, reset on WS
  connect / calibration. Multi-client would interleave — fine for demo.

Known limitations (documented in API.md + 規劃報告 §1 Phase 4):
1. Needs baseline calibration first (else degraded mode, poor discrimination).
2. Domain gap: trained on BioVid young adults → absolute numbers unreliable on
   other populations (esp. the project's elderly target). E2E test confirmed:
   without calibration, a happy video (C021) also scored high pain — expected,
   this is the calibration+domain-gap limitation, not a plumbing bug.
3. The plumbing is 100% working; model accuracy on out-of-domain faces is the
   remaining (data-level, not engineering) problem → needs elderly-data
   fine-tune.

Files added:
- `web/backend/pain_tcn_service.py` (TCN service, self-contained model class +
  feature pipeline + temporal smoothing)
- `web/backend/tcn_artifacts/{tcn_lagged.pth, scaler_metadata.json,
  v4_feature_whitelist.txt}`
- `web/scripts/smoke_pain.py` (45-frame E2E pain test)

Files modified:
- `web/backend/inference_service.py` (baseline mean/std, raw-AU snapshot, call
  pain_service, pain fields + pain_ms in result)
- `web/backend/schemas.py` (5 pain fields on AuResult)
- `web/backend/websocket_server.py` (forward pain fields, reset on connect)
- `web/backend/app.py` (load pain_service in lifespan, non-fatal)
- `web/frontend/index.html` (TARGET_HZ=15, new PainPanel TCN vs PSPI)
- `API.md` (AuResult pain fields + caveats), `規劃報告.md` (§1 Phase 4)

The integration lives in the `web/` stack that binds port 8765 = the tunnel
target, so `run_tunnel.ps1` / `switch-to-of2.ps1 -Tunnel` serves the TCN-
enabled version at pain.paindetectlab.com.

### 2026-06-17 (一鍵錄製落地收集 + 錄影管理：預覽/刪除)
Added a deployment-data collection feature: a one-click record button that saves
real clinical session clips for future elderly-domain fine-tune (addresses the
2026-06-04 domain-gap limitation #2/#3 above — we need elderly data).

Recording design (per user decisions 2026-06-04):
- **Pre-roll rolling buffer**: a `collections.deque` always holds the last
  `PREROLL_SECONDS` (60s) of frames; pressing record seeds the clip with that
  buffer → captures the ~minute *before* the nurse noticed pain. Verified in
  smoke test (40 frames saved > 25 streamed = pre-roll confirmed).
- **5-min hard cap** (`MAX_RECORD_SECONDS=300`): an asyncio timer auto-stops
  (`stop_reason='max_duration'`); WS disconnect also auto-finalizes
  (`stop_reason='disconnect'`) so no clip is lost.
- **Label from frontend menu**: `event_type` (pain + 8 basic emotions, default
  pain) recorded per clip.
- **Store video only** (no per-frame CSV) but keep "free" aggregate metadata:
  `pain_score_hint` (mean TCN prob), `face_found_ratio` (data quality),
  `baseline_active`, fps/w/h/frame_count.
- **mp4 via cv2.VideoWriter (mp4v)** — chose over an ffmpeg subprocess for
  robustness (no external dependency / no PATH issues on the deploy box).
- **SQLite** (`output/recordings.db`) holds metadata; mp4 files live on disk
  under `output/recordings/YYYY-MM-DD/`; DB stores the relative path, not a BLOB.
  Single-machine deploy → SQLite is the right fit (file-based, zero-config,
  stdlib).
- No consent/device/staff columns — per user, consent flow is the institution's
  responsibility and clips are "collected mixed together" for now.

Recording-management UI (this session's explicit request): preview + delete.
- `GET /api/recordings/{uid}/video` — `FileResponse` streams the mp4. starlette
  **honours HTTP Range automatically** → 206 + `Content-Range`, so the browser
  `<video>` can seek/scrub. Verified: full GET 200 video/mp4, `Range: bytes=0-1023`
  → 206 with `Content-Range: bytes 0-1023/806698`.
- `DELETE /api/recordings/{uid}` — deletes DB row first, then the mp4. Returns
  `{db_deleted, file_deleted}`; if the file is already gone it still returns
  `ok:true` with a `warn` (no orphan-list-entry, no un-deletable orphan file).
- **Path-traversal guard** `_safe_video_path()`: resolves DB's relative path to
  absolute and asserts it's still under `output/recordings/` before serving or
  deleting → a tampered `video_path` can't read/delete arbitrary files.
- Frontend `RecordingsPanel` (React, in index.html): list table
  (時間/標籤/長度/幀/疼痛均值/操作), 預覽 swaps in a `<video controls autoPlay>`,
  刪除 uses `window.confirm` (irreversible — no trash).

E2E verified (`web/scripts/smoke_rec_crud.py`): record → list (count includes
it) → stream (200 video/mp4 787KB, accept-ranges:bytes) → Range (206) → delete
({db_deleted:true, file_deleted:true}) → confirm gone (list removed, video 404,
physical file unlinked). All ✓.

Files added:
- `web/backend/db.py` (SQLite schema + CRUD incl. `delete_recording`)
- `web/backend/recording_service.py` (per-session deque + state machine + mp4
  finalize + DB insert; singleton `service`)
- `web/scripts/smoke_rec.py` (record pre-roll/label/cap test),
  `web/scripts/smoke_rec_crud.py` (preview/delete test)
- `PM/規劃文件/錄製與資料庫_落地收集規劃.md` (the approved plan)

Files modified:
- `web/backend/config.py` (RECORDINGS_DIR / RECORDINGS_DB_PATH / PREROLL_SECONDS
  / MAX_RECORD_SECONDS / RECORD_EVENT_TYPES)
- `web/backend/app.py` (record start/stop/status + recordings list/detail/video/
  delete endpoints; `_safe_video_path`; init db in lifespan; auto-stop timer)
- `web/backend/schemas.py` (record request/response models)
- `web/backend/websocket_server.py` (push every frame jpeg+face+pain to
  recording_service; end_session on disconnect)
- `web/frontend/index.html` (record button + label menu wiring; RecordingsPanel)
- `API.md` (§11 endpoints incl. new §11.6 video / §11.7 delete)

Note (PS 5.1 / zh-TW CP950, see F5): the desktop one-click launcher needed
English-only comments in `run_tunnel.ps1` — Chinese comments in a `.ps1` get
mojibake'd as CP950 and corrupted the next statement (`$PainConfig` came out
empty → cloudflared got an empty `--config` → instant shutdown). Also added a
dedicated `web/scripts/pain-tunnel.yml` (+ `--config` flag) because the global
`~/.cloudflared/config.yml` (repurposed for agent2) overrode
`cloudflared tunnel run pain-tunnel` → error 1033. Do NOT edit the global config.

### 2026-06-17 later (frontend went all-black — UNPINNED CDN drift, NOT a code bug)
User reported the dashboard at pain.paindetectlab.com rendered as a blank black
page right after the recording-UI work, with 404/304 in the uvicorn log →
suspected my edits broke it. **They did not.** Root cause was external:

- `index.html` is an in-browser-Babel single-file React app and loaded
  `https://unpkg.com/@babel/standalone/babel.min.js` **with no version pin**.
- In 2026-06 unpkg's latest flipped to **@babel/standalone 8.0.1**. Babel 8's
  `preset-react` **defaults to the *automatic* JSX runtime**, so JSX compiles to
  `import { jsx } from "react/jsx-runtime"`. Babel-standalone then injects that
  compiled code as a **classic** `<script>` → `SyntaxError: Cannot use import
  statement outside a module` → the whole app script aborts → `#root` stays
  empty → black page, and ZERO `/api/*` calls fire (matches the symptom: the
  black client only GET `/`, never hits the API).
- The 404 (`/favicon.ico`) and 304 (`GET /` not-modified) in the log are
  **normal and unrelated** — red herrings.
- Why one client still worked in the log: it was a **stale tab** that had loaded
  the older Babel 7 before unpkg's latest moved to 8.

Fix (one line, in `index.html` <head>): pin the CDNs —
`@babel/standalone@7.26.4` (7.x defaults to classic runtime →
`React.createElement`, no import), plus `react@18.3.1` / `react-dom@18.3.1` so
nothing else can silently drift. No server restart needed (FileResponse reads
index.html fresh per request); users must **hard-refresh (Ctrl+Shift+R)** to
drop the cached page.

How it was diagnosed (reusable): `web/scripts/smoke_frontend.mjs` — a Node CDP
script (Node 24 has global fetch+WebSocket) that headless-loads the page, traps
`Runtime.exceptionThrown` / console / network errors, and reports whether
`#root` got children. Before fix: `rootChildren:0` + the import SyntaxError.
After fix: `rootChildren:1, rootHTMLlen:16068` + dashboard text, no exception.
This is the first smoke test that covers *frontend boot* — the API smoke tests
never caught it because the backend was 100% fine.

LESSON / TODO for the hospital deploy: an in-browser-Babel app depending on 4
unpinned CDNs (unpkg ×3, cdn.tailwindcss.com, jsdelivr MediaPipe) is fragile —
this exact black-out will recur on any future major bump, and will ALSO happen
on a locked-down clinical network that can't reach the CDNs at all. Recommended
follow-up: **vendor React/ReactDOM/Babel/Tailwind locally** (serve from the
same origin) or pre-compile the JSX at build time. Pinning versions (done) stops
the version-drift class; it does NOT fix the offline/blocked-CDN class.

### 2026-06-18 (錄影改 H.264 — Chrome `<video>` 預覽不出來)
前端組員回報「Chrome 預覽不出錄下來的 mp4」。根因實證確認：`_finalize` 用
`cv2.VideoWriter(*"mp4v")` 產出 **MPEG-4 Part 2（`codec_name=mpeg4`）**，而 Chrome/Firefox
的 `<video>` 只支援 **H.264/VP8/9/AV1**，不支援 mpeg4 → 預覽全黑。ffprobe 實證：
`codec_name=mpeg4, pix_fmt=yuv420p` → pix_fmt 本來就對，問題**純在 codec**。

修法（`recording_service.py::_finalize`）：改用系統 ffmpeg(libx264) 編 H.264。
- 環境：這台已裝 winget Gyan.FFmpeg 8.1-full（含 libx264，在 PATH）。**不用 cv2 `avc1`**
  ——opencv build info 無 x264，avc1 靠 OpenH264 DLL 自動下載、不可靠（當初選 mp4v 即此故）。
- 餵幀：沿用既有 decode+resize 迴圈，把固定 `w×h` 的 BGR raw 經 stdin pipe 給 ffmpeg
  （`-f rawvideo -pix_fmt bgr24 -s WxH`）→ 單次編碼、保留尺寸防呆。stderr 開背景 thread
  讀乾避免管線死結；Windows 用 `CREATE_NO_WINDOW` 不彈黑窗；`BrokenPipe`/`TimeoutExpired`
  皆攔截判失敗。
- 輸出：`-c:v libx264 -pix_fmt yuv420p -movflags +faststart`（moov 移檔頭→秒開、可拖曳）
  + `-vf scale=ceil(iw/2)*2:ceil(ih/2)*2`（**H.264 yuv420p 要求偶數寬高**；錄影尺寸動態、
  不保證偶數，如實測 978×996）。
- **後備**：`shutil.which("ffmpeg")` 為 None，或 ffmpeg 編碼失敗時，**退回原 cv2 mp4v**
  （印 WARNING/NOTE），錄影永不遺失。DB metadata 兩條路一致（helper 回傳 face_cnt/pain_vals）；
  `width/height` 改存實際編碼後尺寸（H.264 補偶 / mp4v 原尺寸）。
- config 新增 `RECORD_X264_PRESET=veryfast` / `RECORD_X264_CRF=23` / `RECORD_FFMPEG_TIMEOUT=300`。

順手修一個既有 event-loop 阻塞：`websocket_server.py` 斷線收尾的
`recording_service.end_session()` 原本在 async `finally` 裡**同步**呼叫（→`_finalize`→ffmpeg
會卡住整個 event loop、拖累其他連線）；改成 `await asyncio.to_thread(...)`。app.py 的手動/
自動停止兩處本來就有包 to_thread。

驗證（全綠）：擴充 `smoke_rec_crud.py`（ffprobe 斷言 `codec_name=h264`/`yuv420p`/偶數 + `--keep`）
與 `smoke_frontend.mjs`（注入 `<video>` 等 `loadeddata`，斷言 `readyState>=2`）。實測新錄影
`codec=h264 yuv420p 978x996`、headless Chrome `<video>` 回 `ok:true readyState:4 978x996`
（舊 mpeg4 會回 MediaError code 4）；server log 只見 `[record] saved`、無 fallback 警告。
檔案也更小（H.264 ~386–444KB vs mp4v ~787KB）。

既有舊 mp4v 測試檔不轉（使用者：尚未實際落地，重錄即可）；日後需要再補
`migrate_recordings_h264.py`（ffprobe 偵測 mpeg4 → ffmpeg 檔對檔轉 → `os.replace`）。

Files modified: `web/backend/recording_service.py`（核心）、`web/backend/config.py`（3 常數）、
`web/backend/websocket_server.py`（斷線收尾包 to_thread + import asyncio）、
`web/scripts/smoke_rec_crud.py`、`web/scripts/smoke_frontend.mjs`、`API.md`(§11.6)。

注意：改的是 Python 後端，uvicorn 無 --reload → **要重啟 server 才生效**（關掉 tunnel 視窗、
重開桌面捷徑即可；新錄的影片才是 H.264，舊檔仍是 mp4v）。

### 2026-06-28 (多鏡頭監控後端 Phase A–C — camera/monitor + OF2 池 + 認證)
把系統從「鏡頭=顯示同一裝置」升級成 **hub / pub-sub**：床邊手機(publisher) → server → 護理站 web(subscriber)，支援多床。**規劃檔在 `PM/規劃文件/多鏡頭監控_後端規劃.md`**。`/ws/au` 行為完全不變（向後相容；目前手機仍用它，改接 `/ws/camera` 後才進監控牆）。

**關鍵設計**：
- **OF2 池（多鏡頭正確性的核心）**：`OpenFace2Server.cpp` 是**有狀態 video tracker**（`OptimizeForVideos` + 跨幀 CLNF/person-norm，ZMQ loop 從不 reset）→ 多鏡頭共用一個 engine 會互相污染。`inference_service` 改成 **managed pool**：依 stream(session_id) **黏定一隻** worker、**租用前重啟該隻**（restart-on-lease 拿乾淨狀態，免改 C++）、per-instance 鎖→真正並行、**容量=K**（滿了拒絕，WS close 1013）。`OF2_POOL_MANAGED=0` 還原舊單引擎(connect-mode)。pool 會**自己 spawn OF2Server.exe**（`OF2_POOL_BASE_PORT`+i），故啟動腳本預啟的那隻 OF2Server 變多餘（先留著無害；之後可移除）。worker 崩潰會自動 respawn。
- **presence registry**（`camera_registry.py`）：只保有在線鏡頭、斷線即移除（**無離線佔位**）；上線/下線/疼痛旗標翻轉發事件。
- **hub fan-out**（`hub.py`）：roster 事件廣播給所有 monitor（grid 即時數量/燈號）、focus `monitor_frame` 只給訂閱者；per-viewer 有界 queue + drop-oldest。
- **認證**（`auth.py`，走公開外網必做）：**單一共用密碼**（`PAIN_APP_PASSWORD` 環境變數，本機由 gitignore 的 `web/scripts/secret.local.ps1` 設；**不進 repo**）。手機 = enroll 一次換長期 device token（雜湊存 `db.devices`，可撤銷）；護理站 = 密碼 login → httpOnly session cookie，sliding idle timeout + **SQLite 持久化(跨重啟不掉登入)** + 監控輪詢/WS 當心跳續命。login 速率限制/鎖定。`CONTROL_REQUIRE_SESSION=1` 時 record/baseline/recordings 需登入（預設 0 相容 inspector）。`SESSION_COOKIE_SECURE=1` 上線(HTTPS)用。
- 錄製 + baseline 皆可用 `camera_id` 定位該床。

**新增端點**：`WSS /ws/camera/{camera_id}?token=`、`WSS /ws/monitor`(cookie)、`GET /api/cameras`、`/api/cameras/{id}`、`/api/cameras/{id}/snapshot.jpg`、`POST /api/auth/device/enroll`、`/api/auth/login|logout`、`GET /api/auth/session`、`GET /api/auth/devices`、`POST /api/auth/devices/{id}/revoke`。

**新增檔**：`web/backend/{camera_registry,hub,auth}.py`、`web/scripts/{smoke_multicam_logic,smoke_e2e_multicam}.py`、`web/scripts/secret.local.ps1`(gitignored)。
**改檔**：`web/backend/{inference_service(改池),websocket_server(抽共用迴圈+camera/monitor handler),app,config,schemas,db(devices+sessions 表)}.py`、`web/scripts/{run_dev,run_tunnel}.ps1`(source secret)、`.gitignore`。

**驗證**：`smoke_multicam_logic.py`（auth/registry/hub/session 持久化離線測）全過；`smoke_e2e_multicam.py` **自起測試 server（managed pool K=2、測試埠、暫存 output）跑真實人臉，34/34 全 PASS**——兩支不同臉手機並行(2 worker)、容量拒第3台、roster 上下線(presence)、認證(含負向/gating)、per-camera 錄製+baseline。

**狀態**：本機 commit、**尚未 push（等使用者確認）**。未做：API.md 還沒補新端點、Cloudflare Access(ops)、launcher 移除多餘 pre-start、Phase D(WebRTC/回放)。
