# 任务、轮次和步骤持久化

排查任务为何停下、哪个执行进程仍持有租约，或谁先提交了结果时，请结合任务当前记录、历史轮次、步骤和事件流游标查看。这里也说明了执行额度如何记录。

[数据域](overview.md) · [执行状态机](../module_design/task_execution.md) · [任务仓储](../../src/app/infrastructure/task_store/store.py) · [受理载荷](json_contracts.md#任务轮次和模型绑定)

## ER-05 当前状态与历史

```mermaid
flowchart TB
    R["agent_task_rounds"] -->|task_ref| T["agent_tasks"]
    S["agent_task_steps"] -->|task_ref 和 round_number| R
    I["agent_task_input_receipts"] -->|task_ref| T
    B["agent_task_answer_streams"] -->|任务与轮次| R
    E["agent_task_answer_events"] -->|任务与轮次| B
    T -.->|JSON 会话和授权上下文| C["conversations"]
    T -.->|JSON 模型绑定| M["model_configuration_revisions"]
    T -.->|JSON 工具策略| P["plugin_configuration_revisions"]
```

图中用实线连接的子记录，会在父记录从数据库中删除时一并删除。业务上撤销结果有单独的触发条件。用户看到的任务状态取自当前记录。查看历史轮次时，系统读取指定轮次的结果，并按用户现在的权限决定可见内容。

## 不同粒度的记录

- [`agent_tasks`](../database_descriptions/conversation.md#agent_tasks) 用 `task_ref` 定位当前状态。责任主体、请求键与输入摘要负责防重复，`revision` 防止旧控制命令覆盖当前提交。状态、当前轮次、执行引用及租约列须与 `payload_json` 对应。按所有者和会话的索引服务列表、前台选择与活动量检查，恢复索引分开筛选排队与运行状态。保留期清理走独立条件。
- [`agent_task_rounds`](../database_descriptions/conversation.md#agent_task_rounds) 用任务和轮号保存本轮预算、身份、截止与结果。新的用户补答会增加轮次。自动恢复不得重置既有预算。旧轮次可以因撤权而失去可交付内容。
- [`agent_task_steps`](../database_descriptions/conversation.md#agent_task_steps) 以任务内序号排序，步骤引用标识同一逻辑操作。读某一轮按轮次与序号过滤，日志记录模型调用、工具收据和待答步骤。原始日志不能原样返回浏览器。追踪依据见[运行记录](../../src/app/application/tasks/runtime_journal.py)。
- [`agent_task_input_receipts`](../database_descriptions/conversation.md#agent_task_input_receipts) 以任务和请求键定位补答或续办回执。`answer_input` 把新的执行轮、任务状态、随附消息及回执共同提交。重放先核对回执与摘要，不能给同一次补答再分配一轮。
- [`agent_task_answer_streams`](../database_descriptions/conversation.md#agent_task_answer_streams) 维护每轮正文流的下一序号、最早可读序号、活动草稿与关闭标记。[`agent_task_answer_events`](../database_descriptions/conversation.md#agent_task_answer_events) 保存有界的增量事件，终止或废弃草稿时清理正文。游标过期时按[事件流处理](../../src/app/infrastructure/task_store/answer_stream.py)重新读取有效状态。草稿不构成可供其他任务采用的正式结果。

## 模型及插件配置

[`model_configuration_revisions`](../database_descriptions/conversation.md#model_configuration_revisions) 与 [`plugin_configuration_revisions`](../database_descriptions/conversation.md#plugin_configuration_revisions) 分别按模型或插件加修订追加。管理员保存的是策略，运行凭据单独由部署托管。恢复先前设置同样形成新修订。[`model_selection`](../database_descriptions/conversation.md#model_selection) 记录实例新任务默认模型。默认选择和使用该选择的新任务受理共享事务保护。历史执行按原绑定读取，当前部署与准入限制仍生效。详见[模型配置](../governance/model_configuration.md)和[插件配置](../plugins/README.md#配置与资源生命周期)。

## 并发与恢复

1. **受理提交**　`admit` 锁定任务上下文并检查重复请求、会话状态、策略、容量和附件归属。协作分支先建立关联回执，任务、初轮和随附消息同事务提交。调度发生在提交之后。连接在提交边界断开时必须按原请求身份查结果。
2. **取得执行权**　`claim` 要求排队态、修订一致且前台条件成立。等待上传的授权不能派发。截止满足 `当前时刻 < 租约到期 ≤ 轮次截止`。续租与写步骤分别核查执行身份，旧持有者不能覆盖新提交。
3. **取消与完成竞争**　`control` 和 `_replace` 按修订写入。先提交的结果成为后续操作依据。取消提交后才中断本机执行者。迟到的写入遇到修订冲突需重读，不能把客户端看到的最后一段草稿当作终态。
4. **恢复候选**　`recovery_candidates` 分批读候选，`recover` 在锁内核查前台、租约和时间。普通任务有更新前台任务时可被取消。原轮有剩余时间才能重排。协作失败交还[组调度](collaboration.md)决定。
5. **历史与产物**　`inspect_sources` 先取引用上下文，授权后通过受保护读取检查原状态仍适用。权限变动时拒绝访问或按撤权规则裁剪。旧结果的正文、工具回执与下载分别验证。

核查[任务存储](../../tests/integration/tasks/test_task_store.py)、[补答事务](../../tests/integration/tasks/test_input_transactions.py)、[正文流](../../tests/integration/tasks/test_answer_stream.py)和[模型修订](../../tests/integration/tasks/test_model_configuration_revisions.py)可以区分重复提交、陈旧修订、断流和模型配置变化。
