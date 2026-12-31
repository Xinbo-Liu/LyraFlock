# Conversation 会话应用流程

本模块负责创建、查询和结束会话，接收用户消息，并以原子方式提交完成记录。API 先验证用户身份，再把身份信息和消息传入本模块。
模块把用户目标交给统一的任务执行核心，并在会话中记录请求回执，以及指向具体任务和轮次的引用。
任务拥有答案、来源和业务卡片；本目录拥有公开消息投影、历史与回放，在交付前重新核任务来源权限。
本目录不解析 HTTP Header、不执行 SQL，
也不创建模型或工具客户端。

**先判断用户想做什么**　发送新消息时，要确定当前使用的智能体。回答追问时，要找到等待回复的任务和轮次。网络重传时，请沿用原请求标识。切换智能体后，哪些任务会继续使用旧版本，请参阅[版本选择](../../../../docs/module_design/agent_management.md#一次切换怎样影响任务)。

查询区分安全导航与受保护的消息预览。导航标题只来自 owner 本人的首问，不采用可能包含资料内容的历史派生标题；
消息预览和历史正文仍在交付前实时核验来源。任务投影授权只读取原轮身份和当前安全元数据，
不加载它不使用的答案、问题或私有运行状态。

消费者按职责直接依赖实际定义：DTO 与存储端口来自 [`contracts.py`](contracts.py)，
会话用例来自 [`service.py`](service.py)，错误来自 [`errors.py`](errors.py)，引用工厂来自
[`commands.py`](commands.py)。消息执行组件依赖这些窄合同，不经重导出入口加载上层服务。

## 同一会话中的用户约定

可以先约定“南区预算的计量单位定为万元”，再说明“更正，南区预算的计量单位改为元”。
以后问“南区预算的计量单位是什么”时，助手按最近一次有效设定回答。撤销后，须重新设定才有当前值。
询问变更过程时，助手按原消息的提交顺序说明能找到的版本。

新任务最多保留 12 项近期历史。近期窗口已满或问题指明字段时，系统另按共有文字选取最多六条相关用户原话。
项目代号与汉字可以连写，如“Alpha现金回购策略”可用“现金回购策略”回读。
带字母和数字的标识也可作为候选线索。陈述后接追问时，回读保留整条原话，由智能体结合上下文判断是否构成约定。
问题指明范围和字段时，系统也按用户原话取回字段最近一次设定、更正或撤销的消息。现场测量的温度单位与采样周期、
项目的报告期间与金额单位均可分别回读。询问变更过程时，同一字段最初和最近的原话均按提交顺序进入任务上下文。
每个字段保留原消息的出处，任务目标与补答可以逐项更正。
带附件的消息和补答沿原任务读取。取回约定时，会话必须仍可见，关联任务须通过当前选件和权限核验。
会话提供用户曾经给出的口径。业务核查所需的事实仍由实际选用的证据支持。

PostgreSQL 首次回读时按消息提交序号登记历史用户消息，每个事务最多处理 128 条。
后续回读从上次序号继续。游标版本失效时，首次回读按当前会话重建索引。
索引保存词项摘要、正文摘要、消息引用及提交序号，回答所用文字从当前可见的原消息读取。
会话软删除后停止回读，恢复时重新核权，永久清理时随会话删除索引。

## 输入、输出与调用关系

- API 路由把 `TrustedContext`、分页参数和消息执行配置交给 `ConversationService`。
- 组合根注入异步会话 Store、请求治理、当前知识身份与范围读取、`TaskService`、
  `TaskKnowledgeAuthorization` 和脱敏引用工厂；会话服务不持有模型或 Tool 协调器。
- 查询输出会话摘要与消息页；命令处理创建、软删除、恢复与永久删除。消息提交持久受理后立即返回 JSON，
  历史按当前授权投影原轮真实回答、进度或补充问题。`display.cards` 保存
  `task_ref` 与 `task_round_number`，供[工作台 HTTP 接口](../../../business_workbench/application.py)读取。
- 正式会话 Store 位于 `app.infrastructure.conversation_store`，任务 Store 位于
  `app.infrastructure.task_store`。任务和会话在应用 PostgreSQL 中按账号分区关联。
  `memory_store.py` 仅提供可显式注入的会话存储替身，不实现另一套模型执行器。

## 一条消息如何完成

1. `message_execution.py` 在入口固定消息受理截止，核验会话可见性和已完成回执，再取得限流与请求租约。
   消息请求与已受理的后台任务各自维护所属生命周期；前台断连与任务恢复的约束见[消息执行与失败恢复：超时、取消及资源释放](../../../../docs/governance/message_execution_recovery.md#超时取消及资源释放)。
2. `message_use_case.py` 拥有持久化幂等状态机：校验当前授权空间可见性，裁决预占、等待、接管或
   复用既有结果，取得执行权后调用主流程。
3. `context_flow.py` 只读取得 owner 限定短窗，应用会话 Scope 上限形成受理上下文，
   以同一短窗确定本次选件或近期候选。有附件但未显式选库时关闭文件库检索。
   `task_context.py` 按顺序取得同一归属下的附件目录，分别保存文件版本和候选范围。
   组装新任务的历史时，已确认的附件集合为空。依赖附件正文的历史回答不能仅凭目录带入新任务。
   首次请求读取时，由[附件确认](../tasks/attachment_access.py)绑定用户选择、任务、模型与文件版本。
   用户的选择只在接下来的一轮执行中有效。实际读取时，系统仍要检查会话归属、附件状态和内容摘要。
   `knowledge_selection.py` 解析明确空间、文件缩小或无附件时的默认范围；补答沿用原知识选择，补件按请求核验并采用。上传提问保持原上传范围。
   默认只选择当前组织或公共中的单一空间；已有受众、显式空间及故障不能被替换成另一范围。它不生成会话事实或资料观察，
   也不推断问题类型或预先终结语义。
4. `task_flow.py` 通过 `TaskConversationInteraction` 提交新任务或补答；任务存储在同一 PostgreSQL 受理事务内
   写入用户消息并绑定任务、轮次和回执，然后立即返回受理结果。
   该流程通过 `TaskService.history_entry` 按本轮选件过滤原来源绑定，再核当前来源权限，
   读取授权边界稳定的真实回答或补充问题；来源或轮次边界变化时重新执行整个核验窗口。
   首次提交由原任务的请求键定位，补答由受理回执定位。用户原话与相应回答共同核验原轮次，资料失权或结果不可用时一同退出模型短窗。
   独立用户陈述保留原话。模型以最后一条用户消息为当前任务。
   消息卡只代表其固定轮次；独立任务和继续后未投影到消息的新轮结论经同一授权读取补入。
   历史按任务与轮次去重，新轮结论按同次正文快照的更新时间排序，不改写原消息。
5. `app.application.tasks` 拥有任务受理、业务授权、来源核验及会话结果投影。
   `TaskRunner` 注入端口到 `agent_runtime.engine.RuntimeEngine`；runtime 使用中立 `ModelRequest` 和
   `ModelTurn` 执行原生 assistant/tool 多轮对话、独立委派及恢复。
   `ApplicationRuntimeJournal` 在派发前通过 `PostgresTaskStore` 保存完整轮次和全部调用，
   每次调用另记状态及结果。外呼不占用 PostgreSQL 写事务。
6. `finalization.py` 原子提交受理消息、诊断 trace 和幂等响应；提交及冻结计划恢复均在发布前重新授权。
   正文草稿由任务轮次流交付，正式正文保存在原轮任务结果。若本轮等待补件，会话同时显示已核报告、
   必要披露和补件问题。合计超过消息长度上限时，会话保留问题，完整报告和引用可从同轮任务卡读取。
   `task_projection.py` 校验原任务 owner、会话归属、轮次来源和撤销状态，历史、摘要、回放与回执交付均复用此边界。
   原计划恢复的阶段判定、回执丢失后的接续条件、禁止接管情形和预算约束由[消息执行与失败恢复：按实际阶段恢复](../../../../docs/governance/message_execution_recovery.md#按实际阶段恢复)维护；本节只说明应用用例及公开投影的所有者，不重复状态机规则。

权限撤销后，历史与任务正文流停止交付，列表保留安全元数据并隐藏失去授权的摘要。
资料永久删除在同一维护事务中擦除任务、正文草稿、消息、完成回执和冻结计划中的派生正文；原用户文本和稳定引用保留。
目录观察在同一知识只读快照中取得候选、当前策略、完整材料身份、访问修订及实际采用的知识版本，任务保存这些内部依赖。
材料权限变更只擦除实际依赖该材料的目录任务；已确认没有材料的目录不受具体材料操作影响。
尚未取得完整材料身份的持久依赖仍按同空间保守撤销，不把缺失身份解释为空集合。
删除知识版本只影响实际采用该版本的目录依赖；材料身份已知且未采用知识版本的目录不依赖其他版本。
来源或材料的访问变更按原范围匹配目录、证据和原文依赖：访问修订早于生效修订时撤销，达到或晚于时保留。
目录依赖尚未取得访问修订时按原范围保守匹配。空间、来源链、来源版本和知识版本的永久删除不因后续访问修订而豁免。

创建、查询和软删除由 `commands.py`、`queries.py` 处理；`recycle.py` 为工作台回收目录、恢复及永久删除
绑定当前身份、时间和审计，存储端口在事务内复核状态与期限。`session_facts.py` 只维护提交所需的会话事实。
指定知识受众的创建请求先收窄授权范围，再由知识查询端口解析对应的唯一可用空间；解析失败时不写入会话或成功审计。
空间解析不要求已有活动知识版本，也不访问资料、索引或模型。普通聊天创建不调用知识服务；
消息阶段仍按当次选件解析空间并重新授权，不把创建时的映射结果当作后续读取许可。
软删除在 PostgreSQL 同一事务中取消未结束任务，随后通知任务服务停止本机执行；迟到结果不能越过已取消状态提交。
恢复不重启任务，也不授予历史正文的读取权；记录清理和任务保留规则见[会话存储](../../infrastructure/conversation_store/README.md#聊天回收与清理)。
补答与继续的原轮次、身份和范围约束由[消息交接与任务执行](../../../../docs/governance/message_execution_recovery.md#消息交接与任务执行)维护。

正式 HTTP 与工作台均消费任务应用用例，不自行装配执行者或存储。结果读取逐次核验当前 owner、
资料绑定和权利条件；会话引用接口从对应任务结果投影原 `SourceCitation`，不重新编号或伪造位置。
正文、原引用与未处理限制由任务结果统一提供，完成状态不证明已读取全文或理解图片。
附件范围采用实际交付的页、部件与材料字符窗口；续读后按同一原件版本核对连续覆盖，图像识别另记完成事实。
具体范围合并与失败披露见[原观察、模型视图与证据回读](../../../../docs/governance/message_execution_recovery.md#原观察模型视图与证据回读)。
详细职责见[查询、回答与任务合同](../../../../docs/knowledge_base/contract/specifications/query_and_answers.md)。

## 访问拒绝与提交失败

- 对象不存在与跨授权空间访问使用同一不可见错误，应用层不得先按全局 ID 查询后比较 owner。
- 模型、知识查询、工具和网络调用均在 PostgreSQL 写事务外执行。提交结果须仍持有幂等执行权，失去执行权即停止提交。
- 超时、心跳失败、容量不足、公开校验或最终提交异常按原耐久阶段处理：未派发失败可结清，
  外呼结果未知或冻结计划待采用时保留原义务并核对原记录，不能用空回答掩盖或默认重发。
- HTTP 状态由传输层定义，持久结构由 PostgreSQL 存储层维护。工具目录、provider 配置、MCP 协议 和 Secret 来源见各自的工具、适配与配置模块。

会话持久 JSON 格式由 [`durable_json.py`](durable_json.py) 维护，包含消息展示和会话完成计划。
任务模块定义日志、来源关联和结果格式。存储适配器检查字段结构并处理存储异常。
各项提交操作负责检查数据是否按规定编码，以及编码后的内容是否与业务记录一致。

## 修改影响与验证

修改消息顺序、幂等、租约、事实或 finalizer 会影响消息 API、任务轮次关联、会话 Store 事务和恢复
语义。按修改的真实消费者选择验证，例如：

```powershell
uv run python -B -m pytest -q tests/integration/tasks/test_conversation_tasks.py
uv run python -B -m pytest -q tests/unit/conversation/test_api_idempotency.py
uv run python -B -m mypy src/app/application/conversation
```

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [\_\_init\_\_.py](__init__.py) — 会话命令、查询、消息执行、事实与回答治理的应用能力包。
- [agreements.py](agreements.py) — 同一会话内用户明确约定的历史回读。消息原文及提交顺序是唯一的版本依据。
- [attachments.py](attachments.py) — 会话附件的传输及访问用例。上传内容在短事务采用前完成限长、摘要与格式核对。
- [commands.py](commands.py) — 校验知识范围后通过 owner 限定端口创建或软删除会话，并生成所需的脱敏引用。
- [context\_flow.py](context_flow.py) — 只读准备会话短窗、可信身份上限和资料选件；消息写入由任务受理事务拥有。
- [contracts.py](contracts.py) — 定义 owner 限定的会话持久化 DTO、分页结果、同步内存契约和应用异步窄端口。
- [durable\_json.py](durable_json.py) — 会话持久载荷的 version、kind、payload 字段及 JSON 编解码格式。
- [errors.py](errors.py) — 从统一错误注册表构造可跨 API、应用与存储传播的脱敏会话错误，不携带主体或底层异常。
- [finalization.py](finalization.py) — 会话创建摘要、任务受理回执与消息终态的事务提交器。
- [flow\_state.py](flow_state.py) — 定义消息上下文准备、任务交接与会话最终提交之间传递的不可变内部状态。
- [idempotency.py](idempotency.py) — 定义消息受理、原外呼登记、最终计划及幂等身份，纯计算预占、重放、等待和冲突。
- [knowledge\_dependencies.py](knowledge_dependencies.py) — 回答实际消费的来源依赖及本次授权；不保存正文、不复制资料或缓存允许结论。
- [knowledge\_external\_inventory.py](knowledge_external_inventory.py) — 应用维护消费的宿主运行实例与外部日志观察；仅形状验证，不赋予停止容器或读取文件的权限。
- [knowledge\_log\_inventory.py](knowledge_log_inventory.py) — 应用进程独立核每一条宿主原始日志，只接受当前登记的元数据与安全异常。
- [knowledge\_maintenance.py](knowledge_maintenance.py) — 应用 PostgreSQL 撤权维护的对象绑定与范围匹配；不接收路径、消息正文或授权开关。
- [knowledge\_runtime.py](knowledge_runtime.py) — 知识会话共用的显式运行依赖；不保存授权结论、连接配置或阶段完成状态。
- [knowledge\_selection.py](knowledge_selection.py) — 会话创建、消息与独立任务的知识范围解析；显式范围必须存在，普通聊天创建不读取空间。
- [limits.py](limits.py) — 集中声明并校验会话分页、消息执行、幂等租约、消息预留和保留时间等应用层限制。
- [memory\_store.py](memory_store.py) — 为合同测试和显式内存运行实现 owner 限定的会话、消息、事实与幂等状态。
- [message\_actor.py](message_actor.py) — 消息持久化只消费来源明确的 owner、幂等分区和 Scope，不制造认证会话。
- [message\_execution.py](message_execution.py) — 编排消息受理的可见性、完成态复读、限流、请求租约、心跳和回执提交截止。
- [message\_finalization.py](message_finalization.py) — 消息提交计划的规范字节与原身份校验，恢复复用原消息、回执与会话事实。
- [message\_options.py](message_options.py) — 会话用例解析后的本次资料范围；不参与入站身份核验或幂等请求身份。
- [message\_use\_case.py](message_use_case.py) — 消息 owner 可见性、幂等预占/接管、续权与失败转换用例。
- [queries.py](queries.py) — 会话 owner 查询用例、公开投影、稳定排序和历史摘要规则。
- [recycle.py](recycle.py) — 工作台聊天回收用例：绑定当前身份、单次时钟及审计，存储负责事务内复核。
- [recycle\_contracts.py](recycle_contracts.py) — 聊天回收的当前时间裁决及完整事务端口。
- [service.py](service.py) — 会话应用入口，组合命令、查询、消息执行与任务投影，并绑定当前请求身份。
- [session\_facts.py](session_facts.py) — 定义仅在同一会话内复用的结构化事实记录，不把它们提升为权威知识、全局事实或长期审计数据。
- [task\_context.py](task_context.py) — 聊天与独立任务共用的会话上下文准备；历史结论必须按新范围重新授权。
- [task\_flow.py](task_flow.py) — 会话交互受理与轮次展示；模型执行、补答和恢复共用唯一任务核心。
- [task\_interaction.py](task_interaction.py) — 会话提交到任务轮次的共用持久受理用例；调用方只提供已验证的身份及资料选择。
- [task\_projection.py](task_projection.py) — 公开消息、历史和重放共同使用任务原轮次的当前来源授权。
- [titles.py](titles.py) — 将首条用户消息整理为二十字符短标题；标题与首问在同一事务中保存。
- [use\_case\_ports.py](use_case_ports.py) — 工作台会话的应用用例合同，不依赖 HTTP 适配器。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
