@echo off
chcp 65001 >nul
setlocal
title Qishui Environment Check
cd /d "%~dp0"
set "PATH=%~dp0;%~dp0python;%~dp0python\Scripts;%~dp0platform-tools;%PATH%"
if exist "%~dp0python\python.exe" (
  set "PY=%~dp0python\python.exe"
) else (
  where python >nul 2>nul && set "PY=python" || set "PY=py"
)
"%PY%" "%~dp0launcher.py" --check
pause
