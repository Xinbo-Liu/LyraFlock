<!-- GENERATED: scripts.docs.sync_database_descriptions; DO NOT EDIT -->

# PostgreSQL 工作台账户对象说明

使用 `show --store workbench_accounts <完整身份>` 查询下列对象。连接实例的参数和权限见
[现场检查和同步](README.md#现场检查和同步)。

说明摘要：`sha256:ec7dc103918f4694eeca964388feae7879b75f232e25e337283e08deaf804441`。已登记对象：61。

展开表下的安装定义可查看字段类型、可空性、默认值、约束和索引。未限定名称使用本域命名空间。摘录仅用于查阅，不能单独执行。

## 命名空间

### `wb_identity`

存储工作台账号、浏览器会话和原始操作主体。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

## 表

### `account`

工作台账号、凭据和账号预算。稳定账号标识关联会话，凭据和授权修订独立维护。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE account (
        account_ref TEXT COLLATE "C" PRIMARY KEY, username TEXT COLLATE "C" NOT NULL UNIQUE,
        organization_context_ref TEXT COLLATE "C" NOT NULL, department_ref TEXT COLLATE "C" NOT NULL,
        role TEXT COLLATE "C" NOT NULL CHECK(role IN ('platform_admin','organization_admin','member')),
        enabled SMALLINT NOT NULL CHECK(enabled IN (0,1)),
        authorization_space_ref TEXT COLLATE "C" NOT NULL, password_hash TEXT COLLATE "C" NOT NULL,
        credential_revision BIGINT NOT NULL CHECK(credential_revision>0),
        authorization_revision BIGINT NOT NULL CHECK(authorization_revision>0),
        login_window_at BIGINT NOT NULL,
        login_attempts INTEGER NOT NULL CHECK(login_attempts>=0)
    );
```

</details>

### `account_audit`

工作台账户变更的事务审计。已提交动作与账号修订在同一事务落库，平台管理员可按反馈号或账号查询最近七天的记录。

定义与读写实现：[account_audit.py](../../src/business_workbench/account_audit.py)；[accounts.py](../../src/business_workbench/accounts.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE account_audit (
        audit_ref TEXT COLLATE "C" PRIMARY KEY, occurred_at BIGINT NOT NULL,
        trace_id TEXT COLLATE "C" NOT NULL, actor_ref TEXT COLLATE "C",
        account_ref TEXT COLLATE "C" NOT NULL REFERENCES account(account_ref),
        action TEXT NOT NULL CHECK(action IN ('account_created','identity_changed','password_changed','password_reset')),
        previous_revision BIGINT NOT NULL CHECK(previous_revision>=0),
        revision BIGINT NOT NULL CHECK(revision=previous_revision+1),
        UNIQUE(account_ref,action,revision));
CREATE INDEX account_audit_time ON account_audit(occurred_at DESC,audit_ref DESC);
CREATE INDEX account_audit_trace ON account_audit(trace_id);
```

</details>

### `login_budget`

实例级防滥用窗口；每账号预算保存在账号行，二者在同一短事务占用。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE login_budget (
        singleton SMALLINT PRIMARY KEY CHECK(singleton=1),
        window_at BIGINT NOT NULL, attempts INTEGER NOT NULL CHECK(attempts>=0)
    );
```

</details>

### `mcp_preference`

每个账号按组织分别保存的 MCP 服务默认选择，供聊天初始化服务选择；实际调用仍核对当前服务状态与授权。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)；[plugins.py](../../src/business_workbench/plugins.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE mcp_preference (
    account_ref TEXT COLLATE "C" NOT NULL REFERENCES account(account_ref),
    organization_context_ref TEXT COLLATE "C" NOT NULL, plugin_id TEXT COLLATE "C" NOT NULL,
    PRIMARY KEY(account_ref,organization_context_ref,plugin_id)
);
```

</details>

### `operation_origin`

受理候选与原主体及权限上限的不可变绑定；控制库实际受理摘要选择唯一候选，后台不得用当前登录替换。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE operation_origin (
        operation_ref TEXT COLLATE "C" NOT NULL, request_digest BYTEA NOT NULL CHECK(octet_length(request_digest)=32),
        account_ref TEXT COLLATE "C" NOT NULL REFERENCES account(account_ref),
        organization_context_ref TEXT COLLATE "C" NOT NULL,
        authorization_space_ref TEXT COLLATE "C" NOT NULL, department_ref TEXT COLLATE "C" NOT NULL,
        role TEXT COLLATE "C" NOT NULL, scope_refs TEXT COLLATE "C" NOT NULL, bound_at BIGINT NOT NULL,
        PRIMARY KEY(operation_ref,request_digest)
    );
```

</details>

### `session`

按稳定账号外键保存浏览器会话。Cookie 只保存随机凭据，数据库保存摘要、CSRF、双修订和截止时间。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE session (
        session_ref TEXT COLLATE "C" PRIMARY KEY, token_digest TEXT COLLATE "C" NOT NULL UNIQUE,
        account_ref TEXT COLLATE "C" NOT NULL REFERENCES account(account_ref), csrf_token TEXT COLLATE "C" NOT NULL,
        credential_revision BIGINT NOT NULL, authorization_revision BIGINT NOT NULL,
        created_at BIGINT NOT NULL, used_at BIGINT NOT NULL,
        expires_at BIGINT NOT NULL
    );
CREATE INDEX session_expiry ON session(expires_at);
CREATE INDEX session_account ON session(account_ref,created_at);
```

</details>

### `session_revocation`

已撤销工作台会话的引用及发生时刻，用于明确撤销与恢复后核验。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE session_revocation (
        session_ref TEXT COLLATE "C" PRIMARY KEY, revoked_at BIGINT NOT NULL
    );
```

</details>

## 字段

### `account.account_ref`

账号稳定主键；改密、身份调整和停用均保留其资料归属与原操作责任。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account.authorization_revision`

组织、部门、角色或启停状态变化时递增，旧浏览器会话必须重新认证。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account.authorization_space_ref`

账号授权分区。跨组织变更时轮换，修改密码不会改变历史操作主体。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account.credential_revision`

密码修订号；重置或修改密码递增并撤销该账号全部会话，不改变业务权限。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account.department_ref`

服务端管理的当前部门引用；资料读取仍受当前组织和 ACL 限制。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account.enabled`

账号启停事实；停用撤销其全部会话，后台操作重新核对该事实。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account.login_attempts`

该账号当前窗口的尝试数，每分钟最多五次；成功登录或改密只重置此账号预算。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account.login_window_at`

该账号登录及改密失败预算窗口起点，UTC Unix epoch 微秒整数。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account.organization_context_ref`

当前组织由服务端确定。浏览器自报的组织不能替换此值。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account.password_hash`

包含参数和盐的 Argon2id 密码编码哈希；不保存明文密码，验证使用相同编码参数。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account.role`

固定角色：平台管理员可管理和读取全部资料，组织管理员可管理和读取本组织全部资料，普通成员按资料分享范围访问。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account.username`

全实例唯一的工作台登录名。会话和任务归属使用稳定账号标识。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `account_audit.account_ref`

变更目标的稳定账号外键，供管理员筛选该账号的历史。

定义与读写实现：[account_audit.py](../../src/business_workbench/account_audit.py)；[accounts.py](../../src/business_workbench/accounts.py)。

### `account_audit.action`

已提交的动作类别，区分创建账号、身份调整、自助改密和密码重置。

定义与读写实现：[account_audit.py](../../src/business_workbench/account_audit.py)；[accounts.py](../../src/business_workbench/accounts.py)。

### `account_audit.actor_ref`

会话主体的稳定账号键。宿主初始化、恢复或重置凭据时为空。

定义与读写实现：[account_audit.py](../../src/business_workbench/account_audit.py)；[accounts.py](../../src/business_workbench/accounts.py)。

### `account_audit.audit_ref`

单次已提交变更的稳定审计引用，同一时刻的多条记录以该引用区分。

定义与读写实现：[account_audit.py](../../src/business_workbench/account_audit.py)；[accounts.py](../../src/business_workbench/accounts.py)。

### `account_audit.occurred_at`

服务端记录动作发生的 UTC 微秒时间，用于排序与七天保留窗口。

定义与读写实现：[account_audit.py](../../src/business_workbench/account_audit.py)；[accounts.py](../../src/business_workbench/accounts.py)。

### `account_audit.previous_revision`

该动作提交前的修订号。创建账号时为零，身份调整与凭据动作分别使用授权修订和凭据修订。

定义与读写实现：[account_audit.py](../../src/business_workbench/account_audit.py)；[accounts.py](../../src/business_workbench/accounts.py)。

### `account_audit.revision`

提交后的修订号，等于前一个修订号加一。与目标账号和动作组成唯一键。

定义与读写实现：[account_audit.py](../../src/business_workbench/account_audit.py)；[accounts.py](../../src/business_workbench/accounts.py)。

### `account_audit.trace_id`

工作台请求的服务端反馈号。宿主发起的维护操作由服务端生成独立反馈号。

定义与读写实现：[account_audit.py](../../src/business_workbench/account_audit.py)；[accounts.py](../../src/business_workbench/accounts.py)。

### `login_budget.attempts`

实例当前窗口的尝试总数，每分钟最多六十次；单账号成功不清零实例预算。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `login_budget.singleton`

实例防滥用预算唯一行；独立于每账号失败预算，未知用户名不会创建新预算行。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `login_budget.window_at`

当前登录预算窗口的起始时刻，以 UTC Unix epoch 微秒整数保存。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `mcp_preference.account_ref`

稳定账号主键，引用 account.account_ref；读取与修改均从当前会话确定账号。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `mcp_preference.organization_context_ref`

保存选择时账号所属的组织，与账号及服务标识共同确定一项偏好；跨组织后只读取当前组织的选择，原组织偏好仍保留。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `mcp_preference.plugin_id`

MCP 服务目录中的服务标识；存在该行表示默认选中，取消选择删除该行，服务暂不可用不删除偏好。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)；[plugins.py](../../src/business_workbench/plugins.py)。

### `operation_origin.account_ref`

受理操作时已认证的工作台账户引用，后续归属查询使用原值。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `operation_origin.authorization_space_ref`

受理候选绑定的原授权分区。账号转入其他组织后，旧操作仍受原分区约束。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `operation_origin.bound_at`

来源绑定写入时刻，以 UTC Unix epoch 微秒整数保存。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `operation_origin.department_ref`

受理候选时固定的部门权限上限。后续调动不扩展旧操作的可用权限。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `operation_origin.operation_ref`

已受理知识操作的引用；与 request_digest 共同定位原始调用绑定。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `operation_origin.organization_context_ref`

受理时已核验的组织上下文引用；防止工作台操作跨组织换绑。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `operation_origin.request_digest`

该操作完整规范请求的 32 字节 SHA-256；不同请求摘要不能沿用原操作来源。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `operation_origin.role`

受理时的原管理角色上限；后台同时检查当前管理角色。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `operation_origin.scope_refs`

受理时的业务范围集合，按规范排序 JSON 保存；后台使用原范围与当前范围交集。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session.account_ref`

关联会话所属账号的稳定外键。账号关联须使用此引用，修订号只在对应账号内解释。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session.authorization_revision`

会话签发时授权修订；须与所属账号当前授权修订一致。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session.created_at`

会话建立时刻，UTC Unix epoch 微秒整数；绝对会话期限从此时计算。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session.credential_revision`

会话签发时密码修订；须与所属账号当前密码修订一致。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session.csrf_token`

与当前会话绑定的 CSRF 校验值；修改请求须与对应 Header 一致，不作为账户密码。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session.expires_at`

会话的绝对到期时刻，以 UTC Unix epoch 微秒整数保存。会话持续活动时同样受八小时上限约束。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session.session_ref`

浏览器会话的稳定公开引用；Cookie 凭据摘要与该引用分开保存。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session.token_digest`

随机浏览器 Cookie Token 的 UTF-8 字节 SHA-256，保存完整小写十六进制文本用于查找会话；原始 Cookie Token 不入库。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session.used_at`

最近有效使用时刻，UTC Unix epoch 微秒整数；空闲期限据此判断。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session_revocation.revoked_at`

撤销发生时刻，以 UTC Unix epoch 微秒整数保存。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session_revocation.session_ref`

已明确撤销的浏览器会话引用；用于查询撤销事实，不保存凭据。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

## 索引

### `account_audit_time`

按发生时刻与审计引用倒序读取最新记录，并支持时间窗口清理。

定义与读写实现：[account_audit.py](../../src/business_workbench/account_audit.py)；[accounts.py](../../src/business_workbench/accounts.py)。

### `account_audit_trace`

由工作台反馈号定位对应的账号变更。

定义与读写实现：[account_audit.py](../../src/business_workbench/account_audit.py)；[accounts.py](../../src/business_workbench/accounts.py)。

### `session_account`

按账号和创建时间读取有限会话，签发时只淘汰本账号超过上限的会话。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

### `session_expiry`

按浏览器会话绝对到期时刻清理过期记录，不延长空闲或绝对有效期。

定义与读写实现：[accounts.py](../../src/business_workbench/accounts.py)。

## 约束

### `account_audit.account_audit_account_ref_fkey`

账户审计的 account_ref 引用 wb_identity.account(account_ref)，指向被操作账户；actor_ref 另记操作者且不由此外键约束。仍有审计引用时不能直接物理删除被操作账户。

定义与读写实现：[account_audit.py · AUDIT_DDL](../../src/business_workbench/account_audit.py#L14)。

### `operation_origin.operation_origin_account_ref_fkey`

操作受理来源以 account_ref 引用 wb_identity.account(account_ref)，保存原受理主体的账户归属；仍有来源记录引用时不能直接物理删除该账户。

定义与读写实现：[accounts.py · POSTGRES_DDL](../../src/business_workbench/accounts.py#L46)。

### `session.session_account_ref_fkey`

浏览器会话以 account_ref 引用 wb_identity.account(account_ref)，绑定登录账户的稳定身份；仍有会话引用时不能直接物理删除该账户。

定义与读写实现：[accounts.py · POSTGRES_DDL](../../src/business_workbench/accounts.py#L46)。
