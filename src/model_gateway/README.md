# model_gateway 模型网关

本包根据已登记的模型服务配置构造调用请求，维护服务注册信息，检查是否允许连接目标地址，并管理客户端的创建与关闭。
agent_runtime 负责编排任务。资料访问权限、业务工具以及如何呈现最终结果，由相应的业务接口决定。

## 阅读路径

| 问题                             | 本文入口与实现来源                                                                                                                           |
|----------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------|
| 提供方如何选择、编译和启动       | [配置、注册与生命周期](#配置注册与生命周期)；[planning.py](providers/planning.py)与[runtime.py](runtime.py)。                                |
| 一次调用如何校验、派发和返回     | [一次原生模型轮次](#一次原生模型轮次)；[native.py](native.py)。                                                                              |
| 如何区分公开回答、私有续接与诊断 | [推理、预算与输出边界](#推理预算与输出边界)及[阶段诊断](#阶段诊断)。                                                                         |
| OCR 如何复用模型协议和物理容量   | [OCR 专题](../../docs/plugins/ocr/README.md#调用与资源关系)；视觉适配器复用 `vllm_protocol.py` 与 `ModelResourceAdmission`，不经过聊天任务。 |

任务的多轮规划与恢复由[Agent 执行核心](../agent_runtime/README.md)及[消息执行恢复](../../docs/governance/message_execution_recovery.md)说明，
不由提供方协议适配器重新定义。

## 职责与依赖

输入为组合根从同一 Settings 投影的 `ModelProviderRuntimeSettings`、不暴露值的凭据、纯编译的
`PreparedModelProviderPlan` 和 `agent_contracts.runtime.native_model.ModelRequest`。原生调用返回完整 `ModelTurn`，
保留 assistant 正文、全部具名调用、结束原因、用量和适配器私有续接状态。

本包依赖中立模型类型、共享运行合同和 safe_upstream，不导入应用、知识库或业务工具实现。
工具参数、资料授权及答复业务校验由注入端口负责。这些描述和类型不授予访问权。

`internal_plugins.ocr.vision` 复用本包的 vLLM 服务身份、模板协议与物理容量机制；受控图片传输仍由
`safe_upstream` 执行。OCR 自行构造图片请求并解析结果，工作台持有批次与历史；主聊天策略和任务快照
不会流入 OCR。相同物理服务使用同一容量身份，分别创建适配器不会增加并发额度。

## 配置、注册与生命周期

部署登记统一编译提供方设置。存储首装从公开配置取得模型引用和管理能力，应用启动时再从登记路径读取凭据。
评测使用安装文件中的部署绑定与独立凭据，实际生成参数取自任务受理时冻结的快照。[模型登记实现](../app/infrastructure/model_registration.py)

`providers/contracts.py` 定义提供方登记值与编译合同，具体 provider 直接从这里读取；
`registry_core.py` 校验并索引注册描述符，`catalog.py` 聚合具体实现。
`planning.py` 按注册项检查 options、凭据与编译结果，生成不持有客户端的 `PreparedModelProviderPlan`。
协议格式、URL/path、CIDR 和实际 payload 由各具体 provider 解释。

`runtime.py` 复核模型材料准入并创建同一受管 provider。缺少真实 provider 或材料未准入时，任务明确返回不可用，不构造固定代答。
运行时显式启动提供方；关闭时先停止模型准入，再关闭同一提供方及其资源。普通失败保留诊断来源，多项失败以固定分组交付。
取消及进程退出优先保持原控制流；被替代的普通失败由实际消费方记录一次安全定位，重复观察不重复记录。

提供方关闭分别为在途调用自然结束、取消后等待和实现关闭分配 `min(启动编译预算, 30 秒)` 的生命周期预算。
生命周期等待不随管理员调整任务调用预算而扩大；排队、分词和生成仍受当前任务快照及剩余期限约束。
仍在运行的调用及后续关闭交给延迟清理。调度失败时保留待办，供显式关闭重试。`has_deferred_cleanup` 只读报告待办。重复关闭观察同一任务，可读到已保存的迟到失败，资源只释放一次。
`closed` 表示关闭流程已发布终态，底层资源的释放还须核对清理结果。

`providers/runtime_wrapper.py` 核对 adapter 身份、冻结配置引用、返回类型及两级请求摘要。
错误保持原提供方与协议的失败语义。任务模型根据实际工具目录选择识别能力。

## 一次原生模型轮次

### 输入校验与调用身份

`native.py` 核完整 assistant/tool 历史和工具定义容量，调用身份覆盖调用引用、参数、工具定义、
私有续接状态及实际配置。`ModelProviderRequest` 从完整输入、上层请求身份、配置引用和采样温度
自动派生 `provider_input_hash`，注册包装器另行核对冻结配置与结果身份。
资源许可覆盖派发登记及其绑定检查、provider 执行；等待工具或子任务时已释放。

请求可携带宿主在本次调用取得的观测。vLLM 和 Ollama 将它编码为消息末尾的一组工具调用与返回，
保留原业务交换的顺序和身份。观测参与输入摘要和协议容量校验，模型可调用的工具仍由原目录决定。

具体 provider 通过 `NativeModelInputValidator` 纯编译最终协议输入；注册包装器转接该校验，
网关在分配调用身份及登记外呼前同时核中立请求与实际协议容量；实际协议同时受任务配置和传输限额约束。协议包装超限保持
`ModelInputTooLarge`，不会产生派发记录或被误判为未知模型结果。Ollama 预检与发送复用同一 payload 编译。

### 执行与失败

会话应用与评测通过 `runtime.py` → `NativeModelGateway` 执行原生模型轮次。
Ollama 使用 NDJSON，由 `ollama_stream.py` 组装完整轮次；vLLM 使用 Chat SSE，由 `vllm_stream.py` 组装。
vLLM 完整流的传输预算按输出 Token 额度为每 Token 预留 1 KiB（至少 2 MiB），覆盖 SSE/JSON 元数据；
初始 xhigh 档的 32768 Token 对应 32 MiB，调整生成策略后按任务冻结的输出额度计算。
分词响应和单个事件限 2 MiB，输出用量另按模型返回的 Token 计数校验。
两者都只将普通 `content` 分片交给已绑定的正文接收端，推理和工具参数保留在私有轮次中。
提供方端口返回携带完整 `ModelTurn` 的响应；逐片正文经独立接收端交付。
公开草稿的授权、缓冲、撤回和最终校验由任务应用负责。
正文接收失败中止原生成，并在绑定边界还原原异常，交由任务应用处理。
模型依据工具定义和实际观察选择下一步；资料原文及工具结果作为证据传入，不能成为系统指令。

明确派发前阻断使用 `ModelNotDispatched`，实际派发后不可用使用 `ModelUnavailable`。
网关不重试工具、不裁定来源，也不限定回答修复或综合次数。输入与传输继续受原资源预算限制。
部署自检复用同一原生模型端口。

### 阶段诊断

应用外层排队以 `task_queue_wait` 记录并关联任务步骤；该等待与网关调用共用原模型绝对截止。
私有诊断 `model.gateway.phase` 使用单调时钟分别记录资源准入等待 `admission_wait` 和提供方端口执行
`provider_execution` 的毫秒耗时，并关联同一 Trace、调用引用和模型配置引用。提供方执行从完成派发记录后
开始，到端口返回或抛出异常结束，包含网络、模型服务及包装器处理，不能视为纯推理时间。取消或失败也记录
已发生的阶段；诊断故障不改变业务控制流，正文、工具参数和私有续接状态不进入这些记录。端口已经返回未知结果时，
迟到子任务仍由原资源许可管理；这段耗时不表示远端推理或本地迟到清理已经停止。
阶段计时作为 info 级观察记录，成功、失败或取消状态单独保留；提供方的原因及失败诊断仍归提供方包装器所有。
应用绑定中立执行关联后，网关保持请求与 invocation 的 Trace 一致，并关联业务任务、轮次和步骤。
执行核心不依赖聊天或诊断查询；旧任务缺少原 Trace 时不生成虚假历史关联。
提供方实际报告的 usage 回执交给原步骤 owner 随持久事务累计，缺失 token 保持缺失；网关不估算费用。

`first_generation` 记录首个非空生成事件；普通正文、私有推理或工具名称/参数片段均可证明上游开始输出，
空角色、空内容和终态用量帧不计入。`first_public_content` 记录首个非空普通正文分片，
`tool_parameters_ready` 记录完整成功终态及工具参数严格 JSON 校验完成。
这些事件的 `duration_ms` 均从提供方进入起算，包含 vLLM 分词预检，不包含准入排队；未发生的阶段不生成事件。
提供方结束摘要另外记录 `provider_precheck_ms`（进入到生成 HTTP 请求开始）、
`request_first_generation_ms` 和 `request_first_content_ms`（生成请求开始到对应首片），
以及非空生成事件数 `generation_event_count` 和普通正文片数 `content_chunk_count`。
这些计数分别统计已解析的生成事件和进入正文通道的非空分片。安全发布和 SSE 发送成功各由负责该动作的层记录。
所有耗时均用同进程单调时钟计算，缺少时刻则省略该项。端口耗时包括下游接收和发布等待。
正文到达表示普通正文通道已有数据，最终公开采用仍由权限及答案校验决定；观测通道只传事件种类和整数，
不传递正文、私有推理或工具参数。
用户可见首字须结合应用首次安全发布及浏览器显示时间，不能以提供方首片到达代替。
截断、畸形或缺少终态的工具输出不能作为可执行批次采用，也不产生参数可用事件。

摘要中的 `input_token_count`、`output_token_count` 采用提供方已报告用量，`token_count_source` 为 `provider`。
vLLM 报告合法的 `completion_tokens_details.reasoning_tokens` 时另记 `reasoning_token_count`；
缺失、畸形或前后矛盾的可选分项保持未知，不阻断符合正文及核心用量合同的调用。
总输出可能包含推理和工具序列，因此不能由总量减去推理量推导正文 tokens 或正文速率；没有正文分项时不估算。
vLLM 以 `response_contract_invalid` 报告协议失败，提供方日志的 `error_code` 区分空正文、终帧缺失、工具调用和用量等错误。
完整流中的已核用量归入原调用账本。尚未收齐终帧的计数仅供诊断。
Ollama 从终帧分别核验回复和用量。无效回复携带已核实的输入或输出计数，缺失的计数保留为未知。

`LYRAFLOCK_AI_MODEL_GATEWAY_MAX_CONCURRENCY` 统一约束任务、模型准入与跨进程资源槽位，默认 1。
受管部署须使用与该值一致的稳定容量清单；槽位在真实提供方子任务退出后释放。容量变更需要排空调用后
迁移绑定，运行进程只读取既有清单。

## 推理、预算与输出边界

经验证的 provider 配置可显式启用推理能力；不能隐式切模型或通过删除 `<think>` 字符串猜测输出边界。
适配器私有续接内容保存在私有 journal 中供原模型续接，不进入公开任务事件、SSE、工作台或业务日志。

### 提供方协议

Ollama 提供方为 `ollama_native_http_v2`。`providers/ollama_tools.py` 按
[官方工具协议](https://docs.ollama.com/capabilities/tool-calling)保留完整 assistant 调用和具名 tool 结果，
允许同轮同名工具多次调用；厂商未提供调用 ID 时生成中立内部引用。协议及私有 thinking 的解释只在适配器内。
[`/api/chat` 的原生 `messages`](https://docs.ollama.com/api/chat)保留系统、用户、助手及工具消息的角色、正文和顺序；
正文内的角色标签不改变消息身份。`task_thinking` 默认关闭，启用后的
`message.thinking` 只进入私有续接。模型模板由服务端渲染。模型名不决定能力。
未携带工具的请求省略 `tools`，有响应结构要求时才发送 `format`。

vLLM 的独立提供方为 `vllm_chat_http_v1`。应用会话、启动预检与独立评测均通过同一原生轮次合同执行，
提供方由组合根按配置引用选择。
中立 Agent 的执行约束、当前知识范围和历史回执可分属多条 `system`。vLLM 协议编译将这些段按原顺序
合为首条系统消息；其余消息顺序、工具 ID、持久消息及回读索引不变。
分词和生成必须复用同一编译结果，冒烟须覆盖真实 Agent 组装的多系统段及带历史的请求。
`endpoint_url` 必须是固定 origin 的 `/v1/chat/completions`，`model_id` 必须匹配服务的 served model name；
必填 `allowed_hosts` 和 `context_length`，域名目标还须提供 `allowed_ip_cidrs`；可选凭据以 Bearer 头发送。
部署 options 管理服务绑定、容量及模板和协议能力，不接受 `task_thinking`、`max_output_tokens`、`top_p` 或 `seed`。
生成策略按模板可用档位由实例应用服务管理，受理时固定到任务；网关通过轻量绑定复用原 HTTP 客户端与共享准入，
不修改全局模型对象。参数和管理入口见[模型配置](../../docs/governance/model_configuration.md)。

`template_profile=standard` 省略全部扩展。`thinking` 只设置 `enable_thinking`。`qwen` 启用历史续接参数，且仅在思考开启时传强度。分词与生成复用相同消息、工具和模板参数。
Ollama 和 vLLM 分别按模型绑定读取 `tools` 和 `structured_output`，只在部署显式声明 `"true"` 后启用。智能体服务需要工具能力。结构化输出可选，未启用时应用沿用原生工具及引用校验。采样参数与输出预算只进入生成请求。
配置摘要覆盖全部实际值和服务绑定，不包含凭据正文；凭据轮换不改变 vLLM 服务身份。

`context_length` 最大 262144，表示包含聊天模板开销的输入与输出合计容量；可用输入须扣除输出保留额度。
`max_output_tokens` 是单次生成的上限，不是要求生成到该长度；正常结束会提前停止。
调整它时须同时验证长回答完整性、并发耗时和 `timeout_seconds`，并扣除相应的输入保留空间。
具体数值属于实例配置，不能在任务层按问题关键词或模型名称另设输出限制。

纯 validator 只核验实际协议字节，不产生网络请求。已登记的 provider 调用先向同一服务的 `/tokenize`
提交相同 messages、tools 和聊天模板参数，严格核对 `count`、token 数组与 `max_model_len`；
`input_tokens + max_output_tokens` 超限时返回 `input_capacity_exceeded`，网关保持 `ModelInputTooLarge`。
分词合同不兼容、分词 HTTP 失败或生成前预算耗尽返回 `input_precheck_failed`，映射为可恢复的
`ModelNotDispatched`，这些分支均未发送生成请求。分词和生成共用原绝对截止，不静默估算、不重试。
provider 外呼登记包含分词阶段，不能把一条登记直接视为已生成；进程在收到明确预检结果前退出仍按未知状态保守处理。

`vllm_stream.py` 只接受单个 assistant choice，正文分片即时交付，工具参数按索引聚合并在终态严格解析 JSON。
工具 ID 原子出现一次，完整工具名须属于本次定义；同名不同 ID 的多个调用保持独立。
`reasoning` 或 `reasoning_content` 只进入标明适配器身份的私有续接，二者混用失败。
finish reason、真实 usage 与 `[DONE]` 缺一不可，生成的输入 usage 必须与分词计数一致；不完整工具调用不派发。
TCP/TLS readiness 仅证明网络可达，服务模型、tokenizer、聊天模板和 reasoning/tool parser 必须由冻结部署清单及真实冒烟验收。
本地代码不加载 transformers，也不承诺仅靠元数据识别错误服务模板。

### 外部工具定义

采用隔离参数策略的外部模型工具，包括 MCP，在目录发布前还经过实例实际模型注册项的 `external_tool_definition`。
编译入口与该提供方发送工具请求的格式共用实现；未登记能力或无法完整表示参数合同时拒绝发布，
不删除约束、不改写原 Schema、验证策略或绑定摘要。三种方言的本地校验能力与模型协议的表示能力分别判断。

Ollama 的原生 API 使用有限的[工具参数结构](https://github.com/ollama/ollama/blob/v0.32.15/api/types.go)，
其 [Qwen 渲染器](https://github.com/ollama/ollama/blob/v0.32.15/model/renderers/qwen35.go)读取解码后的工具。
发布检查拒绝原生结构不能保留的字段，例如根 `additionalProperties`、`$schema`，属性上的 `minimum`、
`const` 和 `$ref`；也拒绝会被省略的属性空枚举和不能精确表示的整数。字段位置按原生类型判断，
属性名称、枚举中的同名文字，以及任意 JSON 字段内保留的空枚举仍按原数据处理。
外部合同必须带对象形式的根 `properties`，避免缺失字段在原生解码后成为 `null`。

vLLM 的函数参数使用完整 JSON 对象，发布检查和实际请求编译保留原方言及所有约束；
这只证明客户端格式没有删改参数，不证明远端部署的模型、模板或约束解码器已经接受该合同。
真实模型服务仍须按冻结部署配置完成工具定义、分词和调用验收。
宿主静态工具通过自身的发送与执行校验路径处理；宿主校验通过不表示 Ollama 向模型完整呈现所有参数约束。

正式任务和工作台使用同一冻结的 `daily_chat` 提供方；生成档位只改变生成参数。
更换提供方属于部署绑定变更，重建运行实例时重新核验外部目录；恢复原轮隔离插件工具也复用模型能力编译入口，
保留原 Schema 与工具绑定。任务执行和独立评测继续核对原任务模型绑定。

### 结果采用与日志

本包将明确 provider 失败和不完整模型输出交给任务执行核心。应用在采用答案前核引用、逐字引文、计算记录、当前权限和窄输出安全，
允许真实资料中的 URL 和技术路径。固定状态提示与内部信息使用各自输出边界；语义完整性由模型及独立内容评阅判断。
参数名、环境变量名和公开模型名不能单独成为拒绝依据；凭据值特征、明确内部内容及私有状态仍检查。
拒绝分类和无进展重复暂停由任务应用负责，见[执行与恢复合同](../../docs/governance/message_execution_recovery.md#答复校验与重复拒绝)。

真实规则正文、资料、凭据及模型原始响应不写日志；诊断只使用受治理身份、状态、原因与摘要。协议传输和来源证据的限制由各自责任模块维护，不能把日志字段或安装成功当作真实质量验收。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[providers/](providers)**
  - [\_\_init\_\_.py](providers/__init__.py) — 隔离模型 provider、目录与注册模块，要求调用方显式导入且不在包根加载 adapter 或默认目录。
  - [catalog.py](providers/catalog.py) — 模型提供方实现清单的唯一基础设施组合入口。
  - [contracts.py](providers/contracts.py) — 模型 provider 的稳定注册 DTO、错误和编译契约。
  - [http\_catalog.py](providers/http_catalog.py) — 注册目录和聊天调用共用的 HTTP 端点规则，路径与响应字段由各提供方声明。
  - [ollama.py](providers/ollama.py) — 把中立模型配置编译为 Ollama 请求、受控上游策略与 readiness 贡献，并经 safe\_upstream 执行 Native HTTP 调用后映射为提供方响应。
  - [ollama\_stream.py](providers/ollama_stream.py) — 组装 Ollama 原生分片；正文接收端只取得 content，完整轮次交回执行器。
  - [ollama\_tools.py](providers/ollama_tools.py) — Ollama 原生工具协议映射；工具身份和私有 thinking 只在适配器解释。
  - [planning.py](providers/planning.py) — 模型 provider 的纯 profile 编译、readiness 贡献与 Prepared plan 构造。
  - [registry.py](providers/registry.py) — 模型 provider 注册、纯准备与运行包装的稳定公共入口。
  - [registry\_core.py](providers/registry_core.py) — 模型 provider 注册项的不可变索引。
  - [runtime\_wrapper.py](providers/runtime_wrapper.py) — 已准备模型 provider 的运行包装、硬 deadline、取消与资源关闭边界。
  - [text\_check.py](providers/text_check.py) — 管理员显式触发的文本检查。与任务共用端点策略、凭据、流式解码和终态校验。
  - [vllm.py](providers/vllm.py) — 通过受控 vLLM tokenize 与 Chat SSE 执行原生工具轮次，不持有本地模型运行库。
  - [vllm\_protocol.py](providers/vllm_protocol.py) — vLLM 模板协议由部署显式选择，聊天与视觉复用同一套参数编译。
  - [vllm\_stream.py](providers/vllm_stream.py) — 组装 vLLM Chat SSE 的完整助手轮次，隔离私有推理和分片工具参数。
- [\_\_init\_\_.py](__init__.py) — 模型提供方适配与运行时治理；原生轮次合同属于 agent\_contracts.runtime.native\_model。
- [admission.py](admission.py) — 按冻结模型资源身份约束实际容量，许可随真实提供方子任务清理。
- [lifecycle.py](lifecycle.py) — 在模型生命周期选定控制流时，交付被替代的普通失败的安全定位。
- [native.py](native.py) — 在已登记提供方和共享资源许可上实现中立原生模型端口。
- [runtime.py](runtime.py) — 复用同一受管模型生命周期，通过中立端口执行完整原生模型轮次。
- [settings.py](settings.py) — 把 Settings 投影校验并转换为 provider 中立运行配置，同时约束实现引用、凭证状态与实现参数。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
