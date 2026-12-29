# 知识库能力与合同测试

本目录的测试分别检查当前知识库技术规范、适用于不同版本的治理算法，以及知识库实际能完成的操作。检查当前规范时，使用项目的候选锁文件和摘要清单。
验证错误处理时，每个用例只改动一个字段，并检查错误类别是否符合预期。治理算法测试则使用单独构造的输入。

| 测试子包             | 覆盖职责                                                            |
|----------------------|---------------------------------------------------------------------|
| `current_contract/`  | 当前受测版本声明、真实候选与 owner 最小变异、发布身份和完整合同闭合 |
| `schema/`            | 严格 JSON、摘要/版本/URL、RFC 6901 和稳定键                         |
| `documents/`         | 摘要文件集合安全与 CAS、Markdown、owner 注册表和发布身份读取算法    |
| `query/`             | 检索、证据、当前来源、查询授权与材料定位                            |
| `analysis/`          | 全文目录、冻结来源、分页读取与当前报告权限                          |
| `agent_tools/`       | 任务知识工具的目录、检索、原文读取与来源重授权                      |
| `import_processing/` | 导入领取、格式识别、正文解析及表格原始位置                          |
| `build/`             | 分段、构建尝试、正文发布、向量与索引最终采用                        |
| `storage/`           | PostgreSQL、文件绑定、备份来源和知识存储容量                        |
| `governance/`        | 管理命令、outbox、治理变更与删除义务                                |
| `execution/`         | 一次性任务结果核验、服务端点绑定、容量及诊断                        |
| `primitives/`        | 数值、编码、单元格、坐标和向量等中立数据不变量                      |
| `evaluation/`        | 评测执行、独立数据集与真值、校准、审阅和整体聚合                    |

根目录保存进程边界测试、本说明和跨职责使用的版本中立数据。`_version_test_support.py` 提供中性版本样本和基线构造器。当前发布身份仅在 `current_contract/` 范围使用，其中的 fixture 读取一次固定候选及 owner 文档。

进程边界测试核验两个治理 CLI 的独立启动、快照消费、本地验证顺序、初始化职责及无环依赖。文档测试层的摘要构造器只提供公共输入，期望值由测试单独确定。实际测试入口由下方的 Git candidate 导航列出。

各能力目录内的 `_*_test_support.py` 按业务拥有确有多个消费者的构造器、替身和 fixture，
消费者直接导入对应所有者，支撑模块不聚合导出其他模块的工具。仅一个测试模块使用的辅助函数留在本地。
共享 fixture 的作用域和清理时机由其定义负责，使用它的测试模块显式注册；跨应用生成与评测的支撑由
`conversation/`、`model_gateway/` 各自拥有，不倒置为对知识库测试模块的依赖。

宿主 launcher、容器与应用生命周期位于 `../host_runtime/knowledge_base/`；wheel、镜像构建材料和安装
制品位于 `../deployment/artifacts/`；通用文件身份位于 `../filesystem/`。这些测试使用知识库相关输入，
并不因此成为知识检索或阅读能力的所有者。平台 marker 标明测试所需的操作系统或服务条件。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[agent\_tools/](agent_tools)**
  - [query\_support.py](agent_tools/query_support.py) — 任务知识能力的真实查询结果与提交核对依据对象及授权替身，不构造生成草稿。
  - [reading\_support.py](agent_tools/reading_support.py) — 任务原文读取与目录采用测试世界；实际目录、ACL、冻结和正文仍由知识应用服务执行。
  - [test\_document\_reading.py](agent_tools/test_document_reading.py) — 任务资料目录与连续原文读取，使用真实知识应用服务校验 ACL、原范围和事务释放。
  - [test\_query\_tools.py](agent_tools/test_query_tools.py) — 知识能力返回观察后由同一模型继续补查，回归来源范围、重新授权和非枚举自然答复。
  - [test\_source\_parameters.py](agent_tools/test_source_parameters.py) — 检索工具模型可见的来源格式与实际执行边界保持一致。
- **[analysis/](analysis)**
  - [\_knowledge\_reading\_support.py](analysis/_knowledge_reading_support.py) — 知识原文读取的目录、ACL、正文与分页测试世界；不承担任务编排。
  - [test\_knowledge\_analysis\_service.py](analysis/test_knowledge_analysis_service.py) — 全文 keyset、降级范围、冻结执行及当前报告权限的真实应用用例。
- **[build/](build)**
  - [\_build\_content\_storage\_test\_support.py](build/_build_content_storage_test_support.py) — 共享构建内容发布的稳定来源、材料与目标构造器。
  - [\_segmentation\_test\_support.py](build/_segmentation_test_support.py) — 正文、表格分段与预览共用词级和字符级输入；不替换被测边界规划算法。
  - [test\_build\_attempt\_transaction.py](build/test_build_attempt_transaction.py) — 验证构建领取、心跳和五种阶段完成的返回身份拒绝发生在提交之前。
  - [test\_build\_content\_storage.py](build/test_build_content_storage.py) — 验证索引构建只按内容身份读取，并独立回读证据正文。
  - [test\_build\_coverage.py](build/test_build_coverage.py) — 验证多节点材料原字节、降级完整清单和规范文档全节点覆盖。
  - [test\_build\_finalization\_recovery.py](build/test_build_finalization_recovery.py) — 验证构建最终采用的失效收尾、未知连接结果及无输入副作用的时效投影。
  - [test\_build\_worker\_deadline\_binding.py](build/test_build_worker_deadline_binding.py) — 知识版本构建工作器必须沿用 broker 密封的绝对截止。
  - [test\_canonical\_evidence\_publication.py](build/test_canonical_evidence_publication.py) — 在真实 Linux 文件描述符上核验规范正文封存、重放和失败边界。
  - [test\_content\_storage\_and\_segmentation.py](build/test_content_storage_and_segmentation.py) — 内容寻址安全写入与固定正文分段的聚焦合同测试。
  - [test\_evidence\_unit\_builder.py](build/test_evidence_unit_builder.py) — 确定性 prose/table 边界、定位和 UUIDv7 证据构建测试。
  - [test\_knowledge\_build\_broker\_flow.py](build/test_knowledge_build_broker_flow.py) — 验证资料导入/索引构建共用 broker 仍以 PostgreSQL 二读和 sealed 输入为真源。
  - [test\_postgres\_build\_attempt\_adapter.py](build/test_postgres_build_attempt_adapter.py) — 验证索引构建任务只经 PostgreSQL 领取、更新心跳并提交固定阶段。
  - [test\_postgres\_build\_input\_adapter.py](build/test_postgres_build_input_adapter.py) — 验证索引构建输入只经固定 PostgreSQL 分页函数读取。
  - [test\_prose\_token\_offset\_binding.py](build/test_prose_token_offset_binding.py) — 独立分段复核必须绑定完整 token offsets，重复 ID 不能替代原文位置。
  - [test\_segment\_token\_identity.py](build/test_segment_token_identity.py) — 正文与表格分段共用完整 token 身份核验；同数量不能代替同一段编码。
  - [test\_vector\_build\_boundaries.py](build/test_vector_build_boundaries.py) — TEI 单输入与 Qdrant 构建写入的窄协议边界测试。
  - [test\_vector\_failure\_boundaries.py](build/test_vector_failure_boundaries.py) — 验证向量构建在上游异常、数值越界和截止失效时保持失败分类及副作用边界。
  - [test\_vector\_index\_build\_attempt.py](build/test_vector_index_build_attempt.py) — 向量索引构建应用编排的分页、批次、心跳和撤销边界测试。
- **[current\_contract/](current_contract)**
  - **[candidate/](current_contract/candidate)**
    - [test\_artifacts.py](current_contract/candidate/test_artifacts.py) — 验证制品、wheel、模型文件和官方来源的通用身份格式。
    - [test\_backup\_restore\_contracts.py](current_contract/candidate/test_backup_restore_contracts.py) — 验证备份与隔离恢复任务不会越过锁定镜像、网络、卷和凭据。
    - [test\_owner\_machine\_projection.py](current_contract/candidate/test_owner_machine_projection.py) — 验证当前入口、权限与机器定义；不通过固定句式或重复字段清单判断业务正确性。
    - [test\_policy\_bindings.py](current_contract/candidate/test_policy_bindings.py) — 验证任务模型职责、受管配置和知识权限绑定的单点变异边界。
    - [test\_recovery\_identity\_contracts.py](current_contract/candidate/test_recovery_identity_contracts.py) — 验证异机仓库的实际权限、远端账号及冷启动 Secret 关系。
    - [test\_references.py](current_contract/candidate/test_references.py) — 验证候选引用、owner 与真实入口门禁关系。
    - [test\_relations.py](current_contract/candidate/test_relations.py) — 验证预算、嵌入、网络和存储算术关系。
    - [test\_secret\_files.py](current_contract/candidate/test_secret_files.py) — 验证文件 Secret 注册表拒绝遗漏、越权共享和持久化短期令牌。
    - [test\_structure.py](current_contract/candidate/test_structure.py) — 验证候选顶层、稳定 ID 注册表、策略导航和机器字段归属。
    - [test\_task\_receipts.py](current_contract/candidate/test_task_receipts.py) — 验证当前一次性任务结果只能经独立核验后驱动控制面状态。
    - [test\_validator.py](current_contract/candidate/test_validator.py) — 验证候选锁对版本、制品、策略、关系和所有权引用的约束。
    - [test\_version\_baseline.py](current_contract/candidate/test_version_baseline.py) — 验证知识合同基线只有一套输入、摘要闭包和复用入口。
  - [conftest.py](current_contract/conftest.py) — 为当前合同子树提供真实候选与 owner 的进程级只读快照。
  - [test\_alignment.py](current_contract/test_alignment.py) — 验证发布身份、运行常量与固定合同形成唯一闭合快照。
- **[documents/](documents)**
  - [\_checksum\_fixtures.py](documents/_checksum_fixtures.py) — 提供摘要测试共享的最小固定合同构造器。
  - [test\_checksum\_manifest.py](documents/test_checksum_manifest.py) — 验证摘要清单的解析、排序、固定集合与路径安全边界。
  - [test\_checksum\_writer.py](documents/test_checksum_writer.py) — 验证固定合同摘要写入的幂等、CAS 与失败回滚边界。
  - [test\_checksums.py](documents/test_checksums.py) — 验证固定合同根快照的路径、版本和文件集合边界。
  - [test\_filesystem\_snapshot.py](documents/test_filesystem_snapshot.py) — 验证合同快照的文件类型、路径身份与读后变化防护。
  - [test\_markdown.py](documents/test_markdown.py) — 验证 Markdown 表格、标题间距、链接和合同所有权。
  - [test\_owner\_registry.py](documents/test_owner_registry.py) — 验证 owner 注册表的表格语法、唯一性与稳定机器绑定。
  - [test\_versions.py](documents/test_versions.py) — 验证发布身份选择的知识库版本与合同快照使用同一生产定义。
- **[evaluation/](evaluation)**
  - [\_calibration\_test\_support.py](evaluation/_calibration_test_support.py) — 共享实际通道特征构造器；期望阈值与标签由各测试独立声明。
  - [\_evaluation\_aggregation\_test\_support.py](evaluation/_evaluation_aggregation_test_support.py) — 共享评测聚合策略与版本目标构造器。
  - [\_evaluation\_analysis\_test\_support.py](evaluation/_evaluation_analysis_test_support.py) — 候选资料能力的外部 PostgreSQL I/O 替身；正式适配器、资料服务和授权算法均实际执行。
  - [\_evaluation\_context\_test\_support.py](evaluation/_evaluation_context_test_support.py) — 共享构建前评测元数据目录与当前授权快照，正文和模型由各测试显式装配。
  - [\_evaluation\_dataset\_test\_support.py](evaluation/_evaluation_dataset_test_support.py) — 共享冻结评测资料、清单与样本构造器。
  - [\_evaluation\_end\_to\_end\_test\_support.py](evaluation/_evaluation_end_to_end_test_support.py) — 共享评测执行的授权、查询、真值与网关替身。
  - [\_evaluation\_query\_binding\_test\_support.py](evaluation/_evaluation_query_binding_test_support.py) — 共享评测查询部署目标与密封文件构造器。
  - [\_evaluation\_query\_catalog\_test\_support.py](evaluation/_evaluation_query_catalog_test_support.py) — 共享固定候选目录、查询核心与 Gold 目标构造器；不用于构建前的资料准备。
  - [\_evaluation\_reading\_test\_support.py](evaluation/_evaluation_reading_test_support.py) — 完整评测读资料路径的合成候选目录与模型输出。
  - [test\_business\_samples\_manifest.py](evaluation/test_business_samples_manifest.py) — Git 内开发校准题须随合成资料独立复建，不携带现场身份或模型答案。
  - [test\_calibration\_execution.py](evaluation/test_calibration_execution.py) — 合成开发资料只验证校准的标签绑定与失败判定，不作为实际部署的校准证据。
  - [test\_evaluation\_aggregation.py](evaluation/test_evaluation_aggregation.py) — 验证评测聚合的样本分母、指标与结束结果编码；合成测试不代表资料资格或当前安装通过。
  - [test\_evaluation\_analysis.py](evaluation/test_evaluation_analysis.py) — 固定候选的真实资料与重授权链回归；数据库、文件和时钟由明确外部 I/O fixture 提供。
  - [test\_evaluation\_axis\_execution.py](evaluation/test_evaluation_axis_execution.py) — 轴调度边界回归；实际外部执行为明确替身，只证明独立调用、去标签和停止语义。
  - [test\_evaluation\_axis\_result.py](evaluation/test_evaluation_axis_result.py) — 防止结束聚合漏掉原计划样本、吞掉安全事实或给缺输出补出正确分母。
  - [test\_evaluation\_calibration.py](evaluation/test_evaluation_calibration.py) — 开发阈值的真实分数边界与完整策略身份；不以合成观测宣称校准通过。
  - [test\_evaluation\_composition.py](evaluation/test_evaluation_composition.py) — 验证评测装配的正文读取、资源清理与会话失效；数据库、HTTP、模型、安装及规范正文 I/O 均使用明确替身。
  - [test\_evaluation\_control\_lifecycle.py](evaluation/test_evaluation_control_lifecycle.py) — 评测控制执行权、期限、目录与监听资源回收及退出事实。
  - [test\_evaluation\_conversation\_capacity.py](evaluation/test_evaluation_conversation_capacity.py) — 评测真实 PG 容量准入；容量来自受信维护采样，不读取评测客户端的临时卷。
  - [test\_evaluation\_dataset.py](evaluation/test_evaluation_dataset.py) — 离线原对象的身份、切分污染和实际资格计数回归；合成夹具不代表资料资格。
  - [test\_evaluation\_dataset\_context.py](evaluation/test_evaluation_dataset_context.py) — 构建前评测来源准备：用合成原始目录运行实际授权与关系核验，不连接查询或模型。
  - [test\_evaluation\_end\_to\_end.py](evaluation/test_evaluation_end_to_end.py) — 用真实任务和会话存储验证端到端与 Gold 生成评测，覆盖多轮补答和授权拒绝。
  - [test\_evaluation\_evidence\_metrics.py](evaluation/test_evaluation_evidence_metrics.py) — 评测原始排名、整包替代与严格证据身份的回归，不据合成样本宣称资料质量。
  - [test\_evaluation\_execution\_identity.py](evaluation/test_evaluation_execution_identity.py) — 原 stdin、进程重用和固定 OCI 身份边界的负向测试；模拟输入不构成实际环境证明。
  - [test\_evaluation\_gold.py](evaluation/test_evaluation_gold.py) — 真实查询核心的 Gold 装配回归；外部目录和文件 I/O 明确为原合成 fixture，不代表真实资料资格。
  - [test\_evaluation\_input.py](evaluation/test_evaluation_input.py) — 评测按对象读取与小型执行描述回归；外部内容读取为受控替身，不宣称真实四轴已通过。
  - [test\_evaluation\_model\_gateway.py](evaluation/test_evaluation_model_gateway.py) — 评测任务复用模型注册表、生命周期和冻结的应用配置。
  - [test\_evaluation\_numeric.py](evaluation/test_evaluation_numeric.py) — 证明正文写错数值时不能凭正确候选计分，元组上下文也必须完整一致。
  - [test\_evaluation\_projection.py](evaluation/test_evaluation_projection.py) — 原应用生成与引用计划的结果投影回归；目录、权威、模型及标准均为明确合成输入。
  - [test\_evaluation\_query\_binding.py](evaluation/test_evaluation_query_binding.py) — 候选身份、完整策略及首次校准边界；内存记录不代表实际评测或环境已通过。
  - [test\_evaluation\_read\_projection.py](evaluation/test_evaluation_read_projection.py) — 真实全文分页观察可独立评阅；身份来自原目录，模型和金标均不能补造来源。
  - [test\_evaluation\_reading\_flow.py](evaluation/test_evaluation_reading_flow.py) — 完整评测可直接定位、读取并最终核验同一候选资料。
  - [test\_evaluation\_review.py](evaluation/test_evaluation_review.py) — 自然答复评阅绑定完整正文和实际来源，内容或失败事实变化必须可见。
  - [test\_evaluation\_task\_identity.py](evaluation/test_evaluation_task_identity.py) — 评测作业权限在受理与执行之间收窄，原候选、轮次和截止不可替换。
- **[execution/](execution)**
  - [\_knowledge\_service\_endpoints\_test\_support.py](execution/_knowledge_service_endpoints_test_support.py) — 共享端点绑定的密封父任务输入。
  - [\_producer\_result\_verification\_test\_support.py](execution/_producer_result_verification_test_support.py) — 共享生产者结果核验的原尝试身份与结果构造器。
  - [test\_knowledge\_service\_endpoints.py](execution/test_knowledge_service_endpoints.py) — 验证父工作容器只能使用候选锁定的正式或隔离联调服务端点。
  - [test\_producer\_result\_verification.py](execution/test_producer_result_verification.py) — 验证当前 Qdrant 控制任务只能由独立权威回读确认成功。
  - [test\_storage\_capacity.py](execution/test_storage_capacity.py) — 验证容量档位、稳定 FD 观测和新增目录前拒绝，不分配大磁盘或访问服务。
  - [test\_task\_diagnostic.py](execution/test_task_diagnostic.py) — 验证缺失旧 producer 时的独立诊断身份、只读工具与原调度边界。
- **[governance/](governance)**
  - [\_access\_change\_repository\_test\_support.py](governance/_access_change_repository_test_support.py) — 共享访问变化签名记录、绑定与发布任务构造器。
  - [\_governed\_deletion\_test\_support.py](governance/_governed_deletion_test_support.py) — 共享受管删除任务与原尝试绑定构造器。
  - [\_kbctl\_runtime\_test\_support.py](governance/_kbctl_runtime_test_support.py) — 共享 kbctl 生产运行身份构造器。
  - [\_outbox\_control\_test\_support.py](governance/_outbox_control_test_support.py) — 共享 outbox 领取、对账、数据库和运行时替身。
  - [test\_access\_change\_repository.py](governance/test_access_change_repository.py) — 验证真实访问记录形状、SFTP 身份以及缺失/冲突/独立只读仓库边界。
  - [test\_backup\_source\_inventory.py](governance/test_backup_source_inventory.py) — 核验来源清单的物理位置、原包完整字节摘要与捕获身份。
  - [test\_control\_commands.py](governance/test_control_commands.py) — 验证 kbctl 只把固定逐字段参数转换为冻结控制 DTO。
  - [test\_control\_services.py](governance/test_control_services.py) — 验证控制应用服务的事务、身份、迁移和固定内部编排。
  - [test\_database\_migration\_binding.py](governance/test_database_migration_binding.py) — 验证知识合同基线、锁定 DDL 与数据库迁移执行身份的端到端绑定。
  - [test\_governed\_deletion.py](governance/test_governed_deletion.py) — 验证治理内容删除不能把复合内部引用扩为任意路径或另一个版本。
  - [test\_governed\_deletion\_claim.py](governance/test_governed_deletion_claim.py) — 验证删除同行锁领取、宿主拒绝与已检查候选不能换成另一项副作用。
  - [test\_kbctl\_runtime.py](governance/test_kbctl_runtime.py) — 验证 kbctl 执行层只信任 composition 注入的 launcher 调用身份字段。
  - [test\_local\_deletion.py](governance/test_local_deletion.py) — 核对清理义务、真实文件身份和独立观察；不以工作器返回成功替代实际缺失。
  - [test\_management\_catalog.py](governance/test_management_catalog.py) — 目录按实际 SQL 形态解码；合法空值、独立容量结果与完整性失败分别验证。
  - [test\_management\_query.py](governance/test_management_query.py) — 管理目录的构建范围请求在进入适配器前保持明确。
  - [test\_operation\_continuation.py](governance/test_operation_continuation.py) — 知识控制统一裁决接续阶段与原领取身份，宿主和工作台不复制规则。
  - [test\_outbox\_completion\_transaction.py](governance/test_outbox_completion_transaction.py) — 验证 outbox 完成结果必须在写事务提交前完成领域与任务身份校验。
  - [test\_outbox\_control.py](governance/test_outbox_control.py) — 验证 outbox 严格身份、固定调度分流与 PostgreSQL 受控函数返回的指定字段。
  - [test\_outbox\_payload\_identity.py](governance/test_outbox_payload_identity.py) — 验证 outbox 规范载荷字节和摘要必须与任务类型成对出现或同时缺省。
  - [test\_outbox\_reconcile\_barrier.py](governance/test_outbox_reconcile_barrier.py) — 固定调度在未知对账结果后停止本轮派发，并在后续确定终态后恢复待办。
  - [test\_postgres\_deletion.py](governance/test_postgres_deletion.py) — 覆盖独立观察不能维护、残留不能成功，以及重复领取不能重新改写已清理关系。
  - [test\_postgres\_outbox\_adapter.py](governance/test_postgres_outbox_adapter.py) — 验证 PostgreSQL outbox 适配器保持扫描隔离级别与对账事务身份。
  - [test\_publication.py](governance/test_publication.py) — 用真实领域合同验证发布编排的受理边界、恢复、停止和分批规则。
  - [test\_qdrant\_control\_observation.py](governance/test_qdrant_control_observation.py) — 验证 Qdrant 独立观察使用同一 broker 序列且不会遗留 SCM\_RIGHTS 所有权。
  - [test\_qdrant\_control\_worker.py](governance/test_qdrant_control_worker.py) — 验证 Qdrant 控制 worker 的五动作闭集、固定上游与凭据分权。
- **[import\_processing/](import_processing)**
  - [\_canonical\_result\_test\_support.py](import_processing/_canonical_result_test_support.py) — 扫描与解析替身共享的不可变字节和规范结果；不写数据库或改变业务状态。
  - [\_import\_manifest\_test\_support.py](import_processing/_import_manifest_test_support.py) — 共享合法导入清单、ACL 与原始摘要构造器。
  - [\_xlsx\_native\_evidence\_test\_support.py](import_processing/_xlsx_native_evidence_test_support.py) — 共享逐标量编码的确定性分词器替身。
  - [\_xlsx\_test\_support.py](import_processing/_xlsx_test_support.py) — XLSX provenance 单元测试共用的真实 OOXML 包装与 Docling 表壳；业务单元格内容由各测试显式声明。
  - [test\_content\_safety.py](import_processing/test_content_safety.py) — 验证规范文本安全检查的固定规则、窗口和失败行为。
  - [test\_docling\_candidate\_output\_ownership.py](import_processing/test_docling_candidate_output_ownership.py) — 候选归档按实际 create-new 所有权清理；失败不能删除此前存在的输出。
  - [test\_docling\_candidate\_validation.py](import_processing/test_docling_candidate_validation.py) — 解析任务具名候选必须由父进程从真实文件重建，而非采信控制帧。
  - [test\_document\_parser\_material\_boundaries.py](import_processing/test_document_parser_material_boundaries.py) — 原表节点、真实候选归档及材料回读共同保持完整结构，失败不发布部分结果。
  - [test\_document\_parser\_processing.py](import_processing/test_document_parser_processing.py) — 验证应用处理顺序，以及 Docling 任务只通过一次性文件描述符协议。
  - [test\_document\_parser\_worker.py](import_processing/test_document_parser_worker.py) — 验证一次性文档解析 worker 只实现当前发布真源所选的单包数据面。
  - [test\_document\_processing\_runtime.py](import_processing/test_document_processing_runtime.py) — 资料处理运行身份只绑定宿主已验证制品与唯一父工作。
  - [test\_document\_table\_boundary.py](import_processing/test_document_table_boundary.py) — 表格材料的边界、归档与回读保持完整结构，真实上限与缩放组合分别验证。
  - [test\_format\_classifier.py](import_processing/test_format_classifier.py) — 资料格式分类器只相信稳定句柄和真实容器结构。
  - [test\_import\_claim\_processor.py](import_processing/test_import_claim_processor.py) — 资料包具体处理器必须完成真实边界复核后才允许提交目录。
  - [test\_import\_inbox.py](import_processing/test_import_inbox.py) — 验证固定资料导入箱的 POSIX 句柄、树身份和流式读取边界。
  - [test\_import\_manifest.py](import_processing/test_import_manifest.py) — 验证当前不可变资料导入清单的规范字节、容量、权利依据、来源关系和 ACL 绑定。
  - [test\_import\_operation\_identity.py](import_processing/test_import_operation_identity.py) — 验证父操作身份只有一套领域编码、解析与摘要语义。
  - [test\_import\_package\_processing.py](import_processing/test_import_package_processing.py) — 验证 process-import-package 只按已提交操作引用处理固定导入包。
  - [test\_import\_retry.py](import_processing/test_import_retry.py) — 验证原包重试只使用真实旧操作绑定，且旧宿主残留阻止新父任务。
  - [test\_pdf\_structure\_boundary.py](import_processing/test_pdf_structure_boundary.py) — 用锁定 pikepdf 的真实对象和文件验证普通文字、文件结构及危险动作的边界。
  - [test\_postgres\_import\_catalog\_adapter.py](import_processing/test_postgres_import_catalog_adapter.py) — 验证资料导入 PostgreSQL 适配器只调用四个固定受控函数。
  - [test\_postgres\_import\_claim\_window\_adapter.py](import_processing/test_postgres_import_claim_window_adapter.py) — 验证资料包独占处理窗口只由 PostgreSQL 18 的时钟和 UUIDv7 生成。
  - [test\_postgres\_malware\_scan\_time.py](import_processing/test_postgres_malware_scan_time.py) — 验证扫描时间观察只由一次固定 PostgreSQL 查询和 sealed memfd 形成。
  - [test\_private\_office\_evidence.py](import_processing/test_private_office_evidence.py) — 验证会话与文件库的 Office 原文、数值和来源位置，以及图片阅读回执。
  - [test\_production\_import\_parent\_composition.py](import_processing/test_production_import_parent_composition.py) — 资料处理父工作器只装配一条任务绑定且可完整清理的生产路径。
  - [test\_source\_links.py](import_processing/test_source_links.py) — 链接原文、位置和数值职责共用同一记录，不访问目标或计算字段/公式。
  - [test\_xlsx\_cell\_source\_identity.py](import_processing/test_xlsx_cell_source_identity.py) — 以真实 OOXML 原件核对候选单元格；不一致内容不得降级成为可检索正文。
  - [test\_xlsx\_native\_coverage.py](import_processing/test_xlsx_native_coverage.py) — Docling 丢失原生 XLSX 坐标时，规范材料仍完整保存来源。
  - [test\_xlsx\_native\_evidence.py](import_processing/test_xlsx_native_evidence.py) — 核原生数值/公式来源和完整行分段，不把测试值当成业务注册表。
  - [test\_xlsx\_numeric\_provenance.py](import_processing/test_xlsx_numeric_provenance.py) — 以真实 OOXML 原件验证数值显示拒绝、十进制保真和非数值显示的边界。
  - [test\_xlsx\_provenance\_structure.py](import_processing/test_xlsx_provenance_structure.py) — XLSX provenance 对损坏归档、工作簿身份和 OOXML 整数字段统一失败关闭。
  - [test\_xlsx\_provenance\_xml\_boundary.py](import_processing/test_xlsx_provenance_xml_boundary.py) — 来源 XML 按语法事件拒绝 DTD，普通声明字面量不能阻断工作簿来源链。
  - [test\_xlsx\_table\_projection.py](import_processing/test_xlsx_table_projection.py) — 核对 Docling 单元格级表头投影与原网格坐标，不把同行正文提升为上下文。
- **[primitives/](primitives)**
  - [test\_dense\_vector\_contract.py](primitives/test_dense_vector_contract.py) — 验证稠密向量领域合同对有限数算术溢出的拒绝与合法值原样保留。
  - [test\_fixed\_segment\_scalar\_identity.py](primitives/test_fixed_segment_scalar_identity.py) — 固定分段的字符、令牌和 UTF-8 范围分别核对；字符范围不能借用另两种长度。
  - [test\_scalar\_unicode\_contract.py](primitives/test_scalar_unicode_contract.py) — 验证规范 JSON 的 Unicode 标量边界、拒绝诊断与逐字节身份。
  - [test\_source\_number\_material\_identity.py](primitives/test_source_number_material_identity.py) — 数值定位必须消费完整原表合同；坏尾组不能泄露前缀候选或绕过整表身份。
  - [test\_spreadsheet\_coordinates.py](primitives/test_spreadsheet_coordinates.py) — XLSX A1 地址与列名转换只有一个领域实现，类型收窄与物理网格边界保持分离。
  - [test\_table\_primary\_cell\_ownership.py](primitives/test_table_primary_cell_ownership.py) — 原生表格主格跨组只归属一次；参考表头可重复，全部消费者共用同一材料约束。
  - [test\_table\_row\_cell\_identity.py](primitives/test_table_row_cell_identity.py) — 规范行组只允许一个地址对应一份原格；编码、回读与正文投影共用来源合同。
  - [test\_table\_row\_encoding\_integrity.py](primitives/test_table_row_encoding_integrity.py) — 表格压缩编码必须保留已验证原字段，不能用规范输出掩盖非法或矛盾输入。
  - [test\_table\_row\_single\_pass.py](primitives/test_table_row_single_pass.py) — 规范表格识别与可读投影共用唯一格式判定，并保证每个行组只解码一次。
- **[query/](query)**
  - [\_knowledge\_query\_service\_test\_support.py](query/_knowledge_query_service_test_support.py) — 共享知识查询的目录世界、正文与请求构造器。
  - [test\_application\_query\_gate.py](query/test_application_query_gate.py) — 应用删除门槛只前置新查询；历史重授权保留数据库先判断 T0 的顺序。
  - [test\_default\_scope.py](query/test_default_scope.py) — 默认单一空间的组织隔离、失败边界和原截止检查。
  - [test\_embedding\_instance.py](query/test_embedding_instance.py) — 本机嵌入实例的完整性、同维拒绝和请求前身份检查。
  - [test\_embedding\_profile.py](query/test_embedding_profile.py) — 嵌入配置、分词绑定和索引切换的回归测试。
  - [test\_knowledge\_query\_service.py](query/test_knowledge_query_service.py) — 验证查询唯一入口的真实授权顺序、精确路由和取消清理；测试门禁不构成发布证据。
  - [test\_locked\_tokenizer\_adapter.py](query/test_locked_tokenizer_adapter.py) — 候选锁定 tokenizer 的本地文件、运行身份和 offset 适配测试。
  - [test\_locked\_tokenizer\_file\_boundary.py](query/test_locked_tokenizer_file_boundary.py) — 验证 tokenizer 文件准入和句柄所有权；不加载第三方分词运行库。
  - [test\_material\_identifier\_aliases.py](query/test_material_identifier_aliases.py) — 资料标识只来自原单元格正文；规范编码的行列、格式和来源元数据不能成为别名。
  - [test\_material\_location\_bounds.py](query/test_material_location_bounds.py) — 原文定位先核原始父区间，不能通过偏移运算把损坏元数据变成合法引用。
  - [test\_query\_active\_sources.py](query/test_query_active_sources.py) — 活动来源目录只复用查询预检封存成员，不暴露正文或目录外资料。
  - [test\_query\_admission.py](query/test_query_admission.py) — 核对查询实例配额、排队回收、原截止和失败分类。
  - [test\_query\_binding\_verification.py](query/test_query_binding_verification.py) — 验证查询安装核验复用、截止传播、输入身份变化拒绝与记录编解码互操作；测试记录不发布到任何运行目录。
  - [test\_query\_document\_evidence.py](query/test_query_document_evidence.py) — 同文档材料与证据 SQL 仅使用已绑定空间、版本和采用尝试的固定查询。
  - [test\_rrf\_decimal\_context.py](query/test_rrf_decimal_context.py) — RRF 规范文本只取决于精确分值，不继承调用方十进制上下文或默认上下文的可变状态。
- **[schema/](schema)**
  - [test\_primitives.py](schema/test_primitives.py) — 验证通用 JSON、摘要、版本、URL 与 RFC 6901 原语的失败边界。
- **[storage/](storage)**
  - [test\_backend\_binding\_acl.py](storage/test_backend_binding_acl.py) — 在真实 Linux UID 下核原记录首次发布与刷新 ACL；不生成模型运行通过结论。
  - [test\_backend\_binding\_directory\_identity.py](storage/test_backend_binding_directory_identity.py) — 用真实文件与祖先目录验证绑定记录读取不依赖无关兄弟项，且不放宽目标身份。
  - [test\_build\_finalization\_reader.py](storage/test_build_finalization_reader.py) — 核验共享游标上的证据组合分页，页边界不能改变完整清单顺序或遗漏材料组。
  - [test\_postgres\_baseline\_resources.py](storage/test_postgres_baseline_resources.py) — 验证 PostgreSQL 基线 manifest、分片闭集与联合 DDL 身份。
  - [test\_postgres\_connection.py](storage/test_postgres_connection.py) — 验证 PostgreSQL 文件 Secret 与连接边界不会被调用现场扩展。
  - [test\_postgres\_credential\_boundaries.py](storage/test_postgres_credential_boundaries.py) — 验证 PostgreSQL 凭据文件的稳定读取、严格 JSON、Unicode 和非秘密诊断边界。
  - [test\_postgres\_migration\_identity.py](storage/test_postgres_migration_identity.py) — 验证 PostgreSQL 唯一建库基线的身份、分片装配、安装判定与目录失败关闭。
  - [test\_postgres\_read\_scope\_leases.py](storage/test_postgres_read_scope_leases.py) — 验证 PostgreSQL 来源读取范围的连接租约与事务边界。
  - [test\_qdrant\_secret\_file.py](storage/test_qdrant_secret_file.py) — 验证 Qdrant 固定凭据文件读取不会阻塞于特殊文件，且仍严格维护身份与句柄所有权。
  - [test\_runtime\_version\_baseline.py](storage/test_runtime_version_baseline.py) — 验证知识合同基线只接受两份 root 只读 exact-bytes 来源。
  - [test\_worker\_runtime\_binding\_file.py](storage/test_worker_runtime_binding_file.py) — 验证工作容器运行绑定只从稳定的单链接句柄读取。
- [\_storage\_capacity\_test\_support.py](_storage_capacity_test_support.py) — 为不依赖宿主剩余磁盘的行为测试提供可显式切换的容量观察。
- [\_version\_test\_support.py](_version_test_support.py) — 提供跨知识库通用测试复用的中性版本样本与基线构造器。
- [test\_process\_boundary.py](test_process_boundary.py) — 验证知识库治理脚本的独立帮助入口、固定合同快照与摘要输出。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
