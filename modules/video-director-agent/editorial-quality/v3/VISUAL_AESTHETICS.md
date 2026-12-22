# 可执行视觉审美规范

私人 Profile 的具体参数优先。以下为设计与复审方法，数值是当前作品需明确选择的目标，不是通用审美分数。视觉清晰、切换流畅或响度达标均不能单独证明作品好看。

| 维度 | 正式方案必须明确 | 实际验收 |
|---|---|---|
| 构图与采访 | composition/interview_treatment：视觉重心、眼线/视线空间、反应镜头与裁切依据 | 不截断关键手势或反应；人物与字幕争夺重心时优先理解人物；必须看实际画面 |
| 色彩与连续性 | palette 十六进制色值、continuity：跨来源的统一原则和档案例外 | 区分年代/来源所需差异，不为统一而失真人物肤色；跨章首尾检查视觉关系 |
| 档案排版 | archive_layout：主次、留边、来源/年代/署名位置 | 不把照片变成未证实事件；不拉伸、不伪造运动；署名和双语字幕不重叠 |
| B-roll | 每个 Plan BROLL 的 entity_id、semantic_relation、statement/evidence_ids | 判断是地点/动作/事实证据、解释、或明确标识的示意；主题相似不等于语义匹配 |
| 字幕 | font_px、line_height、max_lines、safe_margin_fraction、reading_chars_per_second、subtitle_rationale | 双语作为共同阅读区计算层级；长句按语义断句，保留否定/限定。局部指标提示后须实际完整阅读 |
| 声音 | dialogue_priority=true、music_voice_policy | 保留原声、自然停顿与人物反应；音乐进入/退出须有叙事原因；测量不能证明没有遮盖或情绪操纵 |
| 转场 | transition_rationale、连续性例外 | 不因追求流畅抹去真实时间/空间变化；对照前后语义及情绪，无必要可直接切 |
| 交付 | target.width/height，优先至少1920×1080（竖屏可互换） | 低于1080p须当前 source_manifest 实际 probe 的低清证据、source_metadata_sha256 与原因；放大不宣称新增细节 |

`cinematic.validate` 实际检查上述字段、数值合法性、色值、B-roll 对应、低清例外和明确渲染设置是否一致；Plan SUBTITLE 的行数、文字密度、明确字号偏离会产生 HUMAN_REQUIRED 提示。它没有检查最终 ASS 排版、像素构图、肤色、面部反应或音乐观感。

例如1080p双语设计可从英文42px、中文46px、共同底部安全留边8%、最多四行总阅读区开始讨论，再按字体与屏幕实测调整；这些示例不是已自动注入渲染器的设置。无完整连续阅读和看听的维度不能标PASS。

问题记录写时间码、实际证据、理解/情绪影响、最小修改建议，以及必须保留什么。先检查目标段和相邻转场；只修真实问题，复验受影响范围。完整候选仍须一次完整内容/画面/音频/字幕/规格 QA 和人工验收。
