# run_https.ps1 — HTTPS LAN server (reuses certs from OpenFace3LiteWeb)
#
# Direct uvicorn-only mode (no OpenFace2Server.exe spawn) — for cases where
# the C++ server is already running separately. For normal use prefer run_dev.ps1
# or run_tunnel.ps1 which orchestrate both processes.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File `
#       "C:\Users\user\Desktop\專題\AFER\Openface2server\web\scripts\run_https.ps1"

$ErrorActionPreference = "Continue"

# Layout: AFER/Openface2server/web/scripts/run_https.ps1 (this file)
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path     # web/scripts
$WebRoot   = Split-Path -Parent $ScriptDir                        # web
$Of2sRoot  = Split-Path -Parent $WebRoot                          # Openface2server
$AferRoot  = Split-Path -Parent $Of2sRoot                         # AFER

$venvPython = Join-Path $AferRoot "OpenFace3\.venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Error "venv python not found: $venvPython"
    exit 1
}
$venvPython = Resolve-Path $venvPython

# Certs are reused from OpenFace3LiteWeb — no new cert needed on laptop
$certsDir = Join-Path $AferRoot "OpenFace3LiteWeb\certs"
$certFile = Join-Path $certsDir "cert.pem"
$keyFile  = Join-Path $certsDir "key.pem"

if (-not (Test-Path $certFile) -or -not (Test-Path $keyFile)) {
    Write-Error "Certs not found in: $certsDir"
    Write-Error "Generate them first in OpenFace3LiteWeb (mkcert)."
    exit 1
}

Write-Host "[OF2-web] Starting HTTPS server on https://0.0.0.0:8765" -ForegroundColor Cyan
Write-Host "[OF2-web] Cert : $certFile" -ForegroundColor Gray
Write-Host "[OF2-web] Key  : $keyFile"  -ForegroundColor Gray
Write-Host "[OF2-web] Press Ctrl+C to stop." -ForegroundColor Gray

Set-Location $WebRoot
& $venvPython -m uvicorn backend.app:app `
    --host 0.0.0.0 --port 8765 `
    --ssl-keyfile  $keyFile `
    --ssl-certfile $certFile
