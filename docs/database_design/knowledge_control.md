# 知识控制、发布和清退

资料从确认到发布，之后又经历评测、治理或清理。这里逐项说明谁负责提交各阶段的结果，以及如何从记录中判断进度。

[知识目录](knowledge.md) · [向量与内容对象](vector_storage.md) · [控制面合同](../knowledge_base/contract/specifications/control_plane.md)

## 操作、领取与结果

[控制适配器](../../src/knowledge_base/adapters/postgres/control.py)只接收已获授权的命令。它会比对操作标识和规范化请求的摘要，判断是否在重复提交同一请求。查询到命令成功后，还要看它完成的是哪个阶段。

- [`operation`](../database_descriptions/postgres.md#kb_controloperation) 保存命令、主体、空间、请求和结果。同一标识不能用于另一个目标。约束和触发器保护导入重试的前驱、构建请求的原始身份。按空间查未完成项，按前次操作号定位导入重试。
- [`outbox`](../database_descriptions/postgres.md#kb_controloutbox) 与受理事实在同一事务建立。领取、外部执行和独立观察分别发生。[领取函数](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)和[完成函数](../../src/knowledge_base/adapters/postgres/baseline/26_control_outbox_completion.sql)核验依赖、身份和实际结果。未决项按空间或操作查找。部分唯一索引限定单项备份、评测、恢复、删除及定时验证任务。`result_unknown` 需要先对账。
- [`processing_stage`](../database_descriptions/postgres.md#kb_controlprocessing_stage) 由导入和构建历史触发器推进。每个操作、类型和尝试限制一个未结束阶段，倒序索引用于查看进度，预览可读阶段另可定位。运行心跳没有完成阶段的含义。实际入口见[阶段记录](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

`kb_control_owner` 与 `kb_catalog_owner` 管理各自对象。安装身份 `kb_migrator`、控制服务 `kb_control_service`、导入构建身份 `kb_import_build_service`、查询身份 `kb_query_reader` 和备份读取身份 `kb_backup_reader` 分别承担不同职责。[角色清单](../../src/knowledge_base/adapters/postgres/baseline/manifest.json)和各分片中的授权语句共同定义可执行函数、列和对象范围。`backup_set` 与 `recovery_check` 没有登记空间行策略，不能推断它们对普通查询者可见。

## 发布一组资料

[发布编排](../../src/knowledge_base/application/publication.py)决定下一动作，[持久实现](../../src/knowledge_base/adapters/postgres/publication.py)经固定函数更新控制事实。保存草稿、确认使用、构建、允许启用和实际生效分别保留依据。

1. [`publication_policy`](../database_descriptions/postgres.md#kb_controlpublication_policy) 按空间追加二次确认策略。[`publication_draft`](../database_descriptions/postgres.md#kb_controlpublication_draft) 记录操作者选择的来源版本，[`publication_draft_exception`](../database_descriptions/postgres.md#kb_controlpublication_draft_exception) 持有逐版本例外。更新草稿时共同比较修订、写入例外，删除草稿会级联移除草稿例外。
2. [`space_publication`](../database_descriptions/postgres.md#kb_controlspace_publication) 固定发布范围、阶段、阻塞原因、候选版本和租约。部分唯一索引限制一个空间同时只有一个未完成流程，另一个索引供后台按到期时间领取。停止请求先收束现有操作，不能把已经提交的动作当作没有发生。
3. [`publication_confirmation`](../database_descriptions/postgres.md#kb_controlpublication_confirmation) 保存各次确认及责任来源。[`publication_confirmation_exception`](../database_descriptions/postgres.md#kb_controlpublication_confirmation_exception) 固定该次确认的例外副本。后续改草稿不改既有确认。确认例外的外键只随对应确认物理删除而级联。
4. [`publication_step`](../database_descriptions/postgres.md#kb_controlpublication_step) 在子命令受理前记录请求与摘要，供中断后按相同身份继续。[`publication_action`](../database_descriptions/postgres.md#kb_controlpublication_action) 记录人工决定的原修订、请求和操作者。新操作者不能取代原后台发起人。
5. [推进机制](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)检查同步、构建、确认、启用与验证。启用事务核对候选版本和当前修订，处理先前活动版本并更新空间指针。存在阻塞时保留原因和可用操作，检查旧活动版本是否仍有效。

```mermaid
stateDiagram-v2
    [*] --> building: 创建知识版本
    building --> ready: 构建收尾并采用尝试
    building --> failed: 构建失败
    ready --> active: 启用条件成立
    active --> inactive: 停用或被替代
    inactive --> active: 再核验后启用
    ready --> deleted: 满足删除条件
    failed --> deleted: 满足删除条件
    inactive --> deleted: 满足删除条件
```

图表示 `knowledge_version.state` 的主要路径。它与 `build_attempt.state`、`space_publication.phase` 分别持久化。`build_attempt` 的活动唯一索引使用常量表达式，在当前知识库内同时约束 `running` 和 `revoking`，因此撤销写凭据未完成也会影响新尝试。不要按空间数推算可并行构建数。

## 评测数据如何与线上材料隔离

评测对象由[评测存储定义](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)和[评测适配器](../../src/knowledge_base/adapters/postgres/evaluation_storage.py)维护。评测能引用当前可用的来源，阅读仍需核对空间、具体对象和访问修订。评测状态不授予访问线上资料的权限。

- [`evaluation_preparation`](../database_descriptions/postgres.md#kb_controlevaluation_preparation) 将拟稿请求、操作和生成定义绑定，进度沿用控制操作。[`evaluation_dataset`](../database_descriptions/postgres.md#kb_controlevaluation_dataset) 分别指向草稿头与已确认定义。[`evaluation_definition`](../database_descriptions/postgres.md#kb_controlevaluation_definition) 保存不可变定义、前驱及确认事实。只有明确确认才能推进可采用定义，基于旧头编辑会产生冲突。
- [`evaluation_definition_object`](../database_descriptions/postgres.md#kb_controlevaluation_definition_object) 记录被该定义引用的样本和证据等对象清单。[`evaluation_content`](../database_descriptions/postgres.md#kb_controlevaluation_content) 以空间和字节摘要保存内容。对象批次必须与清单匹配。来源、原始关联及内容索引支持权限回查和退休处理，不能按内容摘要自由下载。
- [`evaluation_run`](../database_descriptions/postgres.md#kb_controlevaluation_run) 固定实际执行目标和领取事实，观察完成与结果采用分开。[`evaluation_run_axis`](../database_descriptions/postgres.md#kb_controlevaluation_run_axis) 记录每个样本和维度的观察，支持按来源、内容和复核目标定位。[`evaluation_human_review`](../database_descriptions/postgres.md#kb_controlevaluation_human_review) 对精确观察追加人工复核修订，幂等请求不能将意见用于另一目标。恢复时保留原预算与输入。详见[评测合同](../knowledge_base/contract/specifications/evaluation.md)。

## 内容采用、清理和备份

- [内容发布](../../src/knowledge_base/adapters/postgres/cas_publication.py)在正式目录采用前写入 [`cas_publication`](../database_descriptions/postgres.md#kb_controlcas_publication) 和 [`cas_publication_object`](../database_descriptions/postgres.md#kb_controlcas_publication_object)。前者标识一次发布，后者保存受保护成员摘要与大小。未结算发布和保护索引防止使用中的对象被回收。触发器保护不可变的发布身份。
- [`cas_object_lifecycle`](../database_descriptions/postgres.md#kb_controlcas_object_lifecycle) 以空间和内容摘要管理生命周期槽。重新发布与回收借助代次和领取令牌互斥，过期的删除回执不能作用到新的对象。索引可从回收任务定位到相应槽。
- [`deletion_obligation`](../database_descriptions/postgres.md#kb_controldeletion_obligation) 保存触发对象、目标、期限、任务与结果摘要。开放目标和特定物理清退动作受唯一条件约束。按操作查进展，独立核对[物理清理](../../src/knowledge_base/adapters/postgres/deletion.py)。业务不可见、已登记删除和已经物理清退不可混同。
- [`backup_set`](../database_descriptions/postgres.md#kb_controlbackup_set) 保存成套成员与外部快照引用，完整、已验证各有条件。[`recovery_check`](../database_descriptions/postgres.md#kb_controlrecovery_check) 绑定实际恢复目标、已应用空间清单与结果摘要。验证副本不自动成为当前实例。访问与恢复条件见[恢复合同](../knowledge_base/contract/specifications/recovery.md)。

**核对依据**　[发布](../../tests/unit/knowledge_base/governance/test_publication.py)、[任务完成事务](../../tests/unit/knowledge_base/governance/test_outbox_completion_transaction.py)和[收尾恢复](../../tests/unit/knowledge_base/build/test_build_finalization_recovery.py)。
