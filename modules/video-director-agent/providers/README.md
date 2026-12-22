# Provider 边界

标准库适配层提供既有 Director Job 的独立命令入口。`ProviderRegistry.discover/models/spec` 离线读取目录；仅记录 `RUNWAYML_API_SECRET` 是否存在。`RunwayProvider(job_dir).quote(metadata, model, duration, ratio, prompt)` 只用现有 metadata，不打开图片、不联网。metadata 必须有 `path/sha256/mime_type/rights.generation_allowed/person_category`；人物类别目前仅允许 `no_person` 或 `adult_consented`。本层不替代权利核验。报价最多有效一天，为公开价估计，Dev 账户余额和实际账单均 UNKNOWN；MCP Free/0 积分仅属于消费端。

在 `modules/video-director-agent` 目录执行 `python -m providers --job ABS_JOB discover|quote|submit|poll|result|cost`。`quote --image-id ID --request REQUEST.json` 仅接受六项参数：`model/duration/ratio/prompt/generation_allowed/person_category`，图片 path/SHA/权利来源固定取自该 Job 既有规范化 brief；结果位于 `job/generation/quotes/HASH.json`，待批准整句见 `job/generation/last-action.json`。`submit --quote QUOTE.json --approval APPROVAL.json` 读封存批准 wrapper，runtime 只取 Job Manifest；`poll/result/cost --quote-id HASH` 仅访问同一 generation 账本。仅既有未冻结的真实 Director 资产 Job 可用，沿用 Director 排他锁。stdout 仅简短状态、路径、ID及金额，完整当前收据写 `generation/last-action.json`。

网络命令默认停在 LOCAL_MEDIA_ONLY。仅在具体外发原生批准后，由外部受限 Cloud 动作显式追加 `--external-cloud-action` 调用 submit/poll/result；该开关不构成批准、不改变媒体策略、不开网络权限、不绕过 AppContainer 或进程审计限制。result 新进程会先轮询一次以取得仅存内存的 URL。Provider CLI 不改时间线；Director 的 `provider-preflight` 仅记录离线报价与待授权动作，恢复时复用有效报价，已有提交则要求轮询或人工对账。真实生成结果的制作采纳及画质验收仍待验证。

`approval_statement(quote)` 产生待用户整句批准的文字（绑定报价哈希、外发图片哈希、provider、最高费用、仅一次提交、禁止自动充值），并须由真实用户明确确认 `account_autobilling_disabled=true`。客户端不调用充值并不能证明账户自动计费已关闭；账户开关未核实时始终 UNKNOWN，本程序没有经核接口可关闭它。缺少该用户确认的旧批准句一律拒绝。`submit(quote, approval, runtime)` 要求 `approval={statement,human_event:{path,sha256}}`；封存事件须含 `source_thread_id/quote_sha256/observed_item:{type:userMessage,id,content:[{type:text,text}]}`。runtime 须由调用方从 Director 既有可信状态提供 `/root` 与当前 thread_id，封存事件须来自实际原生用户消息；普通 JSON 文件本身并不能证明其来源。句子否定、引用或修改报价均拒绝。

相同 job、图片 SHA、模型、prompt 与规格共用稳定 `request_fingerprint` 及 `requests` 索引；有效未提交报价直接复用，已有任何提交预留或账本时拒绝另开报价，要求 poll 或人工对账。未提交报价过期后，只有公开价格快照仍有效才允许重新报价，原报价及索引历史保留；进程排他锁同时覆盖报价复用及提交预留。

先验证批准，再原子预留每报价账本，之后才读取图片、复核 SHA、调用固定 API。每报价最多一次 POST；超时、异常或未知响应永久保留 SUBMISSION_UNKNOWN，禁止自动重试。`poll(quote_sha256)` 每次只 GET 一次；`result(quote_sha256)` 仅下载本实例刚取得的 SUCCEEDED URL，有大小与时间上限，不跟随重定向；保留原始 MP4 与 SHA。重启后先重新 poll。账本记录 taskid、批准、耗时；`cost` 返回可核实实际费用，当前协议未证实账单字段，故 UNKNOWN。所有失败仅用固定状态，不输出凭证、请求媒体或签名 URL。下载失败的 partial 保留用于本地诊断，不是交付结果。

CLIPCAT 的统一接口全部 BLOCKED：CLI 未安装，二进制可信性及上传时机未证实；禁止执行 installer、CLI 或虚构 API。现有 `media_policy` 不改动，仅具体 job 的原生明确批准构成外发例外。

公开价研究时间超过 24 小时或在未来，拒绝新报价；报价有效期同时受研究时间的 24 小时截止限制。图片上限 2 MiB，序列化 data URI 请求必须小于 5 MiB，下载上限 128 MiB。输出仅允许 `*.runwayml.com/*.runway.com/*.cloudfront.net` 的 HTTPS/443，拒绝 userinfo、IP、私网及 link-local DNS 结果；固定已核验公网 IP 连接并以原域名校验 TLS，不跟随重定向。新域名必须先核验，否则 BLOCKED。

验证：`python -m unittest discover -s modules/video-director-agent/tests -p test_providers.py`。测试全部使用 mock/字节夹具，仅验证协议和安全门，不代表真实 API、真实生成或画质验收。
