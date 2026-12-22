param([Parameter(Mandatory=$true)][string]$Job)
$ErrorActionPreference = 'Stop'
$edgePrivateHome = if ($env:VIDEO_DIRECTOR_HOME) { $env:VIDEO_DIRECTOR_HOME } else { Join-Path $env:USERPROFILE '.video-director' }
$edgeStateDir = if ($env:VIDEO_DIRECTOR_EDGE_STATE) { $env:VIDEO_DIRECTOR_EDGE_STATE } else { Join-Path $edgePrivateHome 'browser-edge' }
$edgeRuntimePath = Join-Path $edgeStateDir 'runtime.json'
$edgeProfile = Join-Path $edgeStateDir 'profile'
$edgeExe = if ($env:VIDEO_DIRECTOR_EDGE_EXE) { $env:VIDEO_DIRECTOR_EDGE_EXE } else { Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe' }
$edgePort = 9338
$edgeJob = (Resolve-Path -LiteralPath $Job).Path
$edgeJobManifest = Get-Content -LiteralPath (Join-Path $edgeJob 'job_manifest.json') -Raw | ConvertFrom-Json
if ($edgeJobManifest.state -eq 'FINALIZED') { throw 'FINALIZED_JOB_READ_ONLY' }
if (!(Test-Path -LiteralPath $edgeExe)) { throw 'EDGE_NOT_INSTALLED' }
New-Item -ItemType Directory -Path $edgeStateDir -Force | Out-Null
New-Item -ItemType Directory -Path $edgeProfile -Force | Out-Null
$edgeHandoffPath = Join-Path $edgeJob 'browser_handoff.json'
if (Test-Path -LiteralPath $edgeHandoffPath) {
    $edgePreviousHandoff = Get-Content -LiteralPath $edgeHandoffPath -Raw | ConvertFrom-Json
    if ($edgePreviousHandoff.status -eq 'BLOCKED') { throw 'HANDOFF_BLOCKED_NO_AUTOMATIC_RESTART' }
    if ($edgePreviousHandoff.status -eq 'ACTIVE') { throw 'HANDOFF_ALREADY_ACTIVE_USE_EXISTING_SESSION' }
}
if (Test-Path -LiteralPath $edgeRuntimePath) {
    $edgeRuntime = Get-Content -LiteralPath $edgeRuntimePath -Raw | ConvertFrom-Json
    $edgeProcess = Get-CimInstance Win32_Process -Filter "ProcessId=$($edgeRuntime.pid)"
    if (!$edgeProcess -or $edgeProcess.ExecutablePath -ne $edgeExe -or !$edgeProcess.CommandLine.Contains($edgeProfile)) {
        throw 'EDGE_SESSION_ENDED_NO_AUTOMATIC_RESTART'
    }
} else {
    if (Get-NetTCPConnection -LocalPort $edgePort -State Listen -ErrorAction SilentlyContinue) { throw 'EDGE_CDP_PORT_ALREADY_IN_USE' }
    $edgeArguments = @('--remote-debugging-address=127.0.0.1', "--remote-debugging-port=$edgePort", ('--user-data-dir="'+$edgeProfile+'"'), '--no-first-run', '--no-default-browser-check', '--disable-backgrounding-occluded-windows', '--new-window', '--window-size=1295,758', 'about:blank')
    $edgeLaunched = Start-Process -FilePath $edgeExe -ArgumentList $edgeArguments -WindowStyle Minimized -PassThru
    # A bounded readiness probe checks the listener only, never opens a website.
    $edgeReady = $false
    for ($edgeProbe = 0; $edgeProbe -lt 20; $edgeProbe++) {
        $edgeListener = @(Get-NetTCPConnection -LocalPort $edgePort -State Listen -ErrorAction SilentlyContinue)
        if ($edgeListener.Count -gt 0) { $edgeReady = $true; break }
        Start-Sleep -Milliseconds 250
    }
    if (!$edgeReady) { throw 'EDGE_CDP_LISTENER_NOT_READY_NO_RELAUNCH' }
    if ($edgeListener.Count -ne 1 -or $edgeListener[0].LocalAddress -ne '127.0.0.1') { throw 'EDGE_CDP_NOT_LOOPBACK_ONLY' }
    $edgeProcess = Get-CimInstance Win32_Process -Filter "ProcessId=$($edgeListener[0].OwningProcess)"
    if ($edgeProcess.ExecutablePath -ne $edgeExe -or !$edgeProcess.CommandLine.Contains($edgeProfile)) { throw 'EDGE_PROCESS_IDENTITY_MISMATCH' }
    $edgeRuntime = @{schema_version=1;browser='Microsoft Edge';pid=$edgeProcess.ProcessId;session_id=$edgeProcess.SessionId;executable=$edgeExe;profile=$edgeProfile;cdp="http://127.0.0.1:$edgePort";started_at=[DateTime]::UtcNow.ToString('o');session_id_token=[guid]::NewGuid().ToString();initial_page='about:blank';target_navigation_by_agent=$false}
    $edgeRuntime | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $edgeRuntimePath -Encoding utf8
}
$edgeListener = @(Get-NetTCPConnection -LocalPort $edgePort -State Listen -ErrorAction SilentlyContinue)
if ($edgeListener.Count -ne 1 -or $edgeListener[0].LocalAddress -ne '127.0.0.1' -or $edgeListener[0].OwningProcess -ne $edgeRuntime.pid) { throw 'EDGE_LISTENER_SESSION_MISMATCH' }
$edgeHandoff = @{schema_version=1;browser='Microsoft Edge';status='WAITING_HUMAN_HANDOFF';expected_url=$edgeJobManifest.source_url;expected_video_id=$edgeJobManifest.identity.video_id;runtime_path=$edgeRuntimePath;session_id_token=$edgeRuntime.session_id_token;prepared_at=[DateTime]::UtcNow.ToString('o');human_handoff=$null;target=$null;checkpoint='edge_blank_ready_waiting_human_open_and_takeover';error=$null;audit=@(@{at=[DateTime]::UtcNow.ToString('o');action='edge_prepared_without_target_navigation'})}
$edgeHandoff | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $edgeHandoffPath -Encoding utf8
# Browser metadata confirms a real CDP connection, without reading a page.
$edgeVersion = Invoke-RestMethod -Uri "$($edgeRuntime.cdp)/json/version" -TimeoutSec 5
@{status='WAITING_HUMAN_HANDOFF';browser='Microsoft Edge';pid=$edgeRuntime.pid;cdp=$edgeRuntime.cdp;cdp_product=$edgeVersion.Browser;user_agent=$edgeVersion.'User-Agent';listener='127.0.0.1';target_opened_by_agent=$false;instruction='请在这个专用 Edge 窗口亲自打开目标视频，完成登录/验证并确认正常播放，然后回复：接管';handoff_path=$edgeHandoffPath} | ConvertTo-Json -Depth 5
