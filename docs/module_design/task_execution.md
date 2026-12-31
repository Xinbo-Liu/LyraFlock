<a id="m04-任务执行补答与恢复"></a>

# M04 任务执行、回答追问与中断恢复

用任务标识找到当前状态，再查看每一轮的步骤记录，就能了解模型和工具的调用过程，以及任务为何暂停。需要补充信息时，请在原任务中回复。对于协作任务，还要检查前面各步的结果和依赖这些结果的后续步骤。

[模块导航](../README.md#核心模块) · [受理时序](../architecture/execution_flow.md#同步受理与异步执行) · [任务表](../database_design/tasks.md) · [恢复规则](../governance/message_execution_recovery.md)

## 先选要看的对象

- `TaskRun` 是当前控制状态。`task_ref` 定位一项任务，`revision` 是控制请求的比较条件。`TaskOwner` 约束可见范围，不能由前端自报。
- `ExecutionRound` 记录一轮执行的标识、预算、截止时间和上下文。自动恢复会接着原来的一轮执行。系统接收用户的回复或继续执行的请求后，可以开始下一轮。`round_number` 用于区分各轮的结果。
- `TaskStep` 保存一次模型、工具或其他受追踪动作的事实。`step_ref` 与序号解决定位和顺序，调用引用识别实际派发。一个步骤可以有多条派发记录。网页只收到受限的进度、卡片或结果。
- `TaskInputReceipt` 与 `TaskContinuationReceipt` 解决“重传时是否已生成新轮”的问题。类型和互斥条件见[领域模型](../../src/app/application/tasks/models.py)。

## 状态机

```mermaid
stateDiagram-v2
    [*] --> queued: 受理提交
    queued --> running: 核权和领取
    queued --> waiting_input: 普通任务前台待核或超期
    queued --> failed: 上传交接失败
    running --> queued: 租约过期且仍有轮次预算
    running --> waiting_input: 提问、证据缺口或中断
    waiting_input --> queued: 补答或已受理的续办
    running --> completed: 核权、核验并保存结果
    running --> failed: 无法继续的执行错误
    queued --> cancelled: 取消或被替代
    running --> cancelled: 取消先提交
    waiting_input --> cancelled: 结束任务
    completed --> revoked: 结果被撤权
    running --> revoked: 执行权限被撤销
```

状态机列出主要可达路径，详细条件见[仓储控制](../../src/app/infrastructure/task_store/store.py)。`completed`、`cancelled`、`revoked` 和 `failed` 停止普通调度。已完成并不保证结果永远可读。组内分支另有[协作状态](collaboration.md#分支状态与人工介入)，部分运行阻塞会转为分支失败交给组处理，不能将所有失败都当成追问。

## 从受理到交付

1. [TaskService.submit](../../src/app/application/tasks/service.py)按原主体和请求键寻找旧提交。摘要必须一致。新提交校验 MCP 选择与资料授权、准备首轮，交由 `admit` 检查选择、容量、消息和任务的一致性。返回的是可追踪的任务身份。
2. `_schedule` 管理本进程中的执行者。`_execute` 先处理恢复及等待上传的交接。启动期与运行期都可发现有资格恢复的候选。进程内去重减少重复调度，跨进程排他依靠数据库领取条件。
3. [TaskRunner.run](../../src/app/application/tasks/runner.py)读取当前元数据与来源绑定，按当前主体和原上限复核。再按修订领取，心跳延续执行权。`claim_ref`、租约和原轮截止同时限制提交资格。任务的心跳与[消息请求心跳](conversation.md)相互独立。
4. [执行核心](../../src/agent_runtime/engine.py)推进模型轮次、工具和委派。[运行记录](../../src/app/application/tasks/runtime_journal.py)在日志锁内把调度事件投影为业务步骤，与[执行快照](../../src/app/application/tasks/runtime_snapshot.py)在同一事务中保存。恢复时校验完整字段和回答声明，终止时只关闭仍在运行的成员。要求记录的派发在请求越过边界前登记，回执和模型用量分别核对调用身份。
5. 执行器完成前复核业务授权和工具结论。[回答校验](../../src/app/application/tasks/answer_validation.py)检查交付声明与原文、计算及工具依据。流式文字可能被撤回，最终卡片与输出应从受权的结果接口取得。
6. 客户端通过 `/tasks/{task_ref}`、`/progress`、`/rounds` 等入口恢复页面。历史结果、源文档、工具回执和下载各自使用授权读取路径。参见[工作台任务路由](../../src/business_workbench/tasks.py)。

### 原轮事实和当前权限

[受理入口](../../src/app/application/conversation/task_context.py)记录原会话、用户消息和[资料选择](../../src/app/application/tasks/materials.py)。排查时分别核对用户指定的资料、工具实际读取的内容和当前用户仍可访问的范围。历史选择不能代替当前权限。

- **知识检索**　独立任务可以没有会话或用户消息标识。若要调用 `knowledge.search`，两个标识都必须齐全且格式有效。缺少关联时应检查[检索请求的来源](knowledge.md#查询如何取得证据)，不要用任务号或步骤号补齐。
- **附件读取**　仅凭目录记录不能读取原件。[用户确认](../../src/app/application/tasks/attachment_access.py)只对接下来的一轮有效。主动修改任务或继续到新一轮时，之前允许读取的附件需要重新确认。同一轮内恢复执行时仍须核验当前权限。

[协作分支](../../src/app/application/collaboration/execution.py)根据受理回执确定本步目标和限制。每个分支创建执行轮次时，先应用智能体策略，再收紧本轮的模型、工具和委派上限。只有未设置整体目标的手动步骤可以继续委派，最多一层。子任务和自动分工的中间步骤不能准备文档。若缺少前置输入，即使本步允许交付文件，也不能直接复用历史文档。

[运行日志](../../src/app/application/tasks/runtime_journal.py)负责记录步骤并保存恢复所需的状态。[证据整理](../../src/app/application/tasks/runtime_evidence.py)和[上下文组装](../../src/app/application/tasks/runtime_context.py)通过只读接口取得执行记录，不能直接提交步骤。交付前还要核对实际使用的来源和回答内容。

[附件认领](../../src/app/infrastructure/attachment_claims.py)在同一数据库事务内按引用顺序加锁，再按用户选择顺序生成消息投影和原件版本。任务与会话共同使用[应用核心结构](../../src/app/infrastructure/app_schema.py)和[擦除义务](../../src/app/infrastructure/erasure_obligations.py)，保留各自的版本检查、租约和事务边界。

## 怎样判断是否完成

[执行阶段](../../src/app/application/tasks/runtime_tools.py)只提供当前能用的工具和声明。[请求构造器](../../src/app/application/tasks/runtime_context.py)按[本轮依据](../../src/app/application/tasks/runtime_evidence.py)和实际授权投影可用参数。智能体决定查证、追问或回答。平台核对选择、权限及实际回执，拒绝相同的无效输出反复占用预算。

延续对话使用精简工具目录时，如果本轮已授权知识检索、没有直接采用的原件且尚未调用知识目录、检索或阅读工具，智能体可以直接调用 `knowledge.search`。自动模式仍允许直接改写已有内容或沿用用户约定。前一轮的答复不能证明本轮的材料事实。协作交接核对输入版本和访问权限，接收方需要核实事实时应查阅本步获准使用的原件，草稿本身不能作为引用。

排查修订时，对照[拒绝回执](../../src/app/application/tasks/output_rejection.py)和下一次模型请求。回执保留原核验位置和次数。模型只在本次可编辑的位置看到 `field`，跨字段安全问题用 `scope` 标明范围。切换协议后，旧回执仅保留拒绝类别和原因码。按行修订仍需核对稿件、行号和原文。

| 看到的现象               | 代表什么                                                       | 如何处理                                                     |
|--------------------------|----------------------------------------------------------------|--------------------------------------------------------------|
| 有具体问题和待答步骤     | 需要用户作决定                                                 | 对原问题提交回答或有效选项                                   |
| 显示“交付未完成”         | `evidence_incomplete` 或 `visual_incomplete`，当前已有明确缺口 | 查看已核部分与限制。独立任务可继续，协作中按失败分支处理     |
| 核验未通过或派发结果未知 | 修正已停止，或无法证明外呼是否执行                             | 查看原因。外部副作用须先核对回执                             |
| 已完成                   | 交付通过当前声明和权限检查                                     | 仍需核对事实含义与用户意图。单靠状态无法证明所有诉求都已覆盖 |

缺口由服务端写入受权的轮次结果。未完成的内容不会成为正式下载或下一轮已完成的回答。受阻子任务的正文不会交给父任务。父任务可采用独立核实的其他依据。

## 文档如何定稿

`task.prepare_document` 登记标题、章节顺序和 `counts`。智能体从原始请求中选择有明确数量和单位的结构要求，未指定时提交空数组。篇幅估计和风格仍按原请求写作。[数量核验](../../src/app/application/answers/document_requirements.py)逐项核对原话里的数值和结构单位。无法绑定的声明先退回智能体。

首次计划还要核对节数和段数是否漏项。原话中带数量的结构单位可能只是在描述背景，平台不会自动添加要求。计划未覆盖该维度时，先请智能体复核。仍有分歧时，由用户确认实际采用的提纲。核对期间不能用普通消息或旧文件代替当前文档。全文总段数少于主节数，或与每节要求无法相互印证时，在写作前确认计数范围。程序不把全文段数换算成每节段数。已受理的结构不能因重写而消失，后续调整须由用户确认。

单层提纲、节数和每节段数都已确定，且本轮模型支持结构化输出时，智能体按章节键提交段落。系统按提纲顺序写入标题和正文，键缺失、重复或段落归属不清时拒绝组装。其他情形沿用 Markdown 源稿。局部修订针对同一草稿的实际 Markdown 行，核对原行后再应用。

文档的 `message` 单独显示在会话里，没有自己的来源清单。需要引用的陈述和脚注须一起写入文档正文。附言中的行内代码和转义示例按字面保留。

只有根任务有可用的历史文档，且没有待定稿的文档、已登记的核查项和本步缺项时，工具目录、候选列表和参数纠错才提供 `reuse_document`。提交时仍须单独指定原件地址，不能另附正文或新依据。

[定稿检查](../../src/app/policies/markdown_output.py)按 Markdown 结构统计主节和正文自然段。子节正文计入主节。列表、引文、纯标记与代码块不能充作正文。可以声明每节、指定节或全文的段数。数量维度已经覆盖，也可能遗漏同类要求中的局部例外。核验下载稿时仍须对照用户原话检查范围与语义。


## 中断后选择正确动作

[停止任务](../../frontend/src/tasks/TaskControls.tsx)按当前修订提交。续租也会推进修订号。收到明确的 `409 TASK_CONFLICT` 后，页面只重读一次进度。账号、会话、任务和轮次仍一致，且任务仍在排队或运行时，才用更新的修订再试一次。等待补答、换轮、终态、失去授权或响应不明时均不重发。服务端对每次请求重新核对权限和修订。

```mermaid
flowchart TD
    Q["发现中断或进程重启"] --> A{"原主体、来源和执行条件有效？"}
    A -->|拒绝或暂不可判| X["阻止采用，保留受控原因"]
    A -->|有效| S{"当前持久状态"}
    S -->|终态| H["按当前权限读历史或拒绝"]
    S -->|排队或运行| L{"是否仍有有效领取？"}
    L -->|有| W["观察原执行者"]
    L -->|无| D{"预算、前台和最近步骤允许继续？"}
    D -->|允许| R["沿原轮恢复，复用已知回执"]
    D -->|需决定| P["按原因暂停或交还协作组"]
    S -->|等待| P
    P --> I{"需要什么？"}
    I -->|真实追问| B["向指定轮次补答"]
    I -->|工具结果未知| C["先核实外部回执"]
    I -->|可续办的障碍| N["按修订与幂等键请求新轮"]
```

- **只读依赖暂时不可用**　只有标为可恢复的故障才能触发[有限恢复](../../src/app/application/tasks/recovery.py)。系统根据[任务策略](../../src/app/application/tasks/policy.py)和剩余时间决定是否等待后重试，并记录每次尝试。预算不足或错误无法恢复时，系统会保留失败原因。不得用这套重试逻辑再次向外部服务写入数据。
- **执行者丢失**　`recover` 锁内重读任务和前台归属。新前台已取代普通根任务时可以取消旧任务。无法判定时暂停。租约过期且原轮仍有预算才有资格重新排队。等待上传的委托单独处理。
- **等待用户回答**　当 `reason=user_input` 且任务提出了具体问题时，回复必须对应原任务、原轮次和提出问题的步骤。`answer_input` 先按请求键查找已有回执，再检查回复目标和所选选项。用户也可能只想修改进行中的任务，因此不能把新消息自动当作对某个问题的回复。
- **继续执行暂停的任务**　只有处于允许继续的等待状态时，才能调用 `continue_task`。提交任务号、轮次、预期修订号和原请求键。重复提交时，系统先查已有的接收回执。如果请求键相同但内容冲突，就不会开始新一轮。独立任务处于 `tool_result_unknown` 状态时，必须先核实结果并明确确认。不能通过这个接口单独重做协作分支。
- **派发与结果不一致**　`model_not_dispatched` 表示尚未派发，`model_result_unknown` 表示结果无法确定。超时或断线本身不能证明远端没有执行。应对照步骤状态、调用标识和有效收据。组内未知状态的解锁另见[协作控制](collaboration.md)。
- **取消任务或撤销权限**　先按修订号提交控制请求，再停止本机执行进程。如果完成记录已先一步提交，取消请求会因任务已结束而发生冲突。撤销权限后，系统另行处理受影响的内容。客户端停止订阅消息时，服务端不会自动取消任务。

## 改动重试策略前

先确定要改变的是依赖重读、模型或工具调用、用户新轮，还是整组重算。追踪[执行策略](../../src/app/application/tasks/policy.py)、[恢复分类](../../src/app/application/tasks/recovery.py)、[运行时状态转换](../../src/agent_runtime/transitions.py)和[持久提交](../database_design/tasks.md#并发与恢复)。核对是否会重复计费、重复引入正文、放大旧权限或丢失原始原因。

定位边界用例可从[依赖恢复](../../tests/unit/tasks/test_recovery.py)、[执行器](../../tests/unit/tasks/test_runner.py)、[前台竞争](../../tests/integration/tasks/test_foreground_control.py)、[模型恢复](../../tests/integration/tasks/test_model_recovery.py)与[历史读取](../../tests/integration/tasks/test_task_history.py)进入。改动调度时尤其要检查“提交完成但响应丢失”以及“取消后收到迟到结果”。
