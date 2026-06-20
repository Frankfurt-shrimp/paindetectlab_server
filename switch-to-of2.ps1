# switch-to-of2.ps1 — kill any OF3 backend, then start OF2 stack on port 8765
#
# Usage (any cwd):
#   powershell -ExecutionPolicy Bypass -File `
#       "C:\Users\user\Desktop\專題\AFER\Openface2server\switch-to-of2.ps1"
#   powershell -ExecutionPolicy Bypass -File `
#       "C:\Users\user\Desktop\專題\AFER\Openface2server\switch-to-of2.ps1" -Tunnel
#
# -Tunnel switch starts via run_tunnel.ps1 (cloudflared) instead of run_dev.ps1

param([switch]$Tunnel)

$ErrorActionPreference = "Continue"
# Layout: AFER/Openface2server/switch-to-of2.ps1 (this file)
$Of2sRoot = Split-Path -Parent $MyInvocation.MyCommand.Path   # Openface2server
$AferRoot = Split-Path -Parent $Of2sRoot                      # AFER
$Port = 8765

Write-Host "[switch-to-of2] Killing whatever is on port $Port and any OF3/OF2 process..." -ForegroundColor Cyan

# Anything listening on port 8765
$listenerPid = (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue).OwningProcess
if ($listenerPid) {
    Write-Host "  port $Port held by pid $listenerPid — killing"
    Stop-Process -Id $listenerPid -Force -ErrorAction SilentlyContinue
}

# Kill any leftover OpenFace2Server.exe
Get-Process -Name "OpenFace2Server" -ErrorAction SilentlyContinue | ForEach-Object {
    Write-Host "  killing OpenFace2Server pid $($_.Id)"
    Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
}

# Kill any cloudflared (only relevant if user is switching from OF3 tunnel mode)
Get-Process -Name "cloudflared" -ErrorAction SilentlyContinue | ForEach-Object {
    Write-Host "  killing cloudflared pid $($_.Id)"
    Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
}

Start-Sleep -Milliseconds 800

# Start OF2 (web scripts now live inside Openface2server/web/scripts/)
$of2Scripts = Join-Path $Of2sRoot "web\scripts"
if ($Tunnel) {
    Write-Host "[switch-to-of2] Launching OF2 stack with cloudflared tunnel..." -ForegroundColor Green
    & (Join-Path $of2Scripts "run_tunnel.ps1")
} else {
    Write-Host "[switch-to-of2] Launching OF2 stack (HTTP dev mode)..." -ForegroundColor Green
    & (Join-Path $of2Scripts "run_dev.ps1")
}
