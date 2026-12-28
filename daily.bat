@echo off
rem daily.bat — the daily automated run (downloads + watch + hosts + drive sync)
rem registered by setup.bat as Task Scheduler task "BookDL Daily" (09:00).
cd /d "%~dp0"
set PY=python
where python >nul 2>nul
if not %errorlevel%==0 set PY=.python\python.exe
"%PY%" download_books.py >> "%~dp0daily-run.log" 2>&1