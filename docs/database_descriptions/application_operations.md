<!-- GENERATED: scripts.docs.sync_database_descriptions; DO NOT EDIT -->

# PostgreSQL 应用运维对象说明

使用 `show --store application_operations <完整身份>` 查询下列对象。连接实例的参数和权限见
[现场检查和同步](README.md#现场检查和同步)。

说明摘要：`sha256:2b68e6d8780c131389450916dcd8699976ab2a502c70a9c64e4df9df694d6df6`。已登记对象：52。

展开表下的安装定义可查看字段类型、可空性、默认值、约束和索引。未限定名称使用本域命名空间。摘录仅用于查阅，不能单独执行。

## 命名空间

### `app_ops`

应用实例的身份、结构登记、容量采样、恢复发布及物理清退证据；由原安装迁移角色持有，与业务正文分域。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[application_postgres.py · application_grant_statements](../../scripts/operations/runtime/application_postgres.py#L128)。

## 表

### `capacity_sample`

宿主对原 PGDATA 所在磁盘的最新容量采样；应用结合逻辑库大小判定存储容量。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[capacity.py](../../src/app/infrastructure/postgres/capacity.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_ops.capacity_sample (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1), instance_id TEXT NOT NULL,
        disk_total_bytes BIGINT NOT NULL CHECK (disk_total_bytes > 0),
        disk_free_bytes BIGINT NOT NULL CHECK (disk_free_bytes >= 0 AND disk_free_bytes <= disk_total_bytes),
        observed_at_us BIGINT NOT NULL);
```

</details>

### `database_identity`

实例与发布状态的唯一控制行；连接验证实例、数据库和存储代次，运行及只读身份只接受 ready。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[connection.py](../../src/app/infrastructure/postgres/connection.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_ops.database_identity (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        instance_id TEXT NOT NULL, database_id TEXT NOT NULL UNIQUE,
        storage_generation TEXT NOT NULL, deployment_kind TEXT NOT NULL
            CHECK (deployment_kind IN ('production','workbench')),
        state TEXT NOT NULL CHECK (state IN ('unpublished','ready','maintenance')),
        created_at_us BIGINT NOT NULL,
        preparation_digest TEXT CHECK (preparation_digest ~ '^sha256:[0-9a-f]{64}$'));
```

</details>

### `governance_receipts`

数据库已经采用的外部删除与知识撤销事实；恢复及后续重放不得退回较旧高水位。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_governance.py · recovery_governance_checkpoint](../../src/app/infrastructure/storage/recovery/postgres_governance.py#L39)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_ops.governance_receipts (
        kind TEXT PRIMARY KEY CHECK(kind IN ('conversation_deletion','knowledge_revocation')),
        revision BIGINT NOT NULL CHECK(revision>=0), record_digest TEXT NOT NULL,
        observed_at_us BIGINT NOT NULL);
```

</details>

### `physical_erasure_runs`

专用维护角色对关系文件与在线 WAL 的物理清退记录；按域、操作和数据库身份持续对账。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_erasure.py · PostgresPhysicalErasure](../../src/app/infrastructure/storage/postgres_erasure.py#L73)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_ops.physical_erasure_runs (
        domain TEXT NOT NULL CHECK(domain IN ('app_core','wb_upload','wb_ocr')),
        operation_ref TEXT NOT NULL, cleanup_revision BIGINT NOT NULL CHECK(cleanup_revision>=1),
        database_identity_digest TEXT NOT NULL, relation_inventory BYTEA NOT NULL,
        wal_fence TEXT, completed_at_us BIGINT, evidence_manifest BYTEA,
        PRIMARY KEY(domain,operation_ref,database_identity_digest));
```

</details>

### `publication_runs`

候选发布的事务回执；与 ready 状态同事务提交，提交结果未知时据此对账。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[service.py](../../scripts/operations/storage_generation/service.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_ops.publication_runs (
        publication_ref TEXT PRIMARY KEY, binding_digest TEXT NOT NULL,
        committed_at_us BIGINT NOT NULL, governance_receipt BYTEA NOT NULL);
```

</details>

### `recovery_runs`

物理恢复的候选验收回执，绑定来源备份、治理高水位及持久记录验证；接纳恢复候选时独立核对。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[restore_validation.py · require_restore_evidence](../../scripts/operations/storage_generation/restore_validation.py#L61)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_ops.recovery_runs (
        recovery_ref TEXT PRIMARY KEY, backup_manifest_sha256 TEXT NOT NULL,
        governance_high_watermark BIGINT NOT NULL, started_at_us BIGINT NOT NULL,
        verified_at_us BIGINT, evidence_manifest BYTEA);
```

</details>

### `schema_catalog`

安装完成后实际系统目录的结构、关系持久性、序列定义、行访问策略、所有者与授权摘要；核验时重新读取同一范围，识别版本未变的漂移。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[catalog.py · catalog_fingerprint](../../src/app/infrastructure/postgres/catalog.py#L104)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_ops.schema_catalog (
        domain TEXT PRIMARY KEY REFERENCES app_ops.schema_versions(domain),
        catalog_fingerprint TEXT NOT NULL);
```

</details>

### `schema_versions`

各安装域的结构版本、DDL 制品指纹及存储代次；与实际目录登记共同验证当前结构。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[migration.py](../../src/app/infrastructure/postgres/migration.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_ops.schema_versions (
        domain TEXT PRIMARY KEY CHECK (domain IN ('app_core','wb_identity','wb_upload','wb_ocr','app_ops')),
        schema_version INTEGER NOT NULL CHECK (schema_version > 0), schema_fingerprint TEXT NOT NULL,
        storage_generation TEXT NOT NULL, installed_at_us BIGINT NOT NULL);
```

</details>

## 字段

### `capacity_sample.disk_free_bytes`

同一次磁盘采样的可用字节数，不得小于零或大于总容量。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[capacity.py](../../src/app/infrastructure/postgres/capacity.py)。

### `capacity_sample.disk_total_bytes`

原 PGDATA 所在磁盘的总字节数，必须大于零。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[capacity.py](../../src/app/infrastructure/postgres/capacity.py)。

### `capacity_sample.instance_id`

产生采样的实例引用，读取时必须与当前 database_identity 对应。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[capacity.py](../../src/app/infrastructure/postgres/capacity.py)。

### `capacity_sample.observed_at_us`

容量采样的 UTC Unix 微秒时间；读取拒绝超前超过五秒或陈旧超过六十秒的样本。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[capacity.py](../../src/app/infrastructure/postgres/capacity.py)。

### `capacity_sample.singleton`

最新采样的单例键，固定为 1。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[capacity.py](../../src/app/infrastructure/postgres/capacity.py)。

### `database_identity.created_at_us`

首次安装控制行时的 UTC Unix 微秒时间。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[connection.py](../../src/app/infrastructure/postgres/connection.py)。

### `database_identity.database_id`

逻辑数据库引用；恢复候选沿用来源谱系，并与连接绑定逐次核对。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[connection.py](../../src/app/infrastructure/postgres/connection.py)。

### `database_identity.deployment_kind`

安装职责类型：production 装配共享应用域，workbench 另装配账户、上传和 OCR 域。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[connection.py](../../src/app/infrastructure/postgres/connection.py)。

### `database_identity.instance_id`

当前物理实例引用，必须与连接 Secret 及宿主实例绑定一致。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[connection.py](../../src/app/infrastructure/postgres/connection.py)。

### `database_identity.preparation_digest`

首装准备意图的规范 SHA-256；与结构、初始化和授权共同提交，供原准备操作在中断后核对归属。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[service.py](../../scripts/operations/storage_generation/service.py)。

### `database_identity.singleton`

单例键，固定为 1；所有连接核验和状态发布都定位这一行。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[connection.py](../../src/app/infrastructure/postgres/connection.py)。

### `database_identity.state`

发布状态：unpublished 为待验收候选，ready 允许运行及只读连接，maintenance 限定维护访问。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[connection.py](../../src/app/infrastructure/postgres/connection.py)。

### `database_identity.storage_generation`

当前存储代次引用，与各域版本登记和连接绑定共同限制数据访问。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[connection.py](../../src/app/infrastructure/postgres/connection.py)。

### `governance_receipts.kind`

治理事实类型：conversation_deletion 为会话及工作台删除账本，knowledge_revocation 为知识访问撤销账本。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_governance.py · recovery_governance_checkpoint](../../src/app/infrastructure/storage/recovery/postgres_governance.py#L39)。

### `governance_receipts.observed_at_us`

数据库采用这组治理事实时的 UTC Unix 微秒时间。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_governance.py · recovery_governance_checkpoint](../../src/app/infrastructure/storage/recovery/postgres_governance.py#L39)。

### `governance_receipts.record_digest`

对应高水位的完整账本摘要；相同高水位出现不同摘要时拒绝重放。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_governance.py · recovery_governance_checkpoint](../../src/app/infrastructure/storage/recovery/postgres_governance.py#L39)。

### `governance_receipts.revision`

该类型已采用的高水位；删除账本使用更新时间的 UTC Unix 微秒，知识撤销使用账本修订号。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_governance.py · recovery_governance_checkpoint](../../src/app/infrastructure/storage/recovery/postgres_governance.py#L39)。

### `physical_erasure_runs.cleanup_revision`

本次清理义务的正整数修订；重试时必须与原登记一致。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_erasure.py · PostgresPhysicalErasure](../../src/app/infrastructure/storage/postgres_erasure.py#L73)。

### `physical_erasure_runs.completed_at_us`

独立回读确认旧关系与 WAL 已退休的 UTC Unix 微秒时间；未完成时为空。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_erasure.py · PostgresPhysicalErasure](../../src/app/infrastructure/storage/postgres_erasure.py#L73)。

### `physical_erasure_runs.database_identity_digest`

实例、逻辑数据库和存储代次的组合摘要，隔离同名操作在不同物理实例上的证明。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_erasure.py · PostgresPhysicalErasure](../../src/app/infrastructure/storage/postgres_erasure.py#L73)。

### `physical_erasure_runs.domain`

负责物理清退的正文域，仅接受会话、上传或 OCR 的受管 schema。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_erasure.py · PostgresPhysicalErasure](../../src/app/infrastructure/storage/postgres_erasure.py#L73)。

### `physical_erasure_runs.evidence_manifest`

规范 JSON 字节，保存关系清单摘要、物理目录核验摘要、WAL 退休边界及完成时间；未证明完成时为空。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_erasure.py · PostgresPhysicalErasure](../../src/app/infrastructure/storage/postgres_erasure.py#L73)。

### `physical_erasure_runs.operation_ref`

同一次物理清退操作的稳定引用，重试沿用原关系清单和 WAL 边界。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_erasure.py · PostgresPhysicalErasure](../../src/app/infrastructure/storage/postgres_erasure.py#L73)。

### `physical_erasure_runs.relation_inventory`

规范 JSON 字节，保存重写前正文表、TOAST 及其索引的真实相对关系文件路径。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_erasure.py · PostgresPhysicalErasure](../../src/app/infrastructure/storage/postgres_erasure.py#L73)。

### `physical_erasure_runs.wal_fence`

关系重写完成后取得的在线 WAL 文件边界。空值表示该边界尚未取得，物理清退仍待核实。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[postgres_erasure.py · PostgresPhysicalErasure](../../src/app/infrastructure/storage/postgres_erasure.py#L73)。

### `publication_runs.binding_digest`

本次候选 GenerationBinding 的规范 JSON SHA-256，防止把其他候选的回执用于重试。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[service.py](../../scripts/operations/storage_generation/service.py)。

### `publication_runs.committed_at_us`

写入发布回执时的 UTC Unix 微秒时间。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[service.py](../../scripts/operations/storage_generation/service.py)。

### `publication_runs.governance_receipt`

发布前治理检查的规范 JSON 字节，记录删除与撤销账本摘要、高水位及重放数量。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[service.py](../../scripts/operations/storage_generation/service.py)。

### `publication_runs.publication_ref`

由候选绑定摘要和发布状态修订定位的稳定发布引用。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[service.py](../../scripts/operations/storage_generation/service.py)。

### `recovery_runs.backup_manifest_sha256`

实际恢复来源的备份清单 SHA-256，与候选来源摘要和回执内清单摘要一致。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[restore_validation.py · require_restore_evidence](../../scripts/operations/storage_generation/restore_validation.py#L61)。

### `recovery_runs.evidence_manifest`

规范 JSON 字节，包含候选绑定、来源备份、治理结果、认证清理及按安装类型提供的工作台和上传验证结果。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[restore_validation.py · require_restore_evidence](../../scripts/operations/storage_generation/restore_validation.py#L61)。

### `recovery_runs.governance_high_watermark`

恢复时采用的会话删除账本高水位，以该账本更新时间的 UTC Unix 微秒表示。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[restore_validation.py · require_restore_evidence](../../scripts/operations/storage_generation/restore_validation.py#L61)。

### `recovery_runs.recovery_ref`

恢复目标实例引用，接纳时按候选实例定位唯一验收回执。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[restore_validation.py · require_restore_evidence](../../scripts/operations/storage_generation/restore_validation.py#L61)。

### `recovery_runs.started_at_us`

恢复后凭据清理与发布验证开始时的 UTC Unix 微秒时间。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[restore_validation.py · require_restore_evidence](../../scripts/operations/storage_generation/restore_validation.py#L61)。

### `recovery_runs.verified_at_us`

候选持久记录校验完成的 UTC Unix 微秒时间。作为已验证回执使用时，此字段必须有值。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[restore_validation.py · require_restore_evidence](../../scripts/operations/storage_generation/restore_validation.py#L61)。

### `schema_catalog.catalog_fingerprint`

由实际字段、关系持久性、表的行安全开关、约束、索引、触发器、函数、序列定义、行访问策略及对象所有者和授权生成的目录摘要。序列定义包括类型、起始值、步长、上下界、缓存和循环规则，不含当前值及是否已经取值。角色按名称识别，授权存储顺序和原生注释不参与。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[catalog.py · catalog_fingerprint](../../src/app/infrastructure/postgres/catalog.py#L104)。

### `schema_catalog.domain`

目录证据所属安装域，必须关联 schema_versions 中同一域的结构登记。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[catalog.py · catalog_fingerprint](../../src/app/infrastructure/postgres/catalog.py#L104)。

### `schema_versions.domain`

所属 PostgreSQL schema，与实际安装域闭集一一对应。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[migration.py](../../src/app/infrastructure/postgres/migration.py)。

### `schema_versions.installed_at_us`

域结构完成安装登记时的 UTC Unix 微秒时间。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[migration.py](../../src/app/infrastructure/postgres/migration.py)。

### `schema_versions.schema_fingerprint`

所属域按顺序连接 DDL 原文后计算的 UTF-8 SHA-256 摘要，不包含说明文字。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[migration.py](../../src/app/infrastructure/postgres/migration.py)。

### `schema_versions.schema_version`

所属域声明的持久结构版本；说明文字修订不改变此值。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[migration.py](../../src/app/infrastructure/postgres/migration.py)。

### `schema_versions.storage_generation`

安装此域的存储代次，必须与实例控制行及连接绑定一致。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)；[migration.py](../../src/app/infrastructure/postgres/migration.py)。

## 约束

### `schema_catalog.schema_catalog_domain_fkey`

目录证据的 domain 引用 app_ops.schema_versions(domain)，每份目录摘要必须属于已登记安装域；仍有目录证据时不能直接删除该域的结构登记。

定义与读写实现：[schema.py · OPS_DDL](../../src/app/infrastructure/postgres/schema.py#L13)。
