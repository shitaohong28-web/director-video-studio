# Shared by both installers. Works in Windows PowerShell 5.1 and PowerShell 7.
# A partial is data only. Only a verified complete archive can be extracted.
function Assert-StudioPlainPath([string]$Path) {
    $pathName = [IO.Path]::GetFullPath($Path)
    $root = [IO.Path]::GetPathRoot($pathName)
    if ($root -notmatch '^[A-Za-z]:[\\/]' -or [IO.DriveInfo]::new($root).DriveType -eq 'Network') {
        throw 'LOCAL_VOLUME_REQUIRED: choose a local drive.'
    }
    while ($pathName) {
        try {
            $attr = [IO.File]::GetAttributes($pathName)
            if ($attr -band [IO.FileAttributes]::ReparsePoint) { throw "Linked path refused: $pathName" }
        } catch [System.IO.FileNotFoundException] {
        } catch [System.IO.DirectoryNotFoundException] {}
        $parent = [IO.Path]::GetDirectoryName($pathName)
        if ($parent -eq $pathName) { break }
        $pathName = $parent
    }
}

function Test-StudioDigest([string]$Path, [string]$Hash) {
    Assert-StudioPlainPath $Path
    if (-not [IO.File]::Exists($Path)) { return $false }
    # An Agent terminal can pass a PowerShell 7 module path to Windows PowerShell.
    # Use the platform SHA-256 implementation directly and never skip validation.
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($Path)
        try {
            $actual = [BitConverter]::ToString($hasher.ComputeHash($stream)).Replace('-', '')
            return [string]::Equals($actual, $Hash, [StringComparison]::OrdinalIgnoreCase)
        } finally { $stream.Dispose() }
    } finally { $hasher.Dispose() }
}

function Receive-StudioPackage($Package, [string]$Directory, [bool]$AllowNetwork) {
    $model = $Package.name -ceq 'ggml-small.bin'
    $cli = $Package.name -ceq 'whisper-bin-x64.zip'
    if ((!$model -and $Package.name -notmatch '^[a-zA-Z0-9][a-zA-Z0-9._-]+\.zip$') -or
        $Package.sha256 -notmatch '^[a-fA-F0-9]{64}$' -or
        [long]$Package.size -lt 1 -or [long]$Package.size -gt 536870912) { throw 'Invalid package lock.' }
    $allowed = @('www.python.org','www.gyan.dev','github.com','release-assets.githubusercontent.com','objects.githubusercontent.com')
    if ($cli) { $allowed = @('github.com','api.github.com','release-assets.githubusercontent.com','objects.githubusercontent.com') }
    if ($model) { $allowed = @('huggingface.co','cdn-lfs.huggingface.co','cdn-lfs.hf.co','cas-bridge.xethub.hf.co','us.aws.cdn.hf.co','us-east-1.aws.cdn.hf.co') }
    $dest = [IO.Path]::Combine($Directory, $Package.name)
    $part = "$dest.part"
    Assert-StudioPlainPath $dest
    Assert-StudioPlainPath $part
    if ([IO.File]::Exists($part) -and (Get-Item -LiteralPath $part -Force).LinkType) {
        throw 'LINKED_PARTIAL: choose a new private archive directory.'
    }
    if (Test-StudioDigest $dest $Package.sha256) {
        if (([IO.FileInfo]::new($dest)).Length -ne [long]$Package.size) { throw "SIZE_MISMATCH: $dest" }
        return $dest
    }
    if ([IO.File]::Exists($dest)) { throw "HASH_MISMATCH: $dest. Kept the original. Check the file or use another cache." }
    if (-not $AllowNetwork) { throw "OFFLINE_PACKAGE_MISSING: $dest" }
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
        # Quarantine just our own temporary archive. A later retry can start clean.
        $rejected = "$part.rejected-" + [guid]::NewGuid().ToString('N')
        [IO.File]::Move($part,$rejected)
        throw "HASH_MISMATCH: $($Package.name). Kept untrusted bytes at $rejected."
    }
    [IO.File]::Move($part,$dest)
    return $dest
}
