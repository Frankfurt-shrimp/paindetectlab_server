# run_tunnel.ps1 -- production start: uvicorn (managed OF2 pool) + cloudflared.
#
# uvicorn (backend.app) spawns its own OpenFace2Server.exe workers on demand,
# so this script no longer pre-starts a single OF2Server. Serves
# pain.paindetectlab.com via the dedicated pain-tunnel.yml config.
#
# Pre-req: cloudflared installed; web/scripts/pain-tunnel.yml present.
#
# NOTE: keep this file ASCII-only -- PowerShell 5.1 on a zh-TW (CP950) machine
# mojibakes non-ASCII bytes in .ps1 and can corrupt the next statement.

$ErrorActionPreference = "Stop"

# Layout: AFER/Openface2server/web/scripts/run_tunnel.ps1 (this file)
$ScriptDir  = Split-Path -Parent $MyInvocation.MyCommand.Path    # web/scripts
$WebRoot    = Split-Path -Parent $ScriptDir                      # web
$Of2sRoot   = Split-Path -Parent $WebRoot                        # Openface2server
$AferRoot   = Split-Path -Parent $Of2sRoot                       # AFER

$OF2Server  = Join-Path $Of2sRoot "build\OpenFace2Server.exe"
$OFBin      = Join-Path $AferRoot "OpenFace\bin\OpenFace_2.2.0_win_x64"
$VenvPython = Join-Path $AferRoot "OpenFace3\.venv\Scripts\python.exe"
$Port       = 8765

foreach ($p in @($OF2Server, $OFBin, $VenvPython, $WebRoot)) {
    if (-not (Test-Path $p)) { throw "missing: $p" }
}
$VenvPython = (Resolve-Path $VenvPython).Path

# Load local secrets (PAIN_APP_PASSWORD etc.) -- gitignored
$SecretFile = Join-Path $ScriptDir "secret.local.ps1"
if (Test-Path $SecretFile) { . $SecretFile; Write-Host "[run_tunnel] loaded secret.local.ps1" }
else { Write-Host "[run_tunnel] WARNING: no secret.local.ps1 -- using default dev password" -ForegroundColor Yellow }

$cloudflared = Get-Command cloudflared -ErrorAction SilentlyContinue
if (-not $cloudflared) { throw "cloudflared not found. winget install --id Cloudflare.cloudflared" }

# Kill stale processes (also clears the old 'Address in use' situation)
Get-Process -Name "OpenFace2Server" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
$listenerPid = (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue).OwningProcess
if ($listenerPid) { Stop-Process -Id $listenerPid -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 500

# ── uvicorn (managed OF2 pool spawns workers itself) ──────────────────────
Write-Host "[run_tunnel] Starting uvicorn on 127.0.0.1:$Port (managed OF2 pool)..." -ForegroundColor Cyan
$uviProc = Start-Process -FilePath $VenvPython `
    -ArgumentList @("-m", "uvicorn", "backend.app:app", "--host", "127.0.0.1", "--port", "$Port", "--log-level", "info") `
    -WorkingDirectory $WebRoot -PassThru -NoNewWindow
Write-Host "[run_tunnel]   uvicorn pid=$($uviProc.Id)" -ForegroundColor Green
Start-Sleep -Seconds 6    # let HSEmotion / TCN / DB load before exposing

# ── cloudflared via dedicated pain-tunnel.yml ─────────────────────────────
# (isolates from the global ~/.cloudflared/config.yml; avoids error 1033.)
$PainConfig = Join-Path $ScriptDir "pain-tunnel.yml"
try {
    Write-Host "[run_tunnel] Starting cloudflared (pain-tunnel)..." -ForegroundColor Cyan
    Write-Host "[run_tunnel] Public URL: https://pain.paindetectlab.com"
    & cloudflared --config "$PainConfig" tunnel run
} finally {
    Write-Host ""
    Write-Host "[run_tunnel] Shutting down..." -ForegroundColor Cyan
    Stop-Process -Id $uviProc.Id -Force -ErrorAction SilentlyContinue
    Get-Process -Name "OpenFace2Server" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Write-Host "[run_tunnel] done." -ForegroundColor Green
}
