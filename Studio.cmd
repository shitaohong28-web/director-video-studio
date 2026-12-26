@echo off
setlocal
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -STA -ExecutionPolicy Bypass -File "%~dp0tools\studio_window.ps1"
if errorlevel 1 (
    echo Unable to open the Windows interface. See Start.html or try Setup.cmd.
    pause
    exit /b 1
)
