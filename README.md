# Director Video Studio

从访谈原片开始，离线识别对白，比较两种剪法，再生成带硬字幕的 MP4 草稿。工作室把剪掉的上下文、需要核听的句子和检测到的画面问题标在时间线上。你可以直接操作窗口，也可以让已有的 Agent 调用同一套本机工具。

**Windows x64**　[下载 ZIP](https://github.com/shitaohong28-web/director-video-studio/archive/refs/heads/main.zip) → 全部解压 → 双击 **Studio.cmd**。不需要先装 Python、Git 或 AI 客户端。只想先看一眼，可离线打开 [Start.html](Start.html)，点「打开交互示例」。在 GitHub 网页点 HTML 只能看源码。

## 第一次打开工作室

1. **按素材选环境**　已有字幕，要出 MP4 就选「下载并配置试剪环境」，约 122 MiB。只有音视频，选「选装自动字幕」，会一起配好试剪工具，另需约 473 MiB。只比较文字选段，下载约 13 MiB 即可。先核对来源和条款。程序校验、解压并测试本机工具，可[从离线包配置](DEPENDENCIES.md#便携环境)。
2. **试一次选段**　在「访谈选段」点「使用示例」，保留 40 秒的目标，点「生成 A / B 方案」。虚构的《河边记录》原稿长 48 秒。A 版从桥边讲起，保留 44 秒。B 版先到上游，保留 40 秒。打开「比较两版剪法」，点击 B 版 00:08 的跳剪，看前后两句能否接上。
3. **换成自己的访谈**　有字幕就拖入与原片时间轴一致的 SRT 或 JSON。没有字幕，先设目标秒数，选择语言，点「从音视频识别」。确认仅本机处理后，等待原文字幕和两套方案。点「校对字幕」，选同一份原片，核听黄色标记，检查姓名、数字和断句。修订后另存 SRT，重新导入。
4. **选择剪法并看样片**　选定方案和视频原片，核实权限和时间轴，点「授权一次并试剪」。查看自动审片摘要，打开审片页逐个核对有问题的地方，再完整看听。单处 SRT 改字可以在窗口「另存并更新选段」。旧稿保留，重剪需要重新确认。

自带练习是虚构文字稿，源码包不含视频。请勿拿练习字幕配其他原片。字幕文件使用 UTF-8，桌面和 Agent 入口每份最多 1 MiB、4096 段。没有时间码的 TXT 仅供读稿。

**接入 AI 助手为可选步骤。** 打开「接入 Agent」，选择客户端，点「实跑示例」，再用「核对回执」检查任务编号。要核对外部助手的工作，请输入它实际返回的编号。支持 Claude Code、Antigravity、Gemini CLI、Codex、VS Code 和其他本地 stdio MCP 客户端。DeepSeek 需要支持函数调用的宿主。请参阅[客户端配置、试用指令和回退](AGENT_CLIENTS.md)。第三方账号、信任提示和可能产生的费用由使用者自己确认。

## 我在哪儿剪，谁来审片？

日常操作在 `Studio.cmd` 打开的窗口里完成。网页各有用途。`Start.html` 帮你选入口、生成命令，`Demo.html` 是可点击的教学示例。导入自己的稿件后，`compare.html` 可以切换两版，展开跳剪前后的原话。生成预览后，`review.html` 用来播放和定位复听点。回到窗口改选项、另存字幕或重新试剪。直接编辑网页不会改变剪法。

以一段河边访谈为例。把“桥边报降”和“上游报升”都剪掉，观众听到“哪台仪器出了问题”时就无从判断。两版时长都合适，也可能漏了同一处关键信息。先展开跳剪看原句，必要时在 `Start.html` 填必留发言的原片秒数，生成新方案。确认开场和因果关系后只渲染选中的版本。

完整协作需要能派出独立 Agent 的主会话和[完整环境](DEPENDENCIES.md#完整媒体自检)。Director 负责分工和取舍，本机工具负责计算时间、按帧试剪和检查。第一位审片员只看本次允许的粗剪证据。封存初评后，另一位依据原片时间码回查。Director 汇总意见并决定是否返工。最后请本人看听。单独打开窗口或接入 MCP 不会启动这两位审片员。

## 选择合适的入口

| 目标 | 打开哪里 | 可用能力 |
| --- | --- | --- |
| 不安装，先体验 | [Start.html](Start.html) → [交互示例](Demo.html) | 浏览器里的虚构对白、时间轴、版本差异与字幕改字示例 |
| 阅读文字和比较结构 | Studio.cmd → 文字环境 | 选段、问答关系、时间码、结构差异和时长 |
| 从原片得到文字稿 | Studio.cmd → 选装自动字幕 | 本机 Whisper small、单音轨、原文 SRT、按时间复听、另存修订稿 |
| 制作原声草稿 | Studio.cmd → 试剪环境 | 恒定帧率视频、原文硬字幕、MP4、复听点和技术报告 |
| 使用中英双语或必留原声位置 | Start.html 的命令生成器 | 便携或手动模式，需本人填写和核对翻译 |
| 借助其他助手 | [接入 Agent](AGENT_CLIENTS.md) | 同一套本机工具，手动确认写入和信任 |
| 验证完整制作链 | [完整媒体自检](DEPENDENCIES.md#完整媒体自检) | 另备 Node、Orkas CLI、本机审片依赖和支持独立 Agent 的会话 |

窗口打不开时可双击 **Setup.cmd**，按菜单选择 1 至 5，配置后使用 Start.html 生成命令。若网络中断，可重试同一配置。单位设备限制脚本执行时，请遵循管理员规定。原片、任务和个人配置应存放在本地非共享目录。

## 已有 Python 的手动模式

以下命令面向自己维护依赖的用户。已用窗口配置时，可在 Start.html 的命令生成器里选「便携模式」。先核对项目来源和脚本，再在解压目录打开 Windows PowerShell。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup-windows.ps1 --launch-demo
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 doctor
```

看到 `READY_OFFLINE_DEMO` 后，打开第一条输出中 `demo.outputs.workbench_html` 指向的文件。手动入口沿用本机 Python 3.12+，不下载依赖。命令中的 Bypass 只对本次进程生效。

- 找不到 Python 时，把当前终端的 `$env:VIDEO_DIRECTOR_PYTHON` 设为真实的 python.exe 绝对路径。脚本会跳过应用商店占位符和 Python 安装管理器。
- 手动模式默认私有目录是 `%USERPROFILE%\.video-director`。已有其他版本的配置时，建议传入新的 `--config` 文件，并在之后的命令中沿用它。移动解压目录后核对 `code_root`。
- 文字示例可用时，完整媒体环境仍可能显示 `PARTIAL`。查看所需能力的单项状态。安装路径、运行时布局和恢复方法见 [依赖说明](DEPENDENCIES.md)。

## 用自己的访谈比较 A、B 两版

选择本人有权使用的 SRT、JSON 或 TXT。下面的目录每次运行都会使用一个新名称。命令行不需要预先创建这个目录。

```powershell
$sub = (Read-Host '本机字幕或转录完整路径').Trim().Trim([char]34)
$person = Read-Host '受访人物'
$topic = Read-Host '本期主题'
$out = Join-Path $env:USERPROFILE ('Interview-' + [guid]::NewGuid().ToString('N'))
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 import-interview --transcript $sub --out $out --subject $person --topic $topic --target-duration 210 --option B
Write-Output $out
```

- `compare.html` 展示按原片顺序和重组后的剪法。`edit_brief.json` 登记两个选项。只读文字分析可查看 `NARRATIVE_ANALYSIS.json`。需要做预览时，请按下一节把原片与转录同时导入新的任务。
- JSON 可用 `{"segments":[{"start":0,"end":3.2,"speaker":"GUEST","text":"我当时决定留下。"}]}`，时间单位为秒。此处只展示字段，实际需要有足够完整对白。角色不确定时可省去 speaker。支持逐词时间，保留原始时间依据。
- 普通 TXT 若缺少时间码，结果仅供读稿。只有时间可靠、语境够完整且确实能形成两个版本时，才会生成两版选段。时长是目标值，保护完整问答可能让结果略长。
- 主题和对白语言不同时，请标记原片中不可丢失的发言位置。可重复添加 `--anchor-second`，每次填一个落在对白里的原片秒数。标记超出时长预算、落在停顿中或无法保留完整语境时，程序会提示调整。标记不会自动证明文意正确。

## 从转录制作原声预览

在 **Start.html → 制作预览** 填写选项并复制命令。用同一原片的真实字幕，选择单独存放的本地原片。便携模式沿用已配置的工具，手动模式首次需要 FFmpeg 和 ffprobe 的完整路径。请按提示输入素材授权和时间轴依据。请在 Windows 普通用户账户下运行。命令细节见 [两程序预览配置](DEPENDENCIES.md#轻量预览)。

1. 导入时带上 `--media`，绑定原片与转录摘要。检查 `compare.html`，留意开头有没有先给结论却丢掉问题，转折和结尾有没有保留限定条件。
2. `interview-draft --preview` 在无网络 AppContainer 中按帧剪辑，保留原声，生成 `draft_plan.json`、`material-preview/preview.mp4`、`preview.srt`、`review.html` 和 `report.json`。字幕已直接压入画面，打开 MP4 即可看见。SRT 可用来单独校对。
3. 检查输出中的 `status`、`acl_cleanup` 和 `result`。启动成功时分别应看到 `PASS`、`REVOKED` 和草稿状态 `DRAFT_ONLY`。预览仍需人工看听。时间戳不规则、来源变化或关键技术检查失败会阻止正常交付。不要覆盖原任务来掩盖差异。

打开 `material-preview/review.html` 即可播放本地试片。点击剪口、短字幕或低声段会从该点前两秒开始回放。短句检查取连续片段内 0.25 至 1 秒的原始话轮，按时长从短到长最多查 48 处。低声提示只说明信号弱。请把此页面和试片一起保存在私有目录，页面包含预览字幕。

需要中英双语时，在 **Start.html → 制作预览 → 画面字幕** 选择中文在上、英文在下。使用 16:9 的英文访谈，按终端提示填写本地翻译表，详见[翻译模板步骤](DEPENDENCIES.md#轻量预览)。只用原文时无需准备翻译。导入访谈还可用 `--break-before-second` 标明新话题在原片中的话轮起始秒数。系统仍会检查是否拆开了单词或问答。

预览会检查每个非连续剪口前后约一秒的实际画面。如检测到残镜，会保留草稿和检测时间供修改。生成时按每条字幕的中间帧比对白字和黑色描边，双语逐行检查。此项只证明抽查时字形轮廓与预期渲染一致，不能识别错字、方框字或判断翻译质量。

**怎样读懂自动审片？** 工作室逐帧测量画面变化，按每条字幕的中间帧抽查硬字幕，按最长 250 毫秒一段连续对照原片和预览的音量，并在部分窗口核对声音时间偏移。原片有声、预览持续缺声，单帧错切或漏烧字幕等故障会阻断试剪。可定位时显示复查时间。技术报告中 `PASS` 表示已测项通过，`REVIEW_ADVISORIES` 列出需要留意的地方，`UNKNOWN` 表示部分证据不足。未测区间的口型、翻译准确性、情节是否完整，仍需本人判断。

**语音识别的范围**　每次最多三小时，单音轨。自动生成的是原文初稿，按发言分段，可能听错或漏句。识别稿、核听页和每次修订都保存在本机。复用相同内容与语言的识别稿可节约时间。需要重跑时勾选「强制重新识别」，保留旧稿。纯录音识别稿只用于核听和选段。要试剪 MP4，请直接从原视频识别，或确认录音与原视频时间轴完全一致后，把 SRT 单独导入并选择视频。双语需自己提供翻译。详见[安装、导出与修复](DEPENDENCIES.md#从音视频识别对白)。

## 如何核实工作流

- 完整运行时可执行 [合成媒体自检](DEPENDENCIES.md#完整媒体自检)，查看实际渲染前后的时间线、缓存复用和复检证据。示例不会创建可发布成片。
- 在启用原生 Agent 的工作区，Director 按 [项目约定](AGENTS.md) 主控。用 `preview-review` 生成只读审片任务后，协调器分两次派给独立 Reviewer。任务就绪、Agent 已执行、技术检查通过和本人批准分别记录。普通 Python 脚本不会启动或冒充真实 Agent。
- 审片证据留在本机。独立 Agent 只接收限定文字摘要、测量结果和文件标识，可能含少量对白摘录。没有相应授权时请只运行本地工具。封存初评后才提供原片时间映射。网页和自动检查均无权批准 FINAL。
- [开发与发布核对](RELEASE_CHECKLIST.md) 包含源码自测和公开范围验证。Windows 已做本机验证，macOS、Linux 和不同机器上的运行时兼容性尚未全面验证。

## 核对剪口和来源

正式渲染前，请把看听反馈和对应的原声预览、草稿一起保存。预览确认只对该次选段有效。指定原片、字幕文字、切点或声音改变时，请重新预览并确认。自动规划会用可靠的逐词时码检查相邻发言，必要时向内收一帧，保留完整发言和明确指定的保护区。没有足够时码的剪口仍需人工听辨。

完成完整制作链后，可从已登记的分块审片版反查音画来源。先确认完整运行时已配置，选取该次任务专用的输出根目录、其中的任务文件夹（含 `job_manifest.json`）和原片。下面查询审片版的第 1 秒和第 10.5 秒。

```powershell
$out = (Read-Host '本次任务专用输出根目录').Trim().Trim([char]34)
$job = (Read-Host '任务文件夹').Trim().Trim([char]34)
$src = (Read-Host '原片文件').Trim().Trim([char]34)
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 local --output-root $out --media $src director trace-time --job $job --at 1 --at 21/2 --from-domain MASTER --to-domain RAW --stream both
```

`MASTER` 是审片文件，`PROGRAM` 是剪辑时间线，`POOL` 是素材池，`RAW` 是登记原片，`SOURCE` 是有独立依据的来源时钟。请分别看画面和声音。转场可以有两个画面来源，同一帧也可被重复使用。`UNKNOWN` 表示缺少对应证据。时间坐标不能证明主观听感和口型。草稿、单独预览或发生改动尚未复检的工程不能用于这项查询。

## 公开范围

此仓库供公开查看与评估，未附单独开源许可证。仅提供通用代码、模板、虚构示例和测试。第三方程序、模型权重、用户配置、历史项目和私人音画不随仓库分发。详见 [第三方组件说明](THIRD_PARTY_NOTICES.md)。
