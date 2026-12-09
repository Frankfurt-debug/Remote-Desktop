@echo off
REM ===  Restart the self-hosted Remote Desktop (after a code update)  ===
REM Kills the host and signaling server and relaunches them. The Cloudflare
REM tunnel is KEPT running: the new host reuses it, so the address stays the
REM same and we don't ask Cloudflare for a new tunnel each time (it limits how
REM often you can). Your client auto-reconnects by room code.
REM To stop everything including the tunnel, use stop.bat.

echo Stopping host and signaling server (keeping the tunnel)...
taskkill /F /IM python.exe      >nul 2>&1
taskkill /F /IM node.exe        >nul 2>&1
timeout /t 2 >nul

echo Relaunching...
start "" "%~dp0start-selfhosted.bat"
exit
