# 本地执行

本机安装位置在私人目录 `environment.json`，可用 `--config FILE` 明确选择。
`local_token_budget_enforcement: false` 明确关闭本地人为Token预算控制及新用量
计算、审计和报告；历史预算记录保留。缺省或true沿用原可选守卫。值必须为JSON
布尔值。启动器将实际`--config`路径传给既有预算/上下文工具；不影响真实平台
额度、付费授权、版权、安全、QA、独立Reviewer或FINAL人审。
ASR使用私人配置`asr_timeout_seconds`（1..1800，缺省600）及`asr_threads`
（1..8，缺省2），由启动器在worker内显式传递；有效ASR时间不超过本次
`--timeout`，启动器总上限仍为1800秒。只用既有whisper-cli和ggml-small。
运行 `python tools/studio_local.py --output-root TASK_ROOT --media EXACT_SOURCE
director resume --job JOB`。`--code-root`用于独立Worktree验证。环境包含既有
Python/FFmpeg/Orkas/Whisper/runtime位置、Job/缓存/锁位置；不保存凭证内容。
启动器只授权指定代码、已选Profile必要文件、精确素材和当前输出树。默认离线
AppContainer，无网络capability并验证真实连接拒绝；未通过不得直接宿主处理媒体。
重媒体并发1。完成后 `--revoke` 撤销临时ACL，不影响其他用户权限。
根Director在Job绑定实际thread_id/agent_id。专业子Agent与Reviewer依旧原生调用。
Reviewer只获准入文字证据。私有素材不传模型，不通过启动器放宽FINAL门。
