@echo off
REM ===  Wisp agent - install + run at every logon (no window, ~0% CPU idle)  ===
REM 1. Installs the Wisp server package (npm install, one time).
REM 2. Puts a hidden shortcut in your Startup folder so the agent starts with Windows.
REM 3. Starts it now.
REM Your launcher CODE and KEY are printed at the end (also in config.json).

set "PY=C:\Users\Administrator\AppData\Local\Python\pythoncore-3.14-64\python.exe"
set "PYW=%PY:python.exe=pythonw.exe%"
cd /d "%~dp0"

echo Installing the Wisp server package...
call npm install --omit=dev
if errorlevel 1 ( echo npm install failed - is Node.js installed? & pause & exit /b 1 )

"%PY%" -m pip install --quiet websockets

REM Creates config.json (and the key) if this is the first run.
"%PY%" agent.py --init >nul

echo Adding to Startup...
powershell -NoProfile -Command ^
  "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\Wisp Agent.lnk');" ^
  "$s.TargetPath='%PYW%'; $s.Arguments='\"%~dp0agent.py\"'; $s.WorkingDirectory='%~dp0'; $s.WindowStyle=7;" ^
  "$s.Description='Wisp proxy agent (idle until started from the launcher)'; $s.Save()"

echo Starting the agent in the background...
start "" "%PYW%" "%~dp0agent.py"

echo.
echo ============================================================
"%PY%" agent.py --init
echo   Open the viewer's Wisp tab (or /wisp on your server) and
echo   enter these once. Change them in config.json if you like
echo   (then run restart-agent.bat).
echo ============================================================
pause
