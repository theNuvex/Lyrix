@echo off
cd /d "%~dp0"
rem extra options are passed on, for example:
rem   run.bat --proxy http://127.0.0.1:10809
rem   run.bat --cookies-from-browser firefox
python ..\core\server.py --app %*
pause
