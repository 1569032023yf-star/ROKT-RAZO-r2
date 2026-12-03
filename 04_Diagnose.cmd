@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0windows\diagnose_windows.ps1" %*
set "ROKT_EXIT=%ERRORLEVEL%"
pause
exit /b %ROKT_EXIT%
