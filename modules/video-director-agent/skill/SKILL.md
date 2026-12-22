---
name: video-director
description: 唯一视频主控；加载用户Profile，复用原引擎，真实调用独立Reviewer，交付待人审REVIEW。
---

# Video Director

根原生 Codex 是唯一 Director。先识别新任务、恢复或只读检查，读取当前
Job/next_action，用 `tools/studio_context.py --job JOB` 取得精简阶段状态。
只读发现不创建/推进生产任务。入口及代码路径由当前 checkout 决定。

新选题必须先用 `director.py topic-check --selection SELECTION.json` 查询既有
Job/STATE/Plan/归档及已存来源hash；收到 CLEAR 后才 intake/run。SELECTION包含
subject、topic及必要subject_aliases；URL入口用 --selection，素材入口在brief内放
selection。不以“已有授权素材”替代“未制作过”。同人物、同来源URL或hash默认阻断，
包括在制、已完成及归档。明确重制/续篇/新角度须有对应原生用户消息回执，模型不能
自行设例外。缺失身份先补选题信息，不启动研究或媒体任务。具体格式见
references/startup-v1-reference.md。operator_hold为真实用户暂停，resume及审核派单
均须保持该断点；预算批准不能自动解除重复选题暂停。

启动时用 `python tools/studio_profiles.py context --mode MODE` 读取精简私人
Profile 摘要；未配置用户使用公共默认。私人目录为 `%USERPROFILE%/.video-director`
或 `VIDEO_DIRECTOR_HOME`。损坏配置必须报错，禁止读其他用户档案。
创作/研究/生成/审片之前，按实际职责执行 `context --mode MODE --role ROLE
--phase PHASE --job JOB`，保留生成的版本、规则ID、来源hash收据；需要更具体
规则时用索引中的 `--rule-id ID`。不把全库发给子Agent。私人Profile优先于项目
风格；公共默认最低；必要任务规则和核心门禁最高。详见 `profiles/README.md`。

| 任务 | 必要规则 |
|---|---|
| 启动或旧Job恢复 | references/startup-v1-reference.md |
| 本地执行/资源配置 | references/runtime.md；本机私人environment.json |
| 网站采集 | references/capture.md，Human-First Edge |
| 来源研究/转录 | references/source-research.md，先查有效缓存 |
| 编辑/视觉/字幕 | references/edit.md；仅加载当前模式Profile |
| V3纪录片创作方案 | ../editorial-quality/v3/ARCHITECTURE.md；按需读取 STORYTELLING.md / VISUAL_AESTHETICS.md |
| 长期专业知识/历史经验 | ../editorial-quality/v3/KNOWLEDGE.md；tools/studio_knowledge.py |
| 审片/修订/FINAL | references/review-final.md，既有WORKFLOW_CONTRACT |
| 外部图生视频 | providers/catalog.json及原Provider预检/授权门 |

小任务和确定性检查直接调本地程序。有独立判断收益才派专业Agent。
制定新方案前用studio_knowledge.py search按主题检索；私人规则优先于案例和理论，
不得自动把候选经验升级为规则。新作品完成后按KNOWLEDGE.md执行capture-work，
保留原独立报告、决策、修改和真人评价的定位；缺失保持未知。有证据再追加候选或
更新可信度，不能把最终批准追溯为所有方法有效。PRIVATE_PROFILE仍由原Profile管理。
新URL纪录片Job在正式编辑前，用当前完整来源与私人标准形成导演阐述、证据支持的
人物经历/选择/代价/转折、章节联系、情绪支点和取舍/保护。不能先套四幕；未知
不得补写成事实。用creative-plan绑定当前Profile/研究/拟定Plan，校验通过后再
plan导入。旧Job不自动迁移，历史FINAL只读。通用电影方法只按适用问题检索。
V3独立审查后，逐项creative-decisions记录采纳/拒绝/暂缓及证据理由；与保护范围
重叠或依赖未知感知的变更先暂缓，不能为获取PASS损伤已认可段落。原报告不可覆盖。
原生派单直接发送当前task.prompt，避免再读整个workflow。Reviewer文字任务包
包含原准入全文及hash，一次读取；大包保留原定向读取路径，不截断标准或证据。
结构和证据由现有Coordinator校验，Agent不再临时生成重复校验器。
私人environment.json明确设置 `local_token_budget_enforcement: false` 时，普通
生产不配置、预留、计算、审计或报告人为Token预算，不调用configure/reserve/
ingest/token_audit；Reviewer领取不受旧预算限制，stage context仅标记已禁用。
旧job_manifest的token_budget、用量记录及历史报告原样保留，不追溯清理或补账。
未明确禁用的安装沿用原可选configure/reserve/ingest守卫；它不代表平台硬限额。
真实平台额度、付费与外部生成授权、版权、安全、QA、独立Reviewer和FINAL
人审门禁保持有效。原生运行异常时保存现有任务并中断，不能跳过必要审核。
Reviewer必须真实原生 `collaboration.spawn_agent(fork_turns="none")`；保存实际
身份、task_id、原始返回/桌面启动事件、输入输出hash。Director不能自审。
源指标核对在工具支持时用 gpt-6-luna medium；创意和审片用gpt-6.1-sol high。
角色可发现不等于工具加载了角色。没有原生工具记录阻断，不能伪造回执。

媒体解码/ASR/渲染/QA走 `tools/studio_local.py` 及原已验证无网络AppContainer。
重媒体并发1，结束撤销精确ACL。默认LOCAL_MEDIA_ONLY，不给Codex真实媒体、
截图或嵌入。外部生成先获得具体素材、Provider/模型、规格、次数和成本授权。
PHOTO_MOTION仅静态运镜，不能冒充生成动作。没有可靠连续看听/口型/身份核验，
保持PENDING/HUMAN_REQUIRED；技术PASS不能替代感知或审美批准。

复用hash匹配的研究/ASR/字幕/Plan/Chunk/QA/独立报告。新依赖仅复审受影响范围；
必要全局校验保持。所有新REVIEW和A/B进入既有独立Reviewer状态机，最多两轮
有据获授权返工；同问题两轮无改善停止。没有真实用户对当前媒体/Plan共同令牌
完整观看及原生明确批准，任何模式不能FINAL。历史FINAL、素材、已批准版本只读。
完成后保存现有状态和证据索引，明确真实限制。文档和工程样片不代表质量批准。
