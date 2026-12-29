# PostgreSQL 全量备份与隔离恢复

请在原宿主机上以 root 身份执行备份、校验、按保留策略清理备份和隔离恢复。主机上的命令只操作已登记的实例资源。
备份和恢复均由 `app.infrastructure.storage.postgres_backup` 执行。恢复时必须使用整个 PostgreSQL 集群的全量备份，不支持恢复到任意时间点（PITR）。

```text
python -m scripts.postgres_backup --binding /absolute/private/binding.json create
python -m scripts.postgres_backup --binding /absolute/private/binding.json verify
python -m scripts.postgres_backup --binding /absolute/private/binding.json list
python -m scripts.postgres_backup --binding /absolute/private/binding.json prune-preview
python -m scripts.postgres_backup --binding /absolute/private/binding.json prune --catalog-digest <preview-sha256>
python -m scripts.postgres_backup --binding /absolute/private/binding.json restore-rehearsal
python -m scripts.postgres_backup --binding /absolute/private/binding.json restore-candidate --backup-set-ref <backup-set-ref>
python -m scripts.postgres_backup --binding /absolute/private/binding.json render-schedule
```

## 配置与资源登记

配置模型是 `config.py::ManagedBackupBinding`，格式标识 `lyraflockManagedPostgresBackup/v1`。
所有路径显式给出，JSON 拒绝未知字段；配置必须 root 私有，代码根及父链由 root 控制。
备份是可选能力。未启用时安装输入 `backup`、应用和资源清单中的 `backup_binding` 均为 `null`，
部署不要求异机目的，备份命令返回 `POSTGRES_BACKUP_DISABLED`。启用后的资源清单 `backup_binding`
须登记配置的 `path`、原始字节 `sha256`，以及 `systemd_units`、`containers` 两类完整写方。配置还包括：

| 配置组 | 必需绑定                                                                                                    |
|--------|-------------------------------------------------------------------------------------------------------------|
| 来源   | `instance_id`、`deployment_kind`、`source_host_id`、`backup_profile_file`、专用 `maintenance_profile_files` |
| 治理   | `key_file`、独立当前 `ledger_path` / `revocation_path`；工作台另需 `uploads_root`                           |
| 控制   | `code_root`、`workspace_root`、`receipts_root`、实例 `operation_lock`、`resources_manifest`                 |
| 目的   | `destination` 的宿主、根、登记引用与 `registration_file`                                                    |
| 工具   | 同 PG 主版本、固定镜像 digest、固定客户端端点/网络/容器前缀和 Docker 路径                                   |
| 恢复   | 来源迁移身份文件 `source_admin_profile_file`；独立恢复根、实例/容器前缀、本机端口和同 digest 镜像           |
| 预算   | 明文上限与工具截止；预检按真实卷计算峰值空间                                                                |

异机登记格式为 `lyraflockPostgresBackupDestination/v1`，字段闭集是 `schema`、`registration_ref`、
`source_host_id`、`destination_host_id`、`root`、`transport`、`filesystem_type`、`mount_source`。
正式 CLI 只接受 `mounted_filesystem`，交叉核验 `/proc/self/mountinfo` 的 NFS、CIFS 或 SSHFS
实际挂载与登记来源。没有已登记异机目的时停止，不把本地副本当作灾备。
停服操作程序可通过底层备份接口显式使用 `maintenance_local`；落点必须登记为来源宿主，清单记录
`maintenance_only=true`。该方式保留完整身份核验、冻结、加密及回读验证，用于维护恢复，不计作异机灾备，
也不由正式备份 CLI 或自动计划启用。独立副本的传送及摘要核对由操作程序负责。

## 备份与校验

归档清单包含本次发行版本和发布身份摘要。恢复命令完成密文认证后，先核对版本、来源谱系及备份引用，再向独立的新目录展开。
缺失或不符时停止，不创建恢复目录。应用库和登记的文件由本命令处理。
同一停写窗口还须单独封存知识库数据库、向量集合和资料文件，参见[全新安装与同版本恢复](../../deploy/OPERATIONS.md#全新安装与同版本恢复)。

工作台的 `maintenance_profile_files` 按角色合同包含 `app_core`、`wb_upload` 和 `wb_ocr`，各自使用
独立维护凭据。OCR 的 BYTEA 原图与结果包含在物理备份中；外部删除账本的 OCR 记录与会话记录一起
认证。恢复演练和存储代次发布使用相同 OCR 重放入口，并撤销旧消费者租约、将执行中断尝试标记失败。
未开始任务仍保留原绑定，重新运行前必须核对当前账号和插件身份。

除只读生成计划的 `render-schedule` 外，命令都持同一实例非阻塞排他 `operation_lock`，已有操作持锁时返回忙碌。
`create` 停声明写方并确认停止，取得物理清理互斥锁，再持当前双治理账本锁完成
`pg_basebackup --format=tar --wal-method=stream`、安全提取、完整 `pg_verifybackup`、文件闭集和
AES-256-GCM 加密发布。随后释放冻结锁、恢复原先运行的写方并清理创建工作目录，再独立回读已发布密文。
密文禁止覆盖；独立验证成功后才保存制品回执并推进 latest 指针。
制品已发布但回执丢失时，用 `verify --backup-set-ref <原引用>` 重新认证并取得当前验证结果。
该命令不补写磁盘制品回执或 latest 指针；缺失的制品回执仍计入目录异常，需核对同一制品及其登记。
备份与恢复演练均在同步回执文件和所在目录后才返回成功。

命令先校验参数关系，合法请求才读取受管绑定。执行失败保留领域错误分类；
`postgres_backup_result_emission_failed` 表示操作已返回结果，但最终回执无法完成输出。
此时先按同一备份引用查询目录、验证对应制品；恢复演练则核对同次资源登记与回执，再处理输出通道。

容器创建响应未确认时，按本次尝试标签和固定镜像核对唯一实例。禁止再次创建或启动。移除已核验的客户端时一并回收其匿名卷。
若返回 `postgres_backup_client_cleanup_unconfirmed`，须保留本次私有工作目录及密码文件，即使后续写方恢复失败也要保留。处理残留前，按完整容器 ID 和挂载归属确认客户端已停止使用该目录。

当前密文格式使用单一随机 96 位 nonce，因此明文上限为 `2^36-32` 字节（约 64 GiB），
遵守 [NIST SP 800-38D §5.2.1.1](https://csrc.nist.gov/pubs/sp/800/38/d/final)。大于此值明确阻断，
配置上限不得超过该值。

## 隔离恢复与演练

`restore-candidate --backup-set-ref` 使用操作者明确选定的备份，生成可接纳的未发布候选。
`restore-rehearsal` 验证隔离库能够进入 `ready`；可用 `--backup-set-ref` 固定来源，未指定时读取一次
`latest`，供定时演练使用。两个命令均把选定引用贯穿认证、恢复和回执，后续 `latest` 前移不会改变本次来源。

恢复按已登记来源谱系先登记全新资源。密文解密、展开一次，
在该候选上校验完整清单、工具主版本和 `pg_verifybackup`，再实际启动独立本机容器。
容器先创建并取得完整 ID，再按同一 ID 启动、探测和停止；创建响应未确认时不启动候选，也不按名称清理。
制品回执缺失时由本次认证内容重建身份。容器启动后先核对 system identifier 及数据库/代次谱系，
再将实例重绑为 `unpublished`。各域版本、DDL 指纹、实际目录及当前认证、会话、任务和工作台持久格式
先通过只读核验，才允许重放独立外部账本中的最新删除与撤权事实。历史或未知格式在业务记录变更前停止。
账本锁覆盖重放、认证 Token 和浏览器会话撤销、上传中断清理、文件核验及回执提交。

工作台恢复先按登记截止清理暂存，再从只读事务取得保留记录。文件核验在事务结束后执行，逐项检查目录与文件的归属、权限和名称。
保留完整原件的登记还须匹配磁盘清单的原始字节，以及正文的 SHA-256 和实际大小。私有初始资料清退正文后，可按原来源和版本保留规则收件。

最终持久记录核验与 `app_ops.recovery_runs` 回执在同一事务中完成。回执绑定目标实例、数据库与代次、
部署类型、完整域证据、来源备份引用及清单摘要，并保存治理高水位、凭据处置和上传校验结果。
演练将隔离库置为 `ready`；接纳用途保持 `unpublished`。随后独立回读目标状态并停止容器，分别返回
`verified_stopped` 或 `prepared_stopped`。失败时保留候选及资源登记供核对；数据库可能已提交回执，
不能仅凭命令失败推断其状态。

需要接纳时，用选定备份的清单摘要作为 `adopt-restore --source-digest`，并在已登记的候选实例配置下
执行[存储代次接纳与发布](../operations/storage_generation/README.md)。接纳和发布均回读本次候选的完整
恢复证据，其他候选的回执不能替代。已完成的 `ready` 演练库不满足接纳前置。
恢复命令不更换应用路由或服务绑定，来源制品、活动数据和最新外部账本始终沿用原归属。

## 调度与保留

`render-schedule` 使用备份绑定的 `python_executable` 和 `code_root` 生成两组 systemd service/timer：每日 UTC 02:00 创建全量备份，
每周日 UTC 03:00 执行隔离恢复演练。该命令不安装、更新或启动单元；部署方安装并启用 timer 后才会调度。
timer 使用 `Persistent=true`，恢复启用时会补执行错过的计划。`ExecStart` 固定受管解释器、代码根和私密绑定；
这些登记路径变更后须重新生成并替换单元。计划只运行正式备份 CLI，不启用本机维护副本或自动清理。

`list` 与 `prune-preview` 按备份创建时间划分保留和删除集合，保留最新十份，不足十份时全部保留。
预览只读取目录与回执，不表示每份制品都已重新解密验证。`prune --catalog-digest` 必须使用预览返回的摘要，
并在同一实例锁内重新核对目录、真实验证最新保留制品，再检查全部待删密文的摘要和文件身份后开始删除。
未知残片、链接、登记不符、摘要变化或验证失败都会阻止清理；没有待删制品时仍须完成验证并返回零删除回执。
保留按份数计算，不按文件年龄到期，也不由应用运行时维护触发。恢复候选及停止的容器保留供核对，
退役由所属资源清单操作负责；未回收资源造成容量不足时，后续执行会受容量预检阻断。

## 部署与验证

部署控制面从受管 `application-postgres.json` 取得唯一 `backup_binding`，核对来源实例、专用备份 Secret 路径
与 create/verify 回执中的数据库谱系；不按默认路径选择其他备份实例。

测试入口与环境要求见[存储验证说明](../../src/app/infrastructure/storage/README.md#验证)。部署方应保存实际
备份、校验和恢复的独立回执；同机测试不证明异机目的可用，也不证明生产恢复时间或数据恢复点目标。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [\_\_init\_\_.py](__init__.py) — 绑定实例资源的 PostgreSQL 全量备份、隔离恢复演练、候选恢复与定时计划。
- [\_\_main\_\_.py](__main__.py) — 固定绑定命令行，不接受自由SQL、宿主命令、数据库端点或活动实例默认值。
- [catalog.py](catalog.py) — 单一PG全量制品目录的保留分区与摘要CAS清理，任何异常条目都保持零删除。
- [config.py](config.py) — 备份控制面只接受已登记的严格私密配置，不发现或回退到任何活动实例。
- [host.py](host.py) — 受管宿主冻结与隔离容器控制；所有命令来自固定动作和已登记实例资源。
- [schedule.py](schedule.py) — 渲染每日全量备份、每周真实恢复的固定计划，不自动安装或启动任何单元。
- [service.py](service.py) — 协调全量备份和隔离恢复。原实例按冻结窗口停写，演练与待接纳候选均在独立数据库验证。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
