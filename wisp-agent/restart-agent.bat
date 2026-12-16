@echo off
REM ===  Restart the Wisp agent (after editing config.json or updating code)  ===
set "PY=C:\Users\Administrator\AppData\Local\Python\pythoncore-3.14-64\python.exe"
set "PYW=%PY:python.exe=pythonw.exe%"
call "%~dp0stop-agent.bat"
timeout /t 2 >nul
start "" "%PYW%" "%~dp0agent.py"
echo Wisp agent restarted in the background.
timeout /t 2 >nul
