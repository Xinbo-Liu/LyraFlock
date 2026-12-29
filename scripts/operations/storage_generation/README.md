# PostgreSQL 存储代次控制

这里的命令只负责在宿主机上发布存储代次。执行时，命令会读取明确登记的私密绑定配置和资源清单摘要，并使用为该操作指定的锁。
运行账号没有执行 DDL、恢复数据或发布的权限。命令不会自行选择当前实例，也不会启动或替换服务。
生产安装调用关系见 [部署入口](../../../deploy/README.md)，物理备份与恢复由
[备份恢复入口](../../postgres_backup/README.md)负责。

## 身份与状态

一个绑定同时登记实例、数据库、storage generation、部署种类和每个 Schema 的版本、DDL 指纹及实际目录摘要。
DDL 指纹按原语句顺序以换行连接 UTF-8 字节，保留所有空白与字面量，不含持久格式版本或外部说明。
DDL 和现场目录摘要采用 64 位小写十六进制，恢复来源摘要采用 `sha256:` 加同样的十六进制编码；说明资源独立计算摘要。
两类安装均包含运维域 `app_ops` 和运行域 `app_core`、`wb_identity`、`wb_upload`、`wb_ocr`。

宿主状态采用 v3 信封。发布时在独占锁内核对 revision，用同一份状态快照计算摘要、原子替换文件并核对回读结果。
状态文件最多 1 MiB，只记录代次与绑定信息。文件缺失且控制目录除代次写锁外为空时，返回 revision 0 的 `empty`；
如有其他状态材料，则报错并保留现场。控制目录不可读取时报告读取错误。写入失败只清理本次创建的临时文件。
各类安装的域从同一角色声明派生；`application_schema_bundles` 提供包含 `app_ops` 的完整安装输入，
安装、备份恢复和发布共同使用这份声明。结构采集在一个只读事务内核对受管命名空间、版本和目录登记。每个域的对象、定义、归属与授权取自同一条 SQL 语句的快照，按组排序后计算摘要。

```mermaid
stateDiagram-v2
    empty --> preparing: prepare-empty
    preparing --> prepared: 安装回执与双账本完成
    empty --> prepared: adopt-restore
    prepared --> publishing: promote
    publishing --> active: 数据库回执与状态 CAS
    prepared --> empty: discard-prepared
```

`status` 只读当前状态。`prepare-empty` 先登记 `preparing`，冻结准备引用、实例身份及安装输入摘要。
输入包括实际域结构、角色授权、插件部署与初始策略、连接配置和治理材料身份。独立迁移角色在同一事务中
建立全部应用域并登记版本、授予职责权限、写入 `database_identity.preparation_digest`，再采集目录摘要和同步原生对象说明。
中断后以原 binding、插件输入及当前 revision 再执行 `prepare-empty`：已提交的数据库须匹配原准备回执与
完整结构证据，已有空账本须通过认证并与原意图一致；只补齐缺失步骤，不覆盖已有文件。状态已为 `prepared`
时直接继续晋升，不重新准备。同名或同谱系的其他数据库不能替代原准备回执。
迁移连接保持角色合同中的 `app_ops` 身份；持久格式校验和治理重放在各自事务中选择所需业务域。
`--plugin-deployment-file` 指定首装插件部署文件，安装事务同时写入各插件的关闭状态策略，时间校准默认启用。
运行时不以部署文件补造缺失的实例策略。
`adopt-restore` 要求目标数据库仍为 `unpublished`，且 `app_ops.recovery_runs` 保存本次候选实际产生的
完整恢复回执。回执的实例、数据库、代次、部署类型、各域证据及来源清单摘要须与候选和 `--source-digest`
一致，治理高水位、业务校验与验证时间必须完整。该命令重新读取实际目录与当前持久格式后才登记候选。

选择恢复命令时先确认用途。`restore-rehearsal` 验证演练库，发布为 `ready` 后停止容器。正式恢复须用 `restore-candidate --backup-set-ref` 固定同基线备份来源，验证后保留停机的 `unpublished` 候选，再由 `adopt-restore` 和 `promote` 接续。已发布的演练库不满足接纳条件。
库级恢复和代次状态由各自的入口编排，正式实例的服务接管由所属部署流程执行。历史版本或未知持久格式会在业务变更前阻断恢复和发布。
部署 `candidate` 另行建立 plan 绑定的独立空库，用于验收制品；恢复候选由本目录按原备份谱系管理，
其服务绑定与启动由所属实例的受管操作负责。

`promote` 核对候选结构、恢复来源回执和当前持久格式后，将宿主状态登记为 `publishing`。
发布持有最新删除与撤权账本的检查点，锁定数据库身份，重放治理事实并撤销旧认证 token。
工作台同时处理浏览器会话、上传中断、OCR 删除和任务中断。数据核验通过后，同一 SQL 事务写入
`app_ops.publication_runs` 回执并将数据库标为 `ready`，随后宿主以 revision CAS 登记 `active`。

提交断线或宿主写后失败时，先查询同一绑定的 `status`。`prepared` 和 `publishing` 均使用回执中的
当前 revision 执行 `promote --expected-revision`，进入 `publishing` 时 revision 已递增。
若数据库已为 `ready`，原发布引用、摘要和现场绑定均吻合，命令只补齐宿主的 `active`，保留发布后的新登录。
宿主已为 `active` 时，发布完成。

`discard-prepared` 要求宿主为 `prepared`、数据库为 `unpublished`，并核对现场绑定与已登记候选一致。
成功后宿主回到 `empty`，数据库、来源副本与诊断文件继续保留。
旧活动实例由所属部署流程注销和清理。
如果写入候选数据后发生故障，修复时应以 PostgreSQL 中的记录为准，在现有状态上继续完成后续操作。如果需要完整恢复，请使用新的、尚未发布的候选代次。

## 操作边界

CLI 的 `--binding` 必须是根身份控制的完整配置，路径和原始字节摘要同时由资源清单登记。
迁移、核心维护、备份、运行和只读身份必须分离，发布依次核验各域固定 Schema；运行时仅接受最终
`active/ready` 绑定。初始安装、调度、停写与服务绑定属于调用者的受管部署流程，不能由命令猜测。

命令正常输出状态回执后返回 0，操作失败返回 2。回执序列化、写入或刷新失败返回 3，并报告
`POSTGRES_GENERATION_RESULT_EMISSION_FAILED`；这不撤销已完成的状态变更。修复输出通道后先执行
同一 binding 的 `status`，核对当前 revision 和发布状态，再按原操作身份恢复，不能盲目重发变更。

外部墓碑与撤权账本共同绑定 `database_id` 和 `storage_generation`，独立于数据库恢复时间线。
恢复可改变实例位置，但必须沿用同一谱系；最新事实和密钥不能被旧备份覆盖，恢复期间不开放读取。
长时间文件复制、物理备份和上传传输不占用业务事务。备份目录、制品校验、保留清理和物理恢复由独立备份入口管理，
本目录只管理当前 PostgreSQL 候选的代次状态。

验证覆盖准备中断续作、发布前拒绝、跨域凭据撤销、上传恢复、提交未知对账及原来源不变，参见
[代次集成测试](../../../tests/integration/storage/test_storage_generation.py)。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [\_\_init\_\_.py](__init__.py) — PostgreSQL 候选代次的显式准备、治理门禁和发布入口。
- [\_\_main\_\_.py](__main__.py) — PostgreSQL 存储代次 CLI 的模块入口。
- [cli.py](cli.py) — 受管 PostgreSQL 候选入口：所有资源来自一个已登记的显式私密配置。
- [models.py](models.py) — PostgreSQL 管理状态；不保存数据文件名、连接凭据或业务记录。
- [persistence.py](persistence.py) — 应用存储代次状态的校验摘要、进程间互斥与原子 CAS 持久化。
- [plugin\_initialization.py](plugin_initialization.py) — 空库安装时从已部署能力初始化关闭状态的实例策略；运行时不补默认配置。
- [restore\_validation.py](restore_validation.py) — 恢复候选的当前格式校验与绑定证据，供物理恢复、接纳和发布共同使用。
- [schema.py](schema.py) — 采集各域 PostgreSQL 结构与实例绑定的代次证据。
- [service.py](service.py) — 显式 PostgreSQL 候选代次编排：准备、治理门禁与可恢复发布，不切换其他实例。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
