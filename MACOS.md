# 在 Mac 上剪第一段访谈

Mac 试用版和 Windows 共用选题、A/B 选段、MCP 调用、试剪许可与技术审片。Mac 使用本地 Python 窗口，支持先试用文字流程，再按需安装媒体工具。首轮建议先做 30–60 秒原声草稿。请保留原片和原项目。

## 从 GitHub 开始

1. [下载源码 ZIP](https://github.com/shitaohong28-web/director-video-studio/archive/refs/heads/main.zip)，解压到本机非同步目录。请核对仓库和脚本来源，勿直接在压缩包里运行。
2. 在访达中打开 `Studio.command`。若解压工具没有保留执行权限，也可以在终端进入解压文件夹，运行下方命令。遇到系统安全或管理策略拦截时请停止并核对来源，保留系统保护。
3. 程序会查找带 Tk 的 Python 3.12 或以上版本。缺少时先征求同意，再下载 [Python 官方通用安装包](https://www.python.org/downloads/release/python-31411/)，核对 SHA-256 和签名后打开系统安装器。Apple 芯片和 Intel 共用此包。请自行确认安装、系统密码和条款。随后回到提示框点「继续」。已有其他解释器时，可把环境变量 `DVS_MAC_PYTHON` 指向其绝对路径。
4. 在「访谈选段」点「使用示例」，用 48 秒虚构文字稿比较两版剪法。无需账号、API 密钥、视频工具或模型。也可以选自己的 UTF-8 SRT 或 JSON，至多 1 MiB、4096 段。TXT 可分析内容，试剪需时间码。

```sh
/bin/sh ./Studio.command
```

## 从原片到 MP4

- **已有字幕**　打开「环境配置」，选「配置试剪」。Apple 芯片使用 [Homebrew](https://brew.sh/) 安装或复用 [ffmpeg-full](https://formulae.brew.sh/formula/ffmpeg-full)。需要 libass、H.264 编码和能显示字幕的本机字体。
- **Apple 芯片**　macOS 15 及以上若缺少 Homebrew，工作室可以在你同意后下载[官方安装包](https://github.com/Homebrew/brew/releases/tag/7.0.23)，核对摘要和系统签名后打开。请亲自完成安装，再回到工作室重新点击配置。已有 Homebrew 可直接复用。各工具和依赖的下载量以本机为准。
- **Intel Mac**　优先复用已安装的 ffmpeg-full 和 whisper-cli。缺少时，经你确认，从 [Evermeet](https://evermeet.cx/ffmpeg/) 下载 Intel 版 FFmpeg 和 ffprobe 9.1，共约 53 MB。它是 [FFmpeg 下载页](https://ffmpeg.org/download.html)列出的独立构建源。选择自动字幕时另从 [whisper.cpp 官方发布包](https://github.com/ggml-org/whisper.cpp/releases/tag/v1.9.2)下载约 51 MiB，仅提取 macOS 语音库。工作室逐个核对压缩包和目标文件的大小及 SHA-256，保存在用户工作室目录。此路径无需编译或安装 Homebrew。
- **没有字幕**　选「配置自动字幕」会一并准备 FFmpeg、whisper.cpp 和 small 模型。Apple 芯片通过 [Homebrew](https://formulae.brew.sh/formula/whisper.cpp) 安装语音工具。下载模型约 465 MiB，来源和摘要见 [speech-lock.json](tools/speech-lock.json)。已有对应文件可点「使用已有模型」。只有本人确认后才执行安装或下载。
- **做试剪**　选择本机单音轨原片，使用「从音视频识别」，或导入与原片同起点的字幕。原片应从零开始、帧率恒定，短边至少 720 像素。先设置目标秒数和可选主题，再比较两版，查看前后问答、遗漏和转场。选定其中一版后，在「试剪与审片」确认本次使用权限和时间轴。输出硬字幕 MP4、SRT、文件摘要和审片页。原片与转录请保存在源码目录之外。
- **复核与修订**　先按提示回听剪口，再完整观看。普通话识别可能混用繁简，务必核对姓名、数字和否定词。可修订 SRT 的单处文字或重新导入新稿。每次试剪独立保存，修改后重新确认。工作室不会自动批准或发布。
- **接着在 Final Cut Pro 编辑**　对已核验试剪选择「导出剪辑时间线」。导出的 FCPXML 1.7 引用本机原始 MOV、MP4 或 M4V，按原始帧率保留主轨顺序、入点、出点和原声。请先确认素材时间码从零开始。字幕另存 Interview.srt。时间线包含本机路径，请勿公开上传。此功能只校验 XML 结构和帧时间，尚未在 Final Cut Pro 内完成导入验收，特效和调色不在范围内。

## 安装位置和限制

- 默认保存在 `~/Library/Application Support/Director Video Studio/Mac`。每个源码目录独立登记工具，保留历史任务，模型可跨工作室复用。移动源码或更新 Homebrew 后，重新检查并登记当前版本。重新配置会保留旧设置。选择「接入 Agent → 生成独立配置」后自行检查对应文件和客户端的信任提示。配置包含本机路径。
- 试剪与识别要求系统提供 `/usr/bin/sandbox-exec`，并实际阻止父、子进程的网络探测和对授权范围外测试文件的读写。缺失、拒绝加载或核验失败时停止媒体步骤，不降级到普通宿主运行。macOS 版本差异可能影响此功能。技术报告保留不同系统各自的隔离证据。
- 请选择本机或本地外置卷上完整下载的素材。不要选择云占位文件、网络共享或同步目录。磁盘估算按 16 kHz 单声道临时音频和 64 MiB 余量计算，单次转录上限 3 小时。另为原片、缓存和导出预留空间。
- Mac 按任务串行运行，限制处理时长和单个文件大小。启动器约每 250 毫秒检查本次进程组的常驻内存总和。试剪预算 2 GiB，识别预算 3 GiB。发现超限或持续读不到用量时会停止工作。此采样可能漏掉短时峰值，也可能重复计入共享内存，不具备操作系统级硬限制的精度。
- 配置自动字幕时会在断网环境内实际加载模型。使用 whisper-cli 时通过一秒合成静音验证带时间码的 JSON 输出。低置信度仅用于提示核听，剪辑和转录都不会自动给出本人批准。
- Mac 端目前侧重访谈试剪。完整的原生独立审片、Orkas 制作和生产级交付仍需已验证的 Windows 环境。客户端回执、剪口技术检测和人工评价各自独立。没有通过这些命令申请 FINAL 的入口。

## 本机自检

进入解压文件夹后，在终端分别运行。带参数的自检不会安装依赖。请先在窗口里准备相应的组件。

```sh
/bin/sh ./Studio.command --check
/bin/sh ./Studio.command --self-test
/bin/sh ./Studio.command --window-check
/bin/sh ./Studio.command --doctor
/bin/sh ./Studio.command --mac-smoke
```

| 命令 | 成功时能证明什么 |
| --- | --- |
| `--check` | 本地 MCP 服务响应。`install_options` 分别列出试剪和自动字幕的安装计划。已有登记仍显示 NOT_CHECKED，未尝试运行媒体组件 |
| `--self-test` | 在临时目录完成虚构文字稿两版选段和回执核对 |
| `--window-check` | 在图形会话里构造四个窗口页面，未触发媒体操作 |
| `--doctor` | 同窗口「检查环境」，分别核对文字、试剪、自动字幕。只有隔离通过才显示 MEDIA_READY，`features.speech` 为 READY 表示已核验语音组件和模型。NOT_RUN 表示未做媒体自检 |
| `--mac-smoke` | 用已配置的本机工具，在独立临时目录生成虚构原片、试剪、审片页、FCPXML 与 SRT。只用合成材料，不下载模型，不上传文件。真实对白、人工审片及 Final Cut Pro 实际导入需另行验证 |
