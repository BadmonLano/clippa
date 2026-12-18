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

rem ---- install requirements once (or if something is missing)
"%PY%" -c "import requests" >nul 2>&1
if errorlevel 1 call :install

:menu
echo.
echo ==============================================
echo    CLIPPA  -  PS5 cloud captures to PC
echo ==============================================
echo   1. Set up / Sign in
echo   2. Pull now (download new clips + screenshots)
echo   3. Watch (keep pulling every few minutes)
echo   4. Make a 9:16 Short from a clip
echo   5. Status
echo   6. Pull now with debug log (for troubleshooting)
echo   7. Quit
echo.
choice /c 1234567 /n /m "Pick 1-7: "
if errorlevel 7 goto :eof
if errorlevel 6 goto debugpull
if errorlevel 5 goto status
if errorlevel 4 goto short
if errorlevel 3 goto watch
if errorlevel 2 goto pull
if errorlevel 1 goto setup
goto menu

:setup
call :install
"%PY%" clip_puller.py setup
pause
goto menu

:pull
"%PY%" clip_puller.py pull
pause
goto menu

:debugpull
"%PY%" clip_puller.py pull --debug
echo Send the newest file in the logs folder (it has no passwords or tokens).
pause
goto menu

:watch
set "MINS="
set /p "MINS=Check every how many minutes? (Enter = 15): "
if "%MINS%"=="" set "MINS=15"
set "MK="
set /p "MK=Also make a 9:16 Short of each new clip? (y/N): "
if /i "%MK%"=="y" (
  "%PY%" clip_puller.py watch --every %MINS% --short
) else (
  "%PY%" clip_puller.py watch --every %MINS%
)
pause
goto menu

:short
set "CLIP="
echo Drag a clip file into this window and press Enter,
set /p "CLIP=or just press Enter to use the newest downloaded clip: "
if defined CLIP set "CLIP=%CLIP:"=%"
set "START="
set /p "START=Start at second (Enter = from the beginning): "
set "LEN="
set /p "LEN=How many seconds to keep (Enter = whole clip): "
set "EXTRA="
if defined START set "EXTRA=%EXTRA% --start %START%"
if defined LEN set "EXTRA=%EXTRA% --length %LEN%"
if defined CLIP (
  "%PY%" clip_puller.py short "%CLIP%" %EXTRA%
) else (
  "%PY%" clip_puller.py short %EXTRA%
)
pause
goto menu

:status
"%PY%" clip_puller.py status
pause
goto menu

:install
echo Checking requirements...
"%PY%" -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 echo pip install had a problem. Check your internet connection.
exit /b 0
