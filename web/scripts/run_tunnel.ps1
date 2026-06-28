# run_tunnel.ps1 — OpenFace2 production-style start: OF2Server + FastAPI + cloudflared
#
# Same `pain.paindetectlab.com` tunnel as OF3 (single-tunnel model).
# OF2 binds the SAME port (8765) as OF3 — they take turns.
#
# Pre-req:
#   - cloudflared installed and `pain-tunnel` configured (see OF3's run_tunnel.ps1)
#   - OF3 backend NOT running (this script does NOT auto-kill OF3 — use
#     switch-to-of2.ps1 if you want a clean swap)
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File `
#       "C:\Users\user\Desktop\專題\AFER\Openface2server\web\scripts\run_tunnel.ps1"

$ErrorActionPreference = "Stop"

# Layout: AFER/Openface2server/web/scripts/run_tunnel.ps1 (this file)
$ScriptDir  = Split-Path -Parent $MyInvocation.MyCommand.Path    # web/scripts
$WebRoot    = Split-Path -Parent $ScriptDir                      # web
$Of2sRoot   = Split-Path -Parent $WebRoot                        # Openface2server
$AferRoot   = Split-Path -Parent $Of2sRoot                       # AFER

$OF2Server  = Join-Path $Of2sRoot "build\OpenFace2Server.exe"
$OFBin      = Join-Path $AferRoot "OpenFace\bin\OpenFace_2.2.0_win_x64"
$VenvPython = Join-Path $AferRoot "OpenFace3\.venv\Scripts\python.exe"

$ZmqAddr    = "tcp://127.0.0.1:5555"
$Port       = 8765
$TunnelName = "pain-tunnel"
$PublicUrl  = "https://pain.paindetectlab.com"

foreach ($p in @($OF2Server, $OFBin, $VenvPython, $WebRoot)) {
    if (-not (Test-Path $p)) { throw "missing: $p" }
}
$VenvPython = (Resolve-Path $VenvPython).Path

# Load local secrets (PAIN_APP_PASSWORD etc.) -- gitignored, optional
$SecretFile = Join-Path $ScriptDir "secret.local.ps1"
if (Test-Path $SecretFile) { . $SecretFile; Write-Host "[run_tunnel] loaded secret.local.ps1" }

$cloudflared = Get-Command cloudflared -ErrorAction SilentlyContinue
if (-not $cloudflared) {
    throw "cloudflared not found. winget install --id Cloudflare.cloudflared"
}

Write-Host "[run_tunnel] Web root   : $WebRoot"
Write-Host "[run_tunnel] OF2Server  : $OF2Server"
Write-Host "[run_tunnel] Tunnel     : $TunnelName"
Write-Host "[run_tunnel] Public URL : $PublicUrl"
Write-Host "[run_tunnel] Local URL  : http://127.0.0.1:$Port (only via tunnel)"
Write-Host ""

# ── 1. OpenFace2Server.exe ────────────────────────────────────────────────
Write-Host "[run_tunnel] Starting OpenFace2Server.exe..." -ForegroundColor Cyan
$cppLog = Join-Path $WebRoot "openface2server.log"
$cppProc = Start-Process -FilePath $OF2Server `
    -ArgumentList @($OFBin, "--zmq", $ZmqAddr) `
    -RedirectStandardOutput $cppLog `
    -RedirectStandardError "$cppLog.err" `
    -PassThru -NoNewWindow

$deadline = (Get-Date).AddSeconds(30)
$ready = $false
while ((Get-Date) -lt $deadline -and -not $ready) {
    foreach ($f in @($cppLog, "$cppLog.err")) {
        if (Test-Path $f) {
            $log = Get-Content $f -Raw -ErrorAction SilentlyContinue
            if ($log -and $log.Contains("ready (send a JPEG")) {
                $ready = $true
                break
            }
        }
    }
    if (-not $ready) { Start-Sleep -Milliseconds 200 }
}
if (-not $ready) {
    Write-Host "[run_tunnel] WARNING: OpenFace2Server didn't print 'ready' within 30s" -ForegroundColor Yellow
    Write-Host "[run_tunnel] stderr tail:" -ForegroundColor Yellow
    if (Test-Path "$cppLog.err") { Get-Content "$cppLog.err" -Tail 10 }
    Stop-Process -Id $cppProc.Id -Force -ErrorAction SilentlyContinue
    exit 2
}
Write-Host "[run_tunnel]   pid=$($cppProc.Id) ready" -ForegroundColor Green

# ── 2. uvicorn ────────────────────────────────────────────────────────────
Write-Host "[run_tunnel] Starting uvicorn on 127.0.0.1:$Port..." -ForegroundColor Cyan
$uviArgs = @(
    "-m", "uvicorn", "backend.app:app",
    "--host", "127.0.0.1",
    "--port", $Port,
    "--log-level", "info"
)
$uviProc = Start-Process -FilePath $VenvPython `
    -ArgumentList $uviArgs `
    -WorkingDirectory $WebRoot `
    -PassThru -NoNewWindow
Write-Host "[run_tunnel]   pid=$($uviProc.Id)" -ForegroundColor Green

Start-Sleep -Seconds 5    # let uvicorn finish startup + service.load()

# ── 3. cloudflared ────────────────────────────────────────────────────────
# Use a DEDICATED config (pain-tunnel.yml) to run the pain-tunnel.
# Why: the global ~/.cloudflared/config.yml was repurposed for agent2/agent4;
#   its `tunnel:` line overrides the CLI tunnel name, so
#   `cloudflared tunnel run pain-tunnel` would actually run agent2, leaving
#   pain.paindetectlab.com unserved -> error 1033.
# Pointing --config at this folder's pain-tunnel.yml (tunnel=1cb6ec4f,
#   ingress -> localhost:8765) isolates it from the global config; pain and
#   agent2 can run side by side.
# NOTE: keep this file ASCII-only. PowerShell 5.1 on zh-TW Windows misreads
#   non-ASCII bytes in .ps1 (CP950), which can corrupt the next statement.
$PainConfig = Join-Path $ScriptDir "pain-tunnel.yml"
try {
    Write-Host ""
    Write-Host "[run_tunnel] Starting cloudflared (pain-tunnel via $PainConfig)..."
    Write-Host "[run_tunnel] Public URL: $PublicUrl"
    Write-Host ""
    & cloudflared --config "$PainConfig" tunnel run
} finally {
    Write-Host ""
    Write-Host "[run_tunnel] Shutting down..." -ForegroundColor Cyan
    Stop-Process -Id $uviProc.Id -Force -ErrorAction SilentlyContinue
    Stop-Process -Id $cppProc.Id -Force -ErrorAction SilentlyContinue
    Write-Host "[run_tunnel] done." -ForegroundColor Green
}
