# Run in a separate PowerShell process. No admin, PATH change or system package manager.
[CmdletBinding()]
param(
    [ValidateSet('Text','Preview','Speech')][string]$Mode = 'Preview',
    [string]$Cache,
    [string]$SpeechFrom,
    [switch]$RepairSpeech,
    [switch]$Download,
    [switch]$DryRun,
    [switch]$Interactive
)
$ErrorActionPreference='Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
. (Join-Path $PSScriptRoot 'tools\portable-paths.ps1')
function Install-StudioPython($Layout, $Lock, [string]$Archive) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $stage = Join-Path $Layout.base ('.python-stage-' + [guid]::NewGuid().ToString('N'))
    $pkg = [IO.File]::Open($Archive,'Open','Read','Read')
    try {
        if (-not (Test-StudioDigest $Archive $Lock.python.sha256)) { throw 'Python archive changed.' }
        [IO.Compression.ZipFile]::ExtractToDirectory($Archive, $stage)
        Assert-StudioPython @{python=$stage} $Lock
        [IO.Directory]::Move($stage, $Layout.python)
    } finally { $pkg.Dispose() }
}
try {
    if (-not [Environment]::Is64BitOperatingSystem -or $env:OS -ne 'Windows_NT' -or
        (($env:PROCESSOR_ARCHITECTURE -ne 'AMD64') -and ($env:PROCESSOR_ARCHITEW6432 -ne 'AMD64'))) {
        throw 'WINDOWS_X64_REQUIRED: use a Windows x64 shell. Start.html still works in the browser.'
    }
    $layout = Get-StudioPortableLayout $PSScriptRoot
    $lock = Get-StudioLock
    if ($Interactive) {
        Write-Host ''
        Write-Host 'Director Video Studio    /    Windows  x64' -ForegroundColor Cyan
        Write-Host '  1  Configure preview + agent tools (Python, FFmpeg, ffprobe, 122 MiB)'
        Write-Host '  2  Configure text planning + agent tools (Python, 13 MiB)'
        Write-Host '  3  Use previously downloaded ZIPs, no network'
        Write-Host '  4  Preview + offline transcription (adds Whisper CLI + small model, 473 MiB)'
        Write-Host '  5  Same, from local packages only'
        Write-Host '  0  Cancel'
        Write-Host 'Sources: python.org / Gyan.dev / GitHub GyanD. Option 4 adds GitHub ggml-org and Hugging Face ggerganov. No API keys.'
        Write-Host 'License details: DEPENDENCIES.md. Nothing is installed system-wide.'
        Write-Host ("Private directory: " + $layout.base)
        $choice = Read-Host 'Choose 1, 2 or 4 to download missing files, 3 or 5 for offline'
        switch ($choice) {
            '1' { $Mode='Preview'; $Download=$true }
            '2' { $Mode='Text'; $Download=$true }
            '3' { $Mode='Preview'; $Download=$false; $Cache=(Read-Host 'Folder containing both ZIPs').Trim().Trim([char]34) }
            '4' { $Mode='Speech'; $Download=$true }
            '5' { $Mode='Speech'; $Download=$false; $Cache=(Read-Host 'Folder containing all ZIPs and ggml-small.bin').Trim().Trim([char]34) }
            default { Write-Host 'Cancelled. No files changed.'; exit 0 }
        }
    }
    if ($Cache) {
        if ($Download) { throw 'Choose either -Cache (offline) or -Download.' }
        $Cache = (Resolve-Path -LiteralPath $Cache).Path
        if (-not [IO.Directory]::Exists($Cache)) { throw 'Cache must be an existing directory.' }
        Assert-StudioPlainPath $Cache
    } else { $Cache = $layout.cache }
    $speech = $Mode -eq 'Speech'
    if ($RepairSpeech -and !$speech) { throw 'Use -Mode Speech to repair speech components.' }
    if ($SpeechFrom -and !$speech) { throw 'Use -Mode Speech when importing an existing Whisper runtime.' }
    if ($speech) {
        $asr = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'tools\speech-lock.json') -Encoding UTF8 -Raw | ConvertFrom-Json
    }
    $config = if ($Mode -ne 'Text') { $layout.preview } else { $layout.text }
    if ($DryRun) {
        [ordered]@{status='DRY_RUN';mode=$Mode;config=$config;cache=$Cache;network_used=$false;
          packages=@($lock.python.name; if ($Mode -ne 'Text') {$lock.preview.name}; if($speech -and !$SpeechFrom){$asr.cli.name;$asr.model.name})} | ConvertTo-Json
        exit 0
    }
    [void][IO.Directory]::CreateDirectory($layout.base)
    $gate = Join-Path $layout.base 'setup.lock'
    Assert-StudioPlainPath $gate
    try { $held = [IO.File]::Open($gate,'OpenOrCreate','ReadWrite','None') }
    catch { throw 'SETUP_BUSY_OR_DENIED: check folder access and close other setup processes.' }
    $restore = Save-StudioEnvironment
    try {
        if (-not [IO.Directory]::Exists($layout.python)) {
            $pythonZip = Receive-StudioPackage $lock.python $Cache $Download.IsPresent
            Install-StudioPython $layout $lock $pythonZip
        }
        Assert-StudioPython $layout $lock
        Set-StudioPortableSession $layout $config
        $installMode = if($speech){'preview'}else{$Mode.ToLowerInvariant()}
        $argsList = @('--site',$layout.site,'--mode',$installMode)
        if ($Mode -ne 'Text') {
            $argsList += @('--media-root',$layout.media)
            if (-not [IO.Directory]::Exists($layout.media)) {
                $zip = Receive-StudioPackage $lock.preview $Cache $Download.IsPresent
                $argsList += @('--archive',$zip)
            }
        }
        if ($speech) {
            $argsList += '--speech'
            if ($RepairSpeech) { $argsList += '--repair-speech' }
            $speechRoot = Join-Path $layout.base 'whisper-1.9.2'
            Assert-StudioPlainPath $speechRoot
            if ($RepairSpeech -or ![IO.Directory]::Exists($speechRoot)) {
                if ($SpeechFrom) {
                    Assert-StudioPlainPath $SpeechFrom
                    $argsList += @('--speech-from',$SpeechFrom)
                } else {
                    # Keep pinned releases with the same upstream filename in separate download caches.
                    $speechCache = if ($Download) { Join-Path $Cache 'whisper-1.9.2' } else { $Cache }
                    $speechZip = Receive-StudioPackage $asr.cli $speechCache $Download.IsPresent
                    $weights = Receive-StudioPackage $asr.model $speechCache $Download.IsPresent
                    $argsList += @('--speech-archive',$speechZip,'--speech-model',$weights)
                }
            }
        }
        & $env:VIDEO_DIRECTOR_PYTHON -B -E -s -X utf8 (Join-Path $PSScriptRoot 'tools\studio_portable.py') @argsList
        if ($LASTEXITCODE -ne 0) { throw "Setup check returned $LASTEXITCODE. See the message above." }
        if ($Interactive) {
            Write-Host 'Setup complete. Open Start.html for a tour and instructions.' -ForegroundColor Green
            Write-Host ("Agent project folders: " + $layout.clients)
        }
    } finally { $held.Dispose(); Restore-StudioEnvironment $restore }
} catch {
    [Console]::Error.WriteLine("SETUP_FAILED: " + $_.Exception.Message)
    exit 2
}
exit 0
