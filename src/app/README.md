# 应用核心

`app` 管理工作台的会话、任务、智能体目录和协作。它连接模型与工具，检查资料访问权限，并负责保存数据、管理请求和记录运行情况。
浏览器登录、用户管理和 HTTP 路由由[工作台模块](../business_workbench/README.md)负责。
[服务入口](../lyraflock_server/README.md)将同源接口、前端静态文件和运行资源绑定到一个站点。

按责任查实现时，从[角色与版本](../../docs/module_design/agent_management.md)查可用智能体，从[会话受理](application/conversation/README.md)查原请求。涉及多步协作时先查[分工与依赖](application/collaboration/service.py)，已派发的步骤再查[任务执行与恢复](../../docs/module_design/task_execution.md)。

## 依赖方向

应用服务声明运行时需要的端口。基础设施实现存储、上游请求和工具，组合根把它们交给应用服务。
[共享类型](../agent_contracts/)提供跨包使用的值对象，模型提供方适配器位于[模型网关](../model_gateway/README.md)。
路由解析请求，调用应用用例，再将结果转换为当前页面使用的响应。领域决策不依赖浏览器菜单或前端缓存。

## 关键请求流

1. [请求边界](../business_workbench/security.py)验证站点、账号会话和写请求。
   [可信上下文](../business_workbench/context.py)从服务端读取身份、组织和能力。
2. 会话用例核对归属、操作范围、幂等键和当前账号与会话的频率限制。任务被接受后返回回执，
   由[任务服务](application/tasks/)负责执行、暂停、补答和恢复。
3. [智能体](application/agents/)限制可调用工具和可读取的材料。
   [协作调度器](application/collaboration/scheduler.py)并行处理独立分支，按显式依赖和当前授权采用其他分支结果。
4. 工具执行经过注册目录、准入、当前权限和预算检查。模型可以提出操作建议，服务端只执行已验证的调用。
   外部操作结果未知时，在重复派发前需要核实结果。
5. 读取正文、历史、原件或导出文件时重新核对当前访问权，恢复流从已有游标继续。
   账号调岗不会将原有任务转交给同名用户。具体规则见[账号与资料授权](../../docs/governance/identity_scope_material_flow.md)。

## 运行时装配

从[宿主安装指南](../../deploy/workbench_host/README.md)准备运行材料。
[应用组合](../lyraflock_server/combined_application.py)构造运行计划并绑定工作台、存储和查询端口。
服务启动时核验数据库结构、实例、代次、角色、工具目录和依赖。就绪状态由本机探针和工作台启动信息分别呈现。
启动失败时逆序关闭资源，不能改用无鉴权实例或临时内存库继续处理请求。

非 HTTP 操作通过 `with observe_operation(...) as observation` 绑定父子 Span，并登记唯一终态。
`OperationObservation` 只持有关联身份、耗时和终态，`finish(exception=None)` 幂等完成记录。
SSE 查询使用独立 `operation_context` 作用域；退出查询后仅交接终态句柄，由响应发送结束时完成记录。
ContextVar 令牌始终由原任务的词法作用域恢复。诊断事实仅保存在正式嵌套 context/exception 中，
转换失败和 stdout 写入失败分别归入观测健康，不提供扁平日志镜像。

## 子系统导航

完整依赖方向由[系统架构](../../docs/governance/system_architecture.md#代码分层)统一说明；以下入口按
实际代码边界定位修改位置，不把目录名当成第二套运行模型：

- [工作台接口](../business_workbench/application.py)负责会话路由。[回答传输](answer_stream_transport.py)控制响应流和错误。
- `application/`：用例、应用端口与请求治理；会话和工具流程分别见
  [Conversation](application/conversation/README.md)和
  [插件架构与合同](../../docs/plugins/README.md)。
- [授权目录](application/auth/)维护工具授权和任务身份校验需要的类型。
- `filesystem/`：路径安全、私密文件读取、ACL、原子发布和运行卷锁等低层原语。
- `infrastructure/`：PostgreSQL、工具和应用端口的具体实现；其中
  `infrastructure/observability/` 保存依赖应用端口的前端诊断观测适配，其他高风险边界见
  [MCP 接入](infrastructure/plugins/mcp/runtime.py)、
  [工作台账户](../business_workbench/accounts.py)、
  [会话 Store](infrastructure/conversation_store/README.md)和
  [通用存储治理](infrastructure/storage/README.md)。
- `observability/`：不依赖应用端口的 Trace、事件、日志、健康与诊断核心。
- `policies/`：随 wheel 交付、由组合根通过包资源接口只读加载的应用策略。
- `schemas/`：HTTP、可信上下文、事件和工具数据的严格 Pydantic Schema。
  `WireSafeRef` 与 `WireIdempotencyRef` 统一校验 ASCII 字符、长度及环境位置和凭据形态；
  可选值和集合成员按注解展开，范围去重与跨字段规则由对应 Schema 校验。
  基础 wire 类型检查每层只展开一次命名别名和 `Annotated`，共享固定的不可变允许类型集合；
  字段注解、联合分支、容器成员和实际输入仍逐次检查，不缓存校验结论。
- [Settings](settings/README.md)：配置字段、Secret 加载、组合不变量和部署投影。
- [工作台操作](../agent_contracts/workbench_operations.py)记录七项基础请求的必需权限。
- [运行时组合](composition/README.md)：把 Settings、应用端口和基础设施实现装配成 lifespan 资源。

具体文件任务由模块 docstring 声明；子系统 README 只解释需要跨多个文件理解的流程、合同和运维边界。

## 失败语义

配置、Schema、Secret、依赖装配或首轮维护失败时应用不进入 ready。已创建资源按逆序尝试关闭，
超时、取消及延迟失败的交付规则见[运行时资源所有权](composition/README.md#正式入口与资源所有权)。
模块导入和测试收集不创建运行资源或访问网络。生成 OpenAPI 时不启动应用资源。
工作台显式 Schema 导出创建一次性临时静态页面壳，并绑定未启动的账户端口，
不打开数据库、不启动 lifespan 或访问上游。公开错误必须来自统一错误注册表；最终错误码、
审计去重和失败证据只通过类型化请求状态交给唯一 HTTP 终态日志。公开响应
与 Caddy 访问事件不包含内部目标、凭据、窗口原值、认证引用、请求原文或来源 IP；统一诊断事件保留
排障上下文并在输出边界替换凭据。

应用将 HTTP 入站、上游调用及非 HTTP 操作 接入统一观测机制。实际调用类别、生命周期事件、
Span 关联、字段闭集、`best_effort` 语义和证据来源完整性由[Readiness、Trace 与错误语义](../../docs/governance/readiness_and_errors.md#访问日志与失败证据)维护；
`OperationKind` 与事件写入实现分别见[HTTP/操作合同](../agent_contracts/observability/http.py)和[生命周期事件实现](observability/events.py)。

账号与会话审计分别持久化到对应的 PostgreSQL Schema。前端、模型及已绑定诊断输出端的上游调用将引用、状态和
有界故障位置写入 backend stdout，正文仍由业务存储管理。

正文 SSE 每个连接结束时写入一条 `task.answer.stream` 的 `transport_summary`，按任务和轮次关联。
帧数、正文增量帧数、心跳数及字节数只计已完成的 ASGI `send`；首个正文帧延迟从本连接开始发送响应计起，
发送等待累计包含首部、结束帧及失败发送。缺少事件或有效时钟区间时不补零。该观测不代表浏览器接收或绘制，
也不与其他进程的时钟相减；正常 45 秒窗口结束、单次发送超时、流内错误和取消分别保留结束原因。

工作台在线维护在继续清理前逐条核验完整 backend 日志。核验接受 Uvicorn 固定的连接与后台任务关闭等待行，以及仅含已登记 `failure_stage` 的内部维护诊断；未知字段、正文或不安全异常位置仍阻止形成完整日志清单。

## 验证

```powershell
uv run python -B -m pytest -q tests/unit/business_workbench tests/unit/conversation tests/unit/tasks --local-test-resources=portable
uv run mypy src/app
uv run lint-imports --config .importlinter
```

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[application/](application)**
  - **[agents/](application/agents)**
    - [\_\_init\_\_.py](application/agents/__init__.py) — 工作台智能体配置、权限和协作编排。
    - [defaults.py](application/agents/defaults.py) — 首次安装的六个独立平台智能体。职责通过版本配置表达，模型由本次环境能力决定。
    - [directory.py](application/agents/directory.py) — 智能体目录的主体投影、权限和持久化端口。工作台外部的服务令牌不能充当管理身份。
    - [policy.py](application/agents/policy.py) — 按所选智能体版本约束任务的资料、工具和执行预算，拒绝明确越界的选择。
  - **[answers/](application/answers)**
    - [\_\_init\_\_.py](application/answers/__init__.py) — 用户明确的答复要求及其来源证据。
    - [attachment\_claims.py](application/answers/attachment_claims.py) — 按本轮可见目录识别尚无读取回执的原件。
    - [attachment\_coverage.py](application/answers/attachment_coverage.py) — 按附件及其内容版本汇总实际阅读范围，并披露采用的内容与缺口。
    - [checks.py](application/answers/checks.py) — 校验智能体明确采用的逐项原文声明。核验不会按提问措辞自动增删项目。
    - [citations.py](application/answers/citations.py) — 按 Markdown 行内引用绑定原片段身份，并只替换引用标记生成公开展示编号。
    - [document\_requirements.py](application/answers/document_requirements.py) — 核对文档声明绑定的原始数量与最终正文，不解析用户写作意图。
    - [evidence.py](application/answers/evidence.py) — 答复核验使用的来源索引、已选正文片段与核查要求。
    - [inline\_sources.py](application/answers/inline_sources.py) — 将作者的正文或逐项判断绑定到本次可见的原片段，生成独立于展示编号的引用声明。
    - [instructions.py](application/answers/instructions.py) — 分隔原始文字、引文与代码，供历史检索和计量核验定位原话。
    - [policy.py](application/answers/policy.py) — 逐轮保存用户原话与已核实的来源，不从自然语言生成检查项或工作流。
    - [quantities.py](application/answers/quantities.py) — 把交付正文中的数量断言与同一来源、同一口径的已读事实或计算结果比较。
    - [quantity\_captions.py](application/answers/quantity_captions.py) — 识别引出原文的栏目，并用被引数量所在原句核对其中明示的出处和主题。
    - [quantity\_units.py](application/answers/quantity_units.py) — 数量的精确换算、计价分母和受理的展示单位约定。
    - [settings.py](application/answers/settings.py) — 为同会话历史检索生成候选键，保留显式单位和期间。
    - [source\_statements.py](application/answers/source_statements.py) — 按原文标点定位完整陈述，保留上下文。
    - [table\_evidence.py](application/answers/table_evidence.py) — 用解析器记录的单元格区间核验原行，模型只选地址。
    - [visual\_evidence.py](application/answers/visual_evidence.py) — 视觉解读只选取已读区域。位置从同一原图的结构化回执重算。
  - **[auth/](application/auth)**
    - [\_\_init\_\_.py](application/auth/__init__.py) — 工作台权限、会话复核与任务执行授权。
    - [catalog.py](application/auth/catalog.py) — 平台工具授权目录。操作声明仅用于筛选，账号权限独立于插件配置。
    - [session.py](application/auth/session.py) — 为会话和任务复核提供不携带身份细节的失败结果。
    - [task\_identity\_models.py](application/auth/task_identity_models.py) — 任务轮次的非秘密执行委托与当前身份端口；不保存前台 token 或旧允许结论。
  - **[collaboration/](application/collaboration)**
    - [\_\_init\_\_.py](application/collaboration/__init__.py) — 为工作台的有向无环任务图提供持久化调度和显式结果传递。
    - [access.py](application/collaboration/access.py) — 协作受理和规划派发共用的会话、智能体及来源授权。
    - [delivery.py](application/collaboration/delivery.py) — 协作交付中的可确定约束与缺项标注。
    - [execution.py](application/collaboration/execution.py) — 根据协作回执确定每一步的目标、调用上限和文档交付条件。
    - [identity.py](application/collaboration/identity.py) — 调度时以原账户有限委托重新取得当前权限，不持久化可用于登录的会话凭据。
    - [inputs.py](application/collaboration/inputs.py) — 按任务版本解析显式输入。来源资料通过原有历史授权，模型和用户都不能直接填充前置结果。
    - [models.py](application/collaboration/models.py) — 分支状态与调度存储边界。组快照不保存用户登录凭据或上游正文。
    - [planner.py](application/collaboration/planner.py) — 基于模型能力的有限任务规划。模型只提出分工建议，受理、授权、工具选件及图校验由宿主持有。
    - [planning\_model.py](application/collaboration/planning_model.py) — 自动规划的单次只读生成。与执行任务共享模型档位、资源准入和宿主推理信号量。
    - [proposal.py](application/collaboration/proposal.py) — 将不可信模型的简短步骤建议约束为当前成员可运行的有限协作图。
    - [scheduler.py](application/collaboration/scheduler.py) — 受理一张图后仅调度已经就绪的分支。模型调用和用户补答仍由现有任务服务负责。
    - [service.py](application/collaboration/service.py) — 工作台协作用例。受理时检查用户目标、图、可选模型和可用身份，执行时再做实时授权。
    - [state.py](application/collaboration/state.py) — 协作图纯状态转换。分支只在其直接输入可用或明确允许缺项时就绪。
  - **[conversation/](application/conversation/README.md)** — Conversation 会话应用流程
  - **[model\_configuration/](application/model_configuration)**
    - [\_\_init\_\_.py](application/model_configuration/__init__.py) — 实例生成策略、修订管理及任务配置冻结的应用边界。
    - [service.py](application/model_configuration/service.py) — 实例配置的唯一读写和任务解析用例，不直接依赖数据库或模型实现。
  - **[plugins/](application/plugins)**
    - [authorization.py](application/plugins/authorization.py) — 插件操作权限的宿主裁决；只比较原轮上限与当前可信范围，不查询业务服务或启停状态。
    - [catalog.py](application/plugins/catalog.py) — 从当前插件目录投影成员可见能力与可选就绪状态，不暴露连接目标、配置或秘密。
    - [configuration.py](application/plugins/configuration.py) — 实例插件策略的读写和执行快照；不读取部署秘密，也不拥有数据库连接。
    - [configuration\_policy.py](application/plugins/configuration_policy.py) — 定义插件策略存储、修订冲突和已保存配置的应用回执。
    - [directory.py](application/plugins/directory.py) — 将工具声明、当前绑定及授权投影为用户插件目录，不改变模型可调用集合。
    - [instances.py](application/plugins/instances.py) — 已准入 MCP 实例的在线登记、修订对账和恢复。宿主提供准入与运行事实。
    - [manager.py](application/plugins/manager.py) — 管理实例内插件资源、操作回执与调用租约；授权由宿主端口提供，业务执行由插件持有。
    - [presentation.py](application/plugins/presentation.py) — 保存工具的用户说明，并将插件声明的公开操作投影为宿主能力项。
    - [snapshots.py](application/plugins/snapshots.py) — 原轮工具合同的持久编码；只保存定义与绑定指纹，不保存客户端或凭证。
    - [task\_bridge.py](application/plugins/task_bridge.py) — 把插件领域调用接入任务端口；宿主持有权限、原文来源、结果引用与展示采用。
    - [time\_calibration.py](application/plugins/time_calibration.py) — 将服务器时间和固定轮次策略注入模型请求，不检查或改写模型输出。
  - **[tasks/](application/tasks)**
    - [\_\_init\_\_.py](application/tasks/__init__.py) — 会话任务受理、业务工具和结果投影；原生执行循环通过 agent\_runtime 注入端口调用。
    - [answer\_draft.py](application/tasks/answer_draft.py) — 沿原模型消息组合完整草稿及局部修订，增量发布逐批核权，未决尾部等待全文核验。
    - [answer\_stream.py](application/tasks/answer_stream.py) — 正文流读取页、绑定游标、有界片段与尝试统计；不拥有模型执行或授权允许缓存。
    - [answer\_validation.py](application/tasks/answer_validation.py) — 恢复完整回答声明，并核对来源、行内引用、逐字引文、计算记录与公开文本。
    - [attachment\_access.py](application/tasks/attachment_access.py) — 附件使用确认。目录只提供选件，补答受理后才为指定续轮开放原件。
    - [attachment\_tool.py](application/tasks/attachment_tool.py) — 读取当前任务可见的会话附件，按页、部件和材料片段提供可定位证据。
    - [authorization.py](application/tasks/authorization.py) — 任务只保存非秘密身份引用；每次资料采用和结果读取均重新查询认证及资料授权。
    - [authorization\_diagnostics.py](application/tasks/authorization_diagnostics.py) — 记录任务授权阶段的安全计量和失败定位；日志故障不改变授权结果、取消或任务状态。
    - [calculator.py](application/tasks/calculator.py) — 对明确常数或观察中的数值事实执行十进制运算；不解释代码、不调用 eval。
    - [calendar\_tool.py](application/tasks/calendar_tool.py) — 使用任务时钟读取当地自然日期，返回带时区和日期来源的观察。
    - [clarification.py](application/tasks/clarification.py) — 校验补答后的原问题回放。
    - [continuation.py](application/tasks/continuation.py) — 从已持久化观察投影有限续接索引；不推断结论、执行顺序或未知调用结果。
    - [control\_tool\_specs.py](application/tasks/control_tool_specs.py) — 从强类型输入生成任务观察、答复交付和补答请求的工具规格。
    - [delegation.py](application/tasks/delegation.py) — 宿主日志使用首次派发步骤标识归并同一子任务的所有尝试。
    - [errors.py](application/tasks/errors.py) — 任务应用失败类型；调用者根据类型处理争用、失权和资源限制。
    - [exports.py](application/tasks/exports.py) — 将一个已授权轮次中的公开输出编码为用户文件。
    - [foreground.py](application/tasks/foreground.py) — 会话前台归属与用户控制决定；执行进度不改变控制版本。
    - [history.py](application/tasks/history.py) — 任务来源绑定的完整恢复与历史采用范围；当前 ACL 允许不代表用户选择了全部资料。
    - [history\_views.py](application/tasks/history_views.py) — 工作台轮次目录与步骤页的安全投影；不承载模型原始输入、响应或来源正文。
    - [inputs.py](application/tasks/inputs.py) — 会话用户输入的目标与资料规则，受理前及持锁提交时使用同一判断。
    - [knowledge\_access.py](application/tasks/knowledge_access.py) — 知识能力所需的当前访问读取端口，独立于工作台登录数据结构。
    - [knowledge\_adapter.py](application/tasks/knowledge_adapter.py) — 为知识工具提供任务的读取范围和实时授权入口，将知识服务错误转换为任务错误。
    - [materials.py](application/tasks/materials.py) — 从任务记录还原知识库选材范围和附件读取许可，访问原件时仍需核验当前权限。
    - [models.py](application/tasks/models.py) — 会话任务、执行轮及业务结果投影；私有原生快照与公开展示字段分开保存。
    - [observation\_paging.py](application/tasks/observation_paging.py) — 原任务观察的显式分页与回读回执；不改变原日志、来源、数值或执行状态。
    - [observation\_progress.py](application/tasks/observation_progress.py) — 观察的稳定事实身份；调用引用、分页回执和失败不构成新业务进展。
    - [observation\_projection.py](application/tasks/observation_projection.py) — 将持久原观察投影为模型输入；引用采用和授权回读以原观察为依据。
    - [observation\_references.py](application/tasks/observation_references.py) — 完整观察恢复与回读收据关系校验；写入和持久记录复核共享，不查询授权或派发能力。
    - [output\_rejection.py](application/tasks/output_rejection.py) — 生成答复拒绝收据，并从当前执行轮的任务步骤恢复重复序列、判断是否暂停。
    - [policy.py](application/tasks/policy.py) — 应用租约、内部调用等待与展示容量；模型资源预算由中立 runtime 配置拥有。
    - [ports.py](application/tasks/ports.py) — 任务执行依赖的异步端口；持久状态采用必须原子校验 owner、revision 和执行 claim。
    - [reasons.py](application/tasks/reasons.py) — 任务列表、进度与详情共用的公开原因；内部异常正文不进入用户接口。
    - [recovery.py](application/tasks/recovery.py) — 应用层依赖故障的有限恢复；保留原原因，不重建执行轮、补充预算或重放未知外呼。
    - [result\_authorization.py](application/tasks/result_authorization.py) — 模型回读和公开结果读取共用的宿主操作授权；不读取当前插件启停状态。
    - [result\_cards.py](application/tasks/result_cards.py) — 投影适配器提供的类型化展示产物；模型动作不具有卡片写入权。
    - [result\_evidence.py](application/tasks/result_evidence.py) — 从已采用的插件结果页生成可复验引用和精确数值；不派发业务查询或猜测单位。
    - [runner.py](application/tasks/runner.py) — 会话应用的任务执行适配器；模型轮次、工具批次、委派和恢复由中立 runtime 执行。
    - [runtime.py](application/tasks/runtime.py) — 产品与端到端评测的唯一任务装配：真实只读能力、执行授权、轮次受理及后台生命周期。
    - [runtime\_answers.py](application/tasks/runtime_answers.py) — 统一处理回答准备、草稿、补答与最终校验。
    - [runtime\_catalog.py](application/tasks/runtime_catalog.py) — 把平台的授权目录投影为执行器可调度的操作。授权与参数校验仍由平台负责。
    - [runtime\_context.py](application/tasks/runtime_context.py) — 构造首次、委派和后续模型请求，限定工具可见的参数与引用。
    - [runtime\_evidence.py](application/tasks/runtime_evidence.py) — 从原轮问答、工具回执和实际派发合同确定可用依据。
    - [runtime\_journal.py](application/tasks/runtime_journal.py) — 把中立 runtime 快照和私有事件原子投影到应用任务存储，保留原租约及版本校验。
    - [runtime\_snapshot.py](application/tasks/runtime_snapshot.py) — 按同一合同保存、恢复并关闭任务执行快照，保留已经结算的回执。
    - [runtime\_tools.py](application/tasks/runtime_tools.py) — 执行本轮工具调用，按原轮合同核验派发与结果采用权限。
    - [runtime\_web.py](application/tasks/runtime_web.py) — 把模型原计划接入同轮审批与逐词登记，只向公网插件传递一次领取的最终词单。
    - [service.py](application/tasks/service.py) — 任务受理、查询与明确控制；HTTP 等待结束不会撤销已受理的后台目标。
    - [tool\_results.py](application/tasks/tool_results.py) — 对话工具结果的 JSON 路径定位与有界分页。
    - [tool\_unavailability.py](application/tasks/tool_unavailability.py) — 按当前轮实际调用区分可选查证与必需依赖，恢复失败预算和可用操作。
    - [tools.py](application/tasks/tools.py) — 绑定领域工具处理器，编译任务目录，并按资料模式、授权范围和资源配置投影模型可用操作。
    - [upload\_questions.py](application/tasks/upload_questions.py) — 会话任务所选上传的不可变来源身份，以及工作台字节回执的窄读取接口。
    - [user.py](application/tasks/user.py) — 工作台的任务用例；身份、资料范围和恢复动作由服务端决定。
    - [web.py](application/tasks/web.py) — 工作台联网的能力投影、受理及审批。网络调用只由任务执行端发起。
    - [web\_authorization.py](application/tasks/web_authorization.py) — 网页检索授权端口。任务持有选择和唯一派发权，插件只收到一次领取的词单。
    - [web\_delivery.py](application/tasks/web_delivery.py) — 网页查证只采用本任务已读正文。成稿、终态恢复和下载核对同一份收据。
  - **[tools/](application/tools)**
    - [\_\_init\_\_.py](application/tools/__init__.py) — 编译工具目录并定义管理输出合同，不创建或选择具体资源。
    - [\_schema\_validation.py](application/tools/_schema_validation.py) — Schema 错误位置投影及外部合同编译；外部合同计算仅在隔离 worker 中执行。
    - [\_schema\_worker.py](application/tools/_schema_worker.py) — 单次外部 Schema 校验进程；载入本地实现后关闭文件、网络和新进程能力。
    - [catalog.py](application/tools/catalog.py) — 编译领域工具定义并生成确定目录；不构造外部资源、不读取权限或持久化任务。
    - [management\_models.py](application/tools/management_models.py) — 工具维护的有版本输出合同；规格内容从领域定义投影，不保存执行对象或凭据。
    - [schema\_worker.py](application/tools/schema_worker.py) — 外部 Schema 的有界隔离计算与成功证明缓存；进程回收完成后释放共享许可。
  - [\_\_init\_\_.py](application/__init__.py) — 应用编排层包，组织会话、工具计划、RAG 上下文和任务用例。
  - [authorized\_request\_context.py](application/authorized_request_context.py) — 将服务端认证的有效权限限制在会话创建时授权的上限内。
  - [business\_audit.py](application/business_audit.py) — 记录工作台会话写操作和权限范围裁决。
  - [capabilities.py](application/capabilities.py) — 合并基座能力、工具贡献和资料查询装配状态，生成公开查询与前端展示共用的能力目录。
  - [error\_registry.py](application/error_registry.py) — 将本地应用错误映射到公开摘要、HTTP 状态及重试语义。
  - [knowledge\_access.py](application/knowledge_access.py) — 知识会话读取当前身份状态的最小端口，不负责登录或材料授权。
  - [material\_integration.py](application/material_integration.py) — 按冻结材料登记判定所需集成域是否全部准入，供资源打开及调用边界使用。
  - [readiness.py](application/readiness.py) — 聚合进程、内部 HTTP 边界、来源、材料、上游与存储检查，生成公开 `ReadinessData`。
  - [request\_governance.py](application/request_governance.py) — 定义消息频率窗口与并发租约端口，并提供按非秘密治理键计数的确定性内存实现。
  - [runtime\_resources.py](application/runtime_resources.py) — 供 FastAPI lifespan 托管启动、关闭和后台维护的中立异步端口。
  - [storage\_errors.py](application/storage_errors.py) — 持久层向应用边界传播的脱敏失败，不暴露驱动或连接类型。
- **[composition/](composition/README.md)** — Composition 运行时装配
- **[domain/](domain)**
  - [\_\_init\_\_.py](domain/__init__.py) — 领域层包，只定义稳定对象、规则和窄端口，不依赖框架或外部 adapter。
  - [clock.py](domain/clock.py) — 系统时钟的单次当地日期事实；不依赖模型、正文解析或外部日历。
  - [message\_knowledge.py](domain/message_knowledge.py) — 单条消息的资料使用方式；选择限定资料范围，不决定业务意图或授予权限。
- **[evaluation/](evaluation)**
  - [\_\_init\_\_.py](evaluation/__init__.py) — 跨域开发评测用例；复用知识领域与应用核心，不创建安装资源或在线查询入口。
  - [axes.py](evaluation/axes.py) — 按冻结的样本和评测项目逐项执行一次；标签只留在评阅侧，实际核心只收到问题和真实业务定位。
  - [calibration.py](evaluation/calibration.py) — 逐样本采集和重放检索；原查询的完整材料重授权不依赖模型回答或会话存储。
  - [conversation.py](evaluation/conversation.py) — 受理评测操作的会话适配；消息和任务生命周期全部复用正式应用用例。
  - [execution.py](evaluation/execution.py) — 一次性评测的资源与持久记录编排；内容评阅在本次模型进程退出后继续。
  - [flow.py](evaluation/flow.py) — 固定候选评测复用统一任务执行器；检索诊断与完整用户任务分别保留真实观察。
  - [identity.py](evaluation/identity.py) — 受理评测作业的任务委托；只通过原控制通道重核身份，不生成登录凭据。
  - [projection.py](evaluation/projection.py) — 投影统一任务的真实查询、引用和自然答复；内容质量由独立评阅补充。
- **[filesystem/](filesystem)**
  - [\_\_init\_\_.py](filesystem/__init__.py) — 提供应用路径边界、私密文件读取、权限、运行材料验证与原子发布。
  - [atomic\_publish.py](filesystem/atomic_publish.py) — 将已同步并收紧权限的同目录临时普通文件原子发布到不存在的目标名，绝不覆盖或跟随链接。
  - [local\_paths.py](filesystem/local_paths.py) — 按显式应用根解析本地路径并拒绝相对越界和非法路径协议对象，全程不访问文件系统。
  - [posix\_directories.py](filesystem/posix_directories.py) — 提供 Linux 目录描述符、父级名称绑定与权限复核等无副作用安全原语。
  - [private\_files.py](filesystem/private_files.py) — 读取主机私密字节或文本前拒绝链接、多硬链接、错误所有权和过宽权限，并复核文件身份。
  - [runtime\_source\_verifier.py](filesystem/runtime_source_verifier.py) — 在镜像构建期只读验证正式 distribution 与角色 `scripts` 源码闭包。
  - [runtime\_volume\_locks.py](filesystem/runtime_volume_locks.py) — 验证既有 Linux 运行卷锁文件并持有共享或排他进程租约。
  - [windows\_acl.py](filesystem/windows_acl.py) — Windows 私密文件 DACL 读取与最小权限校验。
- **[http/](http)**
  - [\_\_init\_\_.py](http/__init__.py) — 工作台 HTTP 生命周期、链路追踪和请求状态。
  - [middleware.py](http/middleware.py) — 在工作台请求最外层记录可审计的追踪、响应与断连状态。
  - [request\_limits.py](http/request_limits.py) — 按正式路由的请求体声明验证传输格式并限制 JSON 解析的内存开销。
  - [request\_state.py](http/request_state.py) — 集中保存 HTTP 适配层跨中间件共享的类型化请求状态。
- **[infrastructure/](infrastructure)**
  - **[conversation\_store/](infrastructure/conversation_store/README.md)** — 会话与任务 PostgreSQL 存储
  - **[observability/](infrastructure/observability)**
    - [\_\_init\_\_.py](infrastructure/observability/__init__.py) — 实现依赖应用端口的前端诊断观测适配器。
  - **[plugins/](infrastructure/plugins)**
    - **[mcp/](infrastructure/plugins/mcp)**
      - [\_\_init\_\_.py](infrastructure/plugins/mcp/__init__.py) — 受管只读 MCP 客户端插件的受信实现入口。
      - [configuration.py](infrastructure/plugins/mcp/configuration.py) — 把 MCP 部署准入与实例选择合为唯一运行配置，保持秘密和网络副作用在资源阶段。
      - [contracts.py](infrastructure/plugins/mcp/contracts.py) — MCP 的独立远端 Schema、模型参数与完整结果合同。
      - [credentials.py](infrastructure/plugins/mcp/credentials.py) — 把已批准的逻辑凭据槽展开一次，并在外部内容进入宿主前拒绝明文回显。
      - [profile.py](infrastructure/plugins/mcp/profile.py) — MCP 运行配置校验与受控错误；校验不读取凭据或创建连接。
      - [protocol.py](infrastructure/plugins/mcp/protocol.py) — 结合传输证据与 SDK 元数据响应，裁定失败原因并协商批准的协议版本。
      - [resources.py](infrastructure/plugins/mcp/resources.py) — 一个 MCP 资源所有者内的有界调用队列；按实例轮转分配共享容量。
      - [runtime.py](infrastructure/plugins/mcp/runtime.py) — 用官方 MCP SDK 执行受限只读工具；独立任务拥有完整网络资源生命周期。
      - [transport.py](infrastructure/plugins/mcp/transport.py) — MCP 资源代次的元数据预算与通知流观察；实际出站仍由原安全传输裁决。
    - [\_\_init\_\_.py](infrastructure/plugins/__init__.py) — 受信插件的基础设施适配实现；宿主通过中立插件合同装配。
    - [configuration.py](infrastructure/plugins/configuration.py) — 读取实例插件部署声明及受控凭证，保存生命周期回执；不写入用户使用策略。
    - [control.py](infrastructure/plugins/control.py) — 实例私有 AF\_UNIX 插件管理协议；只接受类型明确的非敏感策略，不允许修改部署绑定。
    - [policies.py](infrastructure/plugins/policies.py) — 实例插件非敏感策略的 PostgreSQL 修订存储，部署配置仍由宿主独立管理。
    - [transitions.py](infrastructure/plugins/transitions.py) — 停服维护窗口中的 MCP 登记；中断只允许按原操作显式恢复。
  - **[postgres/](infrastructure/postgres)**
    - [\_\_init\_\_.py](infrastructure/postgres/__init__.py) — 应用持久层的唯一 PostgreSQL 连接入口，禁止消费者直接访问驱动连接。
    - [capacity.py](infrastructure/postgres/capacity.py) — 合并数据库实际大小与可信主机采样，为容量准入和就绪检查提供裁决快照。
    - [catalog.py](infrastructure/postgres/catalog.py) — 从实际 PostgreSQL catalog 核对结构，防止只修改表而保留旧版本标记。
    - [connection.py](infrastructure/postgres/connection.py) — 以受限异步池执行原生 PostgreSQL 事务；此模块独占应用侧驱动依赖。
    - [contracts.py](infrastructure/postgres/contracts.py) — 声明应用 PostgreSQL 的固定预算、实例绑定和脱敏故障类型。
    - [credentials.py](infrastructure/postgres/credentials.py) — 从固定私密文件加载应用数据库配置，不读取 libpq 环境变量或隐式服务。
    - [descriptions.json](infrastructure/postgres/descriptions.json) — 维护所属数据库对象的中文语义与实现引用，供原生元数据发布、离线查询和参考文档共同消费。
    - [descriptions.py](infrastructure/postgres/descriptions.py) — 应用 PostgreSQL 说明的目录读取与原生发布；安装和显式同步共用同一事务核心。
    - [migration.py](infrastructure/postgres/migration.py) — 使用专用迁移身份原子安装应用 Schema；运行账号没有此入口的权限。
    - [schema.py](infrastructure/postgres/schema.py) — 应用数据库的实例身份、Schema 版本和主机容量采样真源。
    - [values.py](infrastructure/postgres/values.py) — 严格读取 PostgreSQL 返回值，拒绝用 `str` 或 `int` 强转掩盖 BLOB、布尔和错误亲和类型。
  - **[storage/](infrastructure/storage/README.md)** — PostgreSQL 存储治理与恢复
  - **[task\_store/](infrastructure/task_store)**
    - [\_\_init\_\_.py](infrastructure/task_store/__init__.py) — 任务原生异步 PostgreSQL 仓储；复用会话数据库，不拥有模型或权限裁决。
    - [answer\_stream.py](infrastructure/task_store/answer_stream.py) — 轮次正文流的 PostgreSQL 原语；写入复用任务短事务，执行草稿由调用者核 claim 与租约。
    - [history\_reads.py](infrastructure/task_store/history_reads.py) — 任务轮次与步骤的有界 SQL 投影；读取前由仓储核验账户归属与会话可见性。
    - [knowledge\_maintenance.py](infrastructure/task_store/knowledge_maintenance.py) — 在线清理受资料撤权边界影响的任务、历史与步骤；原 claim 随任务修订失效。
    - [knowledge\_revocations.py](infrastructure/task_store/knowledge_revocations.py) — 按资料范围保存撤权修订，并在任务写事务内阻止旧来源正文重新进入会话库。
    - [lifecycle.py](infrastructure/task_store/lifecycle.py) — 在调用方事务中取消会话任务，并按保留期清理无会话关联的任务。
    - [plugin\_sources.py](infrastructure/task_store/plugin_sources.py) — 插件来源原轮绑定和跨任务回读的存储复核；不读取当前插件状态或授予工具权限。
    - [query\_indexes.py](infrastructure/task_store/query_indexes.py) — 任务目录的 PostgreSQL 排序表达式与查询索引。
    - [rows.py](infrastructure/task_store/rows.py) — 任务行与应用 DTO 的规范 JSON 转换；索引列必须与原快照一致。
    - [store.py](infrastructure/task_store/store.py) — 同一会话库内的任务事务；外呼登记、结果与状态在一个短事务内采用。
    - [validation.py](infrastructure/task_store/validation.py) — 任务、执行轮、步骤和用户操作回执的持久一致性校验；损坏事实失败关闭，不改写、补齐或重新派发。
    - [web.py](infrastructure/task_store/web.py) — 网页授权与逐词派发账本。所有写操作均在原任务锁内，不在数据库事务中访问网络。
  - **[tools/](infrastructure/tools)**
    - [\_\_init\_\_.py](infrastructure/tools/__init__.py) — 发布工具实例诊断快照并核验本机进程身份。
    - [instance\_snapshot.py](infrastructure/tools/instance_snapshot.py) — 尽力发布工具实例样本并核验进程创建身份；不进入工具调用、授权或恢复热路径。
  - [\_\_init\_\_.py](infrastructure/__init__.py) — 会话、存储、观测、恢复与工具适配器的实现层命名空间。
  - [agent\_directory.py](infrastructure/agent_directory.py) — 在会话库内管理不可变智能体版本、独立偏好和会话选择。所有写入使用短事务。
  - [agent\_directory\_ddl.py](infrastructure/agent_directory_ddl.py) — 工作台智能体目录、版本、授权与初始角色的首装结构，运行时不执行 DDL。
  - [app\_core\_ddl.py](infrastructure/app_core_ddl.py) — 会话和任务共同拥有的 PostgreSQL 静态结构；只由迁移角色安装。
  - [app\_schema.py](infrastructure/app_schema.py) — 会话与任务共同使用的 PostgreSQL 版本合同；运行时只核验，不创建或迁移结构。
  - [async\_io.py](infrastructure/async_io.py) — 为同步 I/O 提供有界线程执行、取消后的收尾和资源释放。
  - [attachment\_claims.py](infrastructure/attachment_claims.py) — 会话附件的可见范围与事务内认领。调用方负责把消息、任务和认领一起提交。
  - [collaboration\_ddl.py](infrastructure/collaboration_ddl.py) — 协作图随所属会话清理。分支受理回执和任务、消息写在同一事务内。
  - [collaboration\_store.py](infrastructure/collaboration_store.py) — 协作组短租约与不可变受理回执。轮询不持有数据库连接，过期领取不能再提交。
  - [erasure\_obligations.py](infrastructure/erasure_obligations.py) — 在线逻辑擦除的持久义务；物理证明只能由独立维护身份推进。
  - [json\_files.py](infrastructure/json_files.py) — 从稳定普通文件描述符有界读取 UTF-8 JSON；语法与数值规则由中立严格解析器拥有。
  - [knowledge\_clock.py](infrastructure/knowledge_clock.py) — 隔离 Linux 知识运行时的同源 UTC 与 CLOCK\_BOOTTIME 采样；不提供可暂停的时钟替代。
  - [knowledge\_dates.py](infrastructure/knowledge_dates.py) — 从已核离线 tzdata wheel 读取固定 TZif；公开业务日期不查询宿主时区数据库。
  - [memory\_store\_adapters.py](infrastructure/memory_store_adapters.py) — 将内存会话和请求治理后端的完整操作交由执行器运行，提供异步存储端口。
  - [model\_configuration.py](infrastructure/model_configuration.py) — 在实例 app\_core 内追加配置修订；复用现有数据库池与事务边界。
  - [model\_deployment.py](infrastructure/model_deployment.py) — 冻结模型的提供方设置与凭据文件路径，供部署登记和运行计划共用。
  - [model\_registration.py](infrastructure/model_registration.py) — 从应用设置编译登记模型，供安装、运行和配置诊断共用。
  - [planning\_ddl.py](infrastructure/planning_ddl.py) — 自动规划请求与模型派发台账。只落盘规范请求摘要及已验证计划，不保存原模型回复。
  - [planning\_store.py](infrastructure/planning_store.py) — 规划受理、调用和回执共用现有会话库。执行中不持有事务，失联结果不能重复派发。
  - [runtime\_maintenance.py](infrastructure/runtime_maintenance.py) — 调度组合根注册的固定维护能力，复用启动、周期运行和关闭收口语义。
  - [task\_locks.py](infrastructure/task_locks.py) — 会话与任务共享的 PostgreSQL 业务锁及确定的加锁顺序。
  - [task\_metadata\_sql.py](infrastructure/task_metadata_sql.py) — 任务归属的固定 PostgreSQL 表达式，消息读取、前台互斥、清理和索引使用相同路径。
  - [upstream\_readiness.py](infrastructure/upstream_readiness.py) — 对材料已准入的固定 TCP/TLS 目标执行 DNS 与网络边界探测，并只输出脱敏 readiness 原因码。
- **[observability/](observability)**
  - [\_\_init\_\_.py](observability/__init__.py) — 提供不含正文的运行诊断、HTTP 生命周期、Trace/Span 与观测管线健康计数，不采集业务指标或成本。
  - [access.py](observability/access.py) — 把 HTTP 生命周期事实写入统一诊断链。
  - [diagnostics.py](observability/diagnostics.py) — 把公共诊断合同可靠写入应用 stdout。
  - [events.py](observability/events.py) — 集中写入只含 trace、span、状态、可选耗时和闭集安全维度的结构化运行事件。
  - [health.py](observability/health.py) — 累计观测管线自身的有界故障，并提供不经过 logger 的只读健康快照。
  - [logger.py](observability/logger.py) — 提供统一结构化 logger 与凭据脱敏 formatter。
  - [output.py](observability/output.py) — 按进程顺序写出已脱敏的日志行，限制排队条数、字节和停机等待。
  - [readiness.py](observability/readiness.py) — 把进程观测健康适配为非阻断 readiness 组件，不让应用聚合层读取具体日志状态。
  - [tracing.py](observability/tracing.py) — 生成本地追踪引用，并通过任务上下文传播当前 HTTP 与非 HTTP `span_id`。
- **[policies/](policies)**
  - [\_\_init\_\_.py](policies/__init__.py) — 保存随正式 distribution 交付并由组合根只读加载的应用策略资源。
  - [assistant\_output.py](policies/assistant_output.py) — 公开正文安全策略；全文与增量检测共享规则，保持原文及字段职责。
  - [markdown\_output.py](policies/markdown_output.py) — 提取 Markdown 实际文字与公开链接属性；原生 HTML 保留字面值。
  - [material\_readiness.py](policies/material_readiness.py) — 从正式包资源严格加载材料策略，并返回冻结的 `MaterialReadinessRegistry`。
  - [material\_readiness\_policy.json](policies/material_readiness_policy.json) — 声明已登记材料域是否允许真实集成及其阻断原因，供资源打开、调用和 readiness 判定消费。
  - [task\_output.py](policies/task_output.py) — 任务答案与补答问题的公开文本边界；执行采纳和当前、历史读取共用。
- **[schemas/](schemas)**
  - [\_\_init\_\_.py](schemas/__init__.py) — 组织 HTTP 响应、可信上下文、内部事件、传输对象和 Tool 数据的严格 Pydantic Schema。
  - [agents.py](schemas/agents.py) — 工作台智能体的版本合同。使用者只接收可展示的摘要，管理者才读取配置正文。
  - [assistant\_output.py](schemas/assistant_output.py) — 固定状态等受限字段的环境引用校验，正文安全由应用策略统一拥有。
  - [attachments.py](schemas/attachments.py) — 会话私有附件的公开合同；上传声明、内容和任务选择分别提交。
  - [capabilities.py](schemas/capabilities.py) — 定义能力目录公开项、限制说明和展示卡片 Schema，并约束公开文本不得泄露运行配置或内部目标。
  - [citations.py](schemas/citations.py) — 公开来源引用只投影冻结字段，任务内部阅读要求不进入 HTTP 合同。
  - [collaboration.py](schemas/collaboration.py) — 协作图的工作台合同。输入只能引用已有智能体与任务轮次，不能提供结果正文或执行身份。
  - [collaboration\_message.py](schemas/collaboration_message.py) — 仅供可信调度器向已有消息入口发起工作，未注册成 HTTP 请求类型。
  - [common.py](schemas/common.py) — 提供拒绝额外字段的公共 Schema 基类、线缆安全引用、公开文本校验、公开错误字段分类与 UTC 时间规范化。
  - [context.py](schemas/context.py) — 计算稳定会话归属并校验可信主体、组织和权限结构。
  - [conversation.py](schemas/conversation.py) — 定义会话数据、消息交互请求与前端展示结构，校验公开输出边界。
  - [conversation\_recycle.py](schemas/conversation_recycle.py) — 工作台聊天回收目录及状态操作的公开返回值，不包含消息或答案正文。
  - [feedback.py](schemas/feedback.py) — 用户可复制的精确反馈引用；不包含正文，也不赋予正文或日志读取权限。
  - [health.py](schemas/health.py) — 定义 liveness 和 readiness 的脱敏响应，只允许服务身份、稳定检查引用、状态与原因码。
  - [identity.py](schemas/identity.py) — 本地执行授权和会话附件共用的严格类型。
  - [limits.py](schemas/limits.py) — 定义用户消息、会话分页和消息频率上限，按任务答案合同限制公开回答的展示长度。
  - [material\_readiness.py](schemas/material_readiness.py) — 定义启动期冻结的真实集成材料准入与阻断原因，校验已登记材料域唯一。
  - [mcp\_configuration.py](schemas/mcp_configuration.py) — MCP 实例策略与部署准入的非秘密合同；解析不读取凭据或访问网络。
  - [mcp\_instances.py](schemas/mcp_instances.py) — 工作台登记、导入和手动试调的线缆合同，项目文件只保存策略与宿主档案引用。
  - [message\_knowledge.py](schemas/message_knowledge.py) — 正式客户端和工作台共用的消息资料选择，不接收组织、受众或授权事实。
  - [message\_mcp.py](schemas/message_mcp.py) — 逐消息选择 MCP 服务；选择只缩小工具范围，不携带或授予权限。
  - [model\_catalog.py](schemas/model_catalog.py) — 从审核后的服务、用途和物理容量生成工作台与运维命令共用的只读目录。
  - [model\_configuration.py](schemas/model_configuration.py) — 模型策略管理与档位选择的公开数据结构；不保存服务地址或凭据。
  - [planning.py](schemas/planning.py) — 自动规划只接受用户授予的候选身份和输入。模型输出没有权限字段、工具或模型配置。
  - [plugin\_configuration.py](schemas/plugin_configuration.py) — 实例插件的非秘密策略与修订；MCP 连接选择受独立部署准入约束。
  - [plugin\_directory.py](schemas/plugin_directory.py) — 用户插件目录的安全展示合同；分类、调用方式、运行状态和管理能力分别表达。
  - [response.py](schemas/response.py) — 定义工作台会话和任务接口的 HTTP JSON 成功与错误响应结构。
  - [task\_stream.py](schemas/task_stream.py) — 任务轮次正文流的唯一公开事件合同；正文草稿与安全进度保持独立。
  - [tasks.py](schemas/tasks.py) — 统一任务的受理、轮次状态、补件问题和已核验结果。
  - [time\_calibration.py](schemas/time_calibration.py) — 时间校准的实例配置与执行轮快照。
  - [web.py](schemas/web.py) — 工作台任务的网页检索选择、审批和状态投影。
  - [window.py](schemas/window.py) — 定义会话创建时可选择的授权子集和知识受众。
  - [workbench.py](schemas/workbench.py) — 工作台安装时共用的访问来源与图像资源限制。
- **[settings/](settings/README.md)** — Settings 运行配置
- [\_\_init\_\_.py](__init__.py) — 标识 AI 后端分层包；正式运行端口与生命周期资源由 `app.composition` 集中装配。
- [answer\_stream\_transport.py](answer_stream_transport.py) — 工作台有界正文 SSE 传输，由调用方注入身份及错误映射。
- [attachment\_transport.py](attachment_transport.py) — 会话附件的共同 HTTP 适配；部署入口提供各自的认证上下文与路由前缀。
- [main.py](main.py) — 为平台 HTTP 服务按依赖顺序启动资源，结束或启动失败时逆序释放。
- [output\_transport.py](output_transport.py) — 将交付文件编码为带下载文件名和缓存策略的 HTTP 响应。
- [request\_contracts.py](request_contracts.py) — 工作台 HTTP 查询、路由引用校验和公开请求错误。
- [runtime\_lifecycle.py](runtime_lifecycle.py) — 以统一硬 deadline 启停异步资源，隔离迟到启动结果，并串行化关闭与失败补偿。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
