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

# Explicit portable mode keeps the system install and user profile untouched.
$Portable = $ForwardArgs.Count -gt 0 -and $ForwardArgs[0] -eq 'portable'
$Restore = @{}
try {
if ($Portable) {
    . (Join-Path $PSScriptRoot 'tools\portable-paths.ps1')
    $Restore = Save-StudioEnvironment
    $Layout = Get-StudioPortableLayout $PSScriptRoot
    Assert-StudioPython $Layout (Get-StudioLock)
    $Cfg = if ([IO.File]::Exists($Layout.preview)) { $Layout.preview } else { $Layout.text }
    if (-not [IO.File]::Exists($Cfg)) { throw 'Run Setup.cmd for this copy of the studio first.' }
    Set-StudioPortableSession $Layout $Cfg
    $ForwardArgs = @($ForwardArgs | Select-Object -Skip 1)
    if ($ForwardArgs.Count -eq 0) { $ForwardArgs = @('doctor') }
    if ($ForwardArgs[0] -eq 'paths') {
        [ordered]@{config=$Cfg; clients=$Layout.clients; workspace=$Layout.workspace;
            inbox=Join-Path $Layout.workspace 'inbox'; runs=Join-Path $Layout.workspace 'runs'} | ConvertTo-Json
        exit 0
    }
    if ($ForwardArgs[0] -in @('review-setup','review-start','review-task')) {
        if ($Cfg -ne $Layout.preview) { throw 'REVIEW_PREVIEW_REQUIRED: configure the interview preview first.' }
        $Review = Join-Path $PSScriptRoot 'tools\studio_review_runtime.py'
        & $env:VIDEO_DIRECTOR_PYTHON -B -E -s -X utf8 $Review $Cfg @ForwardArgs
        exit $LASTEXITCODE
    }
    if ($ForwardArgs[0] -eq 'transcribe') {
        $Transcribe = Join-Path $PSScriptRoot 'tools\studio_speech.py'
        $Options = @($ForwardArgs | Select-Object -Skip 1)
        if ($Options -match '^--workspace') { throw 'Use the configured portable workspace.' }
        & $env:VIDEO_DIRECTOR_PYTHON -B -E -s -X utf8 $Transcribe --workspace $Layout.workspace @Options
        exit $LASTEXITCODE
    }
    if ($ForwardArgs[0] -eq 'project') {
        if ($ForwardArgs.Count -ne 1) { throw 'The desktop accepts a local request on stdin.' }
        $Desktop = Join-Path $PSScriptRoot 'tools\studio_desktop.py'
        & $env:VIDEO_DIRECTOR_PYTHON -B -E -s -X utf8 $Desktop --workspace $Layout.workspace
        exit $LASTEXITCODE
    }
    if ($ForwardArgs[0] -eq 'connect') {
        $Connect = Join-Path $PSScriptRoot 'tools\studio_connect.py'
        $ConnectArgs = @($ForwardArgs | Select-Object -Skip 1)
        if ($ConnectArgs -match '^--workspace') { throw 'Workspace is selected by the portable launcher.' }
        & $env:VIDEO_DIRECTOR_PYTHON -B -E -s -X utf8 $Connect --workspace $Layout.workspace @ConnectArgs
        exit $LASTEXITCODE
    }
    if ($ForwardArgs[0] -in @('agent','dispatch','serve-functions','check-agents')) {
        $Kind = $ForwardArgs[0]
        $ForwardArgs = @($ForwardArgs | Select-Object -Skip 1)
        $Tool = Join-Path $PSScriptRoot 'tools\studio_agent.py'
        if ($Kind -in @('dispatch','serve-functions','check-agents')) {
            $Tool = Join-Path $PSScriptRoot 'tools\studio_clients.py'
            if ($Kind -eq 'check-agents') {
                if ($ForwardArgs -match '^--w|^--portable') { throw 'Portable workspace and mode are fixed.' }
                $ForwardArgs = @('check') + $ForwardArgs
            } else {
                if ($ForwardArgs.Count) { throw 'The function adapter accepts requests on stdin only.' }
                $ForwardArgs = @($Kind)
            }
        }
        if ($ForwardArgs.Count -gt 0 -and $ForwardArgs[0] -in @('call','serve','permit','dispatch','serve-functions','check')) {
            $ForwardArgs += @('--workspace',$Layout.workspace)
        }
        if ($Kind -eq 'check-agents') { $ForwardArgs += '--portable' }
        & $env:VIDEO_DIRECTOR_PYTHON -B -E -s -X utf8 $Tool @ForwardArgs
        exit $LASTEXITCODE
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

} finally {
    if ($Restore.Count) { Restore-StudioEnvironment $Restore }
}
