@echo off
REM ===  Deploy the Cloudflare relay and point the Wisp agent at it  ===
REM Needs a free Cloudflare account. The first time, a browser opens to log in.
set "PY=C:\Users\Administrator\AppData\Local\Python\pythoncore-3.14-64\python.exe"
cd /d "%~dp0"

echo Installing wrangler (Cloudflare's deploy tool)...
call npm install
if errorlevel 1 ( echo npm install failed - is Node.js installed? & pause & exit /b 1 )

call npx wrangler whoami | findstr /C:"not authenticated" >nul && call npx wrangler login

echo Deploying...
powershell -NoProfile -Command "npx wrangler deploy 2>&1 | Tee-Object -FilePath deploy.log"

"%PY%" "%~dp0..\wisp-agent\agent.py" --set-relay "%~dp0deploy.log"
if errorlevel 1 (
  echo.
  set /p RELAY=Paste your relay URL ^(https://wisp-relay.something.workers.dev^): 
  call "%PY%" "%~dp0..\wisp-agent\agent.py" --set-relay "%%RELAY%%"
)

echo Restarting the Wisp agent so it uses the relay...
call "%~dp0..\wisp-agent\restart-agent.bat"

echo.
echo ============================================================
echo   Done. Open your relay URL in a browser - it IS the launcher.
echo   (Tell Claude the URL to make the viewer's Wisp tab use it too.)
echo ============================================================
pause
