# Process-local selection; never change the user's PATH or existing studio profile.
. (Join-Path $PSScriptRoot 'portable-download.ps1')

function Get-StudioPortableLayout([string]$Source) {
    $sourcePath = [IO.Path]::GetFullPath($Source).TrimEnd('\','/')
    $override = $env:DVS_PORTABLE_ROOT
    if ($override) {
        if ($override -notmatch '^[A-Za-z]:[\\/]') { throw 'DVS_PORTABLE_ROOT must be a local absolute path.' }
        $base = $override
    } else {
        if (-not $env:LOCALAPPDATA) { throw 'LOCALAPPDATA missing. Set DVS_PORTABLE_ROOT to a dedicated local directory.' }
        $base = Join-Path $env:LOCALAPPDATA 'DirectorVideoStudio\r19'
    }
    $base = [IO.Path]::GetFullPath($base).TrimEnd('\','/')
    if ($base.Length -lt 4 -or $base.StartsWith('\\') -or $base.Contains(';') -or
        ($base + '\').StartsWith($sourcePath + '\',[StringComparison]::OrdinalIgnoreCase) -or
        ($sourcePath + '\').StartsWith($base + '\',[StringComparison]::OrdinalIgnoreCase)) {
        throw 'Use a dedicated directory outside the source tree.'
    }
    Assert-StudioPlainPath $base
    # The Python workspace also checks this after installation. Stop before
    # creating a lock, archive or runtime under a different Git repository.
    $ancestor = [IO.DirectoryInfo]::new($base)
    while ($ancestor) {
        $marker = [IO.Path]::Combine($ancestor.FullName, '.git')
        if ($ancestor.Name -eq '.git' -or [IO.Directory]::Exists($marker) -or [IO.File]::Exists($marker)) {
            throw 'PRIVATE_DIRECTORY_REQUIRED: choose a DVS_PORTABLE_ROOT outside Git.'
        }
        $ancestor = $ancestor.Parent
    }
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        $bytes = $hasher.ComputeHash([Text.Encoding]::UTF8.GetBytes($sourcePath.ToLowerInvariant()))
        $key = [BitConverter]::ToString($bytes).Replace('-','').Substring(0,16).ToLowerInvariant()
    } finally { $hasher.Dispose() }
    $site = Join-Path $base "sites\$key"
    $layout = [ordered]@{
        base = $base
        site = $site
        python = Join-Path $base 'python-3.14.11'
        media = Join-Path $base 'ffmpeg-9.0.2'
        cache = Join-Path $base 'archives'
        preview = Join-Path $site 'preview.json'
        text = Join-Path $site 'text.json'
        workspace = Join-Path $site 'agents'
        clients = Join-Path $site 'clients'
    }
    foreach ($location in $layout.Values) { Assert-StudioPlainPath $location }
    return $layout
}

function Get-StudioLock {
    $path = Join-Path $PSScriptRoot 'portable-lock.json'
    Assert-StudioPlainPath $path
    return (Get-Content -LiteralPath $path -Encoding UTF8 -Raw | ConvertFrom-Json)
}

function Get-StudioFreeSpace([string]$Base) {
    return [IO.DriveInfo]::new([IO.Path]::GetPathRoot($Base)).AvailableFreeSpace
}

function Get-StudioFileSystem([string]$Base) {
    return [IO.DriveInfo]::new([IO.Path]::GetPathRoot($Base)).DriveFormat
}

function Assert-StudioPython($Layout, $Lock) {
    $names = @($Lock.python.files.PSObject.Properties)
    if (-not (Test-Path -LiteralPath $Layout.python -PathType Container)) {
        throw 'PORTABLE_MISSING: run Setup.cmd first.'
    }
    $items = @(Get-ChildItem -LiteralPath $Layout.python -Force)
    if ($items.Count -ne $names.Count) { throw 'PYTHON_FILES_CHANGED: keep the folder and use a new DVS_PORTABLE_ROOT.' }
    foreach ($file in $names) {
        if ($file.Name -notmatch '^[\w.-]+$' -or $file.Name -in @('.','..')) {throw 'Invalid Python file lock.'}
        if (-not (Test-StudioDigest (Join-Path $Layout.python $file.Name) $file.Value)) {
            throw "PYTHON_HASH_MISMATCH: $($file.Name). Use a fresh DVS_PORTABLE_ROOT."
        }
    }
}

function Set-StudioPortableSession($Layout, [string]$ConfigPath) {
    $env:VIDEO_DIRECTOR_HOME = $Layout.site
    $env:VIDEO_DIRECTOR_ENVIRONMENT_CONFIG = $ConfigPath
    $env:VIDEO_DIRECTOR_PYTHON = Join-Path $Layout.python 'python.exe'
    $env:VIDEO_DIRECTOR_HISTORY_ROOTS = $null
    $env:VIDEO_DIRECTOR_WORK_INDEX = $null
    $env:VIDEO_STUDIO_OUTPUT_ROOT = $null
    $env:VIDEO_DIRECTOR_INDEX_ONLY = $null
    $env:VIDEO_DIRECTOR_PRODUCTION_ROOT = $null
    $env:VIDEO_DIRECTOR_WORKSPACE = $null
    $env:VIDEO_HEAVY_LOCK = $null
    $env:PYTHONPATH = $null
    $env:PYTHONUTF8 = '1'
    $env:PYTHONDONTWRITEBYTECODE = '1'
}

function Save-StudioEnvironment {
    $copy = @{}
    foreach ($name in @('VIDEO_DIRECTOR_HOME','VIDEO_DIRECTOR_ENVIRONMENT_CONFIG',
            'VIDEO_DIRECTOR_PYTHON','VIDEO_DIRECTOR_HISTORY_ROOTS','VIDEO_DIRECTOR_WORK_INDEX',
            'VIDEO_DIRECTOR_INDEX_ONLY','VIDEO_STUDIO_OUTPUT_ROOT',
            'VIDEO_DIRECTOR_PRODUCTION_ROOT','VIDEO_DIRECTOR_WORKSPACE','VIDEO_HEAVY_LOCK',
            'PYTHONPATH','PYTHONUTF8','PYTHONDONTWRITEBYTECODE')) {
        $copy[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
    }
    return $copy
}

function Restore-StudioEnvironment($Copy) {
    foreach ($name in $Copy.Keys) {
        [Environment]::SetEnvironmentVariable($name, $Copy[$name], 'Process')
    }
}
