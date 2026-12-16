@echo off
REM ===  Wisp agent - stop it and remove it from Startup  ===
del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Wisp Agent.lnk" >nul 2>&1
call "%~dp0stop-agent.bat"
echo Removed from Startup.
timeout /t 2 >nul
