# 有证据的故事设计

正式剪辑前先理解完整来源和论证链，选取范围内的片段不能替代完整语境。原声为主体，中文解释只用于人物身份、必要背景和衔接。事实未知就保留未知，不为完整人物弧线虚构冲突或成长。章节数由材料决定，允许单章，不预设四幕。

## 创作方案契约

`schema_version=3`；绑定当前 `profile_context_sha256`、规范化 `research_sha256` 与 `plan_creative_sha256`。按需指定 `profile_rule_ids`，不能借选择规则排除最高优先级私人标准。

| 字段 | 应作出的判断 | 可执行核查与限制 |
|---|---|---|
| evidence | 原话支持什么，不能支持什么 | 每项有 ID、research/source 时钟、范围、quote、interpretation；source 另有 segment_id。原话须在对应研究/Plan 范围中，不能把主题相似当事实证明 |
| director_statement | 核心问题、主题、观众及为何采用当前形式 | core_question/theme/intended_audience/form_rationale/statement/evidence_ids 非空；实质论证仍需独立判断 |
| character_journey | experience/conflict/choice/cost/turning_point/growth | 六项各一次；SUPPORTED/INFERRED/UNKNOWN/NOT_APPLICABLE，推断和未知须写 limitation，不能强行补齐 |
| chapters | 章内问题、观众定位、预期情绪与保留理由 | id/title/dramatic_question/keep_reason/audience_orientation/intended_emotion/segment_ids/evidence_ids；每个 KEEP 段恰属一章且有该源段证据 |
| relationship | 与前章是因果、时间、对照、问答或尚不确定 | previous/kind/statement/evidence_ids；只指向已出现章节。不得把先后顺序写成因果；程序不替代因果判断 |
| source_decisions | 什么值得保留，什么重复或无价值 | 每项证据恰有 KEEP/OMIT/PROTECT/HUMAN_CHECK 及 reason；PROTECT 须对应原 Plan 实际 protect 范围 |
| emotional_pivots | 哪一处表达或反应构成情绪支点 | statement/evidence_ids/preserve；找不到支点时写 emotional_pivots_limitation，不人为拔高 |
| method_choices | 选哪条可迁移方法及为何适用 | technique_id/statement/evidence_ids/limitation，须在 context_tags 检索结果中；允许零条 |

## 判断方式

先列人物直接表达、外部已核事实、导演推断三类依据。在保留完整问答、限定语、反应及自然停顿的前提下，比较至少可说明的叙事取舍。开场应提出作品真正能回答的问题；章节转换应让观众知道何时、何人、为何进入下一层，而非只用音乐掩饰缺失的联系。

重复内容可删的理由是信息或人物理解没有增量，不是时长超出模板。沉默可能承载思考；剪口快慢、VAD 或静音比例不能决定其价值。情绪曲线来自实际表达的推进，不要求每章递增或结尾强行积极。

原声必须保留的候选包括：关键选择、限定/否定、承担代价的表述、观点转变、重要问答语境、人物对他人的反应。把这些 span 写入原 Plan protect，Reviewer 与 Director 决策共同核对。B-roll 须解释或印证当前语义，不能暗示人物未经历的事件。

用户批准的历史作品只能校准有可靠记录支持的做法。引用交付记录必须明确是文字记录研究；没有实际看听不能评价镜头或转场的感受。
