<!-- GENERATED: scripts.docs.sync_database_descriptions; DO NOT EDIT -->

# PostgreSQL 上传暂存对象说明

使用 `show --store workbench_uploads <完整身份>` 查询下列对象。连接实例的参数和权限见
[现场检查和同步](README.md#现场检查和同步)。

说明摘要：`sha256:3a490f21b89e7053dade337f4a2ae42097db0764d657534218166ac0f4853565`。已登记对象：42。

展开表下的安装定义可查看字段类型、可空性、默认值、约束和索引。未限定名称使用本域命名空间。摘录仅用于查阅，不能单独执行。

## 命名空间

### `wb_upload`

工作台上传暂存 PostgreSQL；接收、交接发布与副本清理通过上传账本事务协调，不作为解析构建状态来源。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

## 表

### `upload`

工作台文件接收与导入交接的暂存身份。仅管理接收租约、请求、暂存对象与交接清单，解析、构建和删除事实仍从知识控制服务读取。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE upload (
        upload_ref TEXT COLLATE "C" PRIMARY KEY, operation_ref TEXT COLLATE "C" NOT NULL UNIQUE,
        space_ref TEXT COLLATE "C" NOT NULL, account_ref TEXT COLLATE "C" NOT NULL,
        audience_kind TEXT COLLATE "C" NOT NULL CHECK(audience_kind IN ('organization_private','platform_public')),
        request_bytes BYTEA NOT NULL, object_refs TEXT COLLATE "C" NOT NULL,
        size_bytes BIGINT NOT NULL CHECK(size_bytes>=0),
        created_at BIGINT NOT NULL, expires_at BIGINT NOT NULL,
        state TEXT COLLATE "C" NOT NULL, revision BIGINT NOT NULL,
        confirmed_access_revision TEXT COLLATE "C" NOT NULL,
        content_digest TEXT COLLATE "C", failure_code TEXT COLLATE "C", receiver_ref TEXT COLLATE "C",
        receiver_expires_at BIGINT,
        manifest_bytes BYTEA,
        publication_ref TEXT COLLATE "C", publication_epoch BIGINT NOT NULL DEFAULT 0,
        publication_expires_at BIGINT,
        CHECK ((publication_ref IS NULL) = (publication_expires_at IS NULL))
    );
CREATE INDEX upload_expiry ON upload(expires_at);
CREATE INDEX upload_account_space ON upload(account_ref,space_ref,upload_ref);
```

</details>

### `upload_cleanup`

按治理操作固定清理范围和持久修订；失败后仅同范围续接，不因墙钟到期自动解锁。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE upload_cleanup (
        operation_ref TEXT COLLATE "C" PRIMARY KEY, space_ref TEXT COLLATE "C" NOT NULL,
        scope_digest TEXT COLLATE "C" NOT NULL, scope_bytes BYTEA NOT NULL,
        cleanup_revision BIGINT NOT NULL CHECK(cleanup_revision>=1), target_refs BYTEA NOT NULL,
        state TEXT COLLATE "C" NOT NULL CHECK(state IN ('preparing','logical_complete')),
        record_inventory_digest TEXT COLLATE "C", entry_inventory_digest TEXT COLLATE "C"
    );
CREATE INDEX upload_cleanup_space ON upload_cleanup(space_ref);
```

</details>

### `upload_maintenance`

上传清理的持久控制行；独立回读证据使用该行修订号，不以墙钟替代。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE upload_maintenance (
        singleton SMALLINT PRIMARY KEY CHECK(singleton=1), cleanup_revision BIGINT NOT NULL CHECK(cleanup_revision>=0),
        active_operation_ref TEXT COLLATE "C" REFERENCES upload_cleanup(operation_ref),
        fence_epoch BIGINT NOT NULL DEFAULT 0 CHECK(fence_epoch>=0)
    );
```

</details>

## 字段

### `upload.account_ref`

创建上传的工作台账户引用；列表和交接只能在原账户范围内执行。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.audience_kind`

受理上传时服务端核对的空间受众；重试按原受众生成清单，不从新会话或安装组织推断。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.confirmed_access_revision`

用户确认导入时采用的目标空间访问修订号文本；交接前与控制面原条件核对。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.content_digest`

上传文件原始字节的 SHA-256，表示导入清单中的对象身份。接收完成后按 sha256: 加十六进制保存，此前为空。清单与数据库文件各有自己的摘要。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.created_at`

写入上传登记时的 UTC Unix epoch 微秒。登记进入 awaiting_content，初始暂存截止为登记后 24 小时。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.expires_at`

暂存截止的 UTC Unix epoch 微秒。后台交接状态或失败原因变化时，截止至少延至该次更新后 24 小时。到期维护同时核对接收和发布租约，以及公共资料同批待交接的文件。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.failure_code`

接收或交接失败的固定安全代码；未失败时可为空，不保存原始异常或敏感路径。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.manifest_bytes`

完整接收后生成的单文件导入清单规范字节。导入、发布和恢复时按原登记重建清单并逐字节核对。接收完成前为空。私有初始资料的待结算规则收件可在原件清理后继续保留，此时清单为空，规则引用保留至结算后的到期维护。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)；[upload_contracts.py](../../src/business_workbench/upload_contracts.py)。

### `upload.object_refs`

上传受理时固定的来源、版本及关联对象引用 JSON 对象；更新沿用原来源并创建新版本，与导入清单共用身份。规则收件仅适用于私有初始资料：pending_rule_ref 标识待结算收件，结算后由 offered_rule_ref 保留原规则，rule_publication_ref 记录实际发布引用；这些回执不依赖暂存正文，不决定资料正式归属。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.operation_ref`

该上传预留的知识导入操作引用，全表唯一；提交后以同一操作核对受理结果。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.publication_epoch`

发布租约的单调代次；与引用共同隔离已过期的文件发布任务。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.publication_expires_at`

发布租约截止，以 UTC Unix epoch 微秒整数保存；大文件复制不占用数据库事务。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.publication_ref`

当前宿主发布租约引用。最终文件重命名前重新核验租约，过期任务须保留后继任务的租约。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.receiver_expires_at`

接收者租约截止，以 UTC Unix epoch 微秒整数保存；与 receiver_ref 共同判断接收所有权。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.receiver_ref`

当前文件接收者租约引用；无人接收或租约结束时为空，清理不得删除仍由有效接收者持有的对象。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.request_bytes`

上传请求的规范 JSON 字节。重复登记核对原字节，导入和恢复还核对编码、操作引用和登记大小。重新确认的访问修订单独保存。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)；[upload_contracts.py](../../src/business_workbench/upload_contracts.py)。

### `upload.revision`

暂存状态修订号；接收、确认和清理以原修订比较并交换，防止覆盖并发结果。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.size_bytes`

上传登记的原件字节数，用于事务内的实例配额统计。恢复完整原件时，实际读取的字节数与清单中的大小须一致。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)；[storage_validation.py](../../src/business_workbench/storage_validation.py)。

### `upload.space_ref`

本次导入的目标知识空间引用；请求及清单均须绑定同一空间。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.state`

文件接收及交接状态；由 UploadStore 合法转换写入，不表示解析、构建或业务删除状态。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload.upload_ref`

本次暂存上传的稳定服务端引用，用于接收、状态查询和交接，不是最终来源引用。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload_cleanup.cleanup_revision`

首次领取本范围时由控制行分配的持久单调修订，后续观察保持不变。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_cleanup.entry_inventory_digest`

独立文件检查确认原范围无受管条目的摘要。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_cleanup.operation_ref`

原治理操作引用；缓存和答案投影义务共享同一实际清理范围。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_cleanup.record_inventory_digest`

独立数据库回读确认原范围无记录的摘要。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_cleanup.scope_bytes`

已生效原治理绑定与可选材料来源版本的规范 JSON；用于阻止旧权限重插入。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_cleanup.scope_digest`

规范治理范围字节的 SHA-256，独立观察必须保持相同范围。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_cleanup.space_ref`

范围所属知识空间，禁止跨空间套用旧清理栅栏。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_cleanup.state`

preparing 表示文件或记录仍待清理；logical_complete 不单独表示物理擦除完成。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_cleanup.target_refs`

首次领取时固定的上传引用集合，供中断续接校验。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_maintenance.active_operation_ref`

当前持有持久写入栅栏的原治理操作；只有原操作完成逻辑与物理验证后释放。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_maintenance.cleanup_revision`

为首次领取的治理范围分配持久单调修订；独立观察不递增此计数。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload_maintenance.fence_epoch`

每次领取或续接递增的 CAS 代次，拒绝迟到维护动作。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_maintenance.singleton`

清理控制唯一行，固定为 1。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

## 索引

### `upload_account_space`

在已认证账户和知识空间范围内稳定列举上传引用。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

### `upload_cleanup_space`

新增上传按空间检查已清除范围，防止旧权限下重新出现记录。

定义与读写实现：[upload_maintenance.py](../../src/business_workbench/upload_maintenance.py)。

### `upload_expiry`

按上传暂存截止选择清理候选；实际清理与内容发布共用写事务，并核对接收者租约。

定义与读写实现：[uploads.py](../../src/business_workbench/uploads.py)。

## 约束

### `upload_maintenance.upload_maintenance_active_operation_ref_fkey`

active_operation_ref 有值时引用 wb_upload.upload_cleanup(operation_ref)，持久写入栅栏必须绑定已登记清理操作；空值表示没有活动操作，解除引用前不能物理删除对应清理记录。

定义与读写实现：[upload_maintenance.py · CLEANUP_DDL](../../src/business_workbench/upload_maintenance.py#L22)。
