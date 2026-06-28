# run_dev.ps1 -- local dev server (HTTP, port 8765), managed OF2 pool.
#
# uvicorn (backend.app) spawns its own OpenFace2Server.exe workers on demand
# (one per connected camera/stream), so this script just launches uvicorn --
# no separate OF2Server pre-start. Set OF2_POOL_MANAGED=0 for the legacy
# single-engine mode (then you must start OpenFace2Server.exe yourself).
#
# Run from anywhere:
#   powershell -ExecutionPolicy Bypass -File `
#       "C:\Users\user\Desktop\<...>\web\scripts\run_dev.ps1"

$ErrorActionPreference = "Continue"

# Layout: AFER/Openface2server/web/scripts/run_dev.ps1 (this file)
$ScriptDir  = Split-Path -Parent $MyInvocation.MyCommand.Path   # web/scripts
$WebRoot    = Split-Path -Parent $ScriptDir                     # web
$Of2sRoot   = Split-Path -Parent $WebRoot                       # Openface2server
$AferRoot   = Split-Path -Parent $Of2sRoot                      # AFER

$OF2Server  = Join-Path $Of2sRoot "build\OpenFace2Server.exe"
$OFBin      = Join-Path $AferRoot "OpenFace\bin\OpenFace_2.2.0_win_x64"
$VenvPython = Join-Path $AferRoot "OpenFace3\.venv\Scripts\python.exe"
$Port       = 8765

# Sanity: the managed pool needs the exe + model bin dir to spawn workers
foreach ($p in @($OF2Server, $OFBin, $VenvPython, $WebRoot)) {
    if (-not (Test-Path $p)) { Write-Host "[FATAL] missing: $p" -ForegroundColor Red; exit 1 }
}
$VenvPython = (Resolve-Path $VenvPython).Path

# Load local secrets (PAIN_APP_PASSWORD etc.) -- gitignored, optional
$SecretFile = Join-Path $ScriptDir "secret.local.ps1"
if (Test-Path $SecretFile) { . $SecretFile; Write-Host "[run_dev] loaded secret.local.ps1" -ForegroundColor Gray }
else { Write-Host "[run_dev] no secret.local.ps1 -- using default dev password" -ForegroundColor Yellow }

# Kill stale processes (avoid port-bind conflicts / leftover pool workers)
Write-Host "[run_dev] Stopping stale OpenFace2Server / uvicorn..." -ForegroundColor Cyan
Get-Process -Name "OpenFace2Server" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
$listenerPid = (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue).OwningProcess
if ($listenerPid) {
    Write-Host "[run_dev]   port $Port held by pid $listenerPid -- killing" -ForegroundColor Yellow
    Stop-Process -Id $listenerPid -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Milliseconds 500

# Start uvicorn (the managed OF2 pool spawns OpenFace2Server workers itself)
Write-Host "[run_dev] Starting uvicorn on http://0.0.0.0:$Port (managed OF2 pool)..." -ForegroundColor Cyan
Write-Host "[run_dev]   web URL : http://localhost:$Port" -ForegroundColor Gray
Write-Host "[run_dev]   Ctrl+C to stop" -ForegroundColor Gray
try {
    Push-Location $WebRoot
    & $VenvPython -m uvicorn backend.app:app --host 0.0.0.0 --port $Port --log-level info
} finally {
    Pop-Location
    Write-Host ""
    Write-Host "[run_dev] uvicorn stopped; killing any pool OpenFace2Server workers..." -ForegroundColor Cyan
    Get-Process -Name "OpenFace2Server" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Write-Host "[run_dev] done." -ForegroundColor Green
}
