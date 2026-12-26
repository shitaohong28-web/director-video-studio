# 依赖、配置与运行权限

源码 ZIP 不随附解释器、媒体程序、模型、字体或私人素材。Windows x64 推荐便携环境。已经维护 Python 和媒体程序的用户可以跳到[手动方式](#先验证离线功能)。两者分开配置。

## 便携环境

先检查来源、脚本以及[依赖清单和校验值](tools/portable-lock.json)。普通用户完整解压后双击 `Studio.cmd`，选择下载文字工具、下载试剪工具或从本机 ZIP 配置。只打开窗口不会请求下载。备用控制台 `Setup.cmd` 中，1 配置试剪，2 只配文字，3 选择两个原始 ZIP 所在的目录，0 取消。没有自动安装付费插件、模型、外部客户端或完整审片环境。

| 组件 | 固定安装包 | 用途 |
| --- | --- | --- |
| [Python 3.14.11 嵌入版](https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip) | `python-3.14.11-embed-amd64.zip` | 文字规划、本机 Agent 工具、试剪入口 |
| [Gyan FFmpeg 9.0.2 essentials](https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.0.2-essentials_build.zip) 或[同版镜像](https://github.com/GyanD/codexffmpeg/releases/download/9.0.2/ffmpeg-9.0.2-essentials_build.zip) | `ffmpeg-9.0.2-essentials_build.zip` | 试剪用 ffmpeg、ffprobe 和随附许可 |

完整下载合计约 122 MiB。另留足解压、暂存和视频输出空间。程序按清单核对 ZIP 大小、SHA-256 和解压后的文件。校验只确认和清单相同，不证明发布者签名。使用前请核对 [Python 许可](https://docs.python.org/3/license.html)、[FFmpeg 许可说明](https://ffmpeg.org/legal.html) 和所选构建附带的许可。若自行搬运软件包，请确认符合相应分发条件。

**断网安装**　在可联网的电脑上获取上表中原名 ZIP，放到一个本机文件夹，不要提前解压。在窗口中点击「从本机 ZIP 配置」，选择该文件夹即可。下面的独立命令是可选方式。仅 `-Download` 允许取回缺失安装包。离线目录只有 Python 时，最后一行改用 `-Mode Text`。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\prepare-studio.ps1 -Mode Preview -DryRun
powershell -NoProfile -ExecutionPolicy Bypass -File .\prepare-studio.ps1 -Mode Preview -Download
```

```powershell
$cache = (Read-Host '存放原始压缩包的本机目录').Trim().Trim([char]34)
powershell -NoProfile -ExecutionPolicy Bypass -File .\prepare-studio.ps1 -Mode Preview -Cache $cache
```

**核对安装**　在原解压目录运行以下命令，或在工作室点击「检查本机连接」。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable paths
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable check-agents
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable doctor
```

- `READY_OFFLINE_DEMO` 表示文字功能可用。`MCP_OK` 表示本地协议握手、工具清单和状态调用通过。外部客户端要[单独确认](AGENT_CLIENTS.md)。
- `READY_FOR_PREVIEW_PREFLIGHT` 或 `preview_ready=true` 表示试剪工具通过安装检查。首次处理实际素材仍需 Windows AppContainer 隔离、媒体检查和授权。完成后核对 `DRAFT_ONLY`。没有自动生成可发布成片的权限。
- 安装根目录默认在 `%LOCALAPPDATA%\DirectorVideoStudio\r19`。可在当前终端先把 `$env:DVS_PORTABLE_ROOT` 设为本机专用绝对目录，再从同一终端运行 `.\Studio.cmd`。之后也要沿用这个设置。避开 Git、共享盘、链接、源码内外层重叠目录、路径中的分号和过长的目录名。
- `archives` 保存下载缓存。相同根目录下的多份源码可复用工具。每个源码路径分别使用 `sites` 内的独立配置和工作区。文字环境可直接补装试剪工具。移动源码后重新配置，先备份原工作区，并按[客户端恢复步骤](AGENT_CLIENTS.md#出错和恢复)核对旧的绝对路径。
- 网络中断时保留 `.part`，用同一安装选项重试。缓存损坏、文件冲突或 `REPAIR_REQUIRED` 时，保留现有文件和任务，先核对缺失项目。缺少完整媒体目录可从缓存重新配置。已有工具损坏时换一个新根目录，避免手动混合两套组件。使用中的安装锁应等待前一次安装结束。
- 移除前先关闭工作室和对应客户端，撤销相应连接。备份 `sites` 下的稿件、工作记录、试剪和个人配置。多个源码目录可能共用同一份运行时，确认没有其他工程依赖后再移除独立的工具与缓存目录。此过程不需要修改系统 PATH。

## 先验证离线功能

以下手动方式不下载软件，不修改系统 PATH 或执行策略。旧参数 `--apply-deps` 已禁用。在解压后的目录打开 Windows PowerShell。离线示例只需要 Python 3.12 或更新版本，无需 Git、FFmpeg、模型或账号。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup-windows.ps1 --dry-run
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup-windows.ps1 --launch-demo
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 doctor
```

`--dry-run` 只读。第二条命令初始化配置并输出离线工作台路径，第三条命令检查当前配置。命令里的 Bypass 只对该进程生效。若找不到解释器，可从 [Python 官方下载页](https://www.python.org/downloads/) 自行安装，或在当前终端把 `$env:VIDEO_DIRECTOR_PYTHON` 设为已有 python.exe 的绝对路径。PowerShell 入口先检查候选文件的路径和版本信息，跳过 py 启动器、应用商店占位符和 Python 安装管理器。若安装管理器也叫 python.exe，请改选具体版本目录里的解释器。使用自定义路径时请保持本终端的变量设置。

### 选中哪份配置

1. 显式传入的 `--config` 选择唯一文件。初始化时也可用 `--home` 指定私有目录，两者互斥。
2. 未传以上参数时，优先读取 `VIDEO_DIRECTOR_ENVIRONMENT_CONFIG` 指向的文件。
3. 否则在 `VIDEO_DIRECTOR_HOME` 或默认私有目录 `%USERPROFILE%\.video-director` 查找 environment.json 和 config\environment.json。未自定义私有目录时还兼容旧版 `%LOCALAPPDATA%\DirectorVideoStudio\home\config\environment.json`。发现多份会停止，请明确选择。损坏文件不会触发回退或自动覆盖。

默认首次写到 `%USERPROFILE%\.video-director\environment.json`，数据目录为同级的 `%USERPROFILE%\.video-director-workspace`。显式 `--home` 首次沿用该目录下的 config\environment.json，后续可将 VIDEO_DIRECTOR_HOME 指向该目录。显式 `--config` 首次默认在配置旁创建“文件主名-workspace”目录。已存在的配置始终保留。要新增媒体路径，可备份后编辑现有文件，或用新的文件名重新配置。重复运行时不要把其他工作区的路径传给旧文件。

## 完整本地媒体的额外条件

| 依赖 | 用途与检查 |
| --- | --- |
| 独立 Python 3.12+ | Windows AppContainer 需要可授权的本地安装目录、Python DLL 和标准库。使用普通账号。不要把整个系统盘或个人目录作为运行时。 |
| [FFmpeg 与 ffprobe](https://ffmpeg.org/download.html) 5+ | 解码、探测和封装。两者都要通过版本检查。使用独立可执行构建，动态链接版还需配套 DLL。LGPL 或 GPL 取决于实际构建。 |
| [Node.js](https://nodejs.org/) 18+ 与兼容 Orkas CLI | 完整字幕烧录需要 Node、编译好的 Orkas CLI、core、tools 及其本地依赖。仅有 index.js 或系统命令无法满足运行要求。 |
| 审片依赖 | reviewer_runtime 下须有 vendor 子目录。准备与该解释器及 Windows 架构匹配的 NumPy、OpenCV、webrtcvad。Pillow 9+ 可以在该 Python 自身的 site-packages 或 vendor 中。请自行核对包的许可。 |
| [Whisper](https://github.com/ggml-org/whisper.cpp) 与模型 | 仅无字幕转录需要。自行核对代码和权重许可，准备 bin\whisper-cli.exe 和 models\ggml-small.bin。已有 SRT、JSON 或 TXT 可跳过。 |
| [Git](https://git-scm.com/) 2.30+ | 仅源码拉取与更新需要。ZIP 解压目录无需 .git。 |

完整审片环境第一次加载本机库时可能较慢。首次 15 秒超时后会再尝试一次，最多等 45 秒。两次均超时请检查本机负载、依赖路径和访问权限。报缺库或版本不符时请先处理具体提示。窗口的便携试剪不需要这组审片库。

### 轻量预览

只剪带时间码的原片时，准备两个来自可信来源、可独立运行的 Windows 程序。需要 libx264、AAC 编码和 libass 的 `ass` 滤镜。Windows 上还要有与原文匹配的字体。可以在 FFmpeg 目录运行 `.\ffmpeg.exe -hide_banner -filters | Select-String " ass "` 确认字幕支持。不要把快捷方式、链接、需要额外 DLL 且无法独立运行的程序当成独立版。使用新配置可以保留原来的文字环境。

```powershell
$base = Join-Path $env:USERPROFILE '.video-director'
$config = Join-Path $base 'preview.json'
$tools = Join-Path $base 'preview-tools'
$ff = (Read-Host 'ffmpeg.exe 完整路径').Trim().Trim([char]34)
$fp = (Read-Host 'ffprobe.exe 完整路径').Trim().Trim([char]34)
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 configure-runtime --preview-only --out $tools --ffmpeg $ff --ffprobe $fp
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup-windows.ps1 --config $config --runtime-dir $tools
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 doctor --config $config
```

仅第一次需要复制并登记两个程序。看到 `capabilities.interview_draft.status` 为 `PREFLIGHT_REQUIRED`，即可用下列命令在实际任务中检查隔离。此时完整 `media_runtime` 显示 `PARTIAL` 属于预期。请在同一终端逐条运行，发生错误时先停下排查。原片须在输出目录以外。

```powershell
$out = Join-Path $env:USERPROFILE ('Interview-' + [guid]::NewGuid().ToString('N'))
$media = (Read-Host '原片完整路径').Trim().Trim([char]34)
$sub = (Read-Host '字幕或转录的完整路径').Trim().Trim([char]34)
$person = Read-Host '受访人物'
$topic = Read-Host '本期主题'
$rights = Read-Host '本机试剪授权依据'
$timing = Read-Host '字幕与原片时间一致的依据'
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 import-interview --config $config --media $media --transcript $sub --out $out --subject $person --topic $topic --target-duration 210 --option B
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 local --config $config --output-root $out --timeout 1800 --memory-mib 3072 --media $media interview-draft --rights-basis $rights --timebase-evidence $timing --preview
```

输出视频中的字幕直接压入画面，播放器不必支持额外字幕轨道。英文访谈需要原创中文译文时，用同一个 `$out`，将上面最后一条命令的 `--preview` 改成 `--prepare-bilingual`。用 UTF-8 编辑生成的 `bilingual.json`，仅填写各组的 `zh`，保留 `ids`、`original` 和摘要。保存后用同一命令配合 `--bilingual --preview` 生成上中文、下英文的 16:9 视频。每组中文最多两行，每行最多 23 个汉字。未填译文、改动原文、遗漏和重复编号都会被拦下。翻译表和剪辑计划均保留在本机。

草稿指令可以省略 `--preview` 先做计划校验，也可在首次出稿前传 `--option A` 或 `--option B`。已有草稿只能按相同计划补做预览。更换输入、配置版本或已生成的计划时请用新目录。原片、字幕、授权文字及本地配置均不要提交到仓库。

### 已有完整运行时

以下示范路径都要换成本机真实路径。运行时目录只放允许隔离任务读取的工具文件。工作区、运行时、输出和配置请与源码分开。临时目录须由本人可写且完整路径只含 ASCII 字符。Windows 用户名含中文时可另选专用目录。

```powershell
$tools = Join-Path $env:LOCALAPPDATA 'StudioTools'
$env:VIDEO_DIRECTOR_PYTHON = Join-Path $tools 'python\python.exe'
$env:VIDEO_DIRECTOR_ENVIRONMENT_CONFIG = "$env:USERPROFILE\.video-director\media.json"
$scratch = Read-Host '请输入本人可写的纯 ASCII 临时目录绝对路径'
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup-windows.ps1 --runtime-dir "$tools\runtime" --reviewer-runtime-dir "$tools\reviewer-runtime" --work-root "$env:LOCALAPPDATA\StudioWork" --ascii-work "$scratch"
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 doctor
```

清单与运行时文件位于所选 runtime 下。清单中 files 每项含 path、sha256。可以移动目录，校验使用当前目录内的相对位置和真实文件摘要。

清单由本人在本机登记，只能验证文件自登记起是否发生变化。它无法证明下载来源、发布者签名或再分发许可。请先独立核实程序、编译产物和 Python 包的来源与许可，再把它们交给诊断程序。清单含本机路径，请留在私有目录。

```text
runtime/
  installed-tools.json
  ffmpeg/ffmpeg.exe
  ffmpeg/ffprobe.exe
  node/node.exe
  orkas-cli-v2/node_modules/@orkas/video-studio/dist/index.js
  orkas-cli-v2/node_modules/@orkas/video-studio-core/
  orkas-cli-v2/node_modules/@orkas/video-studio-tools/
  orkas-cli-v2/node_modules/citty/
  orkas-cli-v2/node_modules/consola/
reviewer-runtime/
  vendor/
```

### 只有已安装的本地工具

可先镜像已有工具。无需旧工作室或已有清单。准备上述非链接布局的完整 node_modules，五个包都应包含 package.json 和 dist。将下方示例中的本机路径替换后运行。为防止覆盖，请使用新的输出目录。该命令仅复制所列工具、五个包的编译文件与包内现有许可声明，其他构建依赖请按原提供方说明核对。

```powershell
$tools = Join-Path $env:LOCALAPPDATA 'StudioTools'
$source = Read-Host '请输入包含 FFmpeg、Node 和 node_modules 的本机目录绝对路径'
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 configure-runtime --out "$tools\runtime" --ffmpeg "$source\ffmpeg.exe" --ffprobe "$source\ffprobe.exe" --node "$source\node.exe" --orkas-cli "$source\node_modules\@orkas\video-studio\dist\index.js" --reviewer-vendor "$tools\reviewer-runtime\vendor"
```

结果 `RUNTIME_STAGED` 表示文件已登记，接着按上节配置。未传 `--preview-only` 且只有 FFmpeg 两个程序时会返回 `LIMITED_FFMPEG_ONLY` 和退出码 2，仍可用离线示例。请不要把缺少完整依赖的清单用于媒体任务。

### 完整媒体自检

配置好完整环境后，在同一终端运行。输出目录必须是新建空目录。测试生成虚构的测试画面和噪声，记录首轮检查和局部字幕修复后的再次测量。它不需要私人视频。

```powershell
$run = Join-Path $env:USERPROFILE ('StudioTest-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $run | Out-Null
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 local --output-root $run --timeout 1800 --memory-mib 3584 media-demo
```

检查 `demo/result.json`、工作台和入口返回的权限清理状态。完整版和轻量版分别检查，不能用测试图案代替真实访谈验收。

### 诊断与恢复

- `READY_OFFLINE_DEMO` 表示基础示例可用。`PARTIAL` 表示缺少运行条件，请逐条查看 media_runtime.issues。`PREFLIGHT_REQUIRED` 表示只读检查通过，需在实际媒体任务中验证隔离。Whisper 与 AppContainer 显示 `NOT_TESTED` 不代表验证通过。
- 真实任务使用 `start-studio.ps1 local --output-root 已建专用目录 media-demo`。只授权独立输出目录。启动器先验证隔离进程无网络权限，再执行媒体步骤。结束时在同一互斥锁内撤销临时 ACL 并回读。成功需同时看到 status 为 PASS 和 acl_cleanup 为 REVOKED。
- 如清理失败或上一任务尚持有授权，先检查原目录 tools\local-media-sandbox\acl_manifest.json 和日志，确认原任务已退出且未发生独立权限变更。仅在原工程和原配置下运行 `start-studio.ps1 local --revoke`。不要删除清单或关闭隔离后继续。
- 启动命令返回 2 表示缺少条件或参数不合要求，3 表示配置损坏或存在冲突，5 表示权限不足。媒体子进程的非零状态也会向上传递，具体原因见报告中 stderr_path 所指日志。

## 独立审片的范围

在支持原生 Codex 协作的 Director 会话中，使用完整配置。下例沿用上一节的环境变量选择完整运行时，`$out` 和 `$media` 须对应同一个已完成的访谈预览。需另建空的审片目录。该入口额外只读预览配套的 SRT、报告、草稿与已登记转录。

```powershell
$review = Join-Path $env:USERPROFILE ('PreviewReview-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $review | Out-Null
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 local --output-root $review --timeout 1800 --memory-mib 3584 --media "$out\material-preview\preview.mp4" --media $media preview-review
```

`PILOT_TASK_READY` 表示已准备第一项任务。请让原生 Director 会话按项目 Skill 和协调器的实际任务记录推进 `independent` 与 `source_check`，分别绑定独立执行者并回收带日志的结果。没有支持该能力的宿主时保留人工复核。任务包只提供有界文字和指标，未经许可不得把原始音视频、图像或完整转录交给外部服务。纯本地用户可以直接用播放器核听预览，不必创建 Agent 审片任务。

标准流程结合本地测量和人工看听。可选模型名称、开关和授权策略只用于演示判断，本版本没有接通外部原生音视频推理。实际调用状态为 `NOT_RUN`。声画语义、口型、完整对白准确性等未测项保持待核。预览没有修订正式任务、批准 FINAL 或自动发布的权限。
