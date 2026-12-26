# Windows PowerShell 5.1 compatible. CLI help comes from Python.
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'start-studio.ps1') setup @args
exit $LASTEXITCODE
