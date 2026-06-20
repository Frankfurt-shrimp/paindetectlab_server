/**
 * app.js
 * ------
 * Main application logic for the OpenFace3LiteWeb AU streaming client.
 *
 * Flow:
 *   1. Load server config via /api/config
 *   2. Request camera via getUserMedia()
 *   3. Init MediaPipe face landmarker
 *   4. Open WSS connection to /ws/au
 *   5. Loop: draw video → detect landmarks → (at AU interval) send frame
 *   6. Receive AU results → update dashboard
 */

import { MediaPipeClient } from "./mediapipe_client.js";

// ─────────────────────────────────────────────────────────────────────────────
// DOM helpers
// ─────────────────────────────────────────────────────────────────────────────

const $ = (id) => document.getElementById(id);

// ─────────────────────────────────────────────────────────────────────────────
// State
// ─────────────────────────────────────────────────────────────────────────────

const state = {
  serverConfig: null,
  sessionId: null,
  frameIndex: 0,
  auHz: 1.0,
  jpegQuality: 0.65,
  captureWidth: 640,
  captureHeight: 480,
  showLandmarks: true,
  showDebug: false,

  cameraReady: false,
  wsReady: false,
  mpReady: false,
  modelLoaded: false,

  inFlight: false,           // single-in-flight backpressure
  lastAuSendTime: 0,
  reconnectAttempts: 0,
  maxReconnectAttempts: 20,
  reconnectDelay: 2000,

  lastAuResult: null,
  auUpdateCount: 0,
  droppedFrames: 0,
  latencyHistory: [],        // last 30 samples

  stream: null,
  ws: null,
  animId: null,
};

const mpClient = new MediaPipeClient();
let lastMpLandmarks = [];

// ─────────────────────────────────────────────────────────────────────────────
// Startup
// ─────────────────────────────────────────────────────────────────────────────

async function main() {
  setStatus("camera", "loading", "初始化中…");
  setStatus("ws", "loading", "等待…");
  setStatus("mp", "loading", "載入中…");
  setStatus("model", "loading", "等待…");

  try {
    await loadServerConfig();
  } catch (e) {
    logEvent("error", `無法取得 server config: ${e.message}`);
  }

  setupSettingsPanel();

  await startCamera();
  initMediaPipe();   // non-blocking
  connectWebSocket();
  startRenderLoop();
}

// ─────────────────────────────────────────────────────────────────────────────
// Server config
// ─────────────────────────────────────────────────────────────────────────────

async function loadServerConfig() {
  const res = await fetch("/api/config");
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  state.serverConfig = await res.json();
  state.auHz = state.serverConfig.default_au_hz ?? 1.0;
  state.jpegQuality = (state.serverConfig.default_jpeg_quality ?? 65) / 100;
  state.captureWidth = state.serverConfig.default_width ?? 640;
  state.captureHeight = state.serverConfig.default_height ?? 480;
  buildAuDashboard(state.serverConfig.au_labels ?? []);
}

// ─────────────────────────────────────────────────────────────────────────────
// Camera
// ─────────────────────────────────────────────────────────────────────────────

async function startCamera(deviceId = null) {
  try {
    if (state.stream) {
      state.stream.getTracks().forEach((t) => t.stop());
    }

    const constraints = {
      video: {
        width: { ideal: state.captureWidth },
        height: { ideal: state.captureHeight },
        frameRate: { ideal: 30 },
        ...(deviceId ? { deviceId: { exact: deviceId } } : {}),
      },
      audio: false,
    };

    state.stream = await navigator.mediaDevices.getUserMedia(constraints);
    const video = $("video-preview");
    video.srcObject = state.stream;
    await video.play();
    state.cameraReady = true;
    setStatus("camera", "ok", "鏡頭已連接");
    logEvent("info", "鏡頭取得成功");
    populateCameraSelector();
  } catch (e) {
    state.cameraReady = false;
    setStatus("camera", "error", `鏡頭錯誤: ${e.message}`);
    logEvent("error", `鏡頭錯誤: ${e.message}`);
  }
}

async function populateCameraSelector() {
  try {
    const devices = await navigator.mediaDevices.enumerateDevices();
    const cameras = devices.filter((d) => d.kind === "videoinput");
    const sel = $("camera-select");
    sel.innerHTML = "";
    cameras.forEach((cam, i) => {
      const opt = document.createElement("option");
      opt.value = cam.deviceId;
      opt.text = cam.label || `Camera ${i + 1}`;
      sel.appendChild(opt);
    });
  } catch {}
}

// ─────────────────────────────────────────────────────────────────────────────
// MediaPipe
// ─────────────────────────────────────────────────────────────────────────────

async function initMediaPipe() {
  setStatus("mp", "loading", "下載 MediaPipe 模型…");
  try {
    await mpClient.init();
    state.mpReady = true;
    setStatus("mp", "ok", "MediaPipe 就緒");
    logEvent("info", "MediaPipe FaceLandmarker 初始化完成");
  } catch (e) {
    state.mpReady = false;
    setStatus("mp", "error", `MediaPipe 失敗: ${e.message}`);
    logEvent("error", `MediaPipe 失敗: ${e.message}`);
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// WebSocket
// ─────────────────────────────────────────────────────────────────────────────

function connectWebSocket() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const url = `${proto}://${location.host}/ws/au`;

  setStatus("ws", "loading", "連線中…");
  logEvent("info", `WebSocket 連線至 ${url}`);

  const ws = new WebSocket(url);
  state.ws = ws;

  ws.onopen = () => {
    state.wsReady = true;
    state.reconnectAttempts = 0;
    setStatus("ws", "ok", "WebSocket 已連線");
    logEvent("info", "WebSocket 連線成功");
  };

  ws.onmessage = (ev) => {
    try {
      handleServerMessage(JSON.parse(ev.data));
    } catch {}
  };

  ws.onerror = (e) => {
    logEvent("error", "WebSocket 錯誤");
  };

  ws.onclose = () => {
    state.wsReady = false;
    state.inFlight = false;
    setStatus("ws", "error", "已斷線");
    logEvent("warn", "WebSocket 斷線，將重連…");
    scheduleReconnect();
  };
}

function scheduleReconnect() {
  if (state.reconnectAttempts >= state.maxReconnectAttempts) {
    logEvent("error", "已達重連上限，停止重連。");
    return;
  }
  state.reconnectAttempts++;
  const delay = Math.min(state.reconnectDelay * state.reconnectAttempts, 30000);
  logEvent("info", `第 ${state.reconnectAttempts} 次重連，${delay / 1000}s 後重試…`);
  setTimeout(connectWebSocket, delay);
}

function handleServerMessage(msg) {
  switch (msg.type) {
    case "session_start":
      state.sessionId = msg.session_id;
      state.modelLoaded = true;
      $("session-id").textContent = msg.session_id;
      $("device-name").textContent = `${msg.device}${msg.gpu_name ? " / " + msg.gpu_name : ""}`;
      setStatus("model", "ok", `模型就緒 (${msg.device})`);
      logEvent("info", `Session: ${msg.session_id}  device=${msg.device}`);
      break;

    case "au_result":
      state.inFlight = false;
      state.lastAuResult = msg;
      state.auUpdateCount++;
      updateAuDashboard(msg);
      updateEmotionPanel(msg);
      updateLatency(msg.latency_ms);
      $("last-update").textContent = new Date().toLocaleTimeString();
      $("au-update-count").textContent = state.auUpdateCount;
      $("dropped-count").textContent = state.droppedFrames;
      break;

    case "error":
      state.inFlight = false;
      logEvent("error", `Server error: ${msg.message}`);
      break;
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// Render loop
// ─────────────────────────────────────────────────────────────────────────────

function startRenderLoop() {
  const video = $("video-preview");
  const canvas = $("overlay-canvas");
  const ctx = canvas.getContext("2d");
  const captureCanvas = document.createElement("canvas");
  captureCanvas.width = state.captureWidth;
  captureCanvas.height = state.captureHeight;
  const captureCtx = captureCanvas.getContext("2d");

  function renderFrame(now) {
    state.animId = requestAnimationFrame(renderFrame);

    if (!state.cameraReady || video.readyState < 2) return;

    // Sync canvas size to video display size
    if (canvas.width !== video.videoWidth || canvas.height !== video.videoHeight) {
      canvas.width = video.videoWidth || state.captureWidth;
      canvas.height = video.videoHeight || state.captureHeight;
    }

    ctx.clearRect(0, 0, canvas.width, canvas.height);

    // MediaPipe landmarks
    if (state.mpReady && state.showLandmarks) {
      const ts = performance.now();
      lastMpLandmarks = mpClient.detect(video, ts);
      mpClient.drawLandmarks(ctx, lastMpLandmarks, canvas.width, canvas.height);
    }

    // Draw face box from last AU result
    if (state.lastAuResult && state.lastAuResult.face_found) {
      // Server doesn't return bbox in v1, so skip
    }

    // AU sampling
    const auIntervalMs = 1000 / state.auHz;
    if (
      state.wsReady &&
      state.sessionId &&
      !state.inFlight &&
      now - state.lastAuSendTime >= auIntervalMs
    ) {
      state.lastAuSendTime = now;
      sendFrame(video, captureCanvas, captureCtx);
    }
  }

  requestAnimationFrame(renderFrame);
}

// ─────────────────────────────────────────────────────────────────────────────
// Frame capture & send
// ─────────────────────────────────────────────────────────────────────────────

function sendFrame(video, captureCanvas, captureCtx) {
  captureCtx.drawImage(video, 0, 0, captureCanvas.width, captureCanvas.height);

  captureCanvas.toBlob(
    (blob) => {
      if (!blob) return;
      const reader = new FileReader();
      reader.onloadend = () => {
        const b64 = reader.result.split(",")[1];
        if (!state.wsReady || state.ws.readyState !== WebSocket.OPEN) return;

        const payload = {
          type: "frame",
          session_id: state.sessionId,
          frame_index: state.frameIndex++,
          client_ts: Date.now(),
          width: captureCanvas.width,
          height: captureCanvas.height,
          image_b64: b64,
        };

        state.inFlight = true;
        state.ws.send(JSON.stringify(payload));
      };
      reader.readAsDataURL(blob);
    },
    "image/jpeg",
    state.jpegQuality
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// AU Dashboard
// ─────────────────────────────────────────────────────────────────────────────

function buildAuDashboard(auLabels) {
  const container = $("au-bars");
  container.innerHTML = "";
  for (const label of auLabels) {
    const row = document.createElement("div");
    row.className = "au-row";
    row.innerHTML = `
      <span class="au-label">${label}</span>
      <div class="au-bar-bg">
        <div class="au-bar-fill" id="bar-${label}"></div>
      </div>
      <span class="au-value" id="val-${label}">—</span>`;
    container.appendChild(row);
  }
}

function updateAuDashboard(result) {
  const au = result.au || {};
  for (const [label, value] of Object.entries(au)) {
    const bar = $(`bar-${label}`);
    const val = $(`val-${label}`);
    if (!bar || !val) continue;
    if (value === null || value === undefined) {
      bar.style.width = "0%";
      val.textContent = "—";
      continue;
    }
    // AU values roughly 0–5; clamp to [0, 5]
    const pct = Math.min(Math.max(value / 5, 0), 1) * 100;
    bar.style.width = pct + "%";
    bar.style.backgroundColor = value > 2 ? "#ef4444" : value > 1 ? "#f97316" : "#22c55e";
    val.textContent = value.toFixed(2);
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// Emotion panel
// ─────────────────────────────────────────────────────────────────────────────

const EMOTION_EMOJI = {
  neutral: "😐",
  happy: "😊",
  sad: "😢",
  surprise: "😮",
  fear: "😨",
  disgust: "🤢",
  anger: "😠",
  contempt: "😒",
};

function updateEmotionPanel(result) {
  const label = result.face_found ? (result.emotion ?? "—") : "（無臉）";
  const conf = result.emotion_conf;
  const emoji = EMOTION_EMOJI[label] ?? "";
  $("emotion-label").textContent = `${emoji}  ${label}`;
  $("emotion-conf").textContent = conf != null ? `${(conf * 100).toFixed(1)} %` : "—";
  $("face-found-badge").textContent = result.face_found ? "✅ 偵測到人臉" : "❌ 未偵測到人臉";
  $("face-found-badge").className = result.face_found ? "badge ok" : "badge error";
}

// ─────────────────────────────────────────────────────────────────────────────
// Latency
// ─────────────────────────────────────────────────────────────────────────────

function updateLatency(ms) {
  state.latencyHistory.push(ms);
  if (state.latencyHistory.length > 30) state.latencyHistory.shift();
  const avg = state.latencyHistory.reduce((a, b) => a + b, 0) / state.latencyHistory.length;
  $("latency-current").textContent = `${ms.toFixed(1)} ms`;
  $("latency-avg").textContent = `${avg.toFixed(1)} ms`;
}

// ─────────────────────────────────────────────────────────────────────────────
// Settings panel
// ─────────────────────────────────────────────────────────────────────────────

function setupSettingsPanel() {
  $("au-hz-slider").addEventListener("input", (e) => {
    state.auHz = parseFloat(e.target.value);
    $("au-hz-value").textContent = state.auHz.toFixed(1);
  });

  $("jpeg-quality-slider").addEventListener("input", (e) => {
    state.jpegQuality = parseInt(e.target.value) / 100;
    $("jpeg-quality-value").textContent = e.target.value;
  });

  $("landmark-toggle").addEventListener("change", (e) => {
    state.showLandmarks = e.target.checked;
  });

  $("debug-toggle").addEventListener("change", (e) => {
    state.showDebug = e.target.checked;
    $("debug-panel").style.display = e.target.checked ? "block" : "none";
  });

  $("camera-select").addEventListener("change", (e) => {
    startCamera(e.target.value);
  });

  $("resolution-select").addEventListener("change", (e) => {
    const [w, h] = e.target.value.split("x").map(Number);
    state.captureWidth = w;
    state.captureHeight = h;
    const captureCanvas = document.createElement("canvas");
    captureCanvas.width = w;
    captureCanvas.height = h;
    startCamera($("camera-select").value || null);
  });
}

// ─────────────────────────────────────────────────────────────────────────────
// Status indicators
// ─────────────────────────────────────────────────────────────────────────────

function setStatus(key, level, text) {
  const el = $(`status-${key}`);
  if (!el) return;
  el.textContent = text;
  el.className = `status-badge ${level}`;
}

// ─────────────────────────────────────────────────────────────────────────────
// Event log
// ─────────────────────────────────────────────────────────────────────────────

function logEvent(level, msg) {
  const log = $("event-log");
  const ts = new Date().toLocaleTimeString();
  const line = document.createElement("div");
  line.className = `log-line ${level}`;
  line.textContent = `[${ts}] ${msg}`;
  log.prepend(line);
  // Keep only last 50 entries
  while (log.children.length > 50) log.removeChild(log.lastChild);
}

// ─────────────────────────────────────────────────────────────────────────────
// Boot
// ─────────────────────────────────────────────────────────────────────────────

window.addEventListener("DOMContentLoaded", main);
