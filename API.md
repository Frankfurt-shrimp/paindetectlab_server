# OpenFace 2.2 Web Service — API 文件

更新日期：2026-05-13
版本：2.0.0
文件位置：`AFER/Openface2server/API.md`
適用於同一個 `Openface2server/` 資料夾內的兩個 component：
- `build/OpenFace2Server.exe` — C++ ZMQ inference daemon
- `web/backend/` — FastAPI HTTP/WS wrapper

---

## 0. 概觀

這個 service 在同一個 port 上提供兩種介面：

| 介面 | 用途 |
|---|---|
| **HTTP REST** | 健康檢查、設定、session 查詢、baseline 校準控制 |
| **WebSocket** | 即時 frame-by-frame 推論（高吞吐） |

**API 契約**與 [OpenFace3LiteWeb](../OpenFace3LiteWeb/) 完全相容（drop-in replacement）；同一份前端程式碼可以切換 backend 而不用改任何程式碼，只差 AU 數量（OF3 = 8 個、OF2 = 17 個）以及 emotion 欄位（OF2 暫時回 null）。

### Base URLs

| 環境 | URL |
|---|---|
| 公網（tunnel） | `https://pain.paindetectlab.com` |
| 本機（dev） | `http://localhost:8765` |

兩者後端是同一個 process（同一個 port 8765，由 cloudflared tunnel 對外暴露）。

### 認證

目前**無認證**。打 `https://pain.paindetectlab.com/api/health` 任何人都會收到回應。若後續需要 token 驗證，會在 wrapper 加入。

### 對應的命令列文件

`/docs` 與 `/redoc` 是 FastAPI 自動產生的 HTTP-only 互動式版本，**不含 WebSocket**。本文件是完整版（含 WS protocol）。

---

## 1. Endpoint 快速索引

| Method | Path | 用途 | Section |
|---|---|---|---|
| GET | `/api/health` | server 健康檢查 | [§2.1](#21-get-apihealth) |
| GET | `/api/config` | server 設定（AU labels、預設 fps...） | [§2.2](#22-get-apiconfig) |
| GET | `/api/session/{session_id}` | session 查詢（placeholder） | [§2.3](#23-get-apisessionsession_id) |
| POST | `/api/baseline/start` | 開始基線校準 | [§3.1](#31-post-apibaselinestart) |
| GET | `/api/baseline` | 查基線狀態 | [§3.2](#32-get-apibaseline) |
| DELETE | `/api/baseline` | 清除基線 | [§3.3](#33-delete-apibaseline) |
| POST | `/api/record/start` | 開始錄製（一鍵錄製）| [§11](#11-一鍵錄製落地資料收集) |
| POST | `/api/record/stop` | 停止錄製 | [§11](#11-一鍵錄製落地資料收集) |
| GET | `/api/record/status` | 查錄製狀態 | [§11](#11-一鍵錄製落地資料收集) |
| GET | `/api/recordings` | 列出錄影 | [§11](#11-一鍵錄製落地資料收集) |
| GET | `/api/recordings/{uid}` | 單筆錄影詳情 | [§11](#11-一鍵錄製落地資料收集) |
| GET | `/api/recordings/{uid}/video` | 預覽／下載 mp4（支援 Range 拖曳）| [§11](#11-一鍵錄製落地資料收集) |
| DELETE | `/api/recordings/{uid}` | 刪除錄影（DB + 影片檔）| [§11](#11-一鍵錄製落地資料收集) |
| WS | `/ws/au` | 串流推論（FramePayload → AuResult） | [§4](#4-websocket-wsau) |

---

## 2. HTTP — 健康檢查與設定

### 2.1 `GET /api/health`

回報 server 是否就緒、是否載完模型、目前活躍 session 數。

#### Request
無 body、無 query。

#### Response 200 — `HealthResponse`

```jsonc
{
  "status": "ok",            // "ok" | "loading"
  "device": "cpu",           // OF2 永遠是 "cpu"；OF3 是 "cuda" | "cpu"
  "gpu_name": null,          // OF2 永遠 null（沒用 GPU）
  "model_loaded": true,
  "session_count": 0         // 目前活躍的 WebSocket session 數
}
```

#### 範例

```powershell
curl https://pain.paindetectlab.com/api/health
```

---

### 2.2 `GET /api/config`

回報前端應該知道的設定值。建議在 WebSocket 連線**之前**呼叫一次取得 `au_labels`。

#### Response 200 — `ConfigResponse`

```jsonc
{
  "au_labels": [
    "au1","au2","au4","au5","au6","au7","au9","au10","au12",
    "au14","au15","au17","au20","au23","au25","au26","au43"
  ],
  "default_au_hz": 1.0,          // 建議的 frame 送出頻率（內建 Inspector 已 hard-fix 1 Hz）
  "default_jpeg_quality": 70,    // 建議的 JPEG 壓縮品質
  "default_width": 640,
  "default_height": 480
}
```

**注意**：`au_labels` 是 OF3 contract 命名（小寫、無 leading zero）。OF2 額外提供 9 個 AU；其中 `au43` 是用 OpenFace 的 `AU45 (Blink)` 當 `AU43 (Eyes Closed)` 的 PSPI proxy。

---

### 2.3 `GET /api/session/{session_id}`

Session log 查詢的 placeholder。目前回傳：

```jsonc
{
  "session_id": "abc-123",
  "backend": "openface_2.2",
  "note": "session log not yet implemented"
}
```

---

## 3. HTTP — Baseline 校準

設計理念：個人臉部解剖差異（例如本來眉毛就皺）會讓 AU4 baseline 不是 0。校準後輸出的 AU 是 `max(0, raw − median(samples))`，讓 PSPI 變成「**相對於這個人中性表情的 delta**」。

完整流程：

```
POST /api/baseline/start  {"sample_count": 30}
        │
        ▼                       採集 N 個 face_found=true 的 frame
calibrating: true   ────────────────────────────────────────
        │                       樣本達標
        ▼
active: true        ─── 之後每張 frame: au = max(0, raw − baseline)
        │
        ▼
DELETE /api/baseline → 清除、回到 active: false
```

### 3.1 `POST /api/baseline/start`

#### Request — `CalibrationRequest`

```jsonc
{
  "sample_count": 30,        // 範圍 1–600，預設 30 (≈3s @ 10Hz)
  "session_id": "abc12345"   // 選填；見下方「session 綁定」
}
```

| sample_count | 時間 @10Hz | 用途 |
|---|---|---|
| 30 | 3 秒 | demo / 快速校準 |
| 50 | 5 秒 | 一般使用 |
| 100 | 10 秒 | 臨床評估較穩 |
| 600 | 60 秒 | 完整 baseline session |

行為：
1. 立刻清除該 session 既有 baseline（如有）
2. 標記 `calibrating: true`、`samples_target: N`
3. 後續每張 face_found=true 的 frame 會被加入該 session 的 sample buffer
4. 達到 N 之後自動計算每 AU 的中位數、進入 `active: true`

#### ⚠️ session 綁定（baseline 是 per-session 的）

baseline 校準狀態**每個 WS session 各自獨立**（A 裝置校準不影響 B 裝置）。
`/api/baseline/*` 三個端點都接受 `session_id`：

- **單裝置（最常見）**：可以**不帶** `session_id`。後端會自動綁到目前最近建立的
  WS 串流 session。前提是**校準前 WS 已經連上並在串流**（一般前端都是先串流再按校準，符合此前提）。
- **多裝置同時連線**：**必須**帶各自的 `session_id`（從 `session_start` 取得），
  否則無法區分是哪一台要校準。
- GET / DELETE 同理：未帶 `session_id` 時自動解析為當前 WS session；多裝置請明確帶。

> 重要：`/api/baseline/start` 設定的 session，必須跟你 `/ws/au` 串流幀的是
> 同一個 session，`samples_collected` 才會累加。單裝置自動綁定已處理此對應；
> 多裝置請務必帶上從 `session_start` 收到的 `session_id`。

#### Response 200 — `BaselineResponse`

呼叫當下的狀態（多半是 `calibrating:true, samples_collected:0`）：

```jsonc
{
  "active": false,
  "calibrating": true,
  "samples_collected": 0,
  "samples_target": 30,
  "started_at": 1778585902.74,    // epoch seconds
  "values": {}
}
```

#### 範例

```powershell
curl -X POST https://pain.paindetectlab.com/api/baseline/start `
  -H "Content-Type: application/json" `
  -d '{"sample_count": 30}'
```

---

### 3.2 `GET /api/baseline`

查目前狀態。前端建議**校準中**每 ~400 ms 輪詢一次（讓進度條跟得上），**閒置/active** 每 3 秒一次即可。

#### Response 200 — `BaselineResponse`

```jsonc
// 狀態 1：idle（沒校準過）
{
  "active": false,
  "calibrating": false,
  "samples_collected": 0,
  "samples_target": 0,
  "started_at": null,
  "values": {}
}

// 狀態 2：calibrating（採集中）
{
  "active": false,
  "calibrating": true,
  "samples_collected": 12,
  "samples_target": 30,
  "started_at": 1778585902.74,
  "values": {}
}

// 狀態 3：active（已生效）
{
  "active": true,
  "calibrating": false,
  "samples_collected": 30,
  "samples_target": 30,
  "started_at": null,
  "values": {
    "au1":  0.004,
    "au2":  0.236,
    "au4":  0.247,
    "au6":  0.365,
    "au9":  0.063,
    "au43": 0.282,
    ...                  // 17 個 AU 的個人 baseline
  }
}
```

---

### 3.3 `DELETE /api/baseline`

清除 baseline。後續 frame 會回到「原始」AU 輸出。

#### Response 200 — `BaselineResponse`

回 idle 狀態的 BaselineResponse。

#### 範例

```powershell
curl -X DELETE https://pain.paindetectlab.com/api/baseline
```

---

## 4. WebSocket `/ws/au`

**主推論通道**——拉一條長連線、雙向送訊息。

### 4.1 連線

```javascript
const ws = new WebSocket("wss://pain.paindetectlab.com/ws/au");
```

公網走 `wss://`（TLS），本機 dev 走 `ws://localhost:8765/ws/au`。

### 4.2 連線後 server 主動送的第一個訊息

```jsonc
{
  "type": "session_start",
  "session_id": "abc12345-1234-5678-...",
  "device": "cpu",
  "gpu_name": null,
  "au_labels": ["au1","au2","au4",...],
  "backend": "openface_2.2"
}
```

收到這個訊息代表 server 已準備接收 frame。

### 4.3 Client → Server: `FramePayload`

```jsonc
{
  "type": "frame",
  "session_id": "abc12345-...",      // 用 session_start 給的
  "frame_index": 42,                 // client 自己編；server 回傳時保留
  "client_ts": 1746640123456,        // epoch ms（client 端時間）
  "width": 640,
  "height": 480,
  "image_b64": "/9j/4AAQSkZJRg..."   // base64 編碼的 JPEG bytes
}
```

注意：
- `image_b64` 是 base64 字串，**不含** data URI prefix（不要 `data:image/jpeg;base64,` 前綴）
- 建議 JPEG quality 60–80
- 解析度 640×480 是最佳化點；其他解析度可以但會被 OpenFace resize

### 4.4 Server → Client: `AuResult`

每收到一張 frame、server 處理完就會回一個訊息：

```jsonc
{
  "type": "au_result",
  "session_id": "abc12345-...",
  "frame_index": 42,                 // 對應 request 的 frame_index
  "server_ts": 1746640123478,        // epoch ms（server 端時間）
  "device": "cpu",
  "latency_ms": 14.2,                // 純推論時間（不含 ZMQ / WS overhead）
  "queue_depth": 0,                  // 0=正常處理, 1=被 backpressure 丟掉
  "face_found": true,
  "emotion": "Anger",                // ← Phase 3.5: HSEmotion 8-class
  "emotion_conf": 0.5797,
  "emotion_scores": {                // 超集擴充：全 8 類機率（sum ≈ 1.0）
    "Anger":     0.5797,
    "Contempt":  0.0141,
    "Disgust":   0.1957,
    "Fear":      0.0613,
    "Happiness": 0.0006,
    "Neutral":   0.0253,
    "Sadness":   0.0971,
    "Surprise":  0.0262
  },
  "au": {                            // 17 個 AU intensity（0.0–5.0）
    "au1":  0.43,
    "au2":  0.44,
    "au4":  0.84,
    "au5":  0.35,
    "au6":  0.00,
    "au7":  0.00,
    "au9":  0.49,
    "au10": 0.00,
    "au12": 0.00,
    "au14": 0.00,
    "au15": 0.17,
    "au17": 0.47,
    "au20": 0.31,
    "au23": 0.54,
    "au25": 0.54,
    "au26": 0.51,
    "au43": 0.66
  },
  "pain_prob":          0.41,        // ← TCN 即時疼痛偵測（BioVid TCN-lagged）
  "pain_prob_smoothed": 0.58,        //   temporal smoothing（滑動平均）後機率
  "pain_flag":          true,        //   遲滯後的痛/不痛狀態（穩定輸出）
  "pain_ready":         true,        //   是否已累積足夠幀（暖機完成，≥20 幀）
  "pain_frames":        42           //   目前 rolling window 幀數
}
```

**注意事項**：
- `au` 各值在 `[0, 5]` 連續尺度。null 代表「該 AU 未預測出值」（通常因為 face_found=false）
- 若已啟用 baseline 校準，`au` 值已經自動扣除 baseline、clamped 在 0 以上
- `face_found=false` 時，`au` 內各值會是 null、不是 0
- PSPI 公式由前端用 `au` 算：`au4 + max(au6,au7) + max(au9,au10) + au43`

**疼痛偵測欄位（TCN）**：
- `pain_prob`：單幀原始 TCN 疼痛機率 `[0,1]`；暖機未完成（< 20 幀）或無臉時為 `null`
- `pain_prob_smoothed`：最近 8 幀滑動平均後的機率，是前端建議顯示的值
- `pain_flag`：遲滯判定（進入 ≥ 0.55、離開 < 0.40）後的穩定布林狀態
- `pain_ready`：rolling window 是否已累積 ≥ 20 幀；`false` 時前端應顯示「暖機中」
- `pain_frames`：目前視窗幀數（上限 138）
- **需先做 baseline 校準**：TCN 用 `baseline_delta` / `baseline_z` 特徵，未校準時這兩組特徵歸零（degraded 模式），區辨力會明顯下降
- TCN 在 BioVid（25Hz、年輕成人）訓練；建議 client 串流 ≈ 15Hz，且絕對數值受 domain gap 影響，僅供參考

### 4.5 Server → Client: `ErrorFrame`

```jsonc
{
  "type": "error",
  "session_id": "abc12345-...",
  "frame_index": 42,
  "server_ts": 1746640123478,
  "message": "invalid_json"
}
```

可能訊息：`invalid_json`、`zmq_timeout`、`zmq_error:...`、`parse_error:...`、`payload_too_small`、`imdecode_failed`。

### 4.6 Backpressure

Server 同一個 session 一次只處理一個 frame。如果 client 送太快、舊 frame 還沒處理完就送新的：

- Server **不會把新 frame 排隊**
- 直接回一個 `au_result` 但 `queue_depth: 1`、`face_found: false`、`au` 是空字典
- Client 應該停止送、等下一個 `au_result` 回來才送下一張

正確 client 寫法（單 in-flight）：

```javascript
let inFlight = false;
function sendFrame(jpegBytes) {
  if (inFlight) return;            // 上一張還沒回，跳過
  inFlight = true;
  ws.send(JSON.stringify({type:"frame", ...}));
}
ws.onmessage = (ev) => {
  const msg = JSON.parse(ev.data);
  if (msg.type === "au_result") inFlight = false;
};
```

### 4.7 連線斷開

正常斷開：client `ws.close()` → server `WebSocketDisconnect` → cleanup。

異常斷開：server crash / cloudflared 重新整理 → client `ws.onclose` 觸發 → 建議自動重連（exponential backoff）。

---

## 5. 完整 Schema 參考

### 5.1 `FramePayload`（Client → Server）

| 欄位 | 型別 | 必填 | 說明 |
|---|---|---|---|
| `type` | string | ✓ | 必須是 `"frame"` |
| `session_id` | string | ✓ | 從 session_start 拿到的 ID |
| `frame_index` | int | ✓ | client 自己編號（會原樣回傳） |
| `client_ts` | int | ✓ | epoch ms |
| `width` | int | ✓ | 圖片寬 |
| `height` | int | ✓ | 圖片高 |
| `image_b64` | string | ✓ | base64-encoded JPEG（無 data: 前綴） |

### 5.2 `AuResult`（Server → Client）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `type` | string | `"au_result"` |
| `session_id` | string | server 給的 session ID |
| `frame_index` | int | 對應 request 的編號 |
| `server_ts` | int | epoch ms |
| `device` | string | `"cpu"`（OF2 永遠 cpu） |
| `latency_ms` | float | 全鏈路推論時間（OF2 + HSEmotion + TCN 合計，約 40–55ms） |
| `queue_depth` | int | 0=正常、1=backpressure drop |
| `face_found` | bool | 是否偵測到臉 |
| `emotion` | string \| null | AffectNet 8-class 之一；face_found=false 時 null |
| `emotion_conf` | float \| null | argmax 的機率（0–1）；對應 `emotion_scores[emotion]` |
| `emotion_scores` | dict[str, float] \| null | **超集擴充**：全 8 類機率，sum≈1.0 |
| `au` | dict[str, float\|null] | 17 個 AU intensity 0–5 |
| `pain_prob` | float \| null | TCN 單幀疼痛機率 0–1；暖機未完成或無臉時 null |
| `pain_prob_smoothed` | float \| null | 滑動平均（最近 8 幀）後機率；前端建議顯示此值 |
| `pain_flag` | bool | 遲滯判定後的痛/不痛狀態（進入 ≥0.55、離開 <0.40） |
| `pain_ready` | bool | rolling window 是否累積 ≥20 幀（暖機完成） |
| `pain_frames` | int | 目前視窗幀數（上限 138） |

### 5.3 `ErrorFrame`（Server → Client，偶發）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `type` | string | `"error"` |
| `session_id` | string | |
| `frame_index` | int | -1 if not known |
| `server_ts` | int | |
| `message` | string | 錯誤敘述 |

### 5.4 `HealthResponse` / `ConfigResponse`

見 §2.1 / §2.2。

### 5.5 `BaselineResponse` / `CalibrationRequest`

見 §3。

---

## 6. AU 對照表

OpenFace 2.2 輸出的 17 個 AU intensity（在 contract 命名後）：

| Key | OpenFace | FACS 名稱 | 中文 | PSPI 用 |
|---|---|---|---|---|
| `au1`  | AU01 | Inner Brow Raiser    | 內眉上抬   | – |
| `au2`  | AU02 | Outer Brow Raiser    | 外眉上抬   | – |
| `au4`  | AU04 | Brow Lowerer         | 皺眉       | ✓ |
| `au5`  | AU05 | Upper Lid Raiser     | 上瞼上抬   | – |
| `au6`  | AU06 | Cheek Raiser         | 提頰       | ✓ (與 au7 取 max) |
| `au7`  | AU07 | Lid Tightener        | 緊眼       | ✓ (與 au6 取 max) |
| `au9`  | AU09 | Nose Wrinkler        | 皺鼻       | ✓ (與 au10 取 max) |
| `au10` | AU10 | Upper Lip Raiser     | 上唇上抬   | ✓ (與 au9 取 max) |
| `au12` | AU12 | Lip Corner Puller    | 微笑       | – |
| `au14` | AU14 | Dimpler              | 嘴角酒窩   | – |
| `au15` | AU15 | Lip Corner Depressor | 嘴角下垂   | – |
| `au17` | AU17 | Chin Raiser          | 提下巴     | – |
| `au20` | AU20 | Lip Stretcher        | 嘴角拉伸   | – |
| `au23` | AU23 | Lip Tightener        | 抿唇       | – |
| `au25` | AU25 | Lips Part            | 開唇       | – |
| `au26` | AU26 | Jaw Drop             | 落顎       | – |
| `au43` | **AU45** Blink | (Eyes Closed proxy) | 閉眼 | ✓ |

**PSPI 計算**：`PSPI = au4 + max(au6, au7) + max(au9, au10) + au43`，範圍 0–15。

**為什麼 au43 接的是 OpenFace 的 AU45**：OpenFace 2.2 沒有 AU43 (Eyes Closed) 的直接輸出；學界慣例用 AU45 (Blink) 強度當 proxy。如果需要更嚴謹的「真實閉眼時長」，可以在 client 端對 au43 做時間積分。

---

## 7. 範例

### 7.1 Python WebSocket client（最小範例）

```python
import asyncio, base64, json, time, websockets, cv2

async def stream():
    async with websockets.connect("wss://pain.paindetectlab.com/ws/au") as ws:
        # 1. session_start
        session = json.loads(await ws.recv())
        sid = session["session_id"]
        print(f"connected, session={sid}, labels={session['au_labels']}")

        # 2. 從 webcam 連續送
        cap = cv2.VideoCapture(0)
        for i in range(100):
            ok, frame = cap.read()
            if not ok: break
            _, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
            await ws.send(json.dumps({
                "type": "frame",
                "session_id": sid,
                "frame_index": i,
                "client_ts": int(time.time() * 1000),
                "width": frame.shape[1], "height": frame.shape[0],
                "image_b64": base64.b64encode(jpeg.tobytes()).decode("ascii"),
            }))
            result = json.loads(await ws.recv())
            print(f"frame {i}: PSPI={pspi(result['au']):.2f}")
        cap.release()

def pspi(au):
    g = lambda k: max(0, au.get(k) or 0)
    return g("au4") + max(g("au6"), g("au7")) + max(g("au9"), g("au10")) + g("au43")

asyncio.run(stream())
```

### 7.2 完整工作流範例：校準 → 串流

```python
import httpx, asyncio, websockets, json, base64, time, cv2

BASE = "https://pain.paindetectlab.com"

# Step 1: 開啟校準
async def calibrate_and_stream():
    async with httpx.AsyncClient() as h:
        await h.post(f"{BASE}/api/baseline/start",
                     json={"sample_count": 30})

    # Step 2: 連 WebSocket 餵 frame 觸發採集
    async with websockets.connect(f"{BASE.replace('https','wss')}/ws/au") as ws:
        sid = json.loads(await ws.recv())["session_id"]
        cap = cv2.VideoCapture(0)

        print("請維持中性表情 5 秒...")
        for i in range(60):
            ok, frame = cap.read()
            if not ok: continue
            _, jpeg = cv2.imencode(".jpg", frame)
            await ws.send(json.dumps({
                "type":"frame","session_id":sid,"frame_index":i,
                "client_ts":int(time.time()*1000),
                "width":frame.shape[1],"height":frame.shape[0],
                "image_b64":base64.b64encode(jpeg.tobytes()).decode("ascii"),
            }))
            await ws.recv()

        # Step 3: 檢查校準完成
        async with httpx.AsyncClient() as h:
            r = (await h.get(f"{BASE}/api/baseline")).json()
            assert r["active"], f"baseline not active: {r}"
            print(f"baseline locked: {r['values']}")

        # Step 4: 後續 frame 自動扣 baseline
        print("校準完成，從現在起 AU 是 delta...")

asyncio.run(calibrate_and_stream())
```

### 7.3 純 curl 範例（測試 HTTP 端點）

```powershell
# 健康檢查
curl https://pain.paindetectlab.com/api/health

# 設定查詢
curl https://pain.paindetectlab.com/api/config

# 開始校準
curl -X POST https://pain.paindetectlab.com/api/baseline/start `
  -H "Content-Type: application/json" `
  -d '{"sample_count": 30}'

# 查 baseline 狀態
curl https://pain.paindetectlab.com/api/baseline

# 清除 baseline
curl -X DELETE https://pain.paindetectlab.com/api/baseline
```

---

## 8. 對照 OpenFace 3 LiteWeb 的差異

| 項目 | OF3 LiteWeb | OF2 LiteWeb（本服務） |
|---|---|---|
| 同 base URL / port | ✓ | ✓ |
| HTTP `/api/*` endpoints | ✓ | ✓（加 `/api/baseline*`） |
| WebSocket `/ws/au` | ✓ | ✓ |
| Schema 欄位 | – | 相同 |
| `device` | `"cuda"` / `"cpu"` | 永遠 `"cpu"` |
| `gpu_name` | "NVIDIA GPU" / null | 永遠 `null` |
| AU 數量 | 8 | **17** |
| `emotion` | 有（8-class） | **有（8-class，HSEmotion）** |
| `emotion_conf` | 有 | **有** |
| `emotion_scores` | **沒有** | **有**（OF2 超集擴充） |
| 推論延遲 | 22 ms (GPU) | **~44 ms (CPU, OF2+HSEmotion)** |
| Baseline 校準 | 沒有 | **本服務獨有** |

切換是用 `switch-to-of2.ps1 -Tunnel` / `switch-to-of3.ps1 -Tunnel`，公開域名不變。

---

## 9. 互動式文件入口

| 工具 | URL |
|---|---|
| **Swagger UI**（按按鈕可呼叫） | `https://pain.paindetectlab.com/docs` |
| **ReDoc**（適合給人看） | `https://pain.paindetectlab.com/redoc` |
| **OpenAPI JSON**（給 Postman 匯入） | `https://pain.paindetectlab.com/openapi.json` |

注意：互動式文件**只含 HTTP endpoint**，WebSocket 部分需要參考本文件第 4 節。

---

## 10. 相關文件

- [`規劃報告.md`](規劃報告.md) — OF2 server 架構與部署計畫（同資料夾）
- [`CLAUDE.md`](CLAUDE.md) — 開發歷程記錄（給 AI 助理，同資料夾）
- [`OpenFace2Server.cpp`](OpenFace2Server.cpp) — C++ ZMQ server 原始碼（同資料夾）
- [PSPI 上層研究](../../PM/規劃文件/OpenFace2.2_即時串流加速方案總研究.md)
- FastAPI wrapper 程式碼（位於 `web/backend/`，同資料夾內）：
  - [`schemas.py`](web/backend/schemas.py) — Pydantic 模型定義
  - [`app.py`](web/backend/app.py) — FastAPI 路由
  - [`inference_service.py`](web/backend/inference_service.py) — ZMQ client + baseline 邏輯
  - [`websocket_server.py`](web/backend/websocket_server.py) — WS 處理
  - [`au_translation.py`](web/backend/au_translation.py) — AU 鍵名翻譯
- 啟動腳本：[`switch-to-of2.ps1`](switch-to-of2.ps1) / [`switch-to-of3.ps1`](switch-to-of3.ps1)

---

## 11. 一鍵錄製（落地資料收集）

落地部署時，醫護人員按「一鍵錄製」收集真實資料供後續訓練。後端會把**按下前
約 60 秒（pre-roll）到按下停止**之間的影像存成 mp4 + metadata 進 SQLite。
單段上限 **5 分鐘**（超過自動停止）。

### 設計重點
- **Pre-roll**：server 平常就一直緩存最近 60 秒的幀；按錄製時把這段倒出來當開頭。
- **只存影片**：mp4（cv2 VideoWriter, mp4v）。不另存每幀 CSV；但 DB 記少量聚合
  metadata（平均疼痛機率、有臉比例）。
- **標籤**：`event_type` 由前端選單帶入（預設 `pain`，可選 8 基礎情緒）。
- **per-session**：錄製狀態綁 WS session；未帶 `session_id` 時自動解析為當前 session。

### 11.1 `POST /api/record/start`

```jsonc
{
  "session_id": "abc12345",   // 選填；未帶則自動綁當前 WS session
  "event_type": "pain",       // 選填；前端選單值，預設 pain
  "notes": "..."              // 選填
}
```

`event_type` 可用值：`pain`（預設）、`anger`、`contempt`、`disgust`、`fear`、
`happy`、`neutral`、`sad`、`surprise`。（不在清單也照收，只記 log。）

回應：
```jsonc
{
  "recording": true,
  "recording_uid": "rec_xxxxxxxxxxxx",
  "event_type": "pain",
  "button_pressed_at": "2026-06-04T11:00:20.6+08:00",
  "preroll_start_at":  "2026-06-04T10:59:20.6+08:00"   // 約往前 60 秒
}
```

### 11.2 `POST /api/record/stop`

```jsonc
{ "session_id": "abc12345" }   // 選填；自動解析
```
回應（停止後即完成 mp4 編碼 + 寫 DB）：
```jsonc
{
  "recording": false,
  "recording_uid": "rec_xxxxxxxxxxxx",
  "event_type": "pain",
  "stopped_at": "...",
  "duration_sec": 65.2,
  "frame_count": 980,
  "video_path": "recordings/2026-06-04/rec_xxxxxxxxxxxx.mp4"
}
```

> 滿 5 分鐘會由後端自動停止（`stop_reason='max_duration'`）；錄製中 WS 斷線
> 也會自動收尾存檔（`stop_reason='disconnect'`）。前端不按停止也不會遺失。

### 11.3 `GET /api/record/status?session_id=...`

```jsonc
{
  "recording": true,
  "recording_uid": "rec_xxxxxxxxxxxx",
  "event_type": "pain",
  "elapsed_sec": 42.3,
  "frame_count": 640,
  "max_seconds": 300
}
```
（未在錄製時：`{"recording": false}`）

### 11.4 `GET /api/recordings?limit=100&offset=0&event_type=pain`

列出錄影（最新在前）：
```jsonc
{
  "count": 123,
  "recordings": [
    {
      "recording_uid": "rec_...", "event_type": "pain",
      "button_pressed_at": "...", "duration_sec": 65.2,
      "frame_count": 980, "fps": 15.0, "width": 640, "height": 480,
      "pain_score_hint": 0.71, "face_found_ratio": 0.93,
      "baseline_active": 1, "stop_reason": "manual",
      "video_path": "recordings/2026-06-04/rec_....mp4", "notes": null
    }
  ]
}
```

### 11.5 `GET /api/recordings/{recording_uid}`

單筆完整 metadata（欄位同上；找不到回 404 `{"error":"not_found"}`）。

### 11.6 `GET /api/recordings/{recording_uid}/video`

串流（或下載）該筆錄影的 mp4，供前端 `<video>` 預覽。

- **編碼為 H.264 + yuv420p + faststart** → Chrome / Firefox / Safari 的 `<video>` 可直接
  播放、可拖曳、邊載邊播。（早期版本用 cv2 `mp4v`＝MPEG-4 Part 2，瀏覽器不支援、預覽全黑；
  已於 2026-06 改用 ffmpeg libx264。若部署機沒有 ffmpeg，會退回 mp4v 並在 server log 印
  WARNING/NOTE，該檔屆時無法在瀏覽器預覽，只能下載。）
- `Content-Type: video/mp4`、`Content-Disposition: ... filename="{uid}.mp4"`
- **支援 HTTP Range**（`Accept-Ranges: bytes`）：瀏覽器可拖曳進度條、邊下載邊播；
  帶 `Range: bytes=0-1023` 回 `206 Partial Content` + `Content-Range`。
- 路徑安全：後端用 `_safe_video_path()` 把 DB 內的相對路徑解析成絕對路徑後，
  確認仍落在 `output/recordings/` 之下才回傳（防 path traversal）。

| 狀況 | HTTP | body |
|---|---|---|
| 正常 | 200（或 Range 時 206） | mp4 bytes |
| 查無此筆 | 404 | `{"error":"not_found"}` |
| 路徑越界 | 400 | `{"error":"invalid_path"}` |
| DB 有紀錄但檔案不見 | 404 | `{"error":"file_missing"}` |

前端用法：`<video controls src="/api/recordings/{uid}/video" />` 即可。

### 11.7 `DELETE /api/recordings/{recording_uid}`

刪除一筆錄影：先刪 DB 紀錄，再刪實體 mp4 檔。

回傳：
```json
{ "ok": true, "recording_uid": "rec_xxx",
  "db_deleted": true, "file_deleted": true }
```

- 查無此筆 → 404 `{"error":"not_found"}`。
- DB 一定先刪（`db_deleted: true`）；若實體檔刪除失敗（已不存在／被佔用），
  仍回 `ok: true` 但 `file_deleted: false`，並帶 `warn` 說明 → 不會出現
  「清單已消失但檔案殘留卻無從刪起」的孤兒檔。
- 同樣套用 `_safe_video_path()` 邊界檢查，只會刪 `output/recordings/` 內的檔。

> ⚠️ 不可復原：刪除後該段影片即永久消失（無資源回收桶）。前端已用
> `window.confirm` 二次確認。

### 11.8 前端按鈕對接建議

```
使用流程：
  WS 已連線串流中
    → 醫護從選單選標籤（預設 pain）
    → 按「錄製」 → POST /api/record/start { event_type }
    → （可選）輪詢 GET /api/record/status 顯示計時
    → 按「停止」 → POST /api/record/stop
    → 完成（也可不按，滿 5 分自動停）

錄製管理（前端「錄影管理」面板）：
    GET /api/recordings              → 列表（時間 / 標籤 / 長度 / 疼痛均值）
    → 點「預覽」 → <video src=/api/recordings/{uid}/video>（可拖曳）
    → 點「刪除」 → window.confirm → DELETE /api/recordings/{uid} → 重新整理
```

### 11.9 儲存位置

```
web/output/recordings.db                         ← SQLite metadata
web/output/recordings/YYYY-MM-DD/rec_<uid>.mp4   ← 影片
```

> 隱私：影像為病患臉部敏感資料，同意流程由機構負責（目前 schema 未含 consent
> 欄位，依使用者決策先不做）。存取權限請在部署環境控管。


---

## 12. 多鏡頭監控 API（Phase A–C）

把系統從「鏡頭＝顯示同一裝置」升級為 **hub / pub-sub**：床邊手機（publisher）送影像 → server 推論 → 護理站 web（subscriber）顯示，支援多床。**護理站前端 UI 不在本後端範圍**，以下為手機 / 前端要接的契約。`/ws/au`（既有）行為完全不變、向後相容（手機改接 `/ws/camera` 後才會進監控牆）。

### 12.1 認證（單一共用密碼）

密碼由環境變數 `PAIN_APP_PASSWORD` 設定（本機放在 gitignore 的 `web/scripts/secret.local.ps1`，不進 repo）。

| Method | Route | 說明 |
|---|---|---|
| POST | `/api/auth/device/enroll` | 手機一次性註冊：body `{password, camera_id, label?}` → `{device_token}`（長期、可撤銷） |
| POST | `/api/auth/login` | 護理站登入：body `{password}` → 設 httpOnly cookie `painsid`（sliding idle timeout + SQLite 持久化） |
| POST | `/api/auth/logout` | 登出（清 cookie + DB） |
| GET | `/api/auth/session` | `{authenticated: bool}` |
| GET | `/api/auth/devices` | 已註冊裝置清單（需登入） |
| POST | `/api/auth/devices/{camera_id}/revoke` | 撤銷某床的 device token（需登入） |

錯密碼/未授權回 401；連續失敗鎖定回 429。

### 12.2 手機鏡頭（publisher）

**`WSS /ws/camera/{camera_id}?token=<device_token>&label=<顯示名>`**

- 連上回 `session_start`（含 `camera_id`）。
- 之後送 frame：與 `/ws/au` 相同的 `FramePayload`（`type:"frame"`、`frame_index`、`client_ts`、`width`、`height`、`image_b64`）。
- server 回 `AuResult`（手機可忽略）。token 必須對應該 `camera_id`，否則拒絕（close 1008）。
- 同時上線鏡頭上限 = `OF2_POOL_SIZE`；超過時拒絕（close 1013）。

### 12.3 護理站（subscriber）

**`WSS /ws/monitor`**（需帶 §12.1 的 `painsid` cookie；驗證失敗 close 1008）

- 連上先收完整 roster（只含在線鏡頭、presence-based、無離線佔位）：
  ```jsonc
  { "type":"roster", "cameras":[
      { "camera_id":"bed-12A","label":"12A床","status":"online",
        "pain_flag":false,"pain_prob_smoothed":0.1,"face_found_ratio":0.9,"baseline_active":false } ] }
  ```
- 送訂閱：`{ "type":"subscribe", "camera_ids":["bed-12A"] | "all", "mode":"focus" }`
- 之後即時收到：
  - roster delta：`{"type":"camera_online","camera":{...}}`、`{"type":"camera_offline","camera_id":"bed-12A"}`、`{"type":"camera_state","camera_id":"...","pain_flag":true,"pain_prob_smoothed":0.6}`（grid 即時加/移格與燈號）
  - focus 影像：`{"type":"monitor_frame","camera_id":"...","frame_index":N,"server_ts":...,"image_b64":"...","result":{ face_found, au{}, emotion, pain_prob, pain_prob_smoothed, pain_flag, ... }}`

### 12.4 鏡頭清單 / 縮圖（grid 用，皆需登入）

| Method | Route | 說明 |
|---|---|---|
| GET | `/api/cameras` | 在線鏡頭清單（每筆同 roster；presence-based） |
| GET | `/api/cameras/{camera_id}` | 單台詳情 |
| GET | `/api/cameras/{camera_id}/snapshot.jpg?w=320` | 最新一幀（可選縮寬；grid `<img>` 低頻輪詢退路） |

### 12.5 錄製 / 校準用 camera_id 定位

`/api/record/*` 與 `/api/baseline/*` 的 body / query 可帶 `camera_id`（優先於 `session_id`），對「指定床」操作。當 `CONTROL_REQUIRE_SESSION=1` 時，這些端點與 `/api/recordings/*` 需登入。

### 12.6 相關環境變數

| 變數 | 預設 | 說明 |
|---|---|---|
| `PAIN_APP_PASSWORD` | `painlab-dev` | 共用密碼（放 `secret.local.ps1`） |
| `OF2_POOL_MANAGED` | `1` | 1 = 每鏡頭專屬 worker 池；0 = 舊單引擎 |
| `OF2_POOL_SIZE` | `4` | 同時最多鏡頭數（pool worker 數） |
| `OF2_POOL_BASE_PORT` | `5570` | pool worker 的 ZMQ 起始 port |
| `CONTROL_REQUIRE_SESSION` | `0` | 1 = record/baseline/recordings 需登入 |
| `SESSION_COOKIE_SECURE` | `0` | HTTPS 上線設 1 |

> 設計與分階段細節見 `PM/規劃文件/多鏡頭監控_後端規劃.md` 與 `CLAUDE.md`（2026-06-28 entry）。
