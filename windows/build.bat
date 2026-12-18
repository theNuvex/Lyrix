@echo off
setlocal
cd /d "%~dp0"
title Building Lyrix

where python >nul 2>nul
if errorlevel 1 (
  echo Python is not installed or not on PATH. Get Python 3.12 from python.org and tick "Add python.exe to PATH".
  pause
  exit /b 1
)

echo.
echo [1/3] Setting up a build environment (the first time takes a few minutes)
if not exist .buildenv\Scripts\python.exe (
  python -m venv .buildenv
  if errorlevel 1 goto :fail
)
call .buildenv\Scripts\activate.bat
python -m pip install --upgrade pip
if errorlevel 1 goto :fail
python -m pip install -r requirements.txt pyinstaller
if errorlevel 1 goto :fail

echo.
echo [2/3] Building
pyinstaller --noconfirm --clean Lyrix.spec
if errorlevel 1 goto :fail

echo.
echo [3/3] Checking
if not exist "dist\Lyrix.exe" goto :fail
dist\Lyrix.exe --version
if errorlevel 1 goto :fail

echo.
echo Done: dist\Lyrix.exe
echo It is a single file, copy it anywhere and double-click it.
echo   Lyrix.exe --browser                    open in your browser instead of an app window
echo   Lyrix.exe --proxy http://127.0.0.1:10809   proxy for YouTube / SoundCloud
echo Cache, settings and downloads are kept in %%LOCALAPPDATA%%\Lyrix
echo SmartScreen may say "unknown publisher" the first time, because the exe isn't signed: More info, Run anyway.
echo.
pause
exit /b 0

:fail
echo.
echo The build failed, the reason is somewhere above. A common one is a Python newer than 3.12 (winsdk has no wheel for it yet).
pause
exit /b 1
