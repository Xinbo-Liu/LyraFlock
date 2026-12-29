# PostgreSQL 存储治理与恢复

本模块根据明确指定的应用数据库、文件根目录和治理阈值，判断剩余容量能否接收新数据。它还负责定期维护、全量备份、恢复前检查，
以及记录删除、权限撤销和物理擦除的证据。运行时使用 PostgreSQL，各业务模块的 Store 仍负责自己的 Schema 和事务。
本目录不发现活动实例、不操作知识库数据库，也不切换应用路由。

## 运行与恢复边界

`app.composition` 通过容量治理和运行维护入口建立生命周期资源，并持有数据库连接池。容量探测与数据库
维护直接使用异步 PostgreSQL；墓碑账本和受管产物的文件操作使用共享有界 runner。容量证据绑定当前
PG 实例和宿主卷，未知或陈旧采样不能作为无限容量依据。

`postgres_backup` 接收专用 REPLICATION 身份和调用方提供的停写窗口，执行 `pg_basebackup`、文件清单绑定、AES-256-GCM 加密及独立 `pg_verifybackup`。
恢复只写入独立的未发布资源，来源和已 ready 的数据库均受覆盖保护。每日备份与每周恢复由宿主定期执行，见[备份与恢复操作说明](../../../../scripts/postgres_backup/README.md)。

恢复读取独立的最新删除与撤权账本，不能使用备份内旧副本覆盖当前治理事实。治理检查点锁覆盖重放、
凭据失效、最终校验与 ready 发布，阻止检查后发生的新删除被恢复绕过。工作台恢复还要求上传中断处理、
文件与原始清单一致，并保留未完成上传清理栅栏。代次状态 CAS 由 `scripts.operations.storage_generation`
负责；其 `adopt-restore` 要求带验证回执的未发布候选，不直接接纳已发布为 `ready` 的演练库。

永久删除先登记外部事实，再提交业务清理和物理义务。物理擦除通过关系重写、WAL 退休与独立文件回读
形成证明；失败保持义务未完成。证明限定于登记的 PGDATA 和在线 WAL，不声称底层介质已完成取证覆写。
既有加密备份由受管保留策略处理，恢复它们仍必须先重放当前治理事实。

受管制品清理只处理已声明归属、身份与保留期的系统文件，不递归扫描备份、上传或用户导出目录。
密钥、账本、清单及归档入口共同拒绝路径重定向、非普通文件、多硬链接和读取身份漂移。

## 验证

[备份与恢复测试](../../../../tests/unit/storage/test_postgres_backup.py)核对归档、密文、物理备份和恢复。
[代次集成测试](../../../../tests/integration/storage/test_storage_generation.py)验证空库准备、持有恢复回执的候选采用、凭据撤销和发布对账。正式服务接管由部署流程负责。

[删除账本](../../../../tests/integration/storage/test_conversation_deletion_journal.py)覆盖恢复与永久删除的重放、失败重试及审计记录。
[恢复治理](../../../../tests/integration/storage/test_postgres_recovery_governance.py)核对最新删除与撤权事实和未发布候选的读取隔离。
[物理擦除](../../../../tests/integration/storage/test_postgres_erasure.py)核对关系重写和在线 WAL 退休。
真实数据库用例使用 `LYRAFLOCK_TEST_POSTGRES_BINDINGS`；各 worker 使用独立数据库并重建自身应用 Schema，
普通事务用例可共享集群，物理备份与 WAL 用例使用独占集群。环境与验证范围见[测试说明](../../../../tests/README.md#验证阶梯)。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[postgres\_backup/](postgres_backup)**
  - [\_\_init\_\_.py](postgres_backup/__init__.py) — PostgreSQL全量备份、物理验证与独立候选恢复的唯一公共入口。
  - [archive.py](postgres_backup/archive.py) — 全量备份的稳定文件清单、无链接归档和AES-256-GCM流式认证，不解释数据库格式。
  - [contracts.py](postgres_backup/contracts.py) — PostgreSQL 全量备份与独立候选恢复的显式资源、冻结和证据合同。
  - [destination.py](postgres_backup/destination.py) — 核验私密备份目的登记；异机目的须匹配真实挂载，本机维护副本明确另标。
  - [governance.py](postgres_backup/governance.py) — 冻结备份时只读并锁住独立最新双账本，不修改来源数据库或把恢复重放当作备份。
  - [service.py](postgres_backup/service.py) — 冻结写方时采集并加密备份，释放冻结窗口后独立回读；恢复写入独立未发布候选，再按最新治理发布。
  - [tools.py](postgres_backup/tools.py) — 使用固定摘要的短寿命客户端容器执行备份，不向命令参数暴露密码。
- **[recovery/](recovery)**
  - [\_\_init\_\_.py](recovery/__init__.py) — 向组合根与运维公开删除墓碑合同和账本读取。
  - [contracts.py](recovery/contracts.py) — 声明删除墓碑、账本数据与重放结果。
  - [files.py](recovery/files.py) — 数据库无关的私密恢复目录与排他文件创建原语。
  - [journal.py](recovery/journal.py) — 协调回收写事务与外部删除账本，复用维护的锁、认证和原子发布能力。
  - [ocr\_records.py](recovery/ocr_records.py) — 加密删除账本内 OCR 记录的严格编解码；不依赖工作台或其数据库结构。
  - [postgres\_governance.py](recovery/postgres_governance.py) — 恢复发布门禁：在最新外部治理账本锁内重放并保持门禁直到调用方完成发布。
  - [revocation\_ledger.py](recovery/revocation_ledger.py) — 数据库恢复时间线之外的加密撤权事实；先发布治理事实，再改变业务投影。
  - [tombstone\_ledger.py](recovery/tombstone_ledger.py) — AES-256-GCM 删除墓碑账本的格式、认证与原子发布实现。
  - [tombstones.py](recovery/tombstones.py) — 在未开放的 PostgreSQL 恢复候选中重放当前外部删除事实。
  - [validation.py](recovery/validation.py) — 校验恢复引用与 UTC 时间，并拒绝 JSON 重复键。
- [\_\_init\_\_.py](__init__.py) — PostgreSQL 加密备份/恢复、删除墓碑、容量治理与运行时受管制品清理的基础设施包。
- [errors.py](errors.py) — 存储备份、验证、恢复与受管制品治理共用的稳定异常类型。
- [file\_safety.py](file_safety.py) — 提供存储输入文件身份校验和调用方自有文件的尽力清理原语。
- [governance.py](governance.py) — 按应用数据库大小和可信 PGDATA 卷采样裁决容量，并编排异步生命周期维护。
- [keys.py](keys.py) — 数据库备份与独立治理账本的受控 AES-256 密钥读取，不依赖数据库驱动。
- [knowledge\_deletion.py](knowledge_deletion.py) — 应用撤权维护：外部事实先持久化、短事务清除投影，再独立证明关系和在线WAL退休。
- [managed\_artifacts.py](managed_artifacts.py) — 按冻结目录身份和文件命名合同清理到期 partial 与登记的时间戳制品。
- [postgres\_erasure.py](postgres_erasure.py) — 把在线删除与关系重写、WAL退休分开取证；不把DELETE或VACUUM返回值当作物理证明。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
