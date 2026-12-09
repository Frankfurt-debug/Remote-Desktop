@echo off
REM ===  Stop the Remote Desktop completely (host, signaling server, tunnel)  ===
echo Stopping host, signaling server and Cloudflare tunnel...
taskkill /F /IM cloudflared.exe >nul 2>&1
taskkill /F /IM python.exe      >nul 2>&1
taskkill /F /IM node.exe        >nul 2>&1
echo Done.
timeout /t 2 >nul
