@echo off
rem run.bat — start the BOOK-DL server and open the browser (Windows)
cd /d "%~dp0"
set PY=python
where python >nul 2>nul
if not %errorlevel%==0 (
  if exist ".python\python.exe" (set PY=.python\python.exe) else (
    echo No Python found — run setup.bat first.
    pause
    exit /b 1
  )
)
start "BookDL-server" /min "%PY%" plan_server.py
timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8007/"