# 会话、消息与原件

当同一条消息被多次提交、用户重新打开旧会话或删除对话时，系统如何判断该处理哪些数据？可以从原消息开始，依次查看附件、请求键以及消息关联的任务。

[数据域](overview.md) · [会话用例](../module_design/conversation.md) · [持久层](../../src/app/infrastructure/conversation_store/README.md)

## ER-04 会话与消息

```mermaid
flowchart LR
    M["messages"] --> C["conversations"]
    I["message_idempotency_records"] --> C
    F["session_facts"] --> C
    A["conversation_attachments"] --> C
    P["conversation_attachment_chunks"] --> A
    O["conversation_operation_admissions"] --> C
    M -.->|JSON 任务投影| T["agent_tasks"]
    T -.->|JSON 会话定位| C
    B["business_audit_events"] -.->|触发器占用| U["audit_reference_claims"]
    O -.->|触发器占用| U
```

除附件块外，图中指向会话的外键都由授权空间和会话标识组成。将会话移入回收站会保留关联数据，只有从数据库中删除会话时才会级联删除。应用负责维护 `agent_tasks` 与会话的关系，并在删除会话的事务中取消未完成的任务。检查任务是否终止时，不能只看级联删除规则。

任务通过 `payload_json` 内的 `metadata.conversation_id` 归属会话。首条用户消息另用 `user_message_id` 与请求键核对。独立任务可以没有会话，已有标识必须是非空文本。目录索引、协作查询和清理共用[归属表达式](../../src/app/infrastructure/task_metadata_sql.py)。同时修改会话和任务时，按[加锁顺序](../../src/app/infrastructure/task_locks.py)先锁会话再锁任务，在写事务中重查归属、轮次和撤权状态。

<a id="正文附件与事实"></a>

## 消息正文、附件与实际读取记录

- [`conversations`](../database_descriptions/conversation.md#conversations) 按分区创建，保存上下文身份、权限上限和知识范围。更新标题、追加序号和回收站时间都有各自的条件。活跃列表按分区、删除标志、更新时间和稳定标识分页。回收站与到期清理另有专用索引。知识范围由触发器保护。
- [`messages`](../database_descriptions/conversation.md#messages) 是用户与助手的可读投影，按会话内序号取历史。消息标识提供稳定定位，不能拿时间戳代替顺序。关联任务仍需通过任务服务核权。写入与读取参见[消息提交](../../src/app/application/conversation/message_finalization.py)和[查询](../../src/app/application/conversation/queries.py)。
- [`session_facts`](../database_descriptions/conversation.md#session_facts) 用会话内的事实键更新结构化信息。事实类型索引支持按类型读取，来源摘要帮助判断上下文是否匹配。它不产生主体或资料授权。见[会话事实](../../src/app/application/conversation/session_facts.py)。
- [`conversation_attachments`](../database_descriptions/conversation.md#conversation_attachments) 在[上传事务](../../src/app/infrastructure/conversation_store/attachments.py)登记文件名、媒体类型、声明大小和摘要，按原主体、请求与会话校验，随消息受理认领。到期索引服务未认领资料清理。[`conversation_attachment_chunks`](../database_descriptions/conversation.md#conversation_attachment_chunks) 按 `attachment_ref, part` 保存并顺序读取内容，随附件物理删除。上传暂存和 OCR 是[另外两个域](files_and_ocr.md)。

## 同一消息从多个窗口提交

[`message_idempotency_records`](../database_descriptions/conversation.md#message_idempotency_records) 由[幂等仓储](../../src/app/infrastructure/conversation_store/idempotency.py)按分区、会话、操作和幂等引用定位。输入摘要判断同一内容，执行引用和心跳限定本次持有者。已准备的最终内容和派发记录单独保留，避免在响应丢失后重新产生副作用。

1. 同键同内容先查持久记录。已经完成的请求复核可见性后返回回执。仍有执行者时检查心跳和租约，客户端等待不代表事务失败。
2. 同键不同内容拒绝复用。两次有意发出的新请求应使用独立的提交身份。不同请求指向同一会话时，仍需校验智能体选择和任务控制版本。
3. 任务受理与随附消息在同一个事务中提交。确认时只读到了用户输入、还是已经有任务引用、或者已准备好了最终投影，决定从哪步恢复。见[恢复规则](../governance/message_execution_recovery.md)。

[`request_rate_events`](../database_descriptions/conversation.md#request_rate_events) 按范围、键和时间记录请求频率。`event_id` 是自增身份列，所属序列随字段管理。[`request_concurrency_leases`](../database_descriptions/conversation.md#request_concurrency_leases) 由[请求治理](../../src/app/infrastructure/conversation_store/request_governance.py)取得、续期、释放。占用查询使用范围与键，到期清理由截止索引支持。两表仅处理短请求预算，不能用其判定后台是否仍在执行。

## 审计和删除

- [`conversation_operation_admissions`](../database_descriptions/conversation.md#conversation_operation_admissions) 绑定运维会话的原身份、目标摘要、场景、运行引用和截止。重启后仍需符合原条件，不能作为普通用户的长期授权。
- [`business_audit_events`](../database_descriptions/conversation.md#business_audit_events) 记录会话和拒绝事件的最小必要元数据，按目标与时间追踪，按保留期处理。[`audit_reference_claims`](../database_descriptions/conversation.md#audit_reference_claims) 由两类审计引用的占用与释放触发器维护。唯一键使并发跨表同号写入也受限制。详见[业务审计](../../src/app/infrastructure/conversation_store/business_audit.py)。
- [`storage_metadata`](../database_descriptions/conversation.md#storage_metadata) 保存隔离与外部删除账本初始化状态。结构指纹由 `app_ops` 记录。[`knowledge_revocations`](../database_descriptions/conversation.md#knowledge_revocations) 按空间、对象类型和对象标识记录已生效的最高撤权修订。撤权提交和内容擦除联合保护后续读写，迟到结果不得恢复旧内容。
- [`physical_erasure_obligations`](../database_descriptions/conversation.md#physical_erasure_obligations) 在逻辑删除时记录处理义务，索引筛选待办。运行身份仅能插入和查阅，维护流程核验证据后推进。检查[删除日志](../../src/app/infrastructure/conversation_store/deletion_journal.py)与[清退结果](operations.md)，区分用户不可见、物理清退和备份保留三件事。

实现依据还包括[审计事务](../../tests/integration/storage/test_conversation_audit.py)、[消息投影恢复](../../tests/integration/tasks/test_submission_projection_recovery.py)及[删除日志回归](../../tests/integration/tasks/test_postgres_deletion_journal.py)。
