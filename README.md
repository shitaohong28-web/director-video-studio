# Director Video Studio

一套本地访谈剪辑工具。Director 负责选题、编排和交付，Reviewer 先独立审片再核对来源。项目用可检查的剪辑方案、媒体摘要和逐阶段记录连接两个角色，保留剪口、字幕和审片意见的对应关系。

**先试跑元数据自检。** 这一步只需要 Python 3.12 或更新版本。完整视频渲染另需 Windows 隔离环境、媒体工具和真实 Agent 会话。仓库提供源码、合成测试与通用配置示例，未附媒体运行时、模型、素材或项目历史。

## 在项目根目录试运行

```sh
python -B tools/install_studio.py
python -B tools/public_smoke.py
```

第一条命令检查本地配置，返回 `METADATA_READY`。第二条在独立临时目录启用默认配置，检索公共知识库，用合成素材标识创建一个 Job，读回状态后清理临时目录。成功时显示 `METADATA_SMOKE_PASS`。这两条命令不下载依赖，也不需要媒体或云账号。

可继续试用以下命令。

```sh
python -B tools/studio_profiles.py context --mode documentary
python -B tools/studio_knowledge.py search --public-only --query story --limit 2
python -B modules/video-director-agent/director.py --help
python -B tools/studio_local.py --help
python -B -m unittest discover -s tools -v
```

测试使用合成素材描述和隔离目录。通过后仍需在本机分别校验媒体运行时、独立审片和交付许可。

## 一段访谈怎样进入工作室

1. **登记与研究。** Director 核对题材、来源、使用范围和既有项目，读取完整转录。先检查来源与素材，再进入剪辑。
2. **比较剪法。** `tools/plan_drafter.py` 可从两个叙事方案中选一个，记录保留理由和删减范围。分段依据原片时间，字幕投影到节目时间。说话人和音频测量缺证据时保留未知状态。
3. **本机剪辑与质检。** Director 经过素材确认后渲染审片版，检查画面、音频、字幕、分段同步与剪口连续性。工作台按版本显示意见和返工记录。
4. **独立审片。** Reviewer 先依据受限证据包给出初评，再核对来源。Director 按意见发起修订。最终交付仍要求人工看听并明确批准对应的媒体和方案。

| 要找的功能 | 代码入口 |
| --- | --- |
| 选题、计划与审批 | [Director](modules/video-director-agent/director.py) |
| 独立审片与证据 | [Reviewer](modules/video-reviewer-agent/reviewer.py) |
| 派单、恢复与修订 | [工作流协调器](tools/workflow_orchestrator.py) |
| 创作方案与审片规则 | [V3 创作说明](modules/video-director-agent/editorial-quality/v3/ARCHITECTURE.md) |
| 字幕与分段同步 | [字幕检查](tools/subtitle_guard.py) · [同步测量](tools/t19_content_sync.py) |
| 配置继承与回退 | [配置指南](profiles/README.md) |

## 配置完整媒体流程

请将私有配置、素材、缓存、任务与审片结果都放在 Git 仓库之外。默认配置目录为用户目录下的 `.video-director`，可以设置 `VIDEO_DIRECTOR_HOME`。从 [环境示例](profiles/environment.example.json) 复制模板到私有配置目录，命名为 `environment.json`，填写本机实际路径。

- 媒体入口为 `tools/studio_local.py`，要求独立的纯代码 Git 工作树、Windows AppContainer 和已创建的专用输出目录。下载源码压缩包时，可在解压的专用目录运行 `git init`。
- `installed_runtime` 指向用户单独准备并验证的工具目录。启动器会检查 `installed-tools.json`，使用 `ffmpeg/ffmpeg.exe`、`ffmpeg/ffprobe.exe`、`node/node.exe` 和兼容的 Orkas CLI。具体路径见[启动器](tools/studio_local.py)。`reviewer_runtime` 需要相应的 `vendor` 依赖目录。可选的 Whisper 转录还需本地程序、模型和全 ASCII 临时工作路径。
- 真实多 Agent 审片需要能独立派单、记录身份与返回结果的 Codex 环境。角色说明见 [Director 规范](modules/video-director-agent/skill/SKILL.md) 和 [Reviewer 规范](modules/video-reviewer-agent/skill/SKILL.md)。运行 Python 自检不会创建原生审片会话。
- 默认关闭生成服务。需要外部提交或付费时，应单独核对素材权限、预算和本人授权。

## 公开范围

本仓库供公开查看，未附单独的开源许可证。外部依赖、素材和模型不随源码分发。详见[第三方组件说明](THIRD_PARTY_NOTICES.md)和[源码导出检查](RELEASE_CHECKLIST.md)。
