# 实例、目录指纹与恢复记录

排查数据库是否连对、结构是否匹配，或恢复后的数据能否投入使用时，请查看实例标识、结构指纹、存储代次和治理进度。下文也列出了同版本恢复需要保留的记录。

[数据域](overview.md) · [运行保障](../module_design/operations.md) · [备份和演练](../../scripts/postgres_backup/README.md) · [代次发布](../governance/storage_generation_operations.md)

## ER-12 应用运维数据

```mermaid
flowchart LR
    C["schema_catalog"] -->|domain| V["schema_versions"]
    V -.->|storage_generation| I["database_identity"]
    S["capacity_sample"] -.->|instance_id| I
    R["recovery_runs"] -.->|恢复证据| I
    P["publication_runs"] -.->|绑定摘要| I
    G["governance_receipts"] ==>|高水位和摘要| L["外部删除与撤权账本"]
    E["physical_erasure_runs"] -.->|域、操作与库身份| O["各域的处理义务"]
    R ==>|清单摘要与校验记录| B["应用备份清单与登记文件"]
```

`app_ops` 的各列由[运维安装结构](../../src/app/infrastructure/postgres/schema.py)定义。运行账号和只读账号分别按授权访问。安装、物理维护、备份和接纳操作各有指定的执行方式。本页所说的“发布”，专指让实例开始使用某个候选存储代次。资料启用、智能体发布和软件分发各有独立流程。

## 启动前能证明什么

- [`database_identity`](../database_descriptions/application_operations.md#database_identity) 是一条单行控制记录。初始化时，系统会写入实例、数据库、部署类型、存储代次和状态。建立连接时，通过[连接检查](../../src/app/infrastructure/postgres/connection.py)确认连接的是预期实例。候选库在发布前不得作为运行库访问。
- [`schema_versions`](../database_descriptions/application_operations.md#schema_versions) 以域为键，保存安装版本、有序 DDL 指纹和代次。[`schema_catalog`](../database_descriptions/application_operations.md#schema_catalog) 通过同一域外键登记安装后的目录摘要。前者记录预期输入，后者覆盖实际结构、所有者、角色授权、索引、序列及行策略等。[目录实现](../../src/app/infrastructure/postgres/catalog.py)负责取样范围。相同版本号不能排除目录漂移。
- [`capacity_sample`](../database_descriptions/application_operations.md#capacity_sample) 保存宿主对数据盘的最近观测，限制总量与可用量的关系。[容量判断](../../src/app/infrastructure/postgres/capacity.py)结合逻辑库大小和样本时效。没有可信新样本不能证明容量充足。

## 恢复和清理如何对账

- [`recovery_runs`](../database_descriptions/application_operations.md#recovery_runs) 按恢复引用定位备份摘要、治理高水位、验证时刻和证据清单。最终持久记录验证和回执写入同一事务，随后独立回读。完整文件还要检查目录身份、大小与字节摘要。详见[恢复校验](../../scripts/operations/storage_generation/restore_validation.py)。
- [`publication_runs`](../database_descriptions/application_operations.md#publication_runs) 以发布引用绑定目标摘要、提交时刻和治理回执。状态切换和发布证明共同提交。若客户端断线，先按原引用查状态与摘要，不能另起一次发布覆盖未知结果。
- [`governance_receipts`](../database_descriptions/application_operations.md#governance_receipts) 按会话删除或知识撤权的种类记录已经采用的修订与摘要。恢复副本可能早于外部账本。按[治理重放](../../src/app/infrastructure/storage/recovery/postgres_governance.py)核对，拒绝退回更低高水位。OCR 的删除和恢复另有独立账本，不能仅查看该表。
- [`physical_erasure_runs`](../database_descriptions/application_operations.md#physical_erasure_runs) 以职责域、操作标识和数据库身份摘要区分清退批次。记录清理修订、关系清单、WAL 边界和完成证据。只有[物理维护](../../src/app/infrastructure/storage/postgres_erasure.py)取得足够证据才可结清，不能以逻辑删除时间代替。

## 同版本空目标流程

```mermaid
flowchart TB
    A["停写、排空、记录代次"] --> B["固定应用库、文件、知识库与向量快照"]
    B --> C{"版本、来源、完整性和空目标匹配？"}
    C -->|否| X["保留原实例，拒绝覆盖"]
    C -->|是| D["隔离恢复并只读核验"]
    D --> E["重放最新治理事实，复核权限和文件"]
    E --> F{"验证与回执一致？"}
    F -->|否| X
    F -->|是| H["演练仅在隔离目标就绪"]
    F -->|是| I["接纳候选仍未发布，单独核准切换"]
```

实际操作按[全新安装与同版本恢复](../../deploy/OPERATIONS.md#全新安装与同版本恢复)。应用备份命令覆盖应用库和登记文件，同一停写窗口还需单独保护知识库、向量集合和资料。目标必须独立且为空，不可把恢复演练回执当作完整站点已经恢复的证明。切换前核对撤权内容没有重新出现、旧凭据已经处置、任务和 OCR 消费者无法凭旧租约领取工作。

核查依据见[应用安装](../../tests/unit/storage/test_application_schema.py)、[备份](../../tests/unit/storage/test_postgres_backup.py)、[发布](../../tests/unit/storage/test_postgres_backup_publication.py)与[恢复验证](../../tests/unit/storage/test_restore_validation.py)。
