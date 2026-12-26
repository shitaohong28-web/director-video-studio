@echo off
setlocal
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0prepare-studio.ps1" -Interactive
set "studio_rc=%errorlevel%"
pause
exit /b %studio_rc%
