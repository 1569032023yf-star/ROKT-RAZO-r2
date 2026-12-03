@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0windows\import_snapshot.ps1" %*
set "ROKT_EXIT=%ERRORLEVEL%"
pause
exit /b %ROKT_EXIT%
