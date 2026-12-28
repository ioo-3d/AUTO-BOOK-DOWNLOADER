@echo off
rem setup.bat — one-time setup for a fresh Windows machine (no admin needed)
cd /d "%~dp0"
echo === BOOK-DL setup ===
echo.

rem --- Python (embeddable, auto-downloaded if missing) ---
where python >nul 2>nul
if %errorlevel%==0 (
  echo [ok] python found
  goto :tools
)
if exist ".python\python.exe" (
  echo [ok] bundled python found
  goto :tools
)
echo [..] no python — downloading embeddable Python (~11MB)...
powershell -Command "Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip' -OutFile '%TEMP%\pyemb.zip'"
mkdir .python 2>nul
powershell -Command "Expand-Archive -Path '%TEMP%\pyemb.zip' -DestinationPath '%~dp0.python' -Force"
rem make the embeddable python see this folder's modules
>>".python\python312._pth" echo %~dp0.
echo [ok] python -> .python\python.exe
goto :done_py

:tools
echo.
rem --- zlib CLI ---
where zlib >nul 2>nul
if %errorlevel%==0 (echo [ok] zlib found) else (
  echo [!!] zlib missing — download from https://github.com/heartleo/zlib/releases
  echo     (zlib_..._windows_amd64.zip) and put zlib.exe in this folder or on PATH
)
rem --- rclone ---
where rclone >nul 2>nul
if %errorlevel%==0 (echo [ok] rclone found) else (
  echo [!!] rclone missing — https://rclone.org/install/
  echo     then: rclone config  (create a Drive remote named "gdrive")
)

:done_py
echo.
rem --- register scheduled tasks (same automation as the Mac cron) ---
schtasks /create /f /tn "BookDL Daily" /tr "\"%~dp0daily.bat\"" /sc daily /st 09:00 >nul 2>&1
if %errorlevel%==0 (echo [ok] task "BookDL Daily"  — every day 09:00) else (echo [!!] schtasks "BookDL Daily" failed)
schtasks /create /f /tn "BookDL Server" /tr "\"%~dp0serve.bat\"" /sc onlogon >nul 2>&1
if %errorlevel%==0 (echo [ok] task "BookDL Server" — at logon, keeps the page alive) else (echo [!!] schtasks "BookDL Server" failed)
echo.
echo === next steps ===
echo   1. zlib login --domain https://z-lib.gd   (your Z-Library account)
echo   2. rclone config  (only if Drive sync is wanted)
echo   3. run.bat        (starts the server + opens the page)
echo   4. open http://localhost:8007/settings to set paths + accounts
echo.
pause