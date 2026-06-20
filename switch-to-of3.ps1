# switch-to-of3.ps1 — kill OF2 stack, start OF3 backend on port 8765
#
# This is the rollback / fallback script. Use it after testing OF2 to return
# to OF3, or any time you want OF3 (e.g. for the emotion classifier OF2 lacks).
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File `
#       "C:\Users\user\Desktop\專題\AFER\Openface2server\switch-to-of3.ps1"
#   powershell -ExecutionPolicy Bypass -File `
#       "C:\Users\user\Desktop\專題\AFER\Openface2server\switch-to-of3.ps1" -Tunnel

param([switch]$Tunnel)

$ErrorActionPreference = "Continue"
# Layout: AFER/Openface2server/switch-to-of3.ps1 (this file)
$Of2sRoot = Split-Path -Parent $MyInvocation.MyCommand.Path   # Openface2server
$AferRoot = Split-Path -Parent $Of2sRoot                      # AFER
$Port = 8765

Write-Host "[switch-to-of3] Killing whatever is on port $Port and any OF2 process..." -ForegroundColor Cyan

$listenerPid = (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue).OwningProcess
if ($listenerPid) {
    Write-Host "  port $Port held by pid $listenerPid — killing"
    Stop-Process -Id $listenerPid -Force -ErrorAction SilentlyContinue
}

Get-Process -Name "OpenFace2Server" -ErrorAction SilentlyContinue | ForEach-Object {
    Write-Host "  killing OpenFace2Server pid $($_.Id)"
    Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
}

Get-Process -Name "cloudflared" -ErrorAction SilentlyContinue | ForEach-Object {
    Write-Host "  killing cloudflared pid $($_.Id)"
    Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
}

Start-Sleep -Milliseconds 800

$of3Scripts = Join-Path $AferRoot "OpenFace3LiteWeb\scripts"
if ($Tunnel) {
    Write-Host "[switch-to-of3] Launching OF3 stack with cloudflared tunnel..." -ForegroundColor Green
    & (Join-Path $of3Scripts "run_tunnel.ps1")
} else {
    Write-Host "[switch-to-of3] Launching OF3 stack (HTTP dev mode)..." -ForegroundColor Green
    & (Join-Path $of3Scripts "run_dev.ps1")
}
