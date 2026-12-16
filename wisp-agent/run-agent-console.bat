@echo off
REM ===  Run the Wisp agent WITH a window (for testing / seeing what it does)  ===
REM Stop the background one first (stop-agent.bat) - only one can run at a time.
set "PY=C:\Users\Administrator\AppData\Local\Python\pythoncore-3.14-64\python.exe"
cd /d "%~dp0"
"%PY%" agent.py
pause
