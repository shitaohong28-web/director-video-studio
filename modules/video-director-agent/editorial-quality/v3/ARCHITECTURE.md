# Video Director V3 — Cinematic Intelligence

本阶段扩展既有 Director / Job / MASTER_EDIT_PLAN / Chunk / QA / 原生 Reviewer，不增加生产 Agent、渲染引擎或状态机。私人 personal-director 2.1.2 的创作标准高于公共电影方法；现有事实、安全、独立审核与具体版本人审 FINAL 门禁继续有效。

## 实际实现

`cinematic.py` 检查创作方案的引语、时间范围、原 Plan 段落、研究/Profile 依赖、章节与取舍覆盖、保护范围、视觉参数和方法适用性。新 URL 纪录片 Job 标记 `creative_contract_version=3`，正式导入 Plan、准备剪辑和渲染前要求有效创作方案。既有 Job 不追溯迁移；资产/图生视频分支不接入。

方案在现有 Job 写入 `CREATIVE_CONTRACT.json`、现有 research 下的不可变版本及 manifest 的 `creative_plan` 阶段。语义 Plan 指纹忽略纯执行缓存和 cut_basis，但保留内容及明确渲染设置。研究、Profile 或创作 Plan 改变后须重新阐述；不为旧审片换 hash。

Reviewer 的 `creative_review.py` 对 V3 纪录片追加十维结果契约。原 schema 和旧报告不改写。初评只准入封存文字包、rubric、schema 与有限私人规则，先形成独立判断；初评封存后才准入 Director 方案和按问题检索的参考。方案是意图，不能证明实际实现。

`intelligence.py` 复用原参考检索：公共方法与私人目录合并，同 ID 私人优先；仅有实际研究证据且符合标签/反例的条目可用。方法选择可为空，不强制任何导演风格。新增 `technique-add` 与原 `reference-add` 均使用新 ID 追加，不覆盖旧证据。

## 创作反馈闭环

1. Director 依据完整来源、当前私人规则和拟定 Plan，记录创作方案。
2. 原引擎制作，原技术 QA 检查当前候选。
3. 原生独立 Reviewer 初评封存，再来源核对，保存原始 JSON、日志、身份/派单证据及报告。
4. Director 对每个实际 finding 记录 ACCEPT / REJECT / DEFER、证据、理由、预期影响、副作用和重叠保护 ID。原报告保持原样，回应写独立版本。
5. 只有 ACCEPT 且原任务允许自动执行的条目可物化新修订版本。与保护范围重叠或需人审的修改必须 DEFER；不能静默抹掉保护。REJECT 不能进入实际 diff。
6. 原 patch/resume、局部依赖 QA、独立复审继续运行，原最多两轮和无改善停止规则保留。观点被采纳不等于效果已经改善。
7. 人工完整观看并对当前媒体与 Plan 明确批准后，原 FINAL Gate 才能冻结。V3 不增加自动 FINAL 权限。

## 使用入口

```text
director.py creative-plan --job JOB --file PROPOSAL.json --plan DRAFT_PLAN.json
director.py plan --job JOB --file DRAFT_PLAN.json
director.py creative-decisions --job JOB --file DECISIONS.json --task DIRECTOR_REVISION_TASK.json
```

其余命令沿用现有 CLI。方案字段见 STORYTELLING.md、VISUAL_AESTHETICS.md 与 `tests/test_cinematic.py` 的完整合成夹具；后者只展示数据契约。

## 能力边界

有效契约只表示结构与引用通过校验，不能自动证明故事因果正确、情绪自然、构图优美或修改有效。十维无完整可靠感知时保留 HUMAN_REQUIRED / BLOCKED；本地指标、ASR、字幕摘要和导演参考不能冒充连续看听。本阶段不生产新纪录片、不生成 FINAL，不改动图生视频 Agent、Provider 或 API 接入。
