<a id="结构化载荷与读取边界"></a>

# 结构化数据的格式和读取规则

本文用可以直接解析的示例说明智能体配置、任务、模型、协作、规划、引用和工具调用数据的读写规则。

[数据域](overview.md) · [会话](conversations.md) · [执行记录](tasks.md) · [协作](collaboration.md) · [证据](knowledge.md)

查一个 JSON 字段时，先确定它属于请求、已经受理的执行快照、内部证明还是可展示的投影。即使都叫 `version`，智能体版本、知识版本和某次任务的结果修订也不能互换。

所有示例均使用虚构数据。除明确标为规范对象的部分外，示例展示的是传给相应类型构造器的输入，因此可能省略有默认值的字段。保存到数据库时，必须由仓储编码器生成完整记录，不可将示例直接插入表中。示例中的摘要只展示格式，没有对应的真实结果。

实际记录可能含有用户输入、组织标识、原文、工具数据和角色指令。排查问题时，请只摘取必要的状态、计数、错误码和已脱敏的关联标识。

## 智能体配置与受理策略

[AgentConfiguration](../../src/app/schemas/agents.py) 是 [`workspace_agent_versions`](../database_descriptions/conversation.md#workspace_agent_versions) 的 `configuration_json` 业务对象。每次保存配置得到独立版本。类别、图标、欢迎语、建议问题、能力列表、档位、协作模式、职责、风格、各资源限制与预算都有默认值。名称、简介和指令必填。名称去除首尾空白，最长 48 字符。简介和指令拒绝纯空白，分别最多 180 和 6,000 字符。

```json
{
  "name": "资料整理",
  "description": "把已选材料按主题编排",
  "instructions": "逐项注明材料位置，无法判断的项目单独列出。",
  "capabilities": ["chat", "documents"],
  "knowledge": null,
  "mcp_ids": [],
  "collaboration": "manual",
  "budget": {"timeout_seconds": 120, "model_calls": 6, "tool_calls": 8, "delegations": 0}
}
```

- `knowledge`、`tool_refs` 和 `mcp_ids` 为 `null` 时沿用使用者和本次选择的边界，空数组关闭该类资源。已指定空间内的 `source_refs: []` 表示这个空间当前可见的来源。重复项、要求检索却关闭全部空间等矛盾配置会被拒绝。
- `permitted_accounts` 空数组保留作用域内的可见性，个人角色不能借此授权其他账号。角色资源与用户权限取交集，预算再受实例上限约束。
- 选用角色时，[AgentPolicy.bind](../../src/app/application/agents/policy.py) 从同一版本取 `identity`（标识、版本、预览标记、名称、图标）、指令、职责、风格、能力、档位、资源限制、协作方式和预算，写入任务的 `metadata.agent`。普通助手可没有这一项。展示使用身份投影，不应输出指令、受众名单或整份元数据。

## 任务轮次和模型绑定

[TaskRun、ExecutionRound、TaskStep 和操作回执](../../src/app/application/tasks/models.py) 的拆分位置由[持久化编解码](../../src/app/infrastructure/task_store/rows.py)决定。

1. [`agent_tasks`](../database_descriptions/conversation.md#agent_tasks) 的 `payload_json` 保存除 `round` 外的任务。必须提供任务标识、`owner`、请求键、输入摘要、目标和创建、更新时间。`owner` 固定为工作台来源、授权空间命名域和主体。状态和修订有初值，模型、租约、结果、问题、运行快照等可以为空。`metadata` 可能含正文，字段名过滤无法发现任意字符串中的秘密。
2. [`agent_task_rounds`](../database_descriptions/conversation.md#agent_task_rounds) 分别写 `round_json` 与 `outcome_json`。前者保存原截止、预算、消耗、执行身份、工具目录和时间策略，后者固定该轮交付、追问或中断事实。重新组装当前任务时核对完整字段与关系列上的归属、请求、状态、修订、轮号和租约。只读元数据的入口显式排除正文，不能把投影回写为原记录。
3. 执行轮的最小构造示例如下。时间须带时区，截止晚于开始，差值不超过本轮时限。使用量不能超出 `limits`。有执行委托时还须对上任务、原主体、分区、轮次、受理时间和截止。示例省略的计数初始为零，`time_calibration` 的空对象会展开为完整策略。它本身不授予执行权。

```json
{
  "number": 1,
  "started_at": "2026-01-01T10:00:00Z",
  "deadline_at": "2026-01-01T10:02:00Z",
  "timeout_seconds": 120,
  "time_calibration": {}
}
```

显式重试用 [`agent_task_input_receipts`](../database_descriptions/conversation.md#agent_task_input_receipts) 的 `receipt_json`。以下是 `TaskContinuationReceipt`。原任务和请求键须与查询键相同，新轮号恰为上一轮加一，接受修订为正数。同一个键重放返回首次受理的修订。补答改用 `TaskInputReceipt`，不用 `action` 和 `previous_round_number`，改记 `answered_round_number`、可空但必须给出的 `question_step_ref`，以及可选 `user_message_id`。两者都不保存用户正文。

```json
{
  "action": "continue_task",
  "task_ref": "task_example",
  "request_key": "request_retry_1",
  "input_digest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "previous_round_number": 1,
  "accepted_round_number": 2,
  "accepted_revision": 8
}
```

### 模型配置快照

任务的 `model_binding` 可空。存在时，[TaskModelBinding](../../src/agent_contracts/runtime/model_configuration.py) 要求四种非空引用及有限的超时和温度。前两项区分模型与协议，后两项区分生效配置与物理容量。超时在 (0, 600] 秒，温度在 [0, 2]。`structured_output` 缺省为假。`revision` 和 `generation` 一起存在或一起为空，有档位时超时、温度还须与档位一致。

下面专指 `to_canonical_object()` 交给制品的完整对象。它把浮点参数转为规范十进制文本，缺失字段、额外字段或不规范的数值表示会被拒绝。普通任务 JSON 由任务模型直接序列化，不能将这两种数字编码混用。服务地址、密钥、私有思考内容都不进入该对象。

```json
{
  "model_ref": "model-example",
  "provider_ref": "ollama_native_http_v2",
  "model_config_ref": "config-example",
  "resource_ref": "resource-example",
  "timeout_seconds": "60",
  "temperature": "0.2",
  "revision": null,
  "generation": null,
  "structured_output": false
}
```

## 协作图与分支回执

[GroupRecord](../../src/app/application/collaboration/models.py) 对应 [`workspace_collaborations`](../database_descriptions/conversation.md#workspace_collaborations) 的 `record_json`。必填 `view` 和服务端委托 `grant`，另有默认空的停止列表、重试映射和初始为零的失败计数。`view` 记组、会话、计划、修订、状态、时间和各节点。中断、缺项、停止能力随状态更新。客户端读授权投影，不接收委托或领取令牌。

以下是 `view.plan` 的[CollaborationPlan](../../src/app/schemas/collaboration.py) 输入。`goal`、`steps` 以及各步的键、目标与角色选择必填。`mode` 默认手动，`required` 默认真。可附已有结果、附件、知识、MCP 选择和模型档位。手动最多八步，自动最多六步，路径最多四层，至少有一个必需的末端步骤。拒绝预览版本、环、自引用、未知依赖、重复键和重复输入。

```json
{
  "goal": "整理活动资料",
  "steps": [
    {"key": "read", "goal": "摘录活动安排", "agent": {"agent_id": "reader", "version": 2}},
    {"key": "report", "goal": "按时间编排", "agent": {"agent_id": "writer", "version": 1}, "needs": ["read"]}
  ]
}
```

以下是 [`workspace_collaboration_runs`](../database_descriptions/conversation.md#workspace_collaboration_runs) 的 `receipt_json` 所用 [BranchReceipt](../../src/app/schemas/collaboration_message.py)。`branch`、`adopted` 和 `lineage` 必填。`branch` 至少有组、步骤键和尝试号，其他字段可补充总目标、阶段、直接来源和已确认缺项。`adopted` 固定直接采用的结果及 64 位十六进制摘要。`lineage` 记录去重后的来源链，最多 64 项。`omissions` 可选，保留已知缺口供下游披露。尝试号 1 到 4 包含首次受理。

```json
{
  "branch": {
    "group_ref": "group_00000000000000000000000000000001",
    "key": "report",
    "attempt": 1,
    "sources": [{"task_ref": "task_read", "round_number": 1, "revision": 7}]
  },
  "adopted": [
    {
      "task_ref": "task_read",
      "round_number": 1,
      "revision": 7,
      "digest": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    }
  ],
  "lineage": [{"task_ref": "task_read", "round_number": 1, "revision": 7}]
}
```

受理时还要核对组修订和领取身份、结果归属与实际摘要。读取历史链时重查权限，不能凭回执继续展示已失权的正文。

## 自动规划

[PlanningRequest](../../src/app/schemas/planning.py) 要求操作号和目标。可限定参与者、固定步骤、附件、既有结果、知识范围和模型档位。`execute` 默认真，预览须显式关闭。固定步骤必须构成闭合子图。以下请求未选择任何附件。

```json
{
  "operation_id": "coop_00000000000000000000000000000001",
  "goal": "整理本次活动材料",
  "execute": false,
  "participants": [{"agent_id": "reader", "version": 2}]
}
```

原始 `Proposal.decision` 只能有追问或步骤二者之一。步骤至少提供候选序号和目标，文件和前置序号可以省略。序号从 1 开始，只能在服务端提供的候选中绑定。完整步骤示例见[从序号绑定为步骤](../module_design/planning.md#从序号绑定为步骤)。下面的追问不会创建任务。

```json
{"decision": {"question": "需要整理哪一次活动的材料？"}}
```

[`workspace_planning`](../database_descriptions/conversation.md#workspace_planning) 以 `usage_json` 记录有报告的用量，`reply_json` 保存校验后的 `PlanningResult`，不把建组后的 `group` 一起缓存。按 `status` 消费 `planned` 的计划、`clarification` 的问题或 `manual` 的原因。请求摘要、派发身份和答复分开记录，原始模型文本、候选私有配置和凭据不进入可展示的计划。

## 知识来源与引用身份

在[任务来源类型](../../src/agent_contracts/tasks/sources.py)中，`kind` 用于区分证据依赖、目录、原文、插件结果和附件。证据依赖在 `source_bindings` 中以 `kind=dependency` 和 `dependency_json` 字符串保存。下面展示的是字符串解码后的 [KnowledgeDependencyGroupV1](../../src/agent_contracts/knowledge/dependencies.py)，重新写入时须使用规范编码。

```json
{
  "knowledge_scope": {
    "audience_kind": "platform_public",
    "organization_context_ref": null,
    "schema_version": 1,
    "use_context": "general_assistance"
  },
  "space_ref": "0199a005-0000-7000-8000-000000000001",
  "knowledge_version_ref": "0199a005-0000-7000-8000-000000000002",
  "access_revision": "3",
  "targets": [
    {
      "source_ref": "0199a005-0000-7000-8000-000000000003",
      "source_version_ref": "0199a005-0000-7000-8000-000000000004",
      "material_ref": "0199a005-0000-7000-8000-000000000005",
      "acl_policy_ref": "0199a005-0000-7000-8000-000000000006",
      "acl_policy_version": 1,
      "acl_policy_digest": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "kind": "evidence",
      "ordinal": 1,
      "target_ref": "0199a005-0000-7000-8000-000000000007",
      "target_digest": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    }
  ]
}
```

这些字段都必须存在。组织私有范围须携带组织，公开范围显式为空。`access_revision` 是正整数的十进制字符串。空间、版本、来源、材料、策略与目标引用按 UUIDv7 校验。`evidence` 绑定证据单元及摘要，消歧用 `identifier` 并显式给出 `target_digest: null`。序号和类别共同决定引用或候选号。只有当前授权、策略、原版本和目标都核对后才可交付。不能向浏览器暴露完整依赖组。

下面是同一材料的一条[引用对象](../../src/agent_contracts/tasks/models.py)。必填引用号、来源、来源版本和定位。可附引文、视觉解读、内容摘要、来源与版本标签、空间、业务日期及时区等。表格的 `sheet` 和 `row` 同时给出。`requires_context` 为真时需要再读原文。工具分配身份，模型只能选择已提供的引用。前端的标签和定位由[工作台引用投影](../../src/business_workbench/citations.py)给出，视觉解读不能当作逐字引文。

```json
{
  "citation_id": "CIT-01",
  "source_ref": "0199a005-0000-7000-8000-000000000003",
  "source_version_ref": "0199a005-0000-7000-8000-000000000004",
  "locator": "第 2 页",
  "quote": "活动分为两场。"
}
```

## 工具参数、派发与观察

[RuntimeJournal](../../src/app/application/tasks/runtime_journal.py) 将工具步骤写入 [`agent_task_steps`](../database_descriptions/conversation.md#agent_task_steps) 的 `step_json`。任务、轮次、序号、步骤标识、类型、状态、时间和输入为必填，父步骤、结果、错误、派发列表及用量按阶段出现。步骤状态为 `dispatched`、`completed` 或 `unknown`。是否为知识操作从原轮目录与参数派生，不另存当前推断。

以下是 `input_json` 字符串解码后的 `TaskCallTool`。`tool_ref` 必填，参数默认空对象，外层动作固定为 `call_tool`。内层 `action` 由具体工具负责，例如[自然日期工具](../../src/app/application/tasks/calendar_tool.py)要求 `today`，时区可选。

```json
{"tool_ref": "calendar.query", "action": "call_tool", "arguments": {"action": "today", "timezone": "UTC"}}
```

需要外呼时，[ExternalCallDispatch](../../src/agent_contracts/runtime/execution_dispatch.py) 记录类型、调用引用、请求摘要和首次派发序号，不能据此断定调用成功。`result_json` 对应 `TaskObservation`，至少包含工具、状态与文本。状态有 `success`、`unavailable`、`rejected` 和 `needs_input`。示例说明时钟读取失败时的返回，不能将这段文本当成日期证据。

```json
{"tool_ref": "calendar.query", "status": "unavailable", "text": "当前系统时间不可用，不能确定当前日期或星期。"}
```

成功观察可带 `data`、引用、来源绑定、阅读覆盖、计算记录和可交付制品。同次观察中引用号不得重复。限制、必需披露和不可用原因按类型保留。工具正文属于不受信输入，日志、公开进度和界面只使用各自允许的投影。未收到确定结果时按[工具恢复规则](../module_design/tools.md)处理。
