@echo off
REM Start the SF Case SLA Dashboard: http://127.0.0.1:8767/sf-sla
cd /d "%~dp0"
where py >nul 2>nul && (py server.py %*) || (python server.py %*)
pause
