# 启动与恢复

使用当前checkout。新任务提供独立 `--jobs TASK_ROOT`；未设置时写入私人目录。
`director.py intake URL`只建立任务和配置收据，不下载、不渲染。
`run URL`按现有状态机继续，`resume --job JOB`恢复指定任务。
FINALIZED只读；不得自动重渲染。先读当前Job状态及next_action，不读完整历史。
Profile使用本机选定配置，环境使用私人environment.json。只读发现不推进任务。

## 选题去重

每次新选题前在宿主运行 `director.py history-index --refresh`，仅增量读取已知目录的
交付/状态元数据，维护私人目录唯一works_index.json。随后topic-check；隔离生产只读
该元数据快照。索引包括旧Documents/Codex/日期/任务/outputs与media子目录、现有
工作室和FINAL交付报告；媒体缺失不撤销历史制作事实。FINAL文件名本身不等于人审冻结。
明确Final报告、冻结状态和已知作品元数据应交叉核验；缺失或冲突标记为未核实。

新URL生产必须提供 `--selection FILE`；素材brief必须有同格式selection：
`{"subject":"Andrew Garfield","subject_aliases":["安德鲁·加菲尔德"],"topic":"母亲与悲伤","intent":"new"}`。
先运行只读 `director.py topic-check --selection FILE --source-url URL`，有现成素材
hash时加 `--source-sha256 SHA256`。CLEAR只代表当前已登记历史范围未匹配，不表示
许可、画质或人审通过。intake/run/素材入口再次检查；注册源片及导入Plan时复核hash。

直接读取现有Job、STATE、Plan、交付清单及检查点，不另建项目数据库。默认检查原工作区、
原Director jobs、个人jobs、同级人物纪录片、VIDEO/projects及archive/归档目录。
其他归档位置用已有私人environment.json的可选project_history_roots数组登记。
不扫描整个磁盘，不解码/重算大媒体hash，不派模型Agent重新研究。

重复请求使用intent=remake|sequel|new_angle；new_angle另写angle。repeat_authorization
提供session_path、line、record_sha256、statement，指向真实Codex sessions或archived_sessions
中的原生user消息。statement必须是消息内独立一行，明确人物和请求，例如“请重制 示例人物：……”。
新角度还须在该行明确angle。笼统规则、否定句或模型写的许可不构成授权。
既有同路径Job恢复保留其选题收据；新主题须独立输出根，不重写历史FINAL。
