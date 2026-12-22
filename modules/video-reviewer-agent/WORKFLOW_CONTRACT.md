# 确定性双 Agent 派单

现有 Director `job_manifest.json.stages` 与 Reviewer `workflow.json.rounds/coordination` 是事实源。`tools/workflow_orchestrator.py` 没有模型客户端，不创作、不剪辑、不另建状态或缓存。严格 JSON schema 在 `tools/workflow-contracts/`；自然语言报告给人看，Director 消费每轮 `DIRECTOR_REVISION_TASK.json`，实际返工须交 `REVISION_DIFF.json`。

| 阶段 | 唯一负责人 | 消费/交付 |
|---|---|---|
| A | workflow_orchestrator | URL/目标→现有唯一Job、许可/来源需求 |
| B | video_director | 已验证研究→完整故事及源时间 Plan |
| C | video_director | 来源/许可→原引擎采集、ASR/字幕/映射缓存 |
| D | video_director | Plan→现有 Chunk/Orkas/FFmpeg REVIEW |
| E | local_technical_qa | 同版本媒体/映射→hash绑定技术证据 |
| F | video_reviewer | 准入文字证据→独立初评→封存→源核对→报告 |
| G | workflow_orchestrator | 结构化建议/成本/授权→Director局部新版本或人审 |
| H | human_user | 完整具体REVIEW→真实批准→原Director FINAL Gate |
| I | reviewer_intelligence | 真实人审反馈/改后证据→现有条件经验库 |

阶段契约含身份、输入hash/版本、责任人、依赖、输出、完成/失败/证据、人审、恢复、重试和资源指标。新执行计时；历史不可恢复的数据为UNKNOWN。调用器CPU与直接子进程CPU分开，内存是最大直接子进程工作集峰值，不是全机总峰值；I/O是进程传输计数。未观察的后代/模型tokens为UNKNOWN。Chunk自己的命中/重渲染统计仍以原manifest为准。

## Native 工具桥接（由调用Skill的当前Codex完成）

此桥接对每份新 REVIEW_MASTER 及待审 A/B 候选都强制适用。匿名初评不得带 Director 的推荐结论；相同 hash 才可继承已封存的独立结果。`bind` 增加 `--invocation ACTUAL_NATIVE_CALL.json`（tool=collaboration.spawn_agent、实际 agent_id、fork_turns=none、原生返回值和所在任务）。当前环境若只暴露 canonical task path，它就是实际身份，不能编造原生 UUID。没有原生能力记 `INDEPENDENT_REVIEWER_UNAVAILABLE`；调用工具库/读取 Skill/缓存报告不构成独立执行。

`reviewer.independent_review_evidence()` 核对当前媒体 hash、两阶段 DONE 派单及实际绑定、调用回执、封存结果/日志、纯文字输入和最终报告 hash。新生产任务还必须封存并交叉核对实际桌面subAgentActivity启动事件；只有自报身份而无原生事件不能通过。F阶段只有该检查通过才 DONE；否则保留独立审核 PENDING。允许清楚披露缺口后提交人审，但不能宣称双 Agent 审核已完成。原始 BLOCKED/PENDING 感知结论与是否真实执行分开；高不确定的 A/B 选择保留人工批准。结构化意见仍由原 `DIRECTOR_REVISION_TASK.json` 和 Director `consume-revision` 接收，不新建修订协议。

使用本机既有Python运行 `tools/workflow_orchestrator.py advance --workflow PATH`，直到真正的人审/素材/技术/额度边界。它返回一个持久化 `task`；不要让用户复制请求或每阶段输入继续。

1. READY：先 `claim --workflow PATH --executor pending_agent:TASK_ID` 预留，随后才派 Agent，避免两个协调者先重复spawn。NATIVE_REVIEWER_TASK初评必须 `collaboration.spawn_agent(fork_turns="none")`，只传task.prompt及声明准入纯文字文件；源核对也另开fresh Reviewer，只准入已封存首轮与该阶段来源文本。Director修订也用fresh Director子上下文，沿用Director本体。立即 `bind --workflow PATH --executor pending_agent:TASK_ID --agent ACTUAL_AGENT_ID --invocation ACTUAL_NATIVE_CALL.json` 保存真实身份及调用回执；若桌面 `read_thread` 返回 subAgentActivity，再封存其 call id、agentThreadId、agentPath 交叉核验。
2. Agent已提交的结果不再运行模型。Reviewer：`complete --workflow PATH --executor ACTUAL_AGENT_ID --result RESULT.json --log EXECUTION.md`；Director：`complete ... --job NEW_JOB --diff REVISION_DIFF.json`。完整输出由原record-native/accept-revision验证封存；complete自动advance下一个请求。Reviewer始终不能剪片。
3. 中断：`pause ... --executor ACTUAL_AGENT_ID --reason quota`（或human/实际故障），已完成文件保留。确认旧执行者已停止后，`resume-task ... --executor ACTUAL_AGENT_ID --reason 实际恢复依据`，再advance。额度恢复前不忙轮询。无法确认仍RUNNING的旧执行者时先核对原生Agent状态/已有结果，不自动另派；没有原生隔离工具则保留能力阻断。认领不靠超时失效，防重复媒体写入。

本地Python不能自行调用桌面Agent工具；自动桥接发生在调用Skill的Codex回合内，不是常驻后台服务。新对话依赖磁盘事实，同路径恢复。没有额度/原生工具时保存请求，不能用新云端CLI或Director自评冒充审片。

## 路由、局部计算与保护

Reviewer原始PASS/REVISE/BLOCKED和封存字节不改。调度另记：硬技术失败=TECHNICAL_BLOCKED；观察明确、无需人审且授权的原始REVISE=REVISE；严重问题/技术未验=HUMAN_REVIEW_REQUIRED；必要机器证据有效、剩余感知已披露=READY_FOR_HUMAN_REVIEW；原Director明确人工批准/冻结同版本证据有效才FINAL_APPROVED。READY不表示完整感知PASS。每个人审项列重要性和实际区间；全片能力缺口列全片范围。

`director.py consume-revision --job OLD_JOB --task TASK.json`先只读校验并返回机器可执行条目；只有任务allow_execution=true时可加`--materialize`，建立独占的新目录，复制小元数据及已验证CLEAN Chunk，绝不硬链接/覆盖旧母版。不确定收益默认KEEP_ORIGINAL；真实剪口不得盲用字幕边界。修订成本未测为UNKNOWN，不当成零。最多两轮，只有实际修改的id计attempt；两轮无改善交人审。

既有Chunk渲染/ASR/Evidence缓存保留。同时间轴且未变Chunk有字节/hash证明时，复审只密集分析DIRTY范围及±1秒剪口，读受影响章节/期待关系，并检查合并后完整字幕/映射与全局时长/音频约束。删除/重排/全局效果无法证明映射时明确FULL回退，不猜全局时间偏移。旧观感/ASR不伪装成新媒体完整覆盖。必要新技术QA仍由原引擎执行。

一个跨进程重任务锁让Director渲染与非必要Reviewer分析/VLM互斥；冲突持久化RESOURCE_WAIT，不计制作失败。阈值1是本机实测可防重叠的保守策略，并非已证明吞吐最优；轻量派单可继续。LOCAL_MEDIA_ONLY、无网络AppContainer、Human-First Edge、SmolVLM自动语义禁用、人审FINAL和历史保护不变。


V2.1: Profile preferences are local, scoped and versioned. Existing sealed historical reviews keep their original dependencies; new workflows bind the selected Reviewer profile hash. A changed profile requires a new review version.


## 新任务可选的 authored_caption_evidence v1

只有新Job manifest显式evidence_review={version:1,checks:[...]}时启用；历史包、报告、派单和全片审片结论不迁移。当前最小支持：A类caption_time（已批准字面start/end），B类caption_text（已批准字面text）。新事实快照包含完整目标Plan实体、媒体/Plan/声明Hash，初评不含Director的推荐结论。C类视觉/连续视听仍HUMAN_REQUIRED，声明内缺证据/C无能力时该scope必须BLOCKED。

新报告verdict_scope=authored_caption_evidence；PASS只代表声明检查全部通过，REVISE只代表确证差异和Hash绑定typed actions。perceptual_status始终HUMAN_REQUIRED，原感知pending保留并进入交付人审项目；范围结论不等于完整审美/视听批准。旧validate仍pending->BLOCKED。不能删除pending、改能力标记或重写封存报告取得PASS。

原Director consume-revision新增显式 --materialize --execute [--finding-id ID]，由tools/evidence_revision.py在现有离线边界内调用原clone、Patch或Plan import、resume、P0、完整candidate技术QA；typed actions只允许text或start/end，不执行证据中的命令。原任务target/receipt、媒体/Plan Hash、真实Plan增量、两轮/无改善及原生复审门禁均保持。Coordinator.complete追加原workflow的下一round后必须重新fresh初评、封存、来源核查。人类FINAL仍须原exact-media-and-plan完整观看原生批准。

执行入口必须明确已验证code-root和当前独立output-root；studio_local把该边界传为VIDEO_STUDIO_OUTPUT_ROOT，新自动修订的source Job与workflow必须都位于这个明确边界。缺该边界阻断，不猜默认旧仓库路径。生产部署另行审批。
