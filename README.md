# Director Video Studio

在自己的 Windows 电脑上整理长访谈、比较两版剪法、制作原声预览，并追查某个剪口的声音和画面来自哪里。

**第一次看项目**　从 GitHub 选择 **Code → Download ZIP**，完整解压，双击 [Start.html](Start.html)。点击「打开交互示例」即可试用。只需浏览器，无需登录、联网、安装 Python 或提供素材。在 GitHub 网页上点击 HTML 文件只能查看源码。

[交互示例](Demo.html) 使用虚构对白。可切换剪辑版本、拖动时间轴，对比字幕返工结果，测试网页禁止自动签发的规则。页面不会运行终端命令、读取私人文件或调用模型。

## 根据手里已有的材料选择入口

| 目标 | 需要准备 | 运行后可以看到 |
| --- | --- | --- |
| 看示例 | 浏览器 | 解压后打开 Start.html |
| 比较访谈结构 | Python 3.12+、本地文字稿 | 选段、原片时间、问答关系、结构差异和时长 |
| 制作有声预览 | 再准备带时间码的转录、恒定帧率原片、独立版 FFmpeg 和 ffprobe | 原声 MP4、字幕、来源与技术检查报告 |
| 检查完整制作链 | 另配 Node、Orkas CLI 和本机审片依赖 | 合成媒体渲染、风险定位、局部返工与复检 |
| 独立审片 | 完整运行时和支持独立 Agent 的 Codex 会话 | 初评封存后再核对来源。保留待人工看听项 |

普通用户可直接在 **Start.html** 选择「环境检查」「比较方案」或「制作预览」。页面按所选时长、方案和必留原声时间生成命令，文件路径在本机 PowerShell 中输入。下面也提供手工操作方式。

## 第一次运行

在解压出的项目根目录打开 Windows PowerShell，先确认文件来源和脚本内容。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup-windows.ps1 --launch-demo
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 doctor
```

看到 `READY_OFFLINE_DEMO` 后，打开第一条输出中 `demo.outputs.workbench_html` 指向的文件。离线文字流程不依赖 Git、FFmpeg、付费插件、API 密钥或模型。命令仅对当前进程使用 Bypass。脚本不会自动下载依赖或改写系统 PATH。

- 找不到 Python 时，把当前终端的 `$env:VIDEO_DIRECTOR_PYTHON` 设为真实的 python.exe 绝对路径。脚本会跳过应用商店占位符和 Python 安装管理器。可在资源管理器中查看文件属性，确认文件说明是 Python。
- 默认私有目录是 `%USERPROFILE%\.video-director`。已有其他版本的配置时，建议传入新的 `--config` 文件，并在之后的命令中沿用它。移动解压目录后核对 `code_root`。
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

在 **Start.html → 制作预览** 填写选项并复制命令。用同一原片的真实字幕，选择单独存放的本地原片。按提示提供 FFmpeg 和 ffprobe 的完整路径、素材授权和时间轴依据。请在 Windows 普通用户账户下运行。命令细节见 [两程序预览配置](DEPENDENCIES.md#轻量预览)。

1. 导入时带上 `--media`，绑定原片与转录摘要。检查 `compare.html`，留意开头有没有先给结论却丢掉问题，转折和结尾有没有保留限定条件。
2. `interview-draft --preview` 在无网络 AppContainer 中按帧剪辑，保留原声，生成 `draft_plan.json`、`material-preview/preview.mp4`、`preview.srt`、`review.html` 和 `report.json`。字幕已直接压入画面，打开 MP4 即可看见。SRT 可用来单独校对。
3. 检查输出中的 `status`、`acl_cleanup` 和 `result`。启动成功时分别应看到 `PASS`、`REVOKED` 和草稿状态 `DRAFT_ONLY`。预览仍需人工看听。时间戳不规则、来源变化或关键技术检查失败会阻止正常交付。不要覆盖原任务来掩盖差异。

打开 `material-preview/review.html` 即可播放本地试片。点击剪口、短字幕或低声段会从该点前两秒开始回放。短句检查取连续片段内 0.25 至 1 秒的原始话轮，按时长从短到长最多查 48 处。低声提示只说明信号弱。请把此页面和试片一起保存在私有目录，页面包含预览字幕。

需要中英双语时，在 **Start.html → 制作预览 → 画面字幕** 选择中文在上、英文在下。使用 16:9 的英文访谈，按终端提示填写本地翻译表，详见[翻译模板步骤](DEPENDENCIES.md#轻量预览)。只用原文时无需准备翻译。导入访谈还可用 `--break-before-second` 标明新话题在原片中的话轮起始秒数。系统仍会检查是否拆开了单词或问答。

预览会检查每个非连续剪口前后约一秒的实际画面。如检测到残镜，会保留草稿和检测时间供修改。生成时按每条字幕的中间帧比对白字和黑色描边，双语逐行检查。此项只证明抽查时字形轮廓与预期渲染一致，不能识别错字、方框字或判断翻译质量。

预览沿用输入转录，没有自动翻译或替人纠正识别错误。部分英文长行会在逐词时码可核对的位置重新断句，过快的对白和未识别的说话人仍需逐条检查。系统会检查时间戳、字幕可读性、相应原片的画面区域和部分音频窗口。局部波形一致只能说明已测区间的声音对应。请完整核听短句、剪口、低声段和人名，并核对口型。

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
