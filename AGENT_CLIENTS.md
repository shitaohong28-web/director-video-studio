# 在常用的 AI 助手中使用 Director

首次使用请先解压，双击 `Studio.cmd`，配置文字或试剪环境。进入 **接入 Agent → 测试本机 MCP**。看到 5 个工具，说明本机已能启动工具进程、列出工具并调用 `studio_status`。即使没有外部账号，也能在窗口里使用工作室。

## 用一份虚构访谈确认连接

1. 从下表选一个已经安装的客户端。优先在独立项目内试用。要写入个人配置时，先保存工作并关闭该客户端。
2. 在工作室中点「检查配置」。核对目标路径、范围和动作，需要新增时再点「确认写入」。只有明确确认才会修改目标文件。若已是相同配置，直接打开相应项目即可。
3. 在客户端里重新打开项目，检查服务器的本地命令、目录、信任提示和工具权限。客户端支持 MCP 也可能默认禁用工作区服务。只信任自己核对过的目录。
4. 发送下方指令，查看工具调用记录。成功调用会返回 `DEMO_READY`、两组时长和新的 `run_id`。在「试剪与修订 → 所有记录」里打开对应编号的文件夹，按结果中的相对路径查看本机工作台。如果只有服务器名称，没有工具结果，请核对客户端授权。

> 调用 director-video 的 studio_demo，比较 A、B 版的时长、需要复听的段数，告诉我工作台的相对路径。然后用同一个 run_id 调用 studio_summary 复查。只用虚构示例，不要读取其他文件、运行终端或上传内容。

## 用自己的访谈试一次

在窗口打开收件箱，放入获准使用且时间码准确的 `访谈.srt`。以下指令只请求文字选段。可把文件名和时长换成自己的。

> 请调用 director-video 的 studio_status。确认可以读稿后，用 studio_plan 处理收件箱中的“访谈.srt”，目标 60 秒。用 studio_summary 核对同一任务，比较两版时长、结构风险和需要复听的位置，告诉我如何打开 compare.html。只使用这三个工具，先不渲染、不上传素材。

收到摘要后，请在窗口的「所有记录」按任务编号打开对比页。工具摘要不含完整原话，也不会替你确认内容。可在「访谈选段」导入同一份稿件、设置相同时长并核对选项，或按本文后面的单次许可流程继续。带主题、必留位置或双语的任务请保持原有参数，按对应入口重新核对。

若已有支持独立子 Agent 的主会话，并已配置完整审片运行时，可在该会话使用下面的指令。只在有权限分享限定文字与测量摘要时使用。

> 你是 Director。按项目 AGENTS.md 接手这次已完成的预览，核对原片、选段和字幕身份。使用 preview-review。先派一个无历史上下文的审片员，只看允许的初评材料。封存初评，再派另一位回查原片时间码。给我有依据的修改建议和需本人看听的位置。遇到缺环境、缺权限或无法独立派工请列出具体缺项。不要模拟审片员，不做 FINAL，不发布。

## 客户端选择

下表的 `clients` 指安装时生成的私有目录，含本机绝对路径。窗口中的「打开配置目录」打开相应模板或项目，个人配置的实际目标以「检查配置」显示的路径为准。

| 客户端 | 从哪里开始 | 范围和注意事项 |
| --- | --- | --- |
| [Claude Code](https://code.claude.com/docs/en/mcp) | 用它打开 `clients/Claude-Code` | 项目内的 `.mcp.json` 已就绪。首次使用按客户端提示批准。可用 `claude mcp list` 核对连接 |
| [VS Code](https://code.visualstudio.com/docs/copilot/customization/mcp-servers) | 打开 `clients/VS-Code` | 读取项目 `.vscode/mcp.json`。需有支持 MCP 的聊天功能，按提示启用服务和工具 |
| [Antigravity](https://antigravity.google/docs/mcp/) | 窗口选择 Antigravity，核对用户配置 | 当前用户的 `.gemini/config/mcp_config.json`。项目目录的 `.agents/mcp_config.json` 仅供参考，请在客户端中核对实际加载位置 |
| [Gemini CLI](https://geminicli.com/docs/tools/mcp-server/) | 用独立项目 `clients/Gemini`，或选择合并到用户配置 | 项目和用户均使用 `.gemini/settings.json`。选择一种，避免重复。未信任目录可能禁用服务，用 `gemini mcp list` 核对 |
| Codex | 核对 `CODEX_HOME/config.toml`，默认是用户目录下的 `.codex/config.toml` | 使用 `mcp_servers`。指定过 CODEX_HOME 时先确认目录存在，检查 `codex mcp list` |
| 其他 MCP 客户端 | 参考 `clients/MCP/server.json` 中的命令和参数 | 需支持本机 stdio。保持参数数组的边界和顺序，不要拼接成一条 shell 命令。工作室不监听网络端口 |
| [DeepSeek 工具调用](https://api-docs.deepseek.com/guides/tool_calls/) | 在支持函数调用的宿主程序中使用 `clients/DeepSeek` | 见下文。没有安装网页版插件，也不自动调用付费 API |

这些文件只连接本机工具。第三方客户端的版本、账号、模型、计费和管理员策略由使用者自行检查。用本机示例或完成配置都不能证明某一远程模型已成功运行。

## 工具能做什么

| 名称 | 参数举例 | 结果 |
| --- | --- | --- |
| `studio_status` | `{}` | 离线文字入口、收件箱和记录目录的状态 |
| `studio_demo` | `{"option":"B"}` | 单独新建虚构示例和工作台 |
| `studio_plan` | `{"transcript":"例子.srt","option":"B","target_duration_sec":40}` | 文字方案、连贯性和复听提示。也可传 `subject` 和 `topic` |
| `studio_summary` | `{"run_id":"返回的20位编号"}` | 重新读取已完成的文字任务，返回时长和检查摘要 |
| `studio_preview` | `{"permit_id":"操作者提供的一次性许可"}` | 只执行该次本机原文字幕试剪，成功状态为 `DRAFT_ONLY` |

「打开收件箱」后，放入允许处理的 UTF-8 SRT、JSON 或 TXT，每个文件最多 1 MiB、4096 段。只告诉助手文件名。时长为 1 到 86400 秒。没有可靠时间码时只读稿。工具不返回原始转录全文。任务记录、字幕、HTML、备份、许可和音画均留在个人目录，请勿提交到 Git。

**隐私边界**　客户端可能把提示词、文件名、工具参数和结果转给远端模型。仅使用有权提供的信息。不要把许可证据、原声、密钥或私有文件夹直接贴进聊天。允许助手任意执行系统命令或浏览文件会赋予其额外权限。若需严格限制，请仅开放上述工具，禁用额外的终端和文件权限。使用个人原片时可直接在本机窗口试剪。

## 从 PowerShell 验证

在解压目录下运行。窗口检查和以下命令均不会自动批准外部客户端。便携模式使用它自己的 Python。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable paths
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable check-agents
'{}' | powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable agent call studio_demo
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable connect antigravity
```

`paths` 显示配置、项目、收件箱和记录目录。工具返回的 `runs/…` 从 `workspace` 开始定位。运行 `check-agents` 后，`MCP_OK` 只表示本机工具通讯通过。请另看 `preview_ready`、`preview_check` 和 `client_attention`。试剪前还会执行本机隔离和素材检查。

最后一条是配置预览。可将名称换为 `gemini`、`codex`、`claude` 或 `vscode`。若要使用另一个项目，只有后两项可加 `--project` 和已存在的绝对目录。核对输出后，在同一条命令后加 `--apply` 才会写入。勿在共享代码目录提交含个人路径的配置和备份。

### DeepSeek 等函数调用宿主

在宿主中把 `tools.json` 解析为函数定义数组。取得模型返回的一个 `tool_calls` 元素，检查工具及参数，确认用户允许后，直接启动 `dispatch.json` 指定的可执行文件和参数数组。将单个元素以 UTF-8 JSON 写入标准输入并关闭输入。检查退出状态和输出的 `role`、`tool_call_id`、`content`。是否将结果发回模型由宿主和本人决定。多次调用逐个处理，保留原始调用编号，不重复执行试剪。

可以在本机先模拟一轮，不发送模型请求。

```powershell
'{"id":"demo-1","type":"function","function":{"name":"studio_status","arguments":"{}"}}' | powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable dispatch
```

标准输入最多 64 KiB。Windows PowerShell 5.1 管道传中文时，请在当前终端把 `$OutputEncoding` 设为 `[Text.UTF8Encoding]::new($false)`，或由宿主直接发送 UTF-8 字节。

### 由本人签发试剪许可

已有匹配的带时间码转录和本机原片，并且本人同意后才使用。在单独终端中运行下方命令，按实际需要调整 B 版和 40 秒。只需要试剪时可直接用桌面窗口完成这一步。

```powershell
$media = (Read-Host '本人授权的原片完整路径').Trim().Trim([char]34)
$transcript = Read-Host '收件箱内的同源字幕文件名'
$rights = Read-Host '有权本机试剪的依据'
$timing = Read-Host '确认字幕与原片共用时间轴的依据'
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable agent permit --media $media --transcript $transcript --option B --target-duration-sec 40 --rights-basis $rights --timebase-evidence $timing
```

只通过可信通道将返回的 `permit_id` 交给本次工具。它与选用的素材、参数、环境和工作室版本绑定。执行失败或输入有变化时先核对原因，需要重新试剪时由本人另行授权。不得由模型代签。任何工具都不能批准 FINAL 或发布。

## 出错和恢复

- `DRY_RUN` 只预览。写入成功会显示 `APPLIED`，完全相同为 `UNCHANGED`。合并旧配置时会在同级的 `.director-…` 目录保留原文件，输出含备份位置。只改选定客户端的 `director-video` 条目，不替用户批准信任提示。
- 已有同名不同内容、JSON 含重复键、注释或尾逗号、无法安全扩展的 TOML、链接目录等会阻止写入。先在相应客户端中核对，勿直接覆盖整个文件。安装器会保留个人修改，`client_attention` 列出需检查的模板。
- 遇到 `CONFIG_BUSY`、`CONFIG_CHANGED` 或中途断电，先关闭客户端和其他配置进程。核对目标文件、同级备份及 `.director-video.lock`。如目标缺失且备份无误，先保留副本再恢复原文件。存在后续编辑时请手动合并。确认没有进程使用且已妥善保存内容，再将残留锁目录移到私有备份目录，重新检查。
- 要断开，关闭客户端并只移除新增的 `director-video` 条目。配置此后没有其他改动时也可恢复备份。移动源码或重新解压后需重新配置，旧路径不会被自动替换。
