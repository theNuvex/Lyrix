@echo off
rem Creates the key that signs your releases and prints the values for the GitHub secrets.
rem Needs a JDK (keytool). Keep lyrix.keystore somewhere safe and never commit it.
cd /d "%~dp0"
set /p PASS=Password for the key (at least 6 characters): 
keytool -genkeypair -keystore lyrix.keystore -alias lyrix -keyalg RSA -keysize 2048 -validity 10000 -storepass "%PASS%" -keypass "%PASS%" -dname "CN=Lyrix, O=theNuvex"
if errorlevel 1 exit /b 1
echo.
echo Add these as repository secrets (Settings, Secrets and variables, Actions):
echo   LYRIX_KEYSTORE_PASSWORD = the password you just typed
echo   LYRIX_KEY_ALIAS         = lyrix
echo   LYRIX_KEYSTORE_B64      = the text between the lines
echo -----
powershell -NoProfile -Command "[Convert]::ToBase64String([IO.File]::ReadAllBytes('lyrix.keystore'))"
echo -----
pause
