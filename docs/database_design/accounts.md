# 账号与会话身份

账号换了组织，旧会话还能打开吗？这里说明登录凭据、组织关系和浏览器会话分别存在哪里，以及系统如何记录账号撤销、审计事件和登录限制。

[数据域](overview.md) · [身份用例](../module_design/identity.md) · [账号存储](../../src/business_workbench/accounts.py)

## ER-02 组织、账号和授权分区

```mermaid
flowchart TB
    S["session"] -->|account_ref| A["account"]
    R["session_revocation"] -.->|撤销时的 session_ref| S
    L["login_budget"] -.->|同事务占用两级预算| A
    U["account_audit"] -->|被操作的 account_ref| A
    U -.->|可空的 actor_ref| A
    P["mcp_preference"] -->|account_ref| A
    G["operation_origin"] -->|account_ref| A
    G ==>|操作标识和请求摘要| K["kb_control.operation"]
    A -.->|authorization_space_ref| C["app_core.conversations"]
```

站点在 `wb_identity` 中直接记录账号所属的组织和部门，没有单独指向组织树的外键。账号标识用户，组织限定管理范围。即使账号不变，用户在不同组织中的数据也由授权分区隔离。判断一个人能访问哪些会话时，不能只看显示名、用户名或目录记录。

## 读写与生命周期

- [`account`](../database_descriptions/workbench_accounts.md#account) 是管理命令与登录读取的共同对象。`account_ref` 稳定，用户名唯一。凭据变更递增 `credential_revision`，组织、部门、角色或启用状态的有效变化递增 `authorization_revision`。组织改变时再生成新分区。停用保留历史责任主体。管理写入核对受管账号修订并保护最后一名平台管理员。
- [`login_budget`](../database_descriptions/workbench_accounts.md#login_budget) 记录全实例窗口，与账号行上的尝试窗口在同一短事务占用。登录验证读取候选后在存储事务外处理口令，发放会话再核对当前状态。窗口滚动更新计数，避免单次验证长期持锁。
- [`session`](../database_descriptions/workbench_accounts.md#session) 按令牌摘要定位，绑定账号、两种修订、活动和失效时刻。签发、读取、续活、清理按[会话入口](../../src/business_workbench/security.py)区分。`session_expiry` 服务到期清理，`session_account` 支持按账号撤销。日志和示例不包含会话令牌、CSRF 值或口令摘要。
- [`session_revocation`](../database_descriptions/workbench_accounts.md#session_revocation) 保存明确撤销的会话标识和时刻，独立于活动会话的生命周期。检查撤销或恢复后的凭据时读取，不能因为活动行消失就把撤销证据一起删掉。它没有指向活动会话的外键。
- [`operation_origin`](../database_descriptions/workbench_accounts.md#operation_origin) 在管理操作受理前绑定候选身份，键为操作标识和规范请求摘要。在控制库确认实际摘要后，`AccountOperationReader` 按两项定位原账号与授权上限，拒绝不匹配或已不可用的主体。候选存在不代表控制库受理成功。
- [`account_audit`](../database_descriptions/workbench_accounts.md#account_audit) 由[审计写入器](../../src/business_workbench/account_audit.py)随账号动作共同提交。操作对象有外键，操作者引用允许为空。时间与跟踪索引支持平台管理员按账号或反馈号查看近期事件。查询窗口不构成删除期限。
- [`mcp_preference`](../database_descriptions/workbench_accounts.md#mcp_preference) 由账号服务保存，键为账号、组织和插件。新会话读取偏好，修改选择时增减记录。实例停用、授权变化或组织变化后，旧偏好不能授权新调用。工具授权另见[MCP](../module_design/tools.md)。

## 调岗与重复写入

两个管理员同时读取同一修订后，仅仍满足 `expected_authorization_revision` 的变更可提交。账号更新、旧会话撤销和审计追加使用同一事务。客户端遇到冲突先刷新，避免把别人的最新设置覆盖。账号重新加入原组织时也不复用原分区。后台任务按受理身份与当前权限复核，后续登录不能转移任务所有权。

[事务示例](../../tests/integration/business_workbench/test_account_transactions.py)与[账号结构约束](../../tests/integration/business_workbench/test_account_schema_transactions.py)用于定位行为。备份和恢复还须遵守[同版本数据要求](operations.md)。
