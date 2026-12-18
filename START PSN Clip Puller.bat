@echo off
setlocal EnableExtensions
title CLIPPA
cd /d "%~dp0"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

rem ---- find Python 3.12 (falls back to whatever "python" is on PATH)
set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" --version >nul 2>&1
if errorlevel 1 (
  echo Python wasn't found. Install Python 3.12 from python.org and tick "Add to PATH".
  pause
  exit /b 1
)

rem ---- install requirements once (if something is missing)
"%PY%" -c "import requests" >nul 2>&1
if errorlevel 1 (
  echo Checking requirements...
  "%PY%" -m pip install --disable-pip-version-check -q -r requirements.txt
)

rem ---- open the CLIPPA app window
where pythonw >nul 2>&1
set "PYW=%PY:python.exe=pythonw.exe%"
if exist "%PYW%" (
  start "CLIPPA" "%PYW%" app_ui.py
) else (
  start "CLIPPA" /min "%PY%" app_ui.py
)
exit /b 0
