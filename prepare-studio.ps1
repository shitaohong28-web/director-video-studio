# Run in a separate PowerShell process. No admin, PATH change or system package manager.
[CmdletBinding()]
param(
    [ValidateSet('Text','Preview','Speech')][string]$Mode = 'Preview',
    [string]$Cache,
    [string]$SpeechFrom,
    [switch]$RepairSpeech,
    [switch]$Download,
    [switch]$DryRun,
    [string]$ExpectedPlan,
    [switch]$QuarantinePartial,
    [switch]$Interactive
)
$ErrorActionPreference='Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
. (Join-Path $PSScriptRoot 'tools\portable-paths.ps1')

function Test-StudioContents([string]$Folder,[string[]]$Names) {
    Assert-StudioPlainPath $Folder
    if (![IO.Directory]::Exists($Folder)) {return $false}
    $entries=@(Get-ChildItem -LiteralPath $Folder -Force)
    $matchesNames=$entries.Count -eq $Names.Count
    foreach ($item in $entries) {
        if ($item.LinkType -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'UNSAFE_PATH: linked runtime entry.'
        }
        if ($Names -cnotcontains $item.Name) {$matchesNames=$false}
    }
    return $matchesNames
}

# Mirror the installed layouts verified by studio_portable and studio_speech_runtime.
# Return an issue code for damaged files. Unsafe paths must stop even a repair.
function Get-StudioRuntimeIssue($Id,$Root,$Spec,[bool]$Importing) {
    Assert-StudioPlainPath $Root
    if (![IO.Directory]::Exists($Root)) {
        if ([IO.File]::Exists($Root)) {return 'DIRECTORY_CHANGED'}
        return 'ABSENT'
    }
    if ($Id -eq 'python') {
        try {Assert-StudioPython @{python=$Root} @{python=$Spec}}
        catch {
            if ($_.Exception.Message -match '^(PYTHON_FILES_CHANGED|PYTHON_HASH_MISMATCH):') {return $Matches[1]}
            throw
        }
        return ''
    }
    if ($Id -eq 'preview') {
        $bin=Join-Path $Root 'ffmpeg'
        if (!(Test-StudioContents $Root @('ffmpeg','LICENSE','installed-tools.json')) -or
            !(Test-StudioContents $bin @('ffmpeg.exe','ffprobe.exe'))) {return 'MEDIA_FILES_CHANGED'}
        $manifest=Join-Path $Root 'installed-tools.json'
        if (![IO.File]::Exists($manifest) -or ([IO.FileInfo]::new($manifest)).Length -gt 1MB) {return 'MEDIA_FILES_CHANGED'}
        try {$installed=Get-Content -LiteralPath $manifest -Encoding UTF8 -Raw | ConvertFrom-Json}
        catch {return 'MEDIA_FILES_CHANGED'}
        if ($installed.scope -ne 'interview-preview' -or @($installed.files).Count -ne 2) {return 'MEDIA_FILES_CHANGED'}
    } else {
        if (!$Importing -and !(Test-StudioContents $Root @('bin','models'))) {return 'SPEECH_FILES_CHANGED'}
        if ($Id -eq 'model') {
            $models=Join-Path $Root 'models'
            if (!$Importing -and !(Test-StudioContents $models @($Spec.name))) {return 'SPEECH_FILES_CHANGED'}
            $file=Join-Path $models $Spec.name
            if (!(Test-StudioDigest $file $Spec.sha256) -or ([IO.FileInfo]::new($file)).Length -ne $Spec.size) {
                return 'SPEECH_HASH_MISMATCH'
            }
            return ''
        }
        $bin=Join-Path $Root 'bin'
        if (!$Importing -and !(Test-StudioContents $bin @($Spec.files.PSObject.Properties.Name))) {return 'SPEECH_FILES_CHANGED'}
    }
    foreach ($entry in $Spec.files.PSObject.Properties) {
        $name=[IO.Path]::GetFileName($entry.Name)
        if ($name -notmatch '^[\w.-]+$' -or $name -in @('.','..')) {throw 'Invalid file lock.'}
        $file=if ($Id -eq 'preview' -and $name -ceq 'LICENSE') {Join-Path $Root $name} else {Join-Path $bin $name}
        if (!(Test-StudioDigest $file $entry.Value)) {return 'RUNTIME_HASH_MISMATCH'}
        if ($Id -eq 'preview' -and $name -cne 'LICENSE') {
            $matched=@($installed.files | Where-Object {
                $_.path -is [string] -and $_.path.Replace('\','/').EndsWith("/ffmpeg/$name") -and $_.sha256 -ceq $entry.Value
            })
            if ($matched.Count -ne 1) {return 'MEDIA_FILES_CHANGED'}
        }
    }
    return ''
}

function Get-StudioConfigState($Layout,[string]$Config,[string]$Mode) {
    # Only the selected config is bound to this setup, as in studio_portable.verify_bindings.
    Assert-StudioPlainPath $Config
    $state=[ordered]@{status='NEW';sha256='';issue=''}
    if (![IO.File]::Exists($Config) -and ![IO.Directory]::Exists($Config)) {return $state}
    $state.status='CORRUPT'
    $state.issue='CORRUPT_EXISTING_CONFIG'
    $item=Get-Item -LiteralPath $Config -Force
    if ($item.LinkType -or $item.PSIsContainer -or $item.Length -gt 2MB) {return $state}
    try {
        $bytes=[IO.File]::ReadAllBytes($Config)
        $hasher=[Security.Cryptography.SHA256]::Create()
        try {$state.sha256=[BitConverter]::ToString($hasher.ComputeHash($bytes)).Replace('-','')}
        finally {$hasher.Dispose()}
        $raw=[Text.UTF8Encoding]::new($false,$true).GetString($bytes).TrimStart([char]0xFEFF)
        if (!$raw.TrimStart().StartsWith('{')) {return $state}
        $doc=$raw | ConvertFrom-Json
        # ConvertFrom-Json silently collapses repeated keys. Reject duplicates at
        # every object depth before accepting bytes that read_config would refuse.
        Add-Type -AssemblyName System.Runtime.Serialization
        $reader=[Runtime.Serialization.Json.JsonReaderWriterFactory]::CreateJsonReader(
            [Text.Encoding]::UTF8.GetBytes($raw),[Xml.XmlDictionaryReaderQuotas]::new())
        try {
            $objects=@{}
            while ($reader.Read()) {
                if ($reader.NodeType -ne [Xml.XmlNodeType]::Element) {continue}
                $depth=$reader.Depth
                $parent=$objects[($depth-1)]
                if ($null -ne $parent) {
                    $name=if ($reader.GetAttribute('item')) {$reader.GetAttribute('item')} else {$reader.LocalName}
                    if (!$parent.Add($name)) {return $state}
                }
                $objects[$depth]=$null
                if ($reader.GetAttribute('type') -eq 'object') {$objects[$depth]=[Collections.Generic.HashSet[string]]::new()}
            }
        } finally {$reader.Dispose()}
        $expected=[ordered]@{code_root=$PSScriptRoot;python=Join-Path $Layout.python 'python.exe';production_root=Join-Path $Layout.site 'work'}
        if ($Mode -ne 'Text') {$expected.installed_runtime=$Layout.media}
        foreach ($key in $expected.Keys) {
            $value=$doc.$key
            if ($doc.PSObject.Properties.Name -cnotcontains $key -or $value -isnot [string] -or
                $value -notmatch '^[a-z]:[\\/]' -or $value -match '[\\/]\.\.([\\/]|$)' -or
                [IO.Path]::GetFullPath($value).TrimEnd('\') -ine $expected[$key]) {
                $state.status='CONFLICT'
                $state.issue="CONFIG_CONFLICT: $key"
                return $state
            }
        }
    } catch {return $state}
    $state.status='VERIFIED'
    $state.issue=''
    return $state
}

function Get-StudioInstallPlan($Layout,$Specs,$Folders,$Runtime,$Mode,$Config,[bool]$Online,$SpeechFrom,[bool]$Repair) {
    $checks=@{}
    foreach ($id in $Specs.Keys) {
        Assert-StudioPackageLock $Specs[$id]
        $checks[$id]=Get-StudioRuntimeIssue $id $Runtime[$id] $Specs[$id] $false
    }
    $replace=$Repair -and ($checks.cli -or $checks.model) -and $checks.cli -notin @('ABSENT','DIRECTORY_CHANGED')
    $issues=@()
    $configState=Get-StudioConfigState $Layout $Config $Mode
    if ($configState.issue) {$issues+=$configState.issue}
    # The local worker grants temporary permissions to both trees. The offline
    # package directory is only read by setup and need not support Windows ACLs.
    $volumes=[ordered]@{source=Get-StudioFileSystem $PSScriptRoot;target=Get-StudioFileSystem $Layout.base}
    $aclBlocked=@()
    foreach ($key in $volumes.Keys) {
        if ($volumes[$key] -in @('FAT','FAT12','FAT16','FAT32','exFAT','CDFS')) {$aclBlocked+=$key}
    }
    if ($Mode -ne 'Text' -and $aclBlocked.Count) {
        $issues+=('PERSISTENT_ACL_REQUIRED: use local NTFS for '+($aclBlocked -join ' and ')+
            ' (source '+$volumes.source+', target '+$volumes.target+'). Text mode is available.')
    }
    $dependencies=@()
    $remaining=0L
    # Conservative, incremental peak on the target drive. The media installer
    # temporarily keeps both raw executables and their verified mirror.
    $required=8MB
    $mediaBytes=0L
    $speechBytes=0L
    foreach ($id in $Specs.Keys) {
        $spec=$Specs[$id]
        $voice=$id -in @('cli','model')
        $existing=if (!$checks[$id]) {'INSTALLED'} elseif ($checks[$id] -eq 'ABSENT') {'ABSENT'} else {'CORRUPT'}
        $row=[ordered]@{id=$id;name=$spec.name;size_bytes=[long]$spec.size;sha256=$spec.sha256;
            installed=$existing;state=$existing;source_directory=$Runtime[$id];issue='';partial_bytes=0L;download_bytes=0L}
        if ($existing -eq 'ABSENT' -or ($voice -and $replace)) {
            if ($voice -and $SpeechFrom) {
                $row.source_directory=$SpeechFrom
                $problem=Get-StudioRuntimeIssue $id $SpeechFrom $spec $true
                if ($problem) {
                    $row.state=if ($problem -eq 'ABSENT') {'MISSING'} else {'CORRUPT'}
                    $row.issue='SPEECH_IMPORT_INVALID'
                } else {$row.state='IMPORTED'}
            } else {
                $row.source_directory=$Folders[$id]
                $fromCache=Get-StudioCacheState $spec $row.source_directory $Online
                # A valid flat package may coexist with an incomplete versioned
                # cache. Choose per component, never mix unverified partials.
                if ($voice -and $fromCache.state -ne 'CACHED') {
                    $flat=Get-StudioCacheState $spec $Folders.python $false
                    if ($flat.state -eq 'CACHED' -or (!$Online -and $fromCache.state -eq 'MISSING')) {
                        $row.source_directory=$Folders.python
                        $fromCache=$flat
                    }
                }
                foreach ($key in $fromCache.Keys) {$row[$key]=$fromCache[$key]}
            }
            switch ($id) {
                'python'  {$required+=4L*$spec.size}
                'preview' {$mediaBytes=3L*$spec.size}
                'model'   {$speechBytes=[long]$spec.size+64MB}
            }
        } elseif ($existing -eq 'CORRUPT') {
            $row.issue=if ($voice -and $checks[$id] -ne 'DIRECTORY_CHANGED') {'SPEECH_REPAIR_REQUIRED'} else {$checks[$id]}
        }
        if ($row.issue) {$issues+=("$($row.issue): "+$row.name)}
        $remaining+=$row.download_bytes
        $dependencies+=$row
    }
    # Python remains installed. The raw media copy is gone when speech staging begins.
    $required+=$mediaBytes+[math]::Max($mediaBytes,$speechBytes)
    if ($Online) {$required+=$remaining}
    $free=Get-StudioFreeSpace $Layout.base
    $spaceOk=$free -ge $required
    if (!$spaceOk) {$issues+=('DISK_SPACE: {0} MiB free, reserve about {1} MiB on {2}' -f
        [math]::Floor($free/1MB),[math]::Ceiling($required/1MB),[IO.Path]::GetPathRoot($Layout.base))}
    $plan=[ordered]@{status='DRY_RUN';mode=$Mode;config=$Config;cache=$Folders.python;target=$Layout.base;
        config_state=$configState;filesystems=$volumes;media_acl_unsupported=$aclBlocked;
        network_used=$false;download_allowed=$Online;repair_speech=$replace;
        packages=@(foreach ($id in $Specs.Keys) {if (!$SpeechFrom -or $id -notin @('cli','model')) {$Specs[$id].name}});
        dependencies=$dependencies;download_bytes=$remaining;required_bytes=$required}
    $plan.can_quarantine=$Online -and $issues.Count -eq 1 -and $issues[0] -like 'PARTIAL_HASH_MISMATCH:*'
    # Bind the GUI confirmation to the same files, amounts and destination.
    # Available space can change and is checked independently on every run.
    $hasher=[Security.Cryptography.SHA256]::Create()
    try {
        $raw=[Text.Encoding]::UTF8.GetBytes(($plan | ConvertTo-Json -Depth 5 -Compress))
        $plan.plan_id=[BitConverter]::ToString($hasher.ComputeHash($raw)).Replace('-','')
    } finally {$hasher.Dispose()}
    $plan.available_bytes=$free
    $plan.space_ok=$spaceOk
    $plan.issues=$issues
    $plan.ready=$issues.Count -eq 0
    return $plan
}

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
        Write-Host '  6  Text planning from local Python ZIP only'
        Write-Host '  0  Cancel'
        Write-Host 'Sources: python.org / Gyan.dev / GitHub GyanD. Option 4 adds GitHub ggml-org and Hugging Face ggerganov. No API keys.'
        Write-Host 'License details: DEPENDENCIES.md. Nothing is installed system-wide.'
        Write-Host ("Private directory: " + $layout.base)
        $choice = Read-Host 'Choose 1, 2 or 4 to download missing files, 3, 5 or 6 for offline'
        switch ($choice) {
            '1' { $Mode='Preview'; $Download=$true }
            '2' { $Mode='Text'; $Download=$true }
            '3' { $Mode='Preview'; $Download=$false; $Cache=(Read-Host 'Folder containing both ZIPs').Trim().Trim([char]34) }
            '4' { $Mode='Speech'; $Download=$true }
            '5' { $Mode='Speech'; $Download=$false; $Cache=(Read-Host 'Folder containing all ZIPs and ggml-small.bin').Trim().Trim([char]34) }
            '6' { $Mode='Text'; $Download=$false; $Cache=(Read-Host 'Folder containing the Python ZIP').Trim().Trim([char]34) }
            default { Write-Host 'Cancelled. No files changed.'; exit 0 }
        }
    }
    if ($Cache) {
        if ($Download) { throw 'Choose either -Cache (offline) or -Download.' }
        $Cache = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Cache)
        Assert-StudioPlainPath $Cache
        if (-not [IO.Directory]::Exists($Cache)) { throw 'Cache must be an existing directory.' }
    } else { $Cache = $layout.cache }
    $speech = $Mode -eq 'Speech'
    if ($RepairSpeech -and !$speech) { throw 'Use -Mode Speech to repair speech components.' }
    if ($SpeechFrom -and !$speech) { throw 'Use -Mode Speech when importing an existing Whisper runtime.' }
    $specs=[ordered]@{python=$lock.python}
    $folders=@{python=$Cache;preview=$Cache}
    $runtime=@{python=$layout.python;preview=$layout.media}
    if ($Mode -ne 'Text') {$specs.preview=$lock.preview}
    if ($speech) {
        $speechLock=Join-Path $PSScriptRoot 'tools\speech-lock.json'
        Assert-StudioPlainPath $speechLock
        $asr = Get-Content -LiteralPath $speechLock -Encoding UTF8 -Raw | ConvertFrom-Json
        if ($SpeechFrom) {
            $SpeechFrom=$ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($SpeechFrom)
            Assert-StudioPlainPath $SpeechFrom
        }
        # Upstream reuses ZIP filenames across releases. Keep private downloads versioned.
        $versioned=Join-Path $Cache 'whisper-1.9.2'
        foreach ($id in @('cli','model')) {
            $runtime[$id]=Join-Path $layout.base 'whisper-1.9.2'
            $specs[$id]=$asr.$id
            $folders[$id]=$versioned
        }
    }
    $config = if ($Mode -ne 'Text') { $layout.preview } else { $layout.text }
    $gate = Join-Path $layout.base 'setup.lock'
    Assert-StudioPlainPath $gate
    $busy='SETUP_BUSY_OR_DENIED: check folder access and close other setup processes.'
    if ([IO.Directory]::Exists($gate) -or [IO.File]::Exists($layout.base)) {throw $busy}
    if ([IO.File]::Exists($gate)) {
        if ((Get-Item -LiteralPath $gate -Force).LinkType) {throw 'UNSAFE_PATH: linked setup lock.'}
        try {[IO.File]::Open($gate,'Open','Read','None').Dispose()} catch {throw $busy}
    }
    $plan=Get-StudioInstallPlan $layout $specs $folders $runtime $Mode $config ([bool]$Download) $SpeechFrom ([bool]$RepairSpeech)
    if ($DryRun) {
        $plan | ConvertTo-Json -Depth 5
        exit 0
    }
    if ($ExpectedPlan -and $ExpectedPlan -cne $plan.plan_id) {throw 'SETUP_PLAN_CHANGED: check the new plan before continuing.'}
    if ($QuarantinePartial -and (!$ExpectedPlan -or !$plan.can_quarantine)) {
        throw 'PARTIAL_CONSENT_REQUIRED: review the online dry run and provide its matching -ExpectedPlan.'
    }
    if ($Interactive) {
        foreach ($item in $plan.dependencies) {Write-Host ('  {0,-15} {1}' -f $item.state,$item.name)}
        if ($plan.media_acl_unsupported.Count) {Write-Host 'Media isolation needs persistent ACLs. Use a local NTFS drive for the studio files and tool directory. Text mode is available.'}
        Write-Host ('Missing packages: {0} MiB. Estimated free space needed: {1} MiB. Available: {2} MiB.' -f
            [math]::Ceiling($plan.download_bytes/1MB),[math]::Ceiling($plan.required_bytes/1MB),[math]::Floor($plan.available_bytes/1MB))
    }
    if (!$plan.ready) {
        if (!$plan.can_quarantine) {
            throw (($plan.issues -join ' | ') + ". Keep originals. Supply missing or replacement files in a plain local -Cache folder, use -RepairSpeech for a damaged speech runtime, or choose a fresh DVS_PORTABLE_ROOT with enough free space.")
        }
        if (!$QuarantinePartial -and !$Interactive) {
            throw ($plan.issues[0] + '. No changes. Use Setup.cmd or review -Download -DryRun and pass -QuarantinePartial -ExpectedPlan with that plan_id.')
        }
    }
    if ($Interactive) {
        $prompt=if ($plan.ready) {'Apply this plan? [y/N]'} else {'Keep corrupt partial under a rejected filename for a clean retry? [y/N]'}
        if ((Read-Host $prompt) -ne 'y') {
            Write-Host 'Cancelled. No files changed.'
            exit 0
        }
        if ((Get-StudioFreeSpace $layout.base) -lt $plan.required_bytes) {throw 'DISK_SPACE: free space changed during confirmation.'}
    }
    Assert-StudioPlainPath $layout.base
    [void][IO.Directory]::CreateDirectory($layout.base)
    Assert-StudioPlainPath $gate
    try { $held = [IO.File]::Open($gate,'OpenOrCreate','ReadWrite','None') }
    catch { throw $busy }
    $restore = Save-StudioEnvironment
    try {
        $currentConfig=Get-StudioConfigState $layout $config $Mode
        if ($currentConfig.issue -or $currentConfig.sha256 -cne $plan.config_state.sha256) {
            throw 'SETUP_PLAN_CHANGED: existing configuration changed before setup.'
        }
        if ($plan.can_quarantine) {
            $bad=$plan.dependencies | Where-Object {$_.issue -eq 'PARTIAL_HASH_MISMATCH'}
            $backup=Move-StudioRejectedPartial $specs[$bad.id] $bad.source_directory $bad.partial_sha256
            if ($Interactive) {Write-Host ("Kept the partial at $backup. Run setup again to review a new plan.")}
            else {[ordered]@{status='PARTIAL_QUARANTINED';plan_id=$plan.plan_id;network_used=$false;backup=$backup} | ConvertTo-Json}
            exit 0
        }
        # Fetch and verify everything before expanding even the first runtime.
        $archives=@{}
        foreach ($item in $plan.dependencies) {
            if ($item.state -in @('INSTALLED','IMPORTED')) {continue}
            $id=$item.id
            $allowFetch=$Download -and $item.state -ne 'CACHED'
            $archives[$id]=Receive-StudioPackage $specs[$id] $item.source_directory $allowFetch $item.download_bytes
        }
        $staging=$plan.required_bytes
        if ($Download) {$staging-=$plan.download_bytes}
        if ((Get-StudioFreeSpace $layout.base) -lt $staging) {throw 'DISK_SPACE: keep the cache and free up space before retrying.'}
        if ($archives.python) {Install-StudioPython $layout $lock $archives.python}
        Assert-StudioPython $layout $lock
        Set-StudioPortableSession $layout $config
        $installMode = if($speech){'preview'}else{$Mode.ToLowerInvariant()}
        $argsList = @('--site',$layout.site,'--mode',$installMode)
        if ($Mode -ne 'Text') {
            $argsList += @('--media-root',$layout.media)
            if ($archives.preview) {$argsList += @('--archive',$archives.preview)}
        }
        if ($speech) {
            $argsList += '--speech'
            if ($plan.repair_speech) { $argsList += '--repair-speech' }
            if ($SpeechFrom) {$argsList += @('--speech-from',$SpeechFrom)}
            elseif ($archives.cli) {$argsList += @('--speech-archive',$archives.cli,'--speech-model',$archives.model)}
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
