# M05 多智能体协作与选择性重算

多个智能体一起工作时，先确定谁负责哪一步、每一步要用哪一版结果。明确这些依赖关系后，就能判断哪些工作可以同时进行，某一步失败时又要重做哪些工作。工作台的操作方法见[手动编排与自动协作](../getting_started.md#让多个智能体协作)。

[模块导航](../README.md#核心模块) · [工作台入口](../../src/business_workbench/collaboration.py) · [组与回执](../database_design/collaboration.md) · [自动规划](planning.md)

**同时运行的任务不一定有关联。** 同一段对话中可以同时执行几项独立任务。只有提交了协作图，系统才知道哪一步要等哪一步，以及可以使用哪些结果。模型在单个任务内委派的工作由[运行时](../../src/agent_runtime/delegation.py)另行管理，并与原任务共用本轮预算。

## 一个完整的设计案例

用户提供活动简报、人数表和一份可查询的手册，希望生成一页总结。下图是合成的设计示例，展示一组合法依赖的意图。选择的智能体必须已发布、仍被允许且支持相应模式。自动规划可以返回其他合法拆分，也可以先追问。

```mermaid
flowchart TB
    U["用户目标和已选资料"] --> P["明确分工或校验自动计划"]
    P --> A["read · 文档研读<br/>只给简报"]
    P --> B["count · 数据分析<br/>只给人数表"]
    P --> C["rules · 知识问答<br/>限定手册来源"]
    A -->|完成结果版本| D["report · 报告撰写"]
    B -->|完成结果版本| D
    C -->|完成结果版本或已确认缺项| D
    D --> F["完整或受限交付"]
```

1. 通过 `GET /agents` 读取当前账号可用的发布档案。手动分工选择具体版本。自动模式向[规划器](planning.md)提供目标、候选和材料引用，不让模型创造账号、权限或存储标识。
2. 将 `read`、`count`、`rules` 的 `needs` 留空，`report.needs` 指定三者。每步独立决定附件、知识、工具及档位。只有已经成为合法输入的资料才能被采用。手动图可另外指定某个完成任务的精确版本。
3. `POST /conversations/{conversation_id}/collaborations` 提交 `operation_id` 和任务图。[服务](../../src/app/application/collaboration/service.py)先检查会话、操作重放和站点模式，逐步核验智能体、知识选择、附件与结果。失败时不应创建部分分支。新组从修订 1 开始，带一份[有限委托](../../src/app/application/collaboration/identity.py)，最长一天。
4. 调度器每次领取后先复核当前成员，观察已经关联的任务，再计算节点状态。状态有变化先保存。下一次推进选一个就绪节点，经普通消息受理器提交 `parallel=true`。三个独立步骤可以陆续运行，实际并行度受会话、账号和执行资源限制。没有为等待前置结果的 `report` 预先创建任务。
5. 上游满足条件后，`report` 由接收方的权限重新读取已选结果。上游原文、工具和附件不会因为在同一组就自动对所有分支开放。报告页继续通过任务结果接口读取有权展示的内容，组详情本身只返回图和状态。

自动规划只安排分工和步骤之间的依赖。执行时，智能体可以像执行手动安排的任务一样，提问、查证或提交结果。中间步骤不能创建最终文件。缺少输入时，智能体必须调用 `task.ask_user` 才能让当前步骤暂停并等待用户回答。只在正文里写一个问句不会暂停任务。依赖这一步的其他步骤也不能把问题当作结果使用。

## 依赖约束与输入交接

[图模型](../../src/app/schemas/collaboration.py)检查步骤键唯一、依赖存在、无自引用、无环、至多四层且至少有一个必需的最终成果。手动图最多八步，自动图最多六步。试用版本不能参与。自动规划对最终汇总还有[额外校验](planning.md#从序号绑定为步骤)。

[GroupRecord.branch](../../src/app/application/collaboration/models.py)把用户指定结果和已完成直接前驱合并到 `BranchAddress`。父步骤被跳过时记录缺项，父步骤已有缺项也向下游传播。手工步骤只带自己的指令。自动图在没有缺项时可携带总体目标，并区分中间步骤与最终交付。

[collect_inputs](../../src/app/application/collaboration/inputs.py)要求任务同主体、同会话、已完成且轮次和修订仍匹配。它通过 `history_entry` 按接收方知识范围、附件限制和角色策略读取公开正文与允许的文档，拒绝只有状态的记录。对每项实际输入计算摘要，合并来源绑定和传递依赖。不同路径为同一任务声明不同版本时拒绝。编码后的交接内容累计不得超过 64 KiB，来源链与缺项各不超过 64 项。超限要缩小范围，不能静默截掉依据。

[受理事务](../database_design/collaboration.md#一次分支由什么证明)再次按任务标识排序锁定来源链，随后共同写入组、回执和任务。观察到结果与真正采用结果之间发生的修改会在这里被识别。

## 分支状态与人工介入

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> ready: 所有前置完成或已跳过
    pending --> blocked: 依赖失败、取消或受阻
    blocked --> ready: 前置解除阻塞
    ready --> running: 受理提交
    running --> waiting: 原任务等待补答
    waiting --> running: 沿原任务补答
    running --> completed: 取得终态版本
    running --> failed: 失败或授权撤销
    running --> cancelled: 取消已确认
    failed --> skipped: 允许省略或确认缺项
    failed --> pending: 用户批准重算
    cancelled --> pending: 可重试且用户批准
```

这张图突出常见路径。实际可选动作取[状态函数](../../src/app/application/collaboration/state.py)计算的 `actions`，控制请求还要提交 `expected_revision`。客户端不得根据图中箭头自行启用按钮。

- **回答追问**　请把补充信息提交给原任务中等待回答的那一轮。调度器会继续跟踪这个任务。其他不依赖该回答、已经就绪的分支仍可执行。
- **普通失败**　非必需步骤遇到允许省略的错误可自动进入 `skipped`。必需步骤阻塞后继。若失败节点有后继且服务端允许 `skip`，用户必须确认缩小交付范围。系统通过[交付限制](../../src/app/application/collaboration/delivery.py)写入缺项，组进入 `partial` 时不能描述成完整交付。
- **输入或权限变化**　`REQUIRES_REVISION` 中的原因禁止原样重试。调整输入或角色后用 `revise` 提交同键替换步骤并重新验图。改动不会自动授予已经失去的权限。
- **调用结果未知**　即使原任务显示失败或取消，调度器仍检查同轮的派发记录。存在未知步骤或事件不完整时按 `operation_unknown` 等原因锁定。应先对账，在允许的 `resume` 动作中提交 `confirm_checked=true`。这一步仅解除未知标记，重新执行还需另一项明确决定。
- **整组协作中断**　系统暂停新的观察和派发操作，已接收的任务可能仍在运行。原操作人可以用 `recheck` 重新检查，或用 `stop` 停止整组协作。`stop_step` 只能停止单个步骤。如果还有任务在处理，状态先显示为 `stopping`，确认停止后才变为 `cancelled`。

## 选择性重算

若 `count` 的输入错误，需要替换人数表，计算从 `count` 出发的传递后继，得到 `count` 与 `report`。`read` 和 `rules` 保留原记录。若 `report` 尚未受理且没有消耗尝试，仍可使用尝试 1。若原 `report` 已完成且允许重算，重置后使用新尝试。旧的分支回执保留用于追溯。

`affected_keys` 按依赖向后扩展。受影响的步骤中只要有运行、等待、停止中或未核实的外呼，先处理相应阻塞。对已消耗次数的节点增加 `attempt`，超过 4 即拒绝。`retry` 沿用计划，`revise` 重建并校验计划。受影响步骤都要重新检查，最终按组修订写入。多个页面同时操作时旧修订失效，重新读取组再决定。

## 进程中断和退避

[调度器](../../src/app/application/collaboration/scheduler.py)使用 `submit_{group_ref}_{key}_{attempt}` 作为同一次分支派发的消息键。重启、超时和再次领取都不会主动改变该键。已经提交回执的分支只需观察原任务。尚未确认提交时，原键与组领取条件共同防止重复受理。

- 没有并行容量时，约一秒后再查，不占新模型名额。
- 尚未取得受理回执的暂时故障，按一、二、四秒有限退避。组级依赖中断另按一、二、四、八秒复核，再失败时暂停。两类退避与用户重算次数独立。
- 只有等待用户决定且没有待观察任务的组不空转。全部完成且无缺项才是 `completed`，已有部分结果但存在缺项时为 `partial`。终止调度后仍按当前权限读取结果。

**追踪依据**　[状态转换](../../tests/unit/tasks/test_collaboration.py)、[显式图](../../tests/integration/business_workbench/test_collaboration.py)、[自动图](../../tests/integration/business_workbench/test_auto_collaboration.py)。修改某个原因的处理时，同时检查服务端动作、界面确认、尝试计数与依赖传播。
