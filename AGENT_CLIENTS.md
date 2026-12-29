# 在常用的 AI 助手中使用 Director

Mac 用户请按 [Mac 配置说明](MACOS.md) 启动，打开「接入 Agent」并生成独立配置。Mac 客户端和 Windows 共用工具名和任务编号格式。下面的 PowerShell、注册表及自动写入个人配置的步骤仅适用于 Windows。

首次使用请先解压，双击 `Studio.cmd`，配置文字或试剪环境。进入 **接入 Agent**。没有外部账号也能使用工作室。

| 操作 | 能确认什么 |
| --- | --- |
| 测试本机 MCP | 启动本机服务，列出 5 个工具并读取状态。不会新建试用记录 |
| 本机实跑示例 | 只读检查所选客户端配置，再用内置命令执行虚构示例并按编号复查。全程无需模型 |
| 核对回执 | 输入 20 位任务编号，核对本机记录、摘要、文件、所选协议及可用的客户端名称提示 |

选择 DeepSeek 后，演练使用本机 JSONL 函数连接。其他选项使用本机 MCP。配置状态与本机演练结果分开显示，即使配置缺失或有冲突，也能测试内置工具。**第三方客户端仍需本人检查信任提示和工具权限。** 切换下拉选项不会代替你启动或登录客户端。

## 用一份虚构访谈确认连接

1. 从下表选一个已经安装的客户端。优先在独立项目内试用。要写入个人配置时，先保存工作并关闭该客户端。
2. 在工作室中点「检查配置」。核对目标路径、范围和动作，需要新增时再点「确认写入」。只有明确确认才会修改目标文件。若已是相同配置，直接打开相应项目即可。
3. 在客户端里重新打开项目，检查服务器的本地命令、目录、信任提示和工具权限。客户端支持 MCP 也可能默认禁用工作区服务。只信任自己核对过的目录。
4. 在你已获准使用的客户端发送下方指令，核对它的工具调用记录。成功调用会返回 `DEMO_READY`、两组时长和新的 `run_id`。把编号填入工作室「核对回执」，再从「试剪与修订 → 所有记录」打开对应文件夹，按结果中的相对路径查看本机工作台。如果只有服务器名称，没有工具结果，请核对客户端授权。

> 在同一个 director-video 连接中先调用 studio_status。就绪后调用 studio_demo，再把它返回的 run_id 原样传给 studio_summary。核对两次摘要，告诉我任务编号、A/B 版时长、需要复听的段数和工作台相对路径。只用虚构示例，不要读取其他文件、运行终端或上传内容。

## 用自己的访谈试一次

在窗口打开收件箱，放入获准使用且时间码准确的 `访谈.srt`。以下指令只请求文字选段。可把文件名和时长换成自己的。

> 请在同一 director-video 连接中调用 studio_status。确认可以读稿后，用 studio_plan 处理收件箱中的“访谈.srt”，目标 60 秒。用 studio_summary 核对同一任务，告诉我任务编号、两版时长、结构风险、需要复听的段数和 compare.html 的位置。只使用这三个工具，先不渲染、不上传素材。

收到摘要后，请在窗口的「所有记录」按任务编号打开对比页。工具摘要不含完整原话，也不会替你确认内容。可在「访谈选段」导入同一份稿件、设置相同时长并核对选项，或按本文后面的单次许可流程继续。带主题、必留位置或双语的任务请保持原有参数，按对应入口重新核对。

Windows 上的原生 Codex 主控可使用[便携版预览审片](DEPENDENCIES.md#便携版预览审片)。在「环境配置」中选装审片工具，再把原片和同一次生成的预览文件路径告诉主控。只在有权限分享限定文字与测量摘要时使用。

> 你是 Director。按项目 AGENTS.md 接手这次已完成的预览，核对原片、选段和字幕身份。便携版按 DEPENDENCIES.md 使用 review-setup --check、review-start 和 review-task。若已在完整制作环境内，则使用 preview-review。先派一个无历史上下文的审片员，只看允许的初评材料。封存初评，再派另一位回查原片时间码。给我有依据的修改建议和需本人看听的位置。遇到缺环境、缺权限或无法独立派工请列出具体缺项。不要模拟审片员，不做 FINAL，不发布。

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
| `studio_summary` | `{"run_id":"返回的20位编号"}` | 复查文字方案或新试剪的摘要和相对路径。不会重新试剪或再次使用许可 |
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

### 本机实跑与回执核对

工作室窗口自己也是本机 MCP 客户端。用窗口生成方案或直接试剪时，它会先检查就绪状态，在同一个连接内读取新任务摘要，再把编号填入「接入 Agent」。点「核对回执」可以检查本机文件。窗口报告的客户端提示为 `director-desktop`。若试剪期间连接中断，请先查「所有记录」，不要重复签发。

在解压目录打开 PowerShell。先把 `$client` 改成需要检查的选项。首条检查只读，第二条额外创建一份虚构示例并回读。

```powershell
$client = 'claude'
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable check-agents --client $client
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable check-agents --client $client --exercise
```

| `--client` | 只读核对的对象 |
| --- | --- |
| `claude`、`vscode` | 安装生成的 Claude Code、VS Code 独立项目中 `director-video` 的注册项。另选项目时请用 `connect ... --project` 单独核对 |
| `codex`、`gemini`、`antigravity` | 对应的当前用户配置，与 `portable connect` 预览使用同一个检查 |
| `mcp`、`deepseek` | 本机 MCP 或函数配置模板，无法得知其他程序是否已导入 |

`config.status` 的 `MATCH` 表示配置与当前工具一致。`MISSING` 表示缺文件，`ENTRY_MISSING` 表示缺服务条目，`CONFLICT` 表示存在不同设置。遇到 `INVALID` 或 `UNAVAILABLE` 请检查文件格式、目录和权限。检查和演练均不会执行配置中的命令、输出原设置或改写配置。旧用法 `--exercise mcp` 和 `--exercise deepseek` 仍可用，只检查内置适配器，不绑定某个客户端。

如需追加自己的稿件，把已获准的文件放进收件箱，指定与实际文件完全一致的名称。下面的命令会同时生成演示记录和这份稿件的记录。只需本机处理时可以直接使用这条命令。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable check-agents --client $client --exercise --transcript '访谈.srt' --target-duration-sec 60 --option B
```

`EXERCISE_OK` 表示本地宿主已实调工具并核对同一任务的结果。看 `demo.run_id`、`plan.run_id` 和 `plan.status`。没有可靠时间码时会返回 `TIMECODES_REQUIRED`，可用素材不足时会返回 `MORE_MATERIAL_REQUIRED`。这两种结果都需要补充材料。只有 `PROPOSALS_READY` 才有正式对比页。脚本仅按内置定义启动本机工具，已修改的个人客户端设置不会被执行。

检查第三方客户端时，使用它实际返回的编号。下面的命令只读取已有记录。

```powershell
$run = Read-Host '输入本次任务的 20 位编号'
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable check-agents --client $client --verify-run $run
```

在同一 MCP 或 JSONL 函数连接内查到就绪状态、新建演示、读稿或获准的试剪任务、复查同一编号的摘要后，工作室会在 `workspace/.client-receipts/` 另存一份本机回执。不会改写任务内容。回执记录工具名、协议、客户端类别提示、演练选项、编号和散列，不保存原文、文件名、完整路径、密钥或许可。核对会重新读取该编号的摘要，检查列出的输出文件和该次导入的文字快照。之后替换收件箱里的文件不会改变已导入的快照。

- `RECEIPT_MATCH` 表示上述本机内容一致。`client_hint` 来自连接时自报的名称，身份保持 `UNVERIFIED`。回执没有第三方签名。确认具体客户端还需对照它自己的工具记录。回执无法证明它是否用了在线模型、是否完成独立审片或已取得本人批准。
- `source` 为 `LOCAL_EXERCISE`、`LOCAL_DESKTOP` 或 `LOCAL_SDK_CHECK` 表示本机演练、工作室窗口或 SDK 检查。核对助手时，请填入助手自己的编号。`MCP_SESSION` 的 `client_match=HINT_MATCH` 只表示自报名称相符，`UNKNOWN` 表示无法识别。`FUNCTION_SESSION` 和通用 MCP 仅比较协议，返回 `PROTOCOL_ONLY`。
- `RECEIPT_CLIENT_MISMATCH` 表示连接名称提示或本机演练选项和当前选择不同。`RECEIPT_PROTOCOL_MISMATCH` 表示函数和 MCP 类型不符。请核对选择与编号，无需重做试剪。不带 `--client` 的 `--verify-run` 仅检查本机完整性，返回 `NOT_REQUESTED`。
- `RECEIPT_MISSING` 表示没有此编号的完整回执。常见情况包括连接中途重启、没有先查状态、漏掉摘要、旧版任务或回执目录不可写。可在同一连接重新用虚构示例试一次。无需重新试剪。
- `RECEIPT_MISMATCH` 表示记录、文件或路径未通过核对。先检查任务编号、原记录及工作区完整性，保留现有文件。

### DeepSeek 等函数调用宿主

把 `clients/DeepSeek/tools.json` 作为函数定义数组，核对 `serve-functions.json` 中的程序和参数。每个宿主会话只启动一个进程，直接传参数数组。也可用下面的便携命令启动同一接口。只接受获准的工具调用，是否向模型发送摘要由宿主和本人决定。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable serve-functions
```

按顺序逐行输入，每次等一行响应。第三行的 `0123456789abcdef0123` 换成第二行响应 `content` 中的 `run_id`。

```jsonl
{"id":"s1","type":"function","function":{"name":"studio_status","arguments":"{}"}}
{"id":"d1","type":"function","function":{"name":"studio_demo","arguments":"{\"option\":\"B\"}"}}
{"id":"r1","type":"function","function":{"name":"studio_summary","arguments":"{\"run_id\":\"0123456789abcdef0123\"}"}}
```

每行是一个完整的 `tool_calls` 元素。保留原始调用编号，逐条检查 `role=tool`、相同的 `tool_call_id`，再将 `content` 解析成 JSON。请求格式错误会返回顶层 `error`。工具拒绝和重复编号会在 `content` 里返回 `error`。连接可继续使用，切勿自动重发试剪。每个连接最多接受 4096 个不同编号，完成后关闭标准输入并检查退出状态。只知道它是本机函数连接，无法据此认定调用方使用了 DeepSeek 或任何模型。

兼容单次调用的 `dispatch.json` 和 `portable dispatch` 仍然有效。每次发送一条消息后关闭输入，跨进程调用无法形成连续会话回执。可单独测试消息格式。

```powershell
'{"id":"demo-1","type":"function","function":{"name":"studio_status","arguments":"{}"}}' | powershell -NoProfile -ExecutionPolicy Bypass -File .\start-studio.ps1 portable dispatch
```

每个请求最多 64 KiB，JSONL 包含换行符。Windows PowerShell 5.1 管道传中文时，请在当前终端把 `$OutputEncoding` 设为 `[Text.UTF8Encoding]::new($false)`，或由宿主直接发送 UTF-8 字节。

### 由本人签发试剪许可

只在有权使用原片、已核对文字稿和原片时间轴、本人同意试剪时操作。若不想把任何试剪许可交给客户端，直接在「试剪与修订」选择「授权一次并试剪」。

**从窗口交给指定助手**

1. 在 `Studio.cmd` 里生成文字方案，到「试剪与修订」选择 A 或 B 版和本机原片。逐项核对并勾选使用权、时间轴，点「交给 Agent 试剪…」，再次确认。
2. 窗口会显示一条含单次许可的指令。只手动交给一个你信任且已连接的助手。该客户端可能把指令转给模型服务，请先核对隐私和费用。工作室不会自动发送。
3. 保持窗口打开。助手应在同一连接中先调用 `studio_status`，仅调用一次 `studio_preview`，成功后用它返回的 `run_id` 调用 `studio_summary`。超时或报错时保留编号和提示，切勿重复调用试剪。
4. 在窗口点「取回试剪结果」。工作室只读核对此次授权和已有产物，成功后可打开审片页。还可以在「接入 Agent」用相同编号核对调用回执。若客户端中途重连，仍可尝试取回已有试剪，但可能缺少连续调用回执。

如果决定不交给助手，在关闭窗口前点「撤回未用许可」。**关闭窗口不会自动作废许可。** 已领取的许可无法撤回，收起任务也不会中止执行。尚未取得结果时先查看助手返回的状态。

通过隔离及权限回收检查的新试剪会保留 `runs/<任务编号>/preview-receipt.json`。它与工作区密钥、任务及本次授权绑定。复查会核对 MP4、SRT、审片页、对比页、草稿、技术报告、导入方案和文字快照的散列。结果仍为 `DRAFT_ONLY`，只含技术检查汇总和本机相对路径，需本人看听。旧预览缺少凭据、密钥丢失或文件已变化时会返回 `SUMMARY_UNAVAILABLE`，请保留原文件。切勿把个人工作区、密钥或许可提交到代码仓库。

**从独立终端签发**

也可以在单独终端运行下方命令，按实际需要调整 B 版和 40 秒。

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
