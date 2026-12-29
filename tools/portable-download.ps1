# Shared by both installers. Works in Windows PowerShell 5.1 and PowerShell 7.
# A partial is data only. Only a verified complete archive can be extracted.
function Assert-StudioPlainPath([string]$Path) {
    $pathName = [IO.Path]::GetFullPath($Path)
    $root = [IO.Path]::GetPathRoot($pathName)
    if ($root -notmatch '^[A-Za-z]:[\\/]' -or [IO.DriveInfo]::new($root).DriveType -eq 'Network') {
        throw 'LOCAL_VOLUME_REQUIRED: choose a local drive.'
    }
    # Walk top down: do not inspect a child through an existing junction.
    $cursor = $root
    foreach ($piece in $pathName.Substring($root.Length).Split('\')) {
        if (!$piece) {continue}
        $cursor = [IO.Path]::Combine($cursor,$piece)
        try {
            $attr = [IO.File]::GetAttributes($cursor)
            if ($attr -band [IO.FileAttributes]::ReparsePoint) { throw "UNSAFE_PATH: linked path refused: $cursor" }
        } catch [System.IO.FileNotFoundException] {break}
          catch [System.IO.DirectoryNotFoundException] {break}
    }
}

function Test-StudioDigest([string]$Path, [string]$Hash, [ref]$Observed) {
    Assert-StudioPlainPath $Path
    if (-not [IO.File]::Exists($Path)) { return $false }
    if ((Get-Item -LiteralPath $Path -Force).LinkType) {throw "UNSAFE_PATH: linked file refused: $Path"}
    # An Agent terminal can pass a PowerShell 7 module path to Windows PowerShell.
    # Use the platform SHA-256 implementation directly and never skip validation.
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($Path)
        try {
            $actual = [BitConverter]::ToString($hasher.ComputeHash($stream)).Replace('-', '')
            if ($Observed) {$Observed.Value=$actual}
            return [string]::Equals($actual, $Hash, [StringComparison]::OrdinalIgnoreCase)
        } finally { $stream.Dispose() }
    } finally { $hasher.Dispose() }
}

function Assert-StudioPackageLock($Package) {
    $model = $Package.name -ceq 'ggml-small.bin'
    if ((!$model -and $Package.name -notmatch '^[a-zA-Z0-9][a-zA-Z0-9._-]+\.zip$') -or
        $Package.sha256 -notmatch '^[a-fA-F0-9]{64}$' -or
        [long]$Package.size -lt 1 -or [long]$Package.size -gt 536870912) { throw 'Invalid package lock.' }
}

function Get-StudioCacheState($Package, [string]$Directory, [bool]$AllowNetwork) {
    Assert-StudioPackageLock $Package
    Assert-StudioPlainPath $Directory
    if ([IO.File]::Exists($Directory)) {throw "DIRECTORY_CHANGED: expected a cache folder at $Directory"}
    $dest = [IO.Path]::Combine($Directory, $Package.name)
    $part = "$dest.part"
    Assert-StudioPlainPath $dest
    Assert-StudioPlainPath $part
    if ([IO.File]::Exists($part) -and (Get-Item -LiteralPath $part -Force).LinkType) {
        throw 'LINKED_PARTIAL: choose a new private archive directory.'
    }
    $result = @{state='MISSING';issue='';download_bytes=[long]$Package.size;partial_bytes=0L}
    if ([IO.File]::Exists($dest) -or [IO.Directory]::Exists($dest)) {
        if (!(Test-StudioDigest $dest $Package.sha256)) { $result.issue='HASH_MISMATCH' }
        elseif (([IO.FileInfo]::new($dest)).Length -ne [long]$Package.size) { $result.issue='SIZE_MISMATCH' }
        if ($result.issue) { $result.state='CORRUPT' }
        else { $result.state='CACHED'; $result.download_bytes=0L }
    } elseif (!$AllowNetwork) {
        $result.issue='OFFLINE_PACKAGE_MISSING'
    } elseif ([IO.File]::Exists($part)) {
        $length=([IO.FileInfo]::new($part)).Length
        $actual=$null
        if ($length -gt $Package.size) { $result.issue='BAD_PARTIAL'; $result.state='CORRUPT' }
        elseif ($length -eq $Package.size -and !(Test-StudioDigest $part $Package.sha256 ([ref]$actual))) {
            $result.issue='PARTIAL_HASH_MISMATCH'; $result.state='CORRUPT'
            $result.partial_sha256=$actual
            $result.partial_bytes=$length
        } else {
            $result.state=if ($length -eq $Package.size) {'CACHED_PARTIAL'} else {'PARTIAL'}
            $result.partial_bytes=$length
            $result.download_bytes-=$length
        }
    } elseif ([IO.Directory]::Exists($part)) { $result.issue='BAD_PARTIAL'; $result.state='CORRUPT' }
    if ($AllowNetwork -and !$result.issue -and $result.download_bytes -and !@($Package.urls | Where-Object {$_}).Count) {
        throw 'No package sources.'
    }
    return $result
}

function Move-StudioRejectedPartial($Package, [string]$Directory, [string]$ExpectedHash) {
    Assert-StudioPackageLock $Package
    $part = [IO.Path]::Combine($Directory, $Package.name + '.part')
    $current=Get-StudioCacheState $Package $Directory $true
    if ($current.issue -ne 'PARTIAL_HASH_MISMATCH' -or !$ExpectedHash -or $current.partial_sha256 -cne $ExpectedHash) {
        throw 'SETUP_PLAN_CHANGED: partial changed after confirmation.'
    }
    $rejected = "$part.rejected-" + [guid]::NewGuid().ToString('N')
    Assert-StudioPlainPath $part
    [IO.File]::Move($part,$rejected)
    return $rejected
}

function Receive-StudioPackage($Package, [string]$Directory, [bool]$AllowNetwork, [long]$MaxDownloadBytes) {
    $cached = Get-StudioCacheState $Package $Directory $AllowNetwork
    $dest = [IO.Path]::Combine($Directory, $Package.name)
    $part = "$dest.part"
    if ($cached.state -eq 'CACHED') {return $dest}
    if ($cached.issue) { throw "$($cached.issue): $dest. Kept the original. Check the file or use another cache." }
    if (!$AllowNetwork) { throw "OFFLINE_PACKAGE_MISSING: $dest" }
    if ($cached.download_bytes -gt $MaxDownloadBytes) {throw 'SETUP_PLAN_CHANGED: cache changed after confirmation.'}
    if ($cached.state -eq 'CACHED_PARTIAL') {
        [IO.File]::Move($part,$dest)
        return $dest
    }
    $model = $Package.name -ceq 'ggml-small.bin'
    $cli = $Package.name -ceq 'whisper-bin-x64.zip'
    $allowed = @('www.python.org','www.gyan.dev','github.com','release-assets.githubusercontent.com','objects.githubusercontent.com')
    if ($cli) { $allowed = @('github.com','api.github.com','release-assets.githubusercontent.com','objects.githubusercontent.com') }
    if ($model) { $allowed = @('huggingface.co','cdn-lfs.huggingface.co','cdn-lfs.hf.co','cas-bridge.xethub.hf.co','us.aws.cdn.hf.co','us-east-1.aws.cdn.hf.co') }
    $urls = @($Package.urls | Where-Object { $_ })
    if (-not $urls.Count) { throw 'No package sources.' }
    [void][IO.Directory]::CreateDirectory($Directory)
    Add-Type -AssemblyName System.Net.Http
    $handler = New-Object Net.Http.HttpClientHandler
    # Follow HTTPS redirects explicitly. Never send credentials.
    $handler.AllowAutoRedirect = $false
    $client = [Net.Http.HttpClient]::new($handler)
    $client.Timeout = [TimeSpan]::FromSeconds(45)
    $oldTls = [Net.ServicePointManager]::SecurityProtocol
    [Net.ServicePointManager]::SecurityProtocol = $oldTls -bor [Net.SecurityProtocolType]::Tls12
    $size = [long]$Package.size
    $step = 4194304L
    $attempt = 0
    try {
        # No truncation, deletion, or execution of unverified content. Share.None
        # prevents a second setup shell from appending to the same partial.
        $file = [IO.File]::Open($part, 'OpenOrCreate', 'ReadWrite', 'None')
        try {
            if ($file.Length -gt $size) { throw "BAD_PARTIAL: $part" }
            if ($size - $file.Length -gt $MaxDownloadBytes) {throw 'SETUP_PLAN_CHANGED: resume position changed.'}
            $file.Position = $file.Length
            $source = 0
            while ($file.Length -lt $size) {
                $offset = $file.Length
                $end = [math]::Min([long]($offset + $step - 1), $size - 1)
                $address = [Uri]$urls[$source % $urls.Count]
                $response = $null
                try {
                    for ($hop = 0; $hop -lt 6; $hop++) {
                        if ($address.Scheme -ne 'https' -or $address.UserInfo -or
                            $address.Host -notin $allowed) {
                            throw 'Unexpected package origin.'
                        }
                        $req = [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::Get, $address)
                        try {
                            $req.Headers.Range = [Net.Http.Headers.RangeHeaderValue]::new($offset, $end)
                            $req.Headers.UserAgent.ParseAdd('DirectorVideoStudio/20')
                            if ($cli -and $address.Host -eq 'api.github.com') {
                                $req.Headers.Accept.ParseAdd('application/octet-stream')
                            }
                            $response = $client.SendAsync($req,[Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
                        } finally { $req.Dispose() }
                        if ([int]$response.StatusCode -notin @(301,302,303,307,308)) { break }
                        $address = [uri]::new($address, $response.Headers.Location)
                        $response.Dispose()
                        $response = $null
                    }
                    if ($null -eq $response) { throw 'Redirect limit reached.' }
                    $range = $response.Content.Headers.ContentRange
                    $bytes = $end - $offset + 1
                    if ([int]$response.StatusCode -eq 206) {
                        if (-not $range -or $range.Unit -ne 'bytes' -or $range.From -ne $offset -or
                            $range.To -ne $end -or $range.Length -ne $size) { throw 'Unexpected byte range.' }
                    } elseif ([int]$response.StatusCode -eq 200 -and $offset -eq 0 -and
                              $response.Content.Headers.ContentLength -eq $size) {
                        $bytes = $size
                    } else { throw "HTTP $([int]$response.StatusCode) or missing resume support." }
                    if ($null -ne $response.Content.Headers.ContentLength -and $response.Content.Headers.ContentLength -ne $bytes) {
                        throw 'Wrong package length.'
                    }
                    $stream = $response.Content.ReadAsStreamAsync().GetAwaiter().GetResult()
                    $buffer = [byte[]]::new(131072)
                    try {
                        while ($bytes -gt 0) {
                            $read = $stream.ReadAsync($buffer, 0, [int][math]::Min([long]$buffer.Length, [long]$bytes))
                            if (-not $read.Wait(30000)) { throw 'Download timed out.' }
                            $count = $read.GetAwaiter().GetResult()
                            if ($count -le 0) { throw 'Early end of package.' }
                            $file.Write($buffer, 0, $count)
                            $bytes -= $count
                        }
                    } finally { $stream.Dispose() }
                    $file.Flush()
                    $attempt = 0
                    [Console]::Error.WriteLine(("{0} {1}%" -f $Package.name, [math]::Floor($file.Length * 100 / $size)))
                } catch {
                    $attempt++
                    $source++
                    if ($attempt -ge 4) { throw "DOWNLOAD_INTERRUPTED: $($Package.name), byte $($file.Length). Retry to resume or use offline mode. $($_.Exception.Message)" }
                    Start-Sleep -Milliseconds (250 * $attempt)
                } finally { if ($response) { $response.Dispose() } }
            }
        } finally { $file.Dispose() }
    } finally {
        $client.Dispose()
        [Net.ServicePointManager]::SecurityProtocol = $oldTls
    }
    if (-not (Test-StudioDigest $part $Package.sha256)) {
        throw "PARTIAL_HASH_MISMATCH: $($Package.name). Kept $part. Run setup again to review recovery."
    }
    [IO.File]::Move($part,$dest)
    return $dest
}
