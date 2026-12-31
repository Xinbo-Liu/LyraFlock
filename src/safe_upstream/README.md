# safe_upstream 安全出站边界

当应用要访问外部服务、运维工具要调用 API、协议 SDK 需要建立连接，或探针要检查 TCP/TLS 服务是否就绪时，请根据下面的说明选择接口。下文也说明在地址、数据大小、
时限或凭据不符合要求时，系统会怎样拒绝请求或关闭连接。

## 职责

提供业务上游 JSON、二进制请求及 JSON、NDJSON、SSE 响应读取、无 HTTP 连接池的 TCP/TLS readiness 探针，以及运维自测访问
本系统公开 API 的受控 JSON/SSE transport，以及协议 SDK 的受控 HTTP 连接池。知识库专用 PostgreSQL、
Qdrant、TEI 与服务端点实现均由独立 `knowledge_base` 包拥有。

## 输入与输出

输入是受控 URL 或网络可达性目标、显式 allowlist、大小与 deadline 限制和不暴露值的凭证。业务 JSON 请求
以 `SafeUpstreamJsonResponse` 返回实际 2xx 状态、严格 UTF-8 JSON object 和可选响应元数据。
元数据只包含单一且格式合法的 `X-Trace-Id`，非 2xx 异常使用相同的白名单；其他响应 Header 不跨越安全边界。
具体 adapter 按自身操作目录校验状态与必需 Trace 回执。

`get_json_object` 读取提供方的模型目录。它发送无请求体的 GET，复用与生成请求相同的地址固定、凭据交付、响应限额和截止规则。

`post_binary_object` 发送不可变的 `application/octet-stream` 字节，使用 `UpstreamBinaryLimits` 将请求限制为
最多 10 MiB；响应仍遵守普通 JSON 的结构和大小边界，不因图片等二进制请求扩大响应预算。

单图 JSON 请求使用 `UpstreamImageJsonLimits`，编码上限为 16 MiB，用于容纳 10 MiB 原图的 base64
与固定协议字段；调用方可通过 `request_bytes` 收紧额度。普通 JSON 保持 4 MiB 上限，二进制限额不能扩大
JSON 入口预算。图片 JSON 的响应、地址、截止及关闭规则与普通 JSON 共用。

`post_ndjson_objects` 按完整记录解析 JSON object，并依次等待 `receive` 处理；忽略空行，接受没有结尾换行的
最后一条记录，空流失败。响应对象携带最后一条记录，整个流的解压后累计字节受响应大小预算限制。
`post_sse_events` 通过同一业务连接池和 DNS/CIDR 策略逐个交付 `SafeUpstreamSseEvent`，返回实际状态、
事件数和受控响应元数据。UTF-8 字符和 CRLF 都可以跨分片。CR、LF 或 CRLF 结束空行时立即交付事件，
多行 data 以换行连接。注释被忽略，流结束时丢弃未闭合的数据事件并报告错误。
`UpstreamSseLimits` 分别约束单个事件与整条流，较大的流预算不扩大普通 JSON 或单个事件的解析上限。
JSON 对象、`[DONE]`、模型 finish reason 和 usage 由协议消费者校验；接收端取消沿原生命周期关闭响应。
运维入口返回经过校验的 JSON 或 SSE 事件；其中的业务和认证字段保持原值，由调用方按操作合同采用，
不能直接当作脱敏日志。运维 JSON 在收到响应头时提取唯一合法的 `X-Trace-Id` 和 `Retry-After`，
正文超限或读取超时仍保留已取得的回执。网络探针返回可达性状态或稳定失败原因。运维认证值由无网络能力的
`operator_authorization.py` 校验；Secret 文件读取与 HTTP 发送分别属于脚本来源边界和 `operator_api.py`。

## 允许依赖

允许依赖标准库和安全配置值对象。`client.py`、`operator_api.py` 与 `sdk_http.py` 拥有 HTTP 客户端创建和请求发送；
`_body.py` 负责有界读取、媒体类型校验和 JSON 对象解码，`_lifecycle.py` 负责请求预算与资源关闭。
客户端工厂的消费者分别受静态契约约束；`SdkHttpPolicy`、`Address` 与 `LimitedStream` 可具名复用，
分别提供端点策略、地址类型和流字节上限，不授予原始连接能力。本包不得导入知识库包或 PostgreSQL 驱动。

## 传输层的网络权限

本包可独立于具体业务用例、FastAPI 路由和数据库驱动使用。只有已登记的 transport 模块可以持有 socket、HTTP 客户端、标准库网络连接或执行网络命令。
各 transport 禁用环境代理和重定向。业务和运维请求发生错误时直接返回，禁止自动重试。

## 关键流程

- URL 策略一次解析并返回绑定原文的不可变结构。业务出站与运维自测复用该结果完成各自的 host、
  path 和方法裁决；运维 path 额外拒绝转义、空段与相对段。
- 运维认证头在 Secret 来源组装和 transport 发送前执行同一份 Basic/Bearer 闭集校验，避免两层使用
  不同的修剪或规范化规则。
- 业务上游与 SDK HTTP 调用校验全部 DNS 候选后固定已验证 IP，同时保持原始 Host 与 HTTPS SNI。
  业务响应按解压后字节流计数，并按对应格式解析；Header 只提取恰好一个且格式合法的 `X-Trace-Id`。
  缺失、重复或非法值不会被猜测、合并或回显。
  JSON、NDJSON 和 SSE 在收到分片时累计诊断字节数；中途失败保留已读数量，超限统计包含触发拒绝的分片。
  完整性由读取是否结束单独标记，字节计数不保存正文，也不等同于模型 Token 用量。
- SSE 和 NDJSON 响应可省略字符集，也可声明一个 `charset=utf-8` 或 `charset=utf8`，
  支持大小写和成对双引号。每条 NDJSON 记录独立按 UTF-8 JSON 对象解析。
- 运维调用目标由操作员显式指定；`operator_api.py` 校验目标、路径、方法和 Authorization 头格式，不执行
  业务上游的 DNS/CIDR 裁决。
- 运维 SSE 回放最多接收 1 MiB、500 个事件，交叉校验 `id`、`event` 与事件 JSON 数据，不向调用方
  返回原始流文本。
- readiness 探针只接收规范 host、明确端口、已解析网段与 TLS 标志。它重新裁决 DNS 后直接建立
  TCP/TLS 连接，不发送 HTTP 请求。
- URL、DNS 和 readiness 共用特殊 IP 的判断规则。IPv4-mapped IPv6 按等价 IPv4 递归检查，带 scope id 的 IPv6 一律拒绝。URL 策略用纯整数解析识别歧义 IPv4，DNS 查询和 socket 操作留在网络传输层。

## 失败语义

各入口按自身的目标策略和响应合同核验。业务上游 HTTP 与 readiness 执行各自的 DNS/CIDR 裁决；
运维 JSON/SSE 执行其目标、路径、方法和 Authorization 头格式规则。业务与运维 HTTP 的适用策略、媒体类型、编码、
响应结构、解压后大小或总 deadline 任一不满足时调用失败，已创建资源沿原预算关闭。各 transport 不重发 POST，
也不读取 `Location` 继续访问。

单次请求通过 httpcore2 阶段事件记录 TCP、TLS、发送和接收状态。`SafeUpstreamError` 只有在这些
事件证明 HTTP 尚未发送且 TCP 连接拒绝、不可达或超时时，才携带 `connect_failure_before_send`；
请求自身截止触发的 TCP 取消还须由所属 timeout context 确认。证书失败、池等待、缺失阶段事件、
发送后异常及调用方取消都不能形成该证据。诊断是否已输出与 HTTP 是否已发送无关。

本包只报告传输阶段及故障证据。调用方在本次请求的总截止时间内管理目标选择和重试，
对已经发出或无法判断执行结果的请求应先核实处理状态。

业务和运维 HTTP 请求从总预算中预留 `min(1 秒, 总预算 × 20%)` 给清理；数据阶段使用扣除预留后的截止，清理沿用原总截止。
各适配器通过 `UpstreamJsonLimits` 声明请求、响应和总调用预算。业务 HTTP 调用预算默认 30 秒，最多 600 秒；
TCP/TLS readiness 上限为 30 秒。HTTP 每次读取使用数据截止时间的剩余时长，连接、排队、写入分别最多等待 3、1、5 秒。
较长调用时限不授予重试，也不延长已绑定的任务预算。
业务 JSON 请求默认上限为 256 KiB；受控长上下文实例可显式设定 `UpstreamJsonLimits.request_bytes`，最大 4 MiB。
JSON/NDJSON 成功响应的累计解压上限和 SSE 单事件上限均最多 2 MiB。
完整 SSE 流另由 `UpstreamSseLimits.stream_response_bytes` 限制，默认 2 MiB，最多 256 MiB；
调用使用提供方声明的实际额度，vLLM 的计算方式见[模型轮次执行](../model_gateway/README.md#执行与失败)。
提高请求上限不会改变响应、事件、完整流或运维 API 的限额。

业务与运维 HTTP 的 HTTPX 自动关闭只完成逻辑状态；唯一清理任务在请求总截止内关闭响应。
运维请求的独占客户端也沿该截止关闭；前一步超时后仍尝试回收后续资源，不增加等待预算。
注入的 transport 必须响应取消；永久吞取消的实现不属于此合同。响应流终止后才释放请求计数，
共享上游客户端由生命周期所有者等待计数归零后关闭。已有业务失败或取消保持优先；业务上游客户端将响应关闭失败记入附加诊断。
成功响应的普通关闭异常返回网络错误，清理超时返回截止错误，均保留 HTTP 状态；取消按原语义传播。
运维 JSON/SSE 结果在清理终止后构造，耗时包含关闭阶段。

`sdk_http.py` 只访问策略批准的固定端点和允许方法，并拒绝压缩响应。默认策略 `SdkHttpPolicy` 分别以
`max_body_bytes` 限制请求和响应正文。
资源所有者负责等待在途调用结束，并关闭 SDK 上下文和连接池。长连接可通过 `allow_idle_stream` 关闭 HTTP 读取超时，
普通请求和握手仍须由调用方设置截止。MCP 资源只允许一次旧协议通知 GET；事件游标恢复和第二次 GET 在出站前被拒绝，业务工具 POST 不自动重发。

`mcp_http.py` 提供公共 DNS、显式网段与规范查询参数的专用 `McpHttpPolicy`，由 `McpEffectiveProfile.network_policy()` 选择。
其业务 SSE 保留总正文上限；`subscriptions/listen` POST 和本地 `request.extensions["mcp_subscription"] = True`
标记的 GET 使用有界滚动窗口，同时受单事件大小和空闲截止限制。普通 GET（包括业务响应恢复）仍受总正文上限约束；
订阅标记由本机请求所有者设置，响应头和事件游标不能替代这一分类。

## 验证入口

`uv run python -B -m pytest tests/unit/safe_upstream`、`uv run mypy src/safe_upstream`。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [\_\_init\_\_.py](__init__.py) — 统一安全出站 HTTP 与 TCP/TLS readiness 边界。
- [\_addressing.py](_addressing.py) — 安全上游地址、路径与固定 IP URL 的纯规范化原语。
- [\_body.py](_body.py) — 读取有界上游响应，核验媒体类型并解码严格 JSON 对象。
- [\_lifecycle.py](_lifecycle.py) — 统一 HTTP 请求预算与资源清理所有权；错误码和诊断由各调用边界裁决。
- [\_ndjson.py](_ndjson.py) — 有界 NDJSON 解码；按完整 UTF-8 记录交付，不缓存整条模型响应。
- [\_network.py](_network.py) — 受控 DNS 全候选解析与固定 IP TCP/TLS 连接实现。
- [\_sse.py](_sse.py) — 有界 UTF-8 SSE 解码；只交付完整事件，不解释模型 JSON 或结束标记。
- [\_transmission.py](_transmission.py) — 从实际 HTTP 传输阶段记录每请求证据；没有肯定证据的失败一律禁止重放。
- [client.py](client.py) — 失败关闭的业务上游 HTTP 客户端与独立 TCP/TLS 可达性探针。
- [compose\_database.py](compose_database.py) — 单机容器只解析本项目的固定数据库服务，禁止多目标或非私网地址。
- [credentials.py](credentials.py) — 安全出站边界使用的受控敏感请求头。
- [loopback\_probe.py](loopback_probe.py) — 本机探测只访问回环地址和固定路径，工作台 HTTPS 使用实例专属证书。
- [mcp\_http.py](mcp_http.py) — MCP 的精确目标、公共 DNS 与分层流预算。
- [sdk\_http.py](sdk_http.py) — 为协议 SDK 提供受控 HTTP 连接池；协议编码与消息派发仍由对应 SDK 负责。
- [timeouts.py](timeouts.py) — 安全上游的纯传输预算；客户端和配置投影共用，不提供网络或连接池能力。
- [tls.py](tls.py) — 专用上游 CA 信任锚校验与隔离 TLS 上下文构造。
- [url\_policy.py](url_policy.py) — 解析并规范化无凭据 HTTP(S) 地址，按允许 host、端口和 CIDR 裁决，并拒绝歧义 IP 与本地网段绕过。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
