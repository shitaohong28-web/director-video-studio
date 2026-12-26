# Windows PowerShell 5.1, inbox WPF. All work runs in a separate, hidden child.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework,PresentationCore,WindowsBase
. (Join-Path $PSScriptRoot 'portable-paths.ps1')
$SourceRoot = Split-Path $PSScriptRoot -Parent
$PowerShell51 = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
$Markup = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
 xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml" Title="Director Video Studio"
 Width="1052" Height="728" MinWidth="800" MinHeight="520" Background="#F4F4EE"
 WindowStartupLocation="CenterScreen" FontFamily="Microsoft YaHei UI,Segoe UI"
 FontSize="15" Foreground="#163A36" UseLayoutRounding="True">
 <Window.Resources>
  <Style TargetType="TextBlock">
   <Setter Property="VerticalAlignment" Value="Center"/><Setter Property="TextWrapping" Value="Wrap"/>
  </Style>
  <Style TargetType="Button">
   <Setter Property="Padding" Value="17,10"/><Setter Property="Background" Value="#E2EDE6"/>
   <Setter Property="Foreground" Value="#114F45"/><Setter Property="FontWeight" Value="SemiBold"/>
   <Setter Property="Cursor" Value="Hand"/><Setter Property="Margin" Value="0,0,10,0"/>
   <Setter Property="Template">
    <Setter.Value>
     <ControlTemplate TargetType="Button">
      <Border Background="{TemplateBinding Background}" CornerRadius="7" Padding="{TemplateBinding Padding}" x:Name="buttonSurface">
        <ContentPresenter HorizontalAlignment="{TemplateBinding HorizontalContentAlignment}" VerticalAlignment="Center" RecognizesAccessKey="True"/>
      </Border>
      <ControlTemplate.Triggers>
       <Trigger Property="IsMouseOver" Value="True"><Setter TargetName="buttonSurface" Property="Opacity" Value=".82"/></Trigger>
       <Trigger Property="IsPressed" Value="True"><Setter TargetName="buttonSurface" Property="Opacity" Value=".65"/></Trigger>
       <Trigger Property="IsEnabled" Value="False"><Setter Property="Opacity" Value=".46"/><Setter Property="Cursor" Value="Arrow"/></Trigger>
       <Trigger Property="IsKeyboardFocused" Value="True"><Setter TargetName="buttonSurface" Property="BorderBrush" Value="#D96D2A"/><Setter TargetName="buttonSurface" Property="BorderThickness" Value="2"/></Trigger>
      </ControlTemplate.Triggers>
     </ControlTemplate>
    </Setter.Value>
   </Setter>
  </Style>
  <Style TargetType="Button" x:Key="Primary" BasedOn="{StaticResource {x:Type Button}}">
   <Setter Property="Background" Value="#10584E"/><Setter Property="Foreground" Value="White"/>
  </Style>
  <Style TargetType="Button" x:Key="Nav" BasedOn="{StaticResource {x:Type Button}}">
   <Setter Property="Background" Value="#103635"/><Setter Property="Foreground" Value="#D1E6DD"/>
   <Setter Property="HorizontalContentAlignment" Value="Left"/><Setter Property="Padding" Value="16,13"/>
   <Setter Property="Margin" Value="0,0,0,6"/>
  </Style>
  <Style TargetType="TextBlock" x:Key="Title" BasedOn="{StaticResource {x:Type TextBlock}}">
   <Setter Property="FontSize" Value="31"/><Setter Property="FontWeight" Value="Bold"/><Setter Property="Margin" Value="0,0,0,7"/>
  </Style>
  <Style TargetType="TextBlock" x:Key="H2" BasedOn="{StaticResource {x:Type TextBlock}}">
   <Setter Property="FontSize" Value="18"/><Setter Property="FontWeight" Value="DemiBold"/><Setter Property="Margin" Value="0,0,0,9"/>
  </Style>
  <Style TargetType="TextBlock" x:Key="Copy" BasedOn="{StaticResource {x:Type TextBlock}}">
   <Setter Property="Foreground" Value="#496860"/><Setter Property="LineHeight" Value="24"/>
   <Setter Property="Margin" Value="0,0,0,16"/>
  </Style>
  <Style TargetType="Border" x:Key="Card"><Setter Property="Background" Value="#FFFEFA"/>
   <Setter Property="BorderBrush" Value="#D6DED5"/><Setter Property="BorderThickness" Value="1"/>
   <Setter Property="CornerRadius" Value="12"/><Setter Property="Margin" Value="0,0,0,14"/>
   <Setter Property="Padding" Value="21,18"/>
  </Style>
  <Style TargetType="TextBox"><Setter Property="Padding" Value="10,7"/><Setter Property="Background" Value="#F4F6F0"/>
   <Setter Property="BorderBrush" Value="#AAC0B6"/><Setter Property="Foreground" Value="#143939"/>
   <Setter Property="VerticalContentAlignment" Value="Center"/><Setter Property="Margin" Value="0,0,12,0"/>
  </Style>
 </Window.Resources>
 <Grid x:Name="Root" Background="#F4F4EE">
  <Grid.ColumnDefinitions><ColumnDefinition Width="211"/><ColumnDefinition Width="*"/></Grid.ColumnDefinitions>
  <Border Background="#103635">
   <DockPanel Margin="17,27,17,24">
    <StackPanel DockPanel.Dock="Top" Margin="11,0,0,48">
     <StackPanel Orientation="Horizontal">
      <Path Data="M0,1 L14,11 L0,21 Z M13,1 L27,11 L13,21 L17,11 Z" Fill="#D3F778" VerticalAlignment="Center" Margin="0,2,10,0"/>
      <TextBlock Text="Director" Foreground="#FFFDF3" FontFamily="Segoe UI" FontSize="26" FontWeight="Bold"/>
     </StackPanel>
     <TextBlock Text="VIDEO  STUDIO" FontSize="12" FontWeight="Bold" Foreground="#A8C7B7" Margin="38,3,0,0"/>
    </StackPanel>
    <StackPanel DockPanel.Dock="Bottom" Margin="10,0,0,0">
     <TextBlock x:Name="ReadyState" Text="尚未配置" FontWeight="DemiBold" Foreground="#D3F778"/>
     <TextBlock Text="Windows    /    R19" FontSize="13" Margin="0,7,0,0" Foreground="#9DC0B1"/>
    </StackPanel>
    <StackPanel x:Name="Menu">
     <Button x:Name="NavSetup" Content="01　环境配置" Style="{StaticResource Nav}"/>
     <Button x:Name="NavAgent" Content="02　接入 Agent" Style="{StaticResource Nav}"/>
     <Button x:Name="NavPlan" Content="03　访谈选段" Style="{StaticResource Nav}"/>
     <Button x:Name="NavPreview" Content="04　试剪与修订" Style="{StaticResource Nav}"/>
    </StackPanel>
   </DockPanel>
  </Border>
  <Grid Grid.Column="1">
   <Grid.RowDefinitions><RowDefinition Height="*"/><RowDefinition Height="Auto"/></Grid.RowDefinitions>
   <ScrollViewer x:Name="Scroller" VerticalScrollBarVisibility="Auto">
    <Grid x:Name="Pages" Margin="33,29,33,4" MaxWidth="975">
     <StackPanel x:Name="SetupPage">
      <TextBlock Text="配置工作室" Style="{StaticResource Title}"/>
      <TextBlock Text="选择需要的工具。所有文件都放在独立目录，不修改系统 PATH。" Style="{StaticResource Copy}"/>
      <Border Background="#124C48" Padding="24,22" CornerRadius="13" Margin="0,1,0,15">
       <StackPanel>
        <TextBlock Text="本机试剪" Foreground="#FFFDF5" FontWeight="Bold" FontSize="24"/>
        <TextBlock Text="生成两种剪法，核对跳剪位置，导出带字幕的 MP4 预览。" Foreground="#DFEEE5" Margin="0,8,0,21"/>
        <WrapPanel>
         <Button x:Name="InstallMedia" Content="下载并配置试剪环境" Background="#D4F876" Foreground="#113B35"/>
         <TextBlock Text="Python  +  FFmpeg  +  ffprobe     /     约 122 MiB" Foreground="#E2F0E5" FontSize="14"/>
        </WrapPanel>
       </StackPanel>
      </Border>
      <Border Style="{StaticResource Card}">
       <StackPanel>
        <TextBlock Text="只做文字选段" Style="{StaticResource H2}"/>
        <TextBlock Text="导入带时间码的文字稿，比较两版方案。可随时补装试剪工具。" Style="{StaticResource Copy}"/>
        <WrapPanel><Button x:Name="InstallText" Content="下载并配置文字环境"/><TextBlock Text="Python    /    约 13 MiB" Foreground="#496860"/></WrapPanel>
       </StackPanel>
      </Border>
      <WrapPanel>
       <Button x:Name="InstallOffline" Content="从本机 ZIP 配置" ToolTip="选择同时包含两个已锁定 ZIP 的文件夹"/>
       <Button x:Name="CheckInstall" Content="检查本机连接"/>
       <Button x:Name="GoPlan" Content="开始选段  →" Style="{StaticResource Primary}"/>
      </WrapPanel>
      <TextBlock Text="下载来自 python.org、Gyan.dev 或 GitHub GyanD，校验通过后才解压。详情见 DEPENDENCIES.md。没有额外安装模型或账号。首次试剪仍会进行离线隔离检查。" Style="{StaticResource Copy}" Margin="0,17,0,0" FontSize="13"/>
     </StackPanel>
     <StackPanel x:Name="AgentPage" Visibility="Collapsed">
      <TextBlock Text="接入你的 Agent" Style="{StaticResource Title}"/>
      <TextBlock Text="这个步骤可跳过。工作室自带本机 MCP 客户端，不需要登录就能试用。" Style="{StaticResource Copy}"/>
      <Border Style="{StaticResource Card}"><StackPanel>
       <TextBlock Text="选择客户端" Style="{StaticResource H2}"/>
       <WrapPanel Margin="0,2,0,13">
        <ComboBox x:Name="Client" SelectedIndex="0" Width="185" Padding="9,8" Margin="0,0,12,0">
         <ComboBoxItem Content="Claude Code" Tag="claude"/><ComboBoxItem Content="Antigravity" Tag="antigravity"/>
         <ComboBoxItem Content="Gemini CLI" Tag="gemini"/><ComboBoxItem Content="Codex" Tag="codex"/>
         <ComboBoxItem Content="VS Code" Tag="vscode"/><ComboBoxItem Content="DeepSeek 工具调用" Tag="deepseek"/>
         <ComboBoxItem Content="其他 MCP 客户端" Tag="mcp"/>
        </ComboBox>
        <Button x:Name="CheckClient" Content="检查配置" Style="{StaticResource Primary}"/>
        <Button x:Name="ApplyClient" Content="确认写入…" IsEnabled="False"/>
       </WrapPanel>
       <TextBlock x:Name="ClientHint" Style="{StaticResource Copy}"/>
       <WrapPanel><Button x:Name="OpenClient" Content="打开配置目录"/><Button x:Name="OpenInbox" Content="打开收件箱"/><Button x:Name="CheckMcp" Content="测试本机 MCP"/></WrapPanel>
      </StackPanel></Border>
      <Border Style="{StaticResource Card}"><StackPanel>
       <TextBlock Text="在客户端里试一句" Style="{StaticResource H2}"/>
       <TextBox x:Name="ExamplePrompt" Text="调用 studio_demo，比较 A、B 两版的时长，告诉我在哪里看结果。" IsReadOnly="True" TextWrapping="Wrap" BorderThickness="0" Margin="0,0,0,9" Padding="12"/>
       <TextBlock Text="文字稿放在本机收件箱，只把文件名告诉 Agent。第三方客户端可能将对话发给模型，请自行核对数据权限。客户端的信任和批准提示需要本人操作。" Style="{StaticResource Copy}" FontSize="14" Margin="0,4,0,0"/>
      </StackPanel></Border>
     </StackPanel>
     <StackPanel x:Name="PlanPage" Visibility="Collapsed">
      <TextBlock Text="同一段访谈，两种剪法" Style="{StaticResource Title}"/>
      <TextBlock Text="选择文字稿，或先试试 48 秒的虚构故事《河边记录》。" Style="{StaticResource Copy}"/>
      <Border Style="{StaticResource Card}" x:Name="DropArea" AllowDrop="True"><StackPanel>
       <TextBlock Text="文字稿" Style="{StaticResource H2}"/>
       <WrapPanel><Button x:Name="PickFile" Content="选择文件"/><Button x:Name="Sample" Content="使用示例"/>
        <TextBlock x:Name="FileLabel" Text="或拖入 SRT、JSON、TXT" FontWeight="DemiBold" MaxWidth="300" TextTrimming="CharacterEllipsis" TextWrapping="NoWrap"/>
       </WrapPanel>
       <TextBlock Text="需要 UTF-8 文件，最多 1 MiB、4096 段。无时间码的文字只做分析。" Foreground="#507168" Margin="0,10,0,20" FontSize="13"/>
       <WrapPanel>
        <TextBlock Text="目标时长" Margin="0,0,12,0"/>
        <TextBox x:Name="Duration" Width="76" MaxLength="7" Text="40" AutomationProperties.Name="目标原声秒数"/>
        <TextBlock Text="秒" Margin="0,0,22,0"/>
        <Button x:Name="MakePlan" Content="生成 A / B 方案" Style="{StaticResource Primary}"/>
       </WrapPanel>
      </StackPanel></Border>
      <Border x:Name="PlanResult" Style="{StaticResource Card}" Visibility="Collapsed"><StackPanel>
       <TextBlock Text="选段结果" Style="{StaticResource H2}"/>
       <TextBlock x:Name="Counts" Margin="0,0,0,16" Foreground="#466059" FontSize="16"/>
       <WrapPanel><Button x:Name="Compare" Content="比较两版剪法" Style="{StaticResource Primary}"/>
       <Button x:Name="GoPreview" Content="选择试剪版本  →"/><Button x:Name="OpenPlan" Content="选段文件"/></WrapPanel>
      </StackPanel></Border>
      <TextBlock Text="原始文字稿保持不变。工作室会在收件箱保存副本，每次运行单独保存。" Style="{StaticResource Copy}" FontSize="14"/>
     </StackPanel>
     <StackPanel x:Name="PreviewPage" Visibility="Collapsed">
      <TextBlock Text="试剪与修订" Style="{StaticResource Title}"/>
      <TextBlock x:Name="PreviewHint" Text="请先导入与视频对应的带时间码文字稿。" Style="{StaticResource Copy}"/>
      <Border Style="{StaticResource Card}"><StackPanel>
       <WrapPanel Margin="0,0,0,15">
        <RadioButton x:Name="OptA" Content="A　顺叙" GroupName="cut" IsChecked="True" Margin="0,0,22,0" VerticalAlignment="Center" FontWeight="SemiBold"/>
        <RadioButton x:Name="OptB" Content="B　重组" GroupName="cut" Margin="0,0,23,0" VerticalAlignment="Center" FontWeight="SemiBold"/>
        <Button x:Name="PickMedia" Content="选择原片"/><TextBlock x:Name="MediaLabel" MaxWidth="215" TextWrapping="NoWrap" TextTrimming="CharacterEllipsis"/>
       </WrapPanel>
       <CheckBox x:Name="Rights" Content="我有权用所选原片做这次本机试剪。" Margin="0,0,0,10"/>
       <CheckBox x:Name="Timing" Content="我已核对文字稿和原片的起点、时间轴一致。" Margin="0,0,0,17"/>
       <WrapPanel>
        <Button x:Name="RenderOnce" Content="授权一次并试剪" Style="{StaticResource Primary}"/>
        <Button x:Name="SeeCuts" Content="核对选段"/><Button x:Name="OpenRuns" Content="所有记录"/>
       </WrapPanel>
      </StackPanel></Border>
      <Border Style="{StaticResource Card}" x:Name="Plays" Visibility="Collapsed"><StackPanel>
       <TextBlock x:Name="DraftLabel" Style="{StaticResource H2}"/>
       <WrapPanel>
        <Button x:Name="SeePreview" Content="打开审片页" Style="{StaticResource Primary}"/>
        <Button x:Name="SeeVideo" Content="本次 MP4"/><Button x:Name="LastVideo" Content="上次 MP4"/>
       </WrapPanel>
      </StackPanel></Border>
      <Border Style="{StaticResource Card}" x:Name="CaptionCard">
       <StackPanel>
        <TextBlock Text="修订一处 SRT 字幕" Style="{StaticResource H2}"/>
        <TextBlock Text="仅替换唯一匹配的文字。另存新稿并重新选段，试剪需再次确认。" Style="{StaticResource Copy}" FontSize="14"/>
        <WrapPanel>
         <TextBlock Text="原文" Margin="0,0,8,0"/><TextBox x:Name="FindText" Width="136" MaxLength="160" AutomationProperties.Name="原稿中的唯一文字"/>
         <TextBlock Text="改为" Margin="0,0,8,0"/><TextBox x:Name="NewText" Width="136" MaxLength="160" AutomationProperties.Name="修订后文字"/>
         <Button x:Name="Revise" Content="另存并更新选段"/>
        </WrapPanel>
       </StackPanel>
      </Border>
     </StackPanel>
    </Grid>
   </ScrollViewer>
   <Border Background="#E2EAE1" Grid.Row="1" Padding="32,13">
    <StackPanel><TextBlock x:Name="Message" Text="请先配置工作室。" FontSize="14" LineHeight="20" MaxHeight="85" TextTrimming="CharacterEllipsis"/>
     <ProgressBar x:Name="BusyBar" Height="3" Margin="0,9,0,0" Foreground="#0D6153" IsIndeterminate="True" Visibility="Collapsed"/>
    </StackPanel>
   </Border>
  </Grid>
 </Grid>
</Window>
'@

$Window = [Windows.Markup.XamlReader]::Parse($Markup)
$UI = @{}
foreach ($match in [regex]::Matches($Markup, 'x:Name="(\w+)"')) {
    $key=$match.Groups[1].Value
    $UI[$key] = $Window.FindName($key)
}
$State = @{
    Busy=$null; Ready=$false; Media=$false; Pages=@('Setup','Agent','Plan','Preview')
    File=$null; Movie=$null; Sample=$false; Plan=$null; Now=$null; Previous=$null
    Scope=$null; Page='Setup'; Layout=$null; Revision=$null; Stale=$false
}
function Show-StudioStatus([string]$Text, [switch]$Problem) {
    $UI.Message.Text = $Text
    $UI.Message.ToolTip = $Text
    $UI.Message.Foreground = if ($Problem) { '#963411' } else { '#134D43' }
}
function Reset-StudioConsent {
    $UI.Rights.IsChecked=$false
    $UI.Timing.IsChecked=$false
}
function Set-StudioStale {
    if ($State.Now) {
        $State.Stale=$true
        $UI.DraftLabel.Text='上次成功的试剪　·　'+$State.Now.selected_option+' 版　/　尚未为当前选择生成新片'
    }
}
function Update-StudioActions {
    $ready = $State.Ready
    $planned = $null -ne $State.Plan -and $State.Plan.status -eq 'PROPOSALS_READY'
    $UI.CheckInstall.IsEnabled=$null -ne $State.Layout -and (
        [IO.File]::Exists($State.Layout.text) -or [IO.File]::Exists($State.Layout.preview))
    foreach($name in @('GoPlan','CheckMcp','OpenClient','OpenInbox','OpenRuns','CheckClient','MakePlan')){
        $UI[$name].IsEnabled=$ready
    }
    $UI.GoPreview.IsEnabled=$planned
    $UI.Compare.IsEnabled=$planned
    $UI.SeeCuts.IsEnabled=$planned
    $UI.PickMedia.IsEnabled=$planned -and $State.Media
    $UI.CaptionCard.IsEnabled=$planned -and $State.Plan.source_name.EndsWith('.srt')
    $UI.RenderOnce.IsEnabled=$UI.PickMedia.IsEnabled -and $State.Movie -and $UI.Rights.IsChecked -and $UI.Timing.IsChecked
    $UI.PlanResult.Visibility=if ($State.Plan) {'Visible'} else {'Collapsed'}
    $UI.Plays.Visibility=if ($State.Now) {'Visible'} else {'Collapsed'}
    $UI.SeeVideo.Content=if ($State.Stale) {'上次成功的 MP4'} else {'本次 MP4'}
    $UI.SeePreview.Content=if ($State.Stale) {'上次审片页'} else {'打开审片页'}
    $UI.LastVideo.IsEnabled=$null -ne $State.Previous
    $UI.PreviewHint.Text=if (!$planned) {'请先生成两份带时间码的选段方案。'}
        elseif (!$State.Media) {'请先在环境配置中补装试剪工具，然后选择原片。'}
        elseif ($State.Sample) {'示例仅配套 48 秒的《河边记录》动画。请勿与自己的素材混用。'}
        else {'生成带原文字幕的 MP4 草稿，等待本人看听。不会生成终版或自动上传。'}
    $UI.ReadyState.Text=if ($State.Media) {'试剪工具已配置'} elseif ($ready) {'文字环境已配置'} else {'环境待检查'}
}
function Set-StudioPage([string]$Name) {
    $State.Page=$Name
    foreach($item in $State.Pages) {
        $active=$item -eq $Name
        $UI[$item+'Page'].Visibility=if ($active) {'Visible'} else {'Collapsed'}
        $UI['Nav'+$item].Background=if ($active) {'#27534D'} else {'#103635'}
        $UI['Nav'+$item].Foreground=if ($active) {'#D4F876'} else {'#D1E6DD'}
    }
    $UI.Scroller.ScrollToTop()
    Update-StudioActions
    if (!$State.Ready -and $Name -ne 'Setup') {Show-StudioStatus '请先到环境配置完成安装或检查本机连接。'}
}
function Set-StudioInput([string]$File, [switch]$Sample) {
    $State.Revision=$null
    $State.Stale=$false
    $State.File=$File
    $State.Sample=[bool]$Sample
    $State.Plan=$null
    $State.Movie=$null
    $State.Now=$null
    $State.Previous=$null
    $UI.MediaLabel.Text=''
    $UI.FileLabel.Text=if ($Sample) {'河边记录  ·  虚构示例'} else {[IO.Path]::GetFileName($File)}
    $UI.FindText.Text='';$UI.NewText.Text=''
    if ($Sample) {$UI.Duration.Text='40'}
    Reset-StudioConsent
    Update-StudioActions
    Show-StudioStatus '设定希望保留的原声秒数，再生成两份剪辑方案。'
}
function Select-StudioFile([string]$Filter) {
    $pick=New-Object Microsoft.Win32.OpenFileDialog
    $pick.Filter=$Filter
    $pick.CheckFileExists=$true
    $pick.Multiselect=$false
    if ($pick.ShowDialog($Window)) { return $pick.FileName }
}
function Open-StudioItem([string]$File) {
    try {
        $absolute=[IO.Path]::GetFullPath($File)
        $prefix=$State.Layout.site.TrimEnd('\')+'\'
        if (!$absolute.StartsWith($prefix,[StringComparison]::OrdinalIgnoreCase)) {throw 'outside'}
        Assert-StudioPlainPath $absolute
        if (![IO.Directory]::Exists($absolute) -and (![IO.File]::Exists($absolute) -or
              [IO.Path]::GetExtension($absolute) -notin @('.html','.mp4'))) {throw 'missing'}
        # Only a user's click may open the requested folder, video or static page.
        Invoke-Item -LiteralPath $absolute -ErrorAction Stop
    } catch {Show-StudioStatus '无法打开。请检查输出文件或系统默认播放器。' -Problem}
}
function Find-StudioOutput($Result, [string]$Key) {
    $path = $Result.outputs.$Key
    if (!$path -or $path -notmatch '^runs/[a-f0-9]{20}/(studio|preview)/[a-zA-Z0-9_./-]+$') {return ''}
    return Join-Path $State.Layout.workspace $path
}
function Show-StudioClient {
    $State.Scope=$null
    $UI.ApplyClient.IsEnabled=$false
    $client=$UI.Client.SelectedItem.Tag
    $UI.CheckClient.Visibility=if ($client -in @('mcp','deepseek')) {'Collapsed'} else {'Visible'}
    $UI.ApplyClient.Visibility=$UI.CheckClient.Visibility
    $UI.ClientHint.Text=switch ($client) {
        'claude' {'打开生成的 Claude-Code 项目。Claude Code 第一次使用项目工具时会请求本人批准。'}
        'vscode' {'打开生成的 VS-Code 项目。请按客户端提示检查工作区信任和 MCP 工具权限。'}
        'antigravity' {'检查当前用户的 Antigravity 配置。先预览，将在你确认后合并一个本机 MCP 服务。'}
        'gemini' {'检查当前用户的 Gemini CLI 配置。未信任的目录会禁用 MCP，请本人核对工作区。'}
        'codex' {'检查当前 Codex 用户配置。合并后请重新打开客户端，核对可用工具。'}
        'deepseek' {'给支持工具调用的宿主程序使用。配置目录提供 tools.json 和 dispatch.json。不会配置网页、密钥或发起模型请求。'}
        'mcp' {'在客户端中导入或参考 server.json。需要支持本机 stdio 传输，由本人批准连接。'}
    }
}

function Set-StudioPlan($Result) {
    Set-StudioStale
    $State.Plan=$Result
    $UI.Counts.Text=if ($Result.status -eq 'PROPOSALS_READY') {
        ($Result.options | ForEach-Object { '{0} 版　{1} 秒  ·  {2} 段  ·  复听 {3} 处' -f $_.option,$_.estimated_duration_sec,$_.keep_count,$_.relisten_count }) -join [Environment]::NewLine
    } elseif ($Result.status -eq 'TIMECODES_REQUIRED') {
        '已分析文字。请换用带时间码的 SRT 或 JSON 生成剪辑方案。'
    } else {'独立发言或可用时长不足，请补充完整语境或调整目标时长。'}
    Reset-StudioConsent
    Update-StudioActions
}
function Set-StudioHealth($Result, [string]$Message) {
    $State.Ready=$true
    $State.Media=($Result.preview_ready -eq $true -and $Result.preview_check -eq 'PREFLIGHT_REQUIRED')
    if (!$State.Media) {Reset-StudioConsent}
    $notes=@()
    if ($Result.preview_check -eq 'REPAIR_REQUIRED'){
        $notes+='试剪配置或程序未通过校验。可继续文字选段，请先修复试剪环境。'
    }
    if ($Result.client_attention) {
        $notes+='以下客户端文件有改动或缺失，请核对后再启用。'+($Result.client_attention -join '、')
    }
    if ($notes.Count) {Show-StudioStatus ($notes -join ' ') -Problem}
    else {Show-StudioStatus $Message}
}
function Complete-StudioTask([string]$Kind, $Result) {
    switch ($Kind) {
        'setup' {
            if (!$Result.config -or $Result.mcp -ne 'STATUS_CALL_PASSED') {throw 'setup'}
            Set-StudioHealth $Result '安装和本机工具调用已通过。可直接开始选段，或接入已有的 Agent。'
        }
        'check' {
            if ($Result.status -ne 'MCP_OK') {throw 'check'}
            Set-StudioHealth $Result ('本机 MCP 已连接，发现 '+$Result.tools.Count+' 个工具。外部客户端仍需自行启用和授权。')
        }
        'plan' {
            Set-StudioPlan $Result
            if($Result.status -eq 'PROPOSALS_READY') {Show-StudioStatus '文字选段已完成。打开对比页，点击跳剪位置查看原话。'}
            else {Show-StudioStatus $UI.Counts.Text -Problem}
        }
        'revise' {
            $State.Revision=$Result
            $label=if ($State.Sample) {'河边记录  ·  虚构示例'} else {[IO.Path]::GetFileName($State.File)}
            $UI.FileLabel.Text=$label+'  ·  修订稿'
            Set-StudioPlan $Result
            if ($Result.status -eq 'PROPOSALS_READY') {
                $UI.FindText.Clear(); $UI.NewText.Clear()
                Show-StudioStatus '新稿已另存，旧版本保留。请核对选段后重新确认本次试剪。'
            } else {Set-StudioPage Plan;Show-StudioStatus $UI.Counts.Text -Problem}
        }
        'preview' {
            if ($Result.status -ne 'DRAFT_ONLY' -or !$Result.media_rendered) {throw 'preview'}
            $State.Stale=$false
            $State.Previous=$State.Now
            $State.Now=$Result
            $UI.DraftLabel.Text='预览已生成　·　'+$Result.selected_option+' 版　/　'+$Result.frames+' 帧　/　原文硬字幕'
            Show-StudioStatus '已在本机完成隔离试剪。请完整看听，检查原声、画面与字幕。'
            Reset-StudioConsent
        }
        'connect' {
            $UI.ApplyClient.IsEnabled=$false
            if ($Result.status -eq 'DRY_RUN') {
                $State.Scope=$Result
                $UI.ApplyClient.IsEnabled=$true
                $verb=if ($Result.action -eq 'CREATE') {'新建'} else {'保留原设置并合并'}
                Show-StudioStatus ("尚未写入。计划$verb "+$Result.target)
            } elseif ($Result.status -eq 'APPLIED') {
                $note=if ($Result.backup) {"备份在 "+$Result.backup} else {'请重新打开客户端并批准使用工具。'}
                Show-StudioStatus ('已写入选定配置。'+$note)
            } else {Show-StudioStatus '已有相同配置，文件保持不变。打开对应客户端并核对工具权限。'}
        }
    }
}
function Explain-StudioFailure($Code, $Result) {
    if ($Result.message) {return $Result.message}
    if ($Result.backup) {return ('原配置保留在 '+$Result.backup+'。请先关闭客户端，核对当前文件和备份，确认恢复后再检查配置。')}
    if ($Code -match 'CONFIG_BUSY') {return '配置被占用或上次操作未结束。请先核对备份与锁，参见 AGENT_CLIENTS.md。'}
    if ($Code -match 'CONFIG|UNSAFE_PATH|UNSUPPORTED|CONFLICT|BLOCKED') {return '请检查配置格式、同名项和路径。不要覆盖原配置。详情见 AGENT_CLIENTS.md。'}
    if ($Code -match 'PRIVATE_DIRECTORY_REQUIRED|LOCAL_VOLUME_REQUIRED|LINKED_PARTIAL') {return '请为 DVS_PORTABLE_ROOT 选择本机的独立目录，避开 Git、共享盘和链接。'}
    if ($Code -match 'HASH_MISMATCH|FILES_CHANGED|SIZE_MISMATCH|DIRECTORY_CHANGED') {return '校验未通过。请保留原件，使用完整 ZIP 或新的独立目录重新配置。'}
    if ($Code -match 'DOWNLOAD_INTERRUPTED|OFFLINE_PACKAGE_MISSING') {return '下载中断或缓存不完整。重试可续传，也可选择包含两个完整压缩包的离线目录。'}
    if ($Code -match 'SETUP_BUSY') {return '工作室正在配置或目录不可写。请等待另一个窗口结束并检查权限。'}
    return '操作未完成。请检查文件、磁盘和目录权限，或在终端用 Setup.cmd 查看详细信息。'
}
function Start-StudioTask([string]$Kind,[string[]]$Arguments,[string]$Notice,$Data=$null) {
    if ($State.Busy) {return}
    if ($Kind -eq 'connect') {$State.Scope=$null;$UI.ApplyClient.IsEnabled=$false}
    if ($Kind -eq 'preview') {Set-StudioStale; Update-StudioActions}
    try {
        $scriptFile=if ($Kind -eq 'setup') {'prepare-studio.ps1'} else {'start-studio.ps1'}
        $items=@('-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',(Join-Path $SourceRoot $scriptFile))+$Arguments
        $info=New-Object System.Diagnostics.ProcessStartInfo
        $info.FileName=$PowerShell51
        $info.WorkingDirectory=$SourceRoot
        # Local paths cannot include a quotation mark. Protect a trailing separator.
        $info.Arguments=($items|ForEach-Object{
            if ($_ -match '["\r\n]'){throw 'invalid argument'}
            '"' + ($_ -replace '(\\+)$','$1$1') + '"'
        }) -join ' '
        $info.UseShellExecute=$false
        $info.CreateNoWindow=$true
        $info.RedirectStandardOutput=$true
        $info.RedirectStandardError=$true
        $info.RedirectStandardInput=$true
        $enc=[Text.UTF8Encoding]::new($false)
        $info.StandardOutputEncoding=$enc
        $info.StandardErrorEncoding=$enc
        $process=[Diagnostics.Process]::Start($info)
        $stdout=$process.StandardOutput.ReadToEndAsync()
        $stderr=$process.StandardError.ReadToEndAsync()
        if($null -ne $Data) {
            $raw=$enc.GetBytes(($Data|ConvertTo-Json -Depth 5 -Compress))
            $process.StandardInput.BaseStream.Write($raw,0,$raw.Length)
        }
        $process.StandardInput.Close()
        $State.Busy=@{Process=$process;Stdout=$stdout;Stderr=$stderr;Kind=$Kind}
        $UI.BusyBar.Visibility='Visible';$UI.Pages.IsEnabled=$false;$UI.Menu.IsEnabled=$false
        Show-StudioStatus $Notice
        $Timer.Start()
    } catch {
        Show-StudioStatus '未能启动后台工具。请核对脚本完整性与执行权限。' -Problem
    }
}
function Receive-StudioResult {
    $task=$State.Busy
    if(!$task -or !$task.Process.HasExited -or !$task.Stdout.IsCompleted -or !$task.Stderr.IsCompleted){return}
    $Timer.Stop()
    try {
        $out=$task.Stdout.Result
        $err=$task.Stderr.Result
        $result=$null
        if($out.Trim().StartsWith('{')){try{$result=$out|ConvertFrom-Json}catch{}}
        if($task.Process.ExitCode -or !$result -or $result.error) {
            $reason=if($result.error){$result.error}else{'LOCAL_COMMAND_FAILED'}
            $clue=$reason+' '+$err+' '+$result.reason
            $tip=Explain-StudioFailure $clue $result
            Show-StudioStatus ($tip+'  ['+$reason+']') -Problem
            $UI.Message.ToolTip=($tip+[Environment]::NewLine+$clue).Trim()
            if($task.Kind -in @('setup','check')){$State.Ready=$false;$State.Media=$false;Reset-StudioConsent}
        } else { Complete-StudioTask $task.Kind $result }
    } catch {Show-StudioStatus '未收到完整的本机结果。请查看选段目录，避免重复试剪。' -Problem}
    finally {
        if ($task.Kind -eq 'preview'){Reset-StudioConsent}
        $task.Process.Dispose()
        $State.Busy=$null
        $UI.BusyBar.Visibility='Collapsed';$UI.Pages.IsEnabled=$true;$UI.Menu.IsEnabled=$true
        Update-StudioActions
    }
}

function Start-StudioCheck {
    Start-StudioTask check @('portable','check-agents') '正在检查安装并调用本机 MCP 工具…'
}
function Start-StudioInstall([string]$Mode,[string]$Cache='') {
    $params=@('-Mode',$Mode)
    if ($Cache){$params+=@('-Cache',$Cache)}else{$params+='-Download'}
    Start-StudioTask setup $params '正在准备并校验工具，首次下载可能需要几分钟。请保留这个窗口。'
}
function Start-StudioProject([string]$Op) {
    $inputData=@{action=$Op;option=if($UI.OptB.IsChecked){'B'}else{'A'}}
    if ($Op -eq 'plan') {
        if(!$State.Sample -and !$State.File){Show-StudioStatus '请选择文字稿，或点击使用示例。' -Problem;return}
        if($UI.Duration.Text -notmatch '^[0-9]{1,5}$' -or [int]$UI.Duration.Text -lt 1 -or [int]$UI.Duration.Text -gt 86400){
            Show-StudioStatus '请输入 1 到 86400 之间的整数秒数。' -Problem; return
        }
        $inputData.target=[int]$UI.Duration.Text
        if ($State.Revision) {
            $inputData.action='replan'
            $inputData.run_id=$State.Revision.run_id
            $inputData.source_name=$State.Revision.source_name
        } elseif ($State.Sample){$inputData.action='sample'}else{$inputData.file=$State.File}
        $notice='本机正在调用 studio_plan，对照两版的选段和上下文…'
    } else {
        if (!$State.Plan -or $State.Plan.status -ne 'PROPOSALS_READY'){return}
        $inputData.run_id=$State.Plan.run_id
        $inputData.source_name=$State.Plan.source_name
        if ($Op -eq 'revise') {
            $inputData.old=$UI.FindText.Text;$inputData.new=$UI.NewText.Text
            $notice='正在另存新稿，并重新检查剪口…'
        } elseif ($Op -eq 'preview') {
            if (!$UI.RenderOnce.IsEnabled){return}
            $inputData.media=$State.Movie
            $inputData.rights=$UI.Rights.IsChecked
            $inputData.timing=$UI.Timing.IsChecked
            $notice='正在核对本次许可，隔离试剪并检查产物。请等待权限回收，不要关闭窗口。'
        } else {return}
    }
    Start-StudioTask $Op @('portable','project') $notice $inputData
}
function Set-StudioMedia([string]$File){
    Set-StudioStale
    $State.Movie=$File
    $UI.MediaLabel.Text=[IO.Path]::GetFileName($File)
    Reset-StudioConsent
    Update-StudioActions
}
$Timer=New-Object Windows.Threading.DispatcherTimer
$Timer.Interval=[TimeSpan]::FromMilliseconds(230)
$Timer.Add_Tick({Receive-StudioResult})
$Window.Add_Closing({param($sender,$eventArgs)
    if ($State.Busy) {
        $eventArgs.Cancel=$true
        Show-StudioStatus '本次操作尚未结束。请等待它完成，避免留下未完成的安装或权限。' -Problem
    }
})
$UI.NavSetup.Add_Click({Set-StudioPage Setup})
$UI.NavAgent.Add_Click({Set-StudioPage Agent})
$UI.NavPlan.Add_Click({Set-StudioPage Plan})
$UI.NavPreview.Add_Click({Set-StudioPage Preview})
$UI.GoPlan.Add_Click({Set-StudioPage Plan})
$UI.GoPreview.Add_Click({Set-StudioPage Preview})
$UI.InstallText.Add_Click({Start-StudioInstall Text})
$UI.InstallMedia.Add_Click({Start-StudioInstall Preview})
$UI.InstallOffline.Add_Click({
    Add-Type -AssemblyName System.Windows.Forms
    $dialog=New-Object Windows.Forms.FolderBrowserDialog
    $dialog.ShowNewFolderButton=$false
    $dialog.Description='选择装有 Python 和 FFmpeg 两个原始 ZIP 的普通本地文件夹'
    try {if($dialog.ShowDialog() -eq 'OK'){Start-StudioInstall Preview $dialog.SelectedPath}}
    finally {$dialog.Dispose()}
})
$UI.CheckInstall.Add_Click({Start-StudioCheck})
$UI.CheckMcp.Add_Click({Start-StudioCheck})
$UI.Client.Add_SelectionChanged({Show-StudioClient})
$UI.CheckClient.Add_Click({
    Show-StudioClient
    Start-StudioTask connect @('portable','connect',$UI.Client.SelectedItem.Tag) '只检查配置，不会写入。'
})
$UI.ApplyClient.Add_Click({
    $client=$UI.Client.SelectedItem.Tag
    if (!$State.Scope -or $State.Scope.client -ne $client) {return}
    $text="请先保存工作并关闭对应客户端。确认只在下面的文件中添加 director-video 本机工具？已有文件会先备份。"+[Environment]::NewLine+$State.Scope.target
    if ([Windows.MessageBox]::Show($Window,$text,'确认修改配置','YesNo','Question','No') -eq 'Yes'){
        Start-StudioTask connect @('portable','connect',$client,'--apply') '正在再次核对并写入选定配置…'
    }
})
$UI.OpenClient.Add_Click({
    $folder=@{claude='Claude-Code';gemini='Gemini';antigravity='Antigravity';vscode='VS-Code';deepseek='DeepSeek';mcp='MCP';codex='MCP'}[$UI.Client.SelectedItem.Tag]
    Open-StudioItem (Join-Path $State.Layout.clients $folder)
})
$UI.OpenInbox.Add_Click({Open-StudioItem (Join-Path $State.Layout.workspace 'inbox')})
$UI.OpenRuns.Add_Click({Open-StudioItem (Join-Path $State.Layout.workspace 'runs')})
$UI.PickFile.Add_Click({
    $file=Select-StudioFile '文字稿|*.srt;*.json;*.txt'
    if($file){Set-StudioInput $file}
})
$UI.DropArea.Add_Drop({param($sender,$eventArgs)
    if($eventArgs.Data.GetDataPresent([Windows.DataFormats]::FileDrop)){
        $files=@($eventArgs.Data.GetData([Windows.DataFormats]::FileDrop))
        if($files.Count -eq 1 -and [IO.Path]::GetExtension($files[0]) -in @('.srt','.txt','.json')){
            Set-StudioInput $files[0]
        } else {Show-StudioStatus '请一次拖入一个 SRT、TXT 或 JSON。' -Problem}
    }
    $eventArgs.Handled=$true
})
$UI.Sample.Add_Click({Set-StudioInput '' -Sample})
$UI.MakePlan.Add_Click({Start-StudioProject plan})
$UI.Duration.Add_TextChanged({
    if($State.Plan) {$State.Plan=$null;Set-StudioStale;Reset-StudioConsent;Update-StudioActions}
})
$UI.OpenPlan.Add_Click({Open-StudioItem (Join-Path $State.Layout.workspace $State.Plan.run_dir)})
$UI.Compare.Add_Click({Open-StudioItem (Find-StudioOutput $State.Plan 'compare_html')})
$UI.SeeCuts.Add_Click({Open-StudioItem (Find-StudioOutput $State.Plan 'compare_html')})
$UI.PickMedia.Add_Click({
    $file=Select-StudioFile '本机原片|*.mp4;*.mov;*.mkv;*.m4v;*.webm'
    if($file){Set-StudioMedia $file}
})
$UI.OptA.Add_Checked({Set-StudioStale;Reset-StudioConsent;Update-StudioActions})
$UI.OptB.Add_Checked({Set-StudioStale;Reset-StudioConsent;Update-StudioActions})
foreach($control in @($UI.Rights,$UI.Timing)){
    $control.Add_Checked({Update-StudioActions})
    $control.Add_Unchecked({Update-StudioActions})
}
$UI.RenderOnce.Add_Click({Start-StudioProject preview})
$UI.Revise.Add_Click({Start-StudioProject revise})
$UI.SeePreview.Add_Click({Open-StudioItem (Find-StudioOutput $State.Now 'review_html')})
$UI.SeeVideo.Add_Click({Open-StudioItem (Find-StudioOutput $State.Now 'video')})
$UI.LastVideo.Add_Click({Open-StudioItem (Find-StudioOutput $State.Previous 'video')})
function Initialize-StudioWindow {
    try {
        $State.Layout=Get-StudioPortableLayout $SourceRoot
        Show-StudioClient
        Set-StudioPage Setup
        if ($UI.CheckInstall.IsEnabled){Start-StudioCheck}
        else {Show-StudioStatus '第一次使用建议选择本机试剪。下载前请阅读 DEPENDENCIES.md。'}
    } catch {
        $UI.Pages.IsEnabled=$false
        Show-StudioStatus '无法使用此安装目录。请核对 DVS_PORTABLE_ROOT 与源码位置，并避开链接目录。' -Problem
    }
}
if ($MyInvocation.InvocationName -ne '.') {
    Initialize-StudioWindow
    $Window.MaxHeight=[Windows.SystemParameters]::WorkArea.Height
    $Window.MaxWidth=[Windows.SystemParameters]::WorkArea.Width
    [void]$Window.ShowDialog()
}
