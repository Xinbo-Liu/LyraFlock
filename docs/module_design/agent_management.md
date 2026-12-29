# M02 智能体管理

智能体可以归个人、组织或平台管理。用户能看到哪个版本，取决于目录和发布状态。执行任务时，系统还会检查当时的权限。下文说明保存草稿、试用、发布和切换版本分别会改动哪些记录。要在工作台上实际操作，请看[创建自己的智能体](../getting_started.md#创建自己的智能体)。

[模块导航](../README.md#核心模块) · [版本与选择表](../database_design/agents.md) · [配置样例](../database_design/json_contracts.md#智能体配置与受理策略)

管理员和个人在同一工作台维护角色。目录负责“选哪一个版本”，执行策略负责“这个版本在本轮可以做什么”。智能体名称、图标、职责、指令和能力要求来自版本配置。具体的模型连接和密钥由站点配置负责。

<a id="创建管理和使用是三次判断"></a>

## 谁能创建、管理和使用智能体

[AgentOwner](../../src/app/application/agents/directory.py) 分别用 `assign`、`manages` 和 `permits` 判断能否指定归属、管理智能体和使用智能体。[工作台路由](../../src/business_workbench/agents.py)只根据当前会话创建 `AgentActor`。

| 范围 | 允许创建和管理                                                     | 使用限制                                                           |
|------|--------------------------------------------------------------------|--------------------------------------------------------------------|
| 平台 | 平台管理员                                                         | 必须存在启用的已发布版本，并满足配置中的账号限制                   |
| 组织 | 本组织的组织管理员或平台管理员。只有平台管理员可为其他组织指定归属 | 当前组织必须相同，再检查账号限制。跨组织管理不等于跨组织试用或执行 |
| 个人 | 当前账号只在自己的授权分区内管理                                   | 创建者与分区同时相符，禁止通过 `permitted_accounts` 共享私人智能体 |

管理员离开组织后，组织的智能体仍归组织所有。个人智能体仍与原来的授权分区绑定。目录可以提供管理信息和使用信息，普通用户只会看到自己有权查看的内容。

收藏后，可以在[智能体目录](../../frontend/src/agents/AgentDirectory.tsx)中用“我的收藏”筛选。收藏不会改变访问权限或首页的卡片顺序。首页按目录顺序显示前四个可用且已有发布资料的智能体。“最近使用”则按上次使用时间由近到远排列。

## 草稿、试用与发布

```mermaid
stateDiagram-v2
    [*] --> Draft: 创建初稿
    Draft --> Draft: 保存或从历史恢复
    Draft --> Published: 发布当前草稿
    Published --> Pending: 保存新草稿或恢复旧内容
    Pending --> Pending: 再编辑
    Pending --> Published: 发布草稿
    Published --> Disabled: 停用
    Pending --> Disabled: 停用原发布版本
    Disabled --> Disabled: 保存或恢复
    Disabled --> Published: 发布当前草稿
```

图中状态由指针和 `enabled` 推导。`Pending` 表示已经有新草稿，普通使用者仍可使用先前发布的版本。试用不改变状态。受权管理者用 `preview=true` 选择当前草稿，组织归属仍须匹配。草稿变化后，旧试用引用会遇到 `agent_version_changed`。常规新任务只能接受当前启用的已发布版本。

1. `POST /agents` 的 `operation_id` 格式为 `agent_` 加 32 个小写十六进制字符，成为稳定标识。相同所有者和首版内容的重复提交读取已有编辑器。归属或内容冲突时拒绝。
2. `GET /agents/{agent_id}` 加载编辑资料。`PUT` 接受 `expected_revision` 和一个动作。`save` 携带新配置，`restore` 携带历史版本号，`publish` 与 `disable` 不夹带配置。字段互斥及长度检查见[请求模型](../../src/app/schemas/agents.py)。
3. [目录事务](../../src/app/infrastructure/agent_directory.py)在写锁内核对管理权与修订，变更指针并追加审计。版本、目录和选择修订的连续例子见[编号示例](../database_design/agents.md#三种编号如何一起变化)。编辑冲突先刷新再比较草稿，不能换一个修订号直接重发原请求。
4. `GET/PUT /conversations/{conversation_id}/agent` 管理会话默认值。相同选择的重复设置不会额外递增选择修订。目标失效可能得到 `unavailable`，要求重新选择。`PUT /agents/{agent_id}/favorite` 只影响偏好。

## 一次切换怎样影响任务

```mermaid
sequenceDiagram
    participant UI as 两个窗口
    participant Dir as 目录和会话选择
    participant Admit as 受理事务
    participant Run as 已受理任务
    UI->>Dir: 窗口甲读取选择修订 r
    UI->>Dir: 窗口乙改为版本 B，提交 r
    Dir-->>UI: 新选择修订
    UI->>Admit: 窗口甲仍按 r 发送 A
    Admit->>Dir: 锁内复核选择、版本和策略
    Dir-->>Admit: 选择已变
    Admit-->>UI: 返回冲突，重新核对选择后由用户决定
    Run->>Dir: 重新核对原发布版本的权限上限
    Dir-->>Run: 继续采用原指令或阻止执行
```

[受理策略](../../src/app/application/agents/policy.py)把选定版本绑定为 `AgentPolicy`。角色指令、能力、知识上限、工具和 MCP 范围、协作模式及预算一起固定。实际权限还取决于本轮使用者、部署能力与本次选择。必需能力无法提供时返回明确的不可用原因。超时、模型调用、工具调用和委派预算分别取宿主与配置上限的较小值。

[智能体编辑器](../../frontend/src/agents/AgentBindings.tsx)中，「沿用使用者的选择」不附加资料限制。选择「仅允许已绑定空间和文档」后，空绑定列表表示关闭检索。绑定某个空间时不勾选文档，表示允许使用该空间内当前有权查看的已发布资料。勾选文档则进一步限制到这些文档。

聊天输入区依据[使用状态](../../src/app/schemas/agents.py)中的 `inherit`、`restricted` 或 `disabled` 提示范围。清空聊天中的文档选择不会修改智能体配置。受限时，未指定空间使用首个绑定空间，未指定文档沿用相应绑定。显式越界会被拒绝，明确关闭检索则保持关闭。选择范围仍需经过实际读取时的权限检查。

[解析逻辑](../../src/app/infrastructure/agent_directory.py)的 `resolve_agent` 在 `accepted=True` 时允许按原发布记录读取旧版本，前提是当前版本仍可用、原版本确曾发布、账号仍满足条件且旧范围没有超出当前上限。更新角色措辞与缩小知识、工具或 MCP 范围因而有不同效果。执行中禁止把原任务改成另一个智能体以绕过拒绝。

## 如何新增一个角色

先在个人草稿中试用，看看智能体是否能按设定的职责完成工作。确认后，在目标范围内单独创建并发布智能体。如果希望新实例安装时就有这个智能体，请修改[首装定义](../../src/app/application/agents/defaults.py)，并检查[初始数据生成](../../src/app/infrastructure/agent_directory_ddl.py)以及工作台上的实际显示。初次安装时预置多少个智能体，与首页显示多少张常用卡片分别设置。只添加角色名称不会启用模型、工具或资料访问权限。

**核对依据**　[目录并发与授权](../../tests/integration/tasks/test_agent_directory.py)、[工作台接口](../../tests/integration/business_workbench/test_agent_api.py)、[策略约束](../../tests/unit/tasks/test_agent_policy.py)、[文档选择与范围提示](../../frontend/src/chat/MessageFiles.test.tsx)。
