# run_dev.ps1 — local dev server (HTTP, port 8765)
#
# What it does:
#   1. Kill any leftover OF2Server.exe / uvicorn process
#   2. Start OpenFace2Server.exe (ZMQ daemon on tcp://127.0.0.1:5555)
#   3. Wait for it to print "ready"
#   4. Start uvicorn FastAPI on port 8765 (same port as OF3 — they take turns)
#   5. On Ctrl+C, kill both
#
# Run from anywhere:
#   powershell -ExecutionPolicy Bypass -File `
#       "C:\Users\user\Desktop\專題\AFER\Openface2server\web\scripts\run_dev.ps1"

$ErrorActionPreference = "Continue"

# Layout: AFER/Openface2server/web/scripts/run_dev.ps1 (this file)
$ScriptDir   = Split-Path -Parent $MyInvocation.MyCommand.Path   # web/scripts
$WebRoot     = Split-Path -Parent $ScriptDir                     # web
$Of2sRoot    = Split-Path -Parent $WebRoot                       # Openface2server
$AferRoot    = Split-Path -Parent $Of2sRoot                      # AFER

$OF2Server   = Join-Path $Of2sRoot "build\OpenFace2Server.exe"
$OFBin       = Join-Path $AferRoot "OpenFace\bin\OpenFace_2.2.0_win_x64"
$VenvPython  = Join-Path $AferRoot "OpenFace3\.venv\Scripts\python.exe"

$ZmqAddr     = "tcp://127.0.0.1:5555"
$Port        = 8765

# ── Sanity checks ─────────────────────────────────────────────────────────
foreach ($p in @($OF2Server, $OFBin, $VenvPython, $WebRoot)) {
    if (-not (Test-Path $p)) {
        Write-Host "[FATAL] missing: $p" -ForegroundColor Red
        exit 1
    }
}
$VenvPython = (Resolve-Path $VenvPython).Path

# Load local secrets (PAIN_APP_PASSWORD etc.) -- gitignored, optional
$SecretFile = Join-Path $ScriptDir "secret.local.ps1"
if (Test-Path $SecretFile) { . $SecretFile; Write-Host "[run_dev] loaded secret.local.ps1" -ForegroundColor Gray }

# ── Kill stale processes (avoid port-bind conflicts) ──────────────────────
Write-Host "[run_dev] Stopping any existing OpenFace2Server / OF3 / uvicorn..." -ForegroundColor Cyan
Get-Process -Name "OpenFace2Server" -ErrorAction SilentlyContinue | Stop-Process -Force
# uvicorn often runs as python.exe; we kill any python process holding port 8765
$listenerPid = (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue).OwningProcess
if ($listenerPid) {
    Write-Host "[run_dev]   port $Port held by pid $listenerPid — killing" -ForegroundColor Yellow
    Stop-Process -Id $listenerPid -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Milliseconds 500

# ── 1. Start OpenFace2Server.exe ──────────────────────────────────────────
Write-Host "[run_dev] Starting OpenFace2Server.exe..." -ForegroundColor Cyan
$cppLog = Join-Path $WebRoot "openface2server.log"
$cppProc = Start-Process -FilePath $OF2Server `
    -ArgumentList @($OFBin, "--zmq", $ZmqAddr) `
    -RedirectStandardOutput $cppLog `
    -RedirectStandardError "$cppLog.err" `
    -PassThru `
    -NoNewWindow

Write-Host "[run_dev]   pid=$($cppProc.Id)  log=$cppLog" -ForegroundColor Gray

# Wait for "ready" (poll BOTH stdout + stderr logs for up to 30s — model load
# can take a while on cold filesystem cache; "ready" is printed to stderr).
$deadline = (Get-Date).AddSeconds(30)
$ready = $false
while ((Get-Date) -lt $deadline) {
    foreach ($f in @($cppLog, "$cppLog.err")) {
        if (Test-Path $f) {
            $log = Get-Content $f -Raw -ErrorAction SilentlyContinue
            if ($log -and $log.Contains("ready (send a JPEG")) {
                $ready = $true
                break
            }
        }
    }
    if ($ready) { break }
    Start-Sleep -Milliseconds 200
}
if (-not $ready) {
    Write-Host "[FATAL] OpenFace2Server didn't print 'ready' within 30s" -ForegroundColor Red
    Write-Host "[FATAL] last stdout:" -ForegroundColor Red
    if (Test-Path $cppLog) { Get-Content $cppLog -Tail 20 }
    Write-Host "[FATAL] last stderr:" -ForegroundColor Red
    if (Test-Path "$cppLog.err") { Get-Content "$cppLog.err" -Tail 20 }
    Stop-Process -Id $cppProc.Id -Force -ErrorAction SilentlyContinue
    exit 2
}
Write-Host "[run_dev]   OpenFace2Server is listening on $ZmqAddr" -ForegroundColor Green

# ── 2. Start uvicorn ──────────────────────────────────────────────────────
Write-Host "[run_dev] Starting uvicorn on http://0.0.0.0:$Port ..." -ForegroundColor Cyan
Write-Host "[run_dev]   web URL : http://localhost:$Port" -ForegroundColor Gray
Write-Host "[run_dev]   Ctrl+C to stop both" -ForegroundColor Gray

try {
    Push-Location $WebRoot
    & $VenvPython -m uvicorn backend.app:app `
        --host 0.0.0.0 `
        --port $Port `
        --log-level info
} finally {
    Pop-Location
    Write-Host ""
    Write-Host "[run_dev] uvicorn stopped, killing OpenFace2Server (pid $($cppProc.Id))..." -ForegroundColor Cyan
    Stop-Process -Id $cppProc.Id -Force -ErrorAction SilentlyContinue
    Write-Host "[run_dev] done." -ForegroundColor Green
}
