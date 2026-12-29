<a id="协作与自动规划的持久边界"></a>

# 协作和自动规划会保存哪些记录

系统把自动生成的计划保存在哪里？从一份计划对应的协作组开始，可以查到每个分支的执行记录、步骤之间的依赖关系，以及哪些步骤已提交、哪些可以重新执行。

[数据域](overview.md) · [调度案例](../module_design/collaboration.md) · [规划用例](../module_design/planning.md) · [回执数据](json_contracts.md#协作图与分支回执)

## ER-06 任务组和执行回执

```mermaid
flowchart TB
    G["workspace_collaborations"] -->|分区和会话| C["conversations"]
    B["workspace_collaboration_runs"] -->|group_ref| G
    B -.->|task_ref 唯一| T["agent_tasks"]
    B -.->|JSON 上游任务、轮次与修订| R["agent_task_rounds"]
    T -.->|JSON 分支身份| G
    G -.->|JSON 固定智能体选择| A["workspace_agent_versions"]
```

根据[安装定义](../../src/app/infrastructure/collaboration_ddl.py)，协作组和分支回执存放在 `app_core` 中。删除协作组时，外键会级联删除组内的回执。任务表另有归属和清理规则。要确认任务是否也已从数据库中删除，还需查看任务记录。

### 组记录

[`workspace_collaborations`](../database_descriptions/conversation.md#workspace_collaborations) 保存一份权威图。主键 `group_ref` 定位组，分区、账号和 `operation_id` 唯一。重复创建需比较会话和计划摘要，内容不一致时返回冲突。读历史按所属分区、主体、会话和创建时间倒序，`group_ref` 作为同时间记录的排序依据。

[组仓储](../../src/app/infrastructure/collaboration_store.py)用 `workspace_group_due` 只扫描有下次调度时刻的记录。`claim` 按到期时间和组标识取一行，使用 `FOR UPDATE SKIP LOCKED`，写领取引用并将下一次可领取时间推后 30 秒。观察或控制再按当前修订比较写入。用户决定不必等旧领取结束，过期执行者写入失败就要读最新组。`next_tick` 为空时没有自动唤醒时间。

### 一次分支由什么证明

[`workspace_collaboration_runs`](../database_descriptions/conversation.md#workspace_collaboration_runs) 是分支**受理**回执。主键为 `group_ref, step_key, attempt`。它回答某一次尝试关联哪项任务、当时打算采用什么输入。任务最终结果另查指定任务和轮次。

- `group_ref` 引用所属组并随组级联删除。`task_ref` 唯一，阻止同一任务被登记为两个分支尝试。它没有指向任务表的外键。`receipt_json` 保留输入版本、实际采用的摘要、来源链和已确认缺项。
- `attempt` 范围 1 至 4，首次即为 1。已受理、已显式结束或失败的步骤在重算时会消耗一次尝试。尚未执行的下游重置时可以保留原编号。消息受理退避、任务内部补答和分支重算分别计数。
- `link_branch` 在[任务受理事务](../../src/app/infrastructure/task_store/store.py)中锁定仍有效的组领取，复核账号、会话、修订、节点状态、指令和智能体。再按任务标识顺序对来源链逐项加共享锁，检查当前轮、修订、完成态及所属会话。
- 同一事务插入分支回执、推进组节点、提交随附消息、任务和首轮。任一步冲突都不应留下孤立的受理凭证。提交响应丢失时按原组、步骤与尝试号重查，不能先加一再试。
- 上游完成后输入变化，旧修订不能冒充最新结果。审查组中已采用的输入及其后继，按[依赖闭包](../module_design/collaboration.md#选择性重算)处理。结果未知先核实，确认动作本身不派发新调用。

## ER-07 自动规划与单次派发

```mermaid
flowchart LR
    P["workspace_planning"] -->|分区和会话| C["conversations"]
    P -.->|请求操作标识| G["workspace_collaborations"]
    P -.->|JSON 已校验的步骤和版本| V["workspace_agent_versions"]
    P ==>|invocation_ref 与请求摘要| M["模型网关"]
    M ==>|实际回执的用量| P
```

[`workspace_planning`](../database_descriptions/conversation.md#workspace_planning) 按分区、主体和操作标识定位。相同操作号用于计划和实际建组时，两处的摘要对象不同。前者涵盖规范化规划请求，后者是经校验的协作图。预览、追问或转手动都可以只有规划行。会话物理删除会级联清理该行。

1. [规划仓储](../../src/app/infrastructure/planning_store.py)的 `begin` 按账号加事务锁。已完成则读取校验结果，同键不同会话或内容冲突。新请求由 `workspace_plan_quota` 辅助检查最近时间窗和未决操作。
2. `dispatch` 只允许模型调用。相同记录要同时满足未派发、未填写结果、仍在有效窗口和会话未删除，才会写入调用标识与摘要。两字段同时有值或同时为空。调用标识唯一。这次提交先于真正的外呼，存在记录不证明上游已经完成。
3. `record_usage` 只接受原调用的同一份用量。没有提供用量时保留空值，不能推断为零。`finish` 保存通过校验的规划结果，原始自由文本不作为可执行计划落盘。`reply_json` 的限制见[规划 DDL](../../src/app/infrastructure/planning_ddl.py)。
4. 如果规划已记录而建组前中断，重传同一请求先读已保存的结果，再按组的幂等规则受理。未决记录超出窗口后转人工，不能根据空结果推断可以自动再调一次模型。

这些边界可与[自动协作集成用例](../../tests/integration/business_workbench/test_auto_collaboration.py)和[显式协作集成用例](../../tests/integration/business_workbench/test_collaboration.py)一起阅读。
