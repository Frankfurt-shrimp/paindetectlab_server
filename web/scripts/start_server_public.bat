@echo off
chcp 65001 >nul
title OpenFace2 Pain Server [PUBLIC  pain.paindetectlab.com]
echo ============================================================
echo   OpenFace2 Pain Server - PUBLIC (cloudflared tunnel)
echo   URL : https://pain.paindetectlab.com
echo   Runs: OpenFace2Server.exe + uvicorn + cloudflared
echo   Keep this window open. Press Ctrl+C to stop.
echo ============================================================
echo.
powershell -NoExit -ExecutionPolicy Bypass -File "%~dp0run_tunnel.ps1"
