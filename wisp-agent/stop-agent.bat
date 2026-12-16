@echo off
REM ===  Stop the Wisp agent and anything it started  ===
REM Only touches the agent's own processes (matched by command line), never
REM the remote-desktop host, signaling server or its tunnel.
powershell -NoProfile -Command ^
  "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'wisp-agent\\agent\.py|wisp-server\.mjs|127\.0\.0\.1:20481' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo Wisp agent stopped.
