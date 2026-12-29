# 智能体目录、版本与选择

保存草稿、发布版本和在对话中选用智能体，分别会改动哪些记录？下面用同一个例子说明角色标识、版本号、编辑修订号和用户偏好的区别。

[数据域](overview.md) · [智能体管理](../module_design/agent_management.md) · [安装定义](../../src/app/infrastructure/agent_directory_ddl.py) · [事务实现](../../src/app/infrastructure/agent_directory.py)

## ER-03 版本、偏好和审计

```mermaid
flowchart TB
    V["workspace_agent_versions"] -->|agent_id| D["workspace_agents"]
    D -.->|draft_version 与 published_version| V
    A["workspace_agent_audit"] -->|agent_id 和 version| V
    P["workspace_agent_preferences"] -->|agent_id| D
    S["workspace_agent_selections"] -->|可空的版本对| V
    S -->|同分区会话，级联删除| C["conversations"]
    T["agent_tasks"] -.->|JSON 受理策略中的版本| V
    P -.->|owner_partition| I["wb_identity.account"]
```

智能体目录保存在 `app_core` 中。创建智能体时，系统先写入目录记录，再写入版本记录。版本表通过外键指向目录。目录里的草稿指针和发布指针由列约束与应用共同维护，绘制关系图时不要把它们标成反向外键。

## 五张表的分工

- [`workspace_agents`](../database_descriptions/conversation.md#workspace_agents) 保存稳定身份、范围与当前指针。平台范围没有组织，个人范围有所有者分区。已启用必须有已发布版本。`workspace_agent_org` 以范围、组织和分区辅助筛选，结果还要用 `AgentOwner` 复核。
- [`workspace_agent_versions`](../database_descriptions/conversation.md#workspace_agent_versions) 按智能体和版本追加配置。`configuration_json` 为受长度约束的文本，写入时按 UTF-8 校验字节数，读取走 `AgentConfiguration`。创建、保存、恢复都会追加版本。旧版本供历史定位和恢复使用。
- [`workspace_agent_audit`](../database_descriptions/conversation.md#workspace_agent_audit) 每次有效管理动作追加一行，主键中的修订标识动作，复合外键指向受影响的实际版本。发布、停用也有审计。重读已受理的旧版本时，需要能证明该版本曾经发布。
- [`workspace_agent_preferences`](../database_descriptions/conversation.md#workspace_agent_preferences) 的首列是账号分区。收藏和最近使用共用一行，设置收藏不应重置使用记录。普通任务受理时记录最近使用，试用或重放不会借此生成新的公开使用记录。偏好不决定管理权或可见性。
- [`workspace_agent_selections`](../database_descriptions/conversation.md#workspace_agent_selections) 按授权分区与会话保存默认选择和选择修订。`MATCH FULL` 要求智能体和版本同时为空或同时有值。清空选择可以保留修订。会话物理删除后选择行级联删除。旧任务已有自己的受理快照，切换默认值不会改写它。

## 三种编号如何一起变化

假设管理员新建智能体，依次执行以下操作。此例的顺序对应 `PostgresAgentDirectory.create` 与 `change`，没有并发写入。

| 动作       | 目录修订 | 草稿版本 | 已发布版本 | 可供普通用户选用 |
|------------|----------|----------|------------|------------------|
| 创建       | 1        | 1        | 空         | 否               |
| 发布       | 2        | 1        | 1          | 版本 1           |
| 保存新指令 | 3        | 2        | 1          | 版本 1           |
| 发布       | 4        | 2        | 2          | 版本 2           |
| 从 1 恢复  | 5        | 3        | 2          | 版本 2           |
| 停用       | 6        | 3        | 2          | 否               |
| 再发布     | 7        | 3        | 3          | 版本 3           |

上表的选用还要求账号满足范围和许可名单。第六步审计的目标是版本 2。会话选择修订独立变化，用户只改目录不会使它自动指向版本 3。

## 事务为何需要两次检查

`change` 在智能体写锁内重读管理权限与目录修订，更新指针并同事务执行 `_append`。保存或恢复时同时插入配置和审计，任何一步失败都不能留下半个版本。创建重放对照原归属与第一个版本的配置。

`selection` 在会话范围内校验选择，使用共享锁解析当前版本。`admit_agent` 在任务受理事务内再读选择修订和配置，核对绑定的完整策略。首次发送可以在预期修订为零且没有选择行时共同建立首个选择。并发切换后，新的消息必须处理 `agent_selection_changed`，不能按后台当前选项替换用户原先确认的对象。

[版本测试](../../tests/integration/tasks/test_agent_directory.py)覆盖目录和事务路径。配置与任务快照的字段差异见[结构化载荷](json_contracts.md#智能体配置与受理策略)。
