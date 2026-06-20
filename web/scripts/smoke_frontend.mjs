// 用 Chrome DevTools Protocol 載入頁面，攔截 console / 例外 / 載入失敗，
// 並回報 #root 是否有被 React 填入內容。Node 24 內建 fetch + WebSocket。
import { spawn } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const URL_TO_OPEN = process.argv[2] || "http://localhost:8765";
const VIDEO_UID = process.argv[3] || "";   // 選填：指定要驗的錄影 uid；省略則用最新一筆
const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const PORT = 9333;
const userDir = mkdtempSync(join(tmpdir(), "cdp-"));

const chrome = spawn(CHROME, [
  "--headless=new", "--disable-gpu", "--no-sandbox",
  `--remote-debugging-port=${PORT}`, `--user-data-dir=${userDir}`,
  "about:blank",
], { stdio: "ignore" });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function getWsUrl() {
  for (let i = 0; i < 40; i++) {
    try {
      const r = await fetch(`http://localhost:${PORT}/json`);
      const tabs = await r.json();
      const page = tabs.find((t) => t.type === "page");
      if (page?.webSocketDebuggerUrl) return page.webSocketDebuggerUrl;
    } catch {}
    await sleep(250);
  }
  throw new Error("DevTools endpoint not ready");
}

const logs = [];
let id = 0;
const pending = new Map();

function send(ws, method, params = {}) {
  return new Promise((res) => {
    const _id = ++id;
    pending.set(_id, res);
    ws.send(JSON.stringify({ id: _id, method, params }));
  });
}

const wsUrl = await getWsUrl();
const ws = new WebSocket(wsUrl);
await new Promise((r) => (ws.onopen = r));

ws.onmessage = (ev) => {
  const m = JSON.parse(ev.data);
  if (m.id && pending.has(m.id)) { pending.get(m.id)(m.result); pending.delete(m.id); return; }
  if (m.method === "Runtime.consoleAPICalled") {
    const txt = (m.params.args || []).map((a) => a.value ?? a.description ?? a.type).join(" ");
    logs.push(`[console.${m.params.type}] ${txt}`);
  }
  if (m.method === "Runtime.exceptionThrown") {
    const d = m.params.exceptionDetails;
    const desc = d.exception?.description || d.text;
    logs.push(`[EXCEPTION] ${desc}  @ ${d.url || ""}:${d.lineNumber}`);
  }
  if (m.method === "Log.entryAdded") {
    const e = m.params.entry;
    if (e.level === "error" || e.level === "warning")
      logs.push(`[network.${e.level}] ${e.text}  ${e.url || ""}`);
  }
};

await send(ws, "Runtime.enable");
await send(ws, "Log.enable");
await send(ws, "Page.enable");
await send(ws, "Page.navigate", { url: URL_TO_OPEN });
await sleep(7000); // 給 Babel 編譯 + React render 充足時間

const rootInfo = await send(ws, "Runtime.evaluate", {
  expression: `(() => {
     const r = document.getElementById('root');
     return JSON.stringify({
       rootChildren: r ? r.children.length : -1,
       rootHTMLlen: r ? r.innerHTML.length : -1,
       bodyText: (document.body.innerText||'').slice(0,200),
       hasReact: typeof React,
       hasBabel: typeof Babel,
     });
   })()`,
  returnByValue: true,
});

console.log("=== #root / globals ===");
console.log(rootInfo.result.value);
console.log("\n=== console / exceptions / network errors (" + logs.length + ") ===");
for (const l of logs) console.log(l);

// === 錄影預覽：真的能在 Chrome 的 <video> 播嗎？ ===
// 注入一個 <video> 指向 /api/recordings/<uid>/video，等 loadeddata / error。
// H.264 → 觸發 loadeddata、readyState>=2；舊 mpeg4 → error code 4（格式不支援）。
const videoProbe = await send(ws, "Runtime.evaluate", {
  awaitPromise: true,
  returnByValue: true,
  expression: `(async () => {
    let uid = ${JSON.stringify(VIDEO_UID)};
    if (!uid) {
      try {
        const lst = await (await fetch('/api/recordings?limit=1')).json();
        uid = lst.recordings && lst.recordings[0] && lst.recordings[0].recording_uid;
      } catch (e) {}
    }
    if (!uid) return JSON.stringify({ ok:false, err:'no_recording_to_test' });
    return await new Promise((resolve) => {
      const v = document.createElement('video');
      v.muted = true; v.preload = 'auto';
      const done = (o) => resolve(JSON.stringify({ uid, ...o }));
      v.addEventListener('loadeddata', () =>
        done({ ok:true, readyState:v.readyState, w:v.videoWidth, h:v.videoHeight }));
      v.addEventListener('error', () =>
        done({ ok:false, err: v.error ? ('MediaError code '+v.error.code) : 'unknown' }));
      setTimeout(() => done({ ok:false, err:'timeout', readyState:v.readyState }), 8000);
      v.src = '/api/recordings/' + uid + '/video';
      document.body.appendChild(v); v.load();
    });
  })()`,
});
console.log("\n=== <video> 預覽播放測試 ===");
console.log(videoProbe.result.value);

ws.close();
chrome.kill();
process.exit(0);
