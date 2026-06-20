@echo off
chcp 65001 >nul
title OpenFace2 Pain Server [LOCAL  http://localhost:8765]
echo ============================================================
echo   OpenFace2 Pain Server - LOCAL
echo   URL : http://localhost:8765
echo   Runs: OpenFace2Server.exe + uvicorn (FastAPI)
echo   Keep this window open. Press Ctrl+C to stop.
echo ============================================================
echo.
powershell -NoExit -ExecutionPolicy Bypass -File "%~dp0run_dev.ps1"
