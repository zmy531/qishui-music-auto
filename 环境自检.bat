@echo off
chcp 65001 >nul
setlocal
title Qishui Environment Check
cd /d "%~dp0"
set "PATH=%~dp0;%~dp0python;%~dp0python\Scripts;%~dp0platform-tools;%PATH%"
if not exist "%~dp0python\python.exe" (
  echo [ERROR] Bundled Python not found. Please extract the whole zip again.
  pause
  exit /b 1
)
"%~dp0python\python.exe" "%~dp0launcher.py" --check
pause
