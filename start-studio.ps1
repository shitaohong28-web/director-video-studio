# Offline Windows entry point. No Python manager, Store alias, winget or policy change.
$ErrorActionPreference = 'Stop'
$ForwardArgs = @($args)

function Test-DirectorPythonLauncher([string]$Path) {
    # The standalone install manager also ships EXEs named python and python3.
    # Inspect the path and file metadata without ever launching the candidate.
    if ($Path -match '(?:^|[\\/])WindowsApps[\\/]' -or
        $Path -match '(?:^|[\\/])(?:py|pymanager)\.exe$' -or
        $Path -match '(?:^|[\\/])PyManager[\\/]python3?\.exe$') { return $true }
    $Version = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($Path)
    return ($Version.FileDescription -eq 'Python Install Manager' -or
            $Version.ProductName -eq 'manage')
}

function Find-DirectorPython {
    if ($env:VIDEO_DIRECTOR_PYTHON) {
        # A pinned interpreter is authoritative. Do not silently switch environments.
        $Candidates = @($env:VIDEO_DIRECTOR_PYTHON)
    } else {
        $Candidates = @(Get-Command -CommandType Application -Name 'python.exe','python3.exe' -All -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty Source -Unique)
    }
    foreach ($Candidate in $Candidates) {
        if (-not $Candidate -or -not (Test-Path -LiteralPath $Candidate -PathType Leaf)) { continue }
        try {
            $Exe = (Resolve-Path -LiteralPath $Candidate).Path
            if (Test-DirectorPythonLauncher $Exe) { continue }
            $Valid = & $Exe -B -I -S -c "import sys; print(int(sys.version_info >= (3, 12)))" 2>$null
            if ($LASTEXITCODE -eq 0 -and ($Valid -join '').Trim() -eq '1') { return $Exe }
        } catch { continue }
    }
}

$Python = Find-DirectorPython
if (-not $Python) {
    [Console]::Error.WriteLine('Python 3.12+ required. Install from https://www.python.org/downloads/ or set VIDEO_DIRECTOR_PYTHON to the full path of python.exe. No installer was run.')
    exit 2
}

$Entry = Join-Path $PSScriptRoot 'tools\studio_quickstart.py'
if ($ForwardArgs.Count -eq 0 -or $ForwardArgs[0] -eq 'help') {
    $ForwardArgs = @('--help')
} elseif ($ForwardArgs[0] -eq 'setup') {
    $Entry = Join-Path $PSScriptRoot 'tools\studio_bootstrap.py'
} elseif ($ForwardArgs[0] -eq 'local') {
    $Entry = Join-Path $PSScriptRoot 'tools\studio_local.py'
    $ForwardArgs = @($ForwardArgs | Select-Object -Skip 1)
}
if (-not (Test-Path -LiteralPath $Entry -PathType Leaf)) {
    [Console]::Error.WriteLine("Incomplete ZIP. Missing entry point $Entry")
    exit 4
}
& $Python -B -E -s -X utf8 $Entry @ForwardArgs
exit $LASTEXITCODE
