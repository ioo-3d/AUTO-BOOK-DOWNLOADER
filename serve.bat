@echo off
rem serve.bat — keep the server running at logon (no console window)
rem registered by setup.bat as Task Scheduler task "BookDL Server" (onlogon).
cd /d "%~dp0"
set PY=pythonw
where pythonw >nul 2>nul
if not %errorlevel%==0 set PY=.python\pythonw.exe
start "" "%PY%" plan_server.py