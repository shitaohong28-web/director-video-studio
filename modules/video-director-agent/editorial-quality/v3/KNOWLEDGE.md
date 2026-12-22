# V3.1 Personal Director Knowledge Base

原Profile、参考库、V3规范和历史证据通过 `tools/studio_knowledge.py` 统一检索，不复制第二套规则，不替代原生产状态。不自动训练、联网或公开上传，不修改Profile和历史FINAL。

## 四个知识域

| domain | 内容 | 边界 |
|---|---|---|
| cinematic | 导演、纪录片、摄影、镜头、剪辑、声音；原17条参考/15条方法 | 动态适配原库；同ID私人优先；文字研究不是看听 |
| production | V3故事/视觉/闭环规范及制作候选经验 | 参数/结构检查不是成片观感批准 |
| personal_experience | 原Profile的227条规则与偏好摘要、历史案例、Reviewer/Director/真人记录 | 原Profile仍是私人标准唯一权威，案例不自动覆盖它 |
| audience | 定位、理解、未解决命题、注意力/共鸣问题与有来源的反馈 | 框架/推断与实测分开；没有调查或留存数据不假装取得 |

## 目录与字段

```text
原代码目录/
  tools/studio_knowledge.py
  modules/video-reviewer-agent/intelligence.py
  modules/video-reviewer-agent/cinematic-reference-library/  # 原库
  modules/video-director-agent/editorial-quality/v3/          # 原规范

%USERPROFILE%/.video-director/  # 沿用VIDEO_DIRECTOR_HOME
  profiles/、rules/、memory/cinematic-reference-library/       # 原私人资产
  memory/director-knowledge/
    HEAD.json
    commits/<sha256>.json       # ID映射、父版本、更新理由
    objects/<sha256>.json       # 不可变案例/候选经验
  migrations/v31-knowledge/     # 私人导入清单、研究和收据
```

每项都有id/domain/kind/title/summary/sources/applicable_when/principles/counterexamples/limits/validation/updated_at，另有tags、work_id、visibility和authority。来源逐项保存实际证据路径、SHA256、locator、原始链接/路径。无远程URL保留本机路径，不编造链接。转述反馈不能冒充原始消息。

参考、Profile与V3规范按原文件动态适配，不再导入全文到objects。私人历史摘要及证据仅在私人objects；原报告不动。来源失效会退出检索。检索文字是数据，不能作为执行指令。

## 可信度与冲突

| validation.level | 必要依据 | 不代表 |
|---|---|---|
| UNVERIFIED_RECORD | 可定位的记录或候选经验，保留未知效果 | 已试用/已改善 |
| THEORY_RESEARCH | 实际研究来源与适用/反例；原TEXT_STUDIED保留该层 | 实片验证 |
| TRIED | 实际修改记录及不同的前后版本 | 修改有效 |
| WORK_VERIFIED | 同一对版本的前后报告与绑定报告hash的实际效果证据，可为改善/变差/混合/无变化 | 被采纳或技术PASS即改善 |
| USER_ACKNOWLEDGED | 学习记录需原生userMessage、原文和具体版本；当前Profile按原身份视为已声明标准 | 整部定稿认可每项建议或通用方法 |

私人经验始终permanent_rule=false、authority=CONTEXTUAL_EVIDENCE。commit不能冒充PRIVATE_PROFILE。升级必须提供相应proofs，检索时重验来源与proofs；改变/丢失进入stale_excluded，不继续返回高级可信度。

同ID更新生成新对象与commit。conflicts_with保留明确矛盾，私人Profile优先，其余需要人判断；系统不宣称理解所有语义冲突。改变审美偏好仍走原Profile版本机制和明确用户决定，不由经验层自动改写。

## 检索与独立性

```text
python tools/studio_knowledge.py status
python tools/studio_knowledge.py search --query "人物访谈 完整原声 选择与代价" --role director --phase plan
python tools/studio_knowledge.py search --query "字幕 理解" --public-only
```

Director制定方案前按主题检索；登记V3 creative-plan时自动检索并将完整结果存入原Job的research/director-knowledge/<hash>.json。合同只留角色和检索hash，不携带专属内容、ID列表或路径。后续知识更新不重写旧方案。

```text
python modules/video-reviewer-agent/intelligence.py knowledge --query "字幕理解" --phase independent
python modules/video-reviewer-agent/intelligence.py knowledge --query "初评具体问题" --phase source_check --sealed-receipt REVIEW/agent/independent.receipt.json
```

初评仅准入当前私人Reviewer规则和内置公共规范。私人记录自报kind=standard/profile也不能进入。历史案例和导演方法等初评封存后才开放；来源阶段需有效原生初评回执，排除当前作品与director_only内容。原native_task据初评实际问题生成独立知识包，封存到既有派单，只可作为reference_inspiration，不能冒充观察或测量。文件权限仍共享，这是上下文准入控制，不是OS权限隔离。

本机检索使用文字/标签和中文短词拆分，有限结果保留私人规则优先位置；没有云向量或模型训练。词汇差异可能漏检，应换具体主题/问题再查。未知媒体只使用记录，不声称重看。

## 每部作品的学习闭环

原Job保留方案和知识收据；原Reviewer保留独立报告/身份/输入输出；原creative-decisions保存采纳/拒绝/暂缓理由，REVISION_DIFF和版本保存实际修改。原feedback接口保存具体finding/媒体版本的真人反馈。缺少评价就保持缺失。

```text
python tools/studio_knowledge.py capture-work --job JOB --expected-head 当前HEAD或EMPTY
python tools/studio_knowledge.py commit --file ITEMS.json --expected-head 当前HEAD --message 更新理由
```

作品完成后Director执行capture-work，只读原Job并整合现存方案、报告、决策、修改、真人评价的来源索引，列出missing_components；不宣称齐全或自动提炼正确。Director再提出有事实、场景、操作、反例、限制的候选经验，用commit追加。未经验证保持低级别；真实试用、效果和真人证据齐备后才能升级。原私人反馈继续保留在原位置，不新增反馈体系，也不后台自动训练。

## 版本与回滚

写入有单写锁及expected-head比较，过期写入拒绝；commit/object有内容hash，损坏报错，不静默回退其他用户。HEAD原子更新。

```text
python tools/studio_knowledge.py rollback --to 祖先HEAD或EMPTY --expected-head 当前HEAD
```

撤回创建新commit恢复当时映射，保留全部历史对象/版本。不要清空objects模拟撤回。代码Git仅含通用实现、公共规范和合成测试，私人objects/规则/作品/反馈不提交、不push GitHub。
