<!-- GENERATED: scripts.docs.sync_database_descriptions; DO NOT EDIT -->

# PostgreSQL 会话与任务对象说明

使用 `show --store conversation <完整身份>` 查询下列对象。连接实例的参数和权限见
[现场检查和同步](README.md#现场检查和同步)。

说明摘要：`sha256:4702312f0fc9bc12c6e2a3fc39672602c1ccbf67377189abce838044c2602155`。已登记对象：332。

展开表下的安装定义可查看字段类型、可空性、默认值、约束和索引。未限定名称使用本域命名空间。摘录仅用于查阅，不能单独执行。

## 命名空间

### `app_core`

会话及任务域按授权空间限定读写，保存消息、附件、任务轮次、运行预算和公开输出。

定义与读写实现：[app_schema.py](../../src/app/infrastructure/app_schema.py)；[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

## 表

### `agent_task_answer_events`

可撤回草稿的有界已提交事件；正式完成或废弃时删除草稿正文。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.agent_task_answer_events (
        task_ref TEXT COLLATE "C" NOT NULL,
        round_number BIGINT NOT NULL,
        sequence BIGINT NOT NULL CHECK(sequence >= 1),
        event_json TEXT COLLATE "C" NOT NULL CHECK(event_json IS JSON),
        PRIMARY KEY(task_ref, round_number, sequence),
        FOREIGN KEY(task_ref, round_number) REFERENCES app_core.agent_task_answer_streams(task_ref, round_number)
            ON DELETE CASCADE
    );
```

</details>

### `agent_task_answer_streams`

每轮正文流的唯一游标及活动尝试；与任务控制同事务更新。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.agent_task_answer_streams (
        task_ref TEXT COLLATE "C" NOT NULL,
        round_number BIGINT NOT NULL CHECK(round_number >= 1),
        next_sequence BIGINT NOT NULL CHECK(next_sequence >= 1),
        minimum_sequence BIGINT NOT NULL CHECK(minimum_sequence >= 1 AND minimum_sequence <= next_sequence),
        draft_ref TEXT COLLATE "C",
        text_chars BIGINT NOT NULL CHECK(text_chars >= 0 AND text_chars <= 64000),
        closed BIGINT NOT NULL DEFAULT 0 CHECK(closed IN (0,1)),
        PRIMARY KEY(task_ref, round_number),
        FOREIGN KEY(task_ref, round_number) REFERENCES app_core.agent_task_rounds(task_ref, round_number) ON DELETE CASCADE
    );
```

</details>

### `agent_task_input_receipts`

任务补答的幂等回执。与补答消息、新执行轮及任务状态在同一事务落库，重复请求复用相同回执。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.agent_task_input_receipts (
        task_ref TEXT COLLATE "C" NOT NULL,
        request_key TEXT COLLATE "C" NOT NULL,
        receipt_json TEXT COLLATE "C" NOT NULL CHECK(receipt_json IS JSON),
        PRIMARY KEY(task_ref, request_key),
        FOREIGN KEY(task_ref) REFERENCES app_core.agent_tasks(task_ref) ON DELETE CASCADE
    );
```

</details>

### `agent_task_rounds`

认知任务每一执行轮的原始预算和结果快照。后续补答只增加新轮，不覆写既有轮次的截止与调用消耗。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[rows.py](../../src/app/infrastructure/task_store/rows.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.agent_task_rounds (
        task_ref TEXT COLLATE "C" NOT NULL,
        round_number BIGINT NOT NULL CHECK(round_number >= 1),
        round_json TEXT COLLATE "C" NOT NULL CHECK(round_json IS JSON),
        outcome_json TEXT COLLATE "C" NOT NULL CHECK(outcome_json IS JSON),
        deadline_at_us BIGINT GENERATED ALWAYS AS (
            app_core.task_instant_us(round_json::json #>> '{deadline_at}')
        ) STORED NOT NULL,
        PRIMARY KEY(task_ref, round_number),
        FOREIGN KEY(task_ref) REFERENCES app_core.agent_tasks(task_ref) ON DELETE CASCADE
    );
```

</details>

### `agent_task_steps`

认知任务完整步骤日志，包含原生模型调用与工具收据。任务内序号及步骤引用唯一，公开进度从日志另做有限投影。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[rows.py](../../src/app/infrastructure/task_store/rows.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.agent_task_steps (
        task_ref TEXT COLLATE "C" NOT NULL,
        sequence BIGINT NOT NULL CHECK(sequence >= 1),
        round_number BIGINT NOT NULL CHECK(round_number >= 1),
        step_ref TEXT COLLATE "C" NOT NULL,
        step_json TEXT COLLATE "C" NOT NULL CHECK(step_json IS JSON),
        PRIMARY KEY(task_ref, sequence),
        UNIQUE(task_ref, step_ref),
        FOREIGN KEY(task_ref, round_number)
            REFERENCES app_core.agent_task_rounds(task_ref, round_number) ON DELETE CASCADE
    );
CREATE INDEX agent_task_steps_round_sequence ON app_core.agent_task_steps(task_ref,round_number,sequence DESC);
```

</details>

### `agent_tasks`

认知任务当前快照及查询列。SQL 归属、状态、轮次与租约列必须与规范 JSON 快照一致；原执行轮和步骤独立存储，恢复不重置预算。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.agent_tasks (
        task_ref TEXT COLLATE "C" PRIMARY KEY,
        owner_source TEXT COLLATE "C" NOT NULL CHECK(owner_source = 'workbench'),
        owner_namespace TEXT COLLATE "C" NOT NULL,
        principal_id TEXT COLLATE "C" NOT NULL,
        request_key TEXT COLLATE "C" NOT NULL,
        input_digest TEXT COLLATE "C" NOT NULL,
        state TEXT COLLATE "C" NOT NULL,
        revision BIGINT NOT NULL CHECK(revision >= 1),
        current_round BIGINT NOT NULL CHECK(current_round >= 1),
        claim_ref TEXT COLLATE "C",
        lease_expires_at BIGINT,
        payload_json TEXT COLLATE "C" NOT NULL CHECK(payload_json IS JSON),
        created_at_us BIGINT GENERATED ALWAYS AS (
            app_core.task_instant_us(payload_json::json #>> '{created_at}')
        ) STORED NOT NULL,
        updated_at_us BIGINT GENERATED ALWAYS AS (
            app_core.task_instant_us(payload_json::json #>> '{updated_at}')
        ) STORED NOT NULL,
        UNIQUE(owner_source, owner_namespace, principal_id, request_key),
        CHECK((claim_ref IS NULL) = (lease_expires_at IS NULL))
    );
CREATE INDEX agent_tasks_owner ON app_core.agent_tasks (
        owner_source, owner_namespace, principal_id, task_ref
    );
CREATE INDEX agent_tasks_recovery_queued ON app_core.agent_tasks(task_ref) WHERE state='queued';
CREATE INDEX agent_tasks_recovery_running ON app_core.agent_tasks(lease_expires_at,task_ref) WHERE state='running';
CREATE INDEX agent_tasks_conversation_lifecycle ON app_core.agent_tasks (owner_namespace,(payload_json::json #>> '{metadata,conversation_id}'),task_ref);
CREATE INDEX agent_tasks_owner_created ON app_core.agent_tasks (owner_source,owner_namespace,principal_id,((app_core.task_timestamp_order_v1(payload_json::json #>> '{created_at}')||'|'||task_ref) COLLATE "C") DESC);
CREATE INDEX agent_tasks_conversation_created ON app_core.agent_tasks (owner_source,owner_namespace,principal_id,(payload_json::json #>> '{metadata,conversation_id}'),((app_core.task_timestamp_order_v1(payload_json::json #>> '{created_at}')||'|'||task_ref) COLLATE "C") DESC);
CREATE INDEX agent_tasks_conversation_active ON app_core.agent_tasks (owner_source,owner_namespace,principal_id,(payload_json::json #>> '{metadata,conversation_id}'),((app_core.task_timestamp_order_v1(payload_json::json #>> '{created_at}')||'|'||task_ref) COLLATE "C") DESC) WHERE state IN ('queued','running','waiting_input');
CREATE INDEX agent_tasks_retention ON app_core.agent_tasks(updated_at_us,task_ref);
CREATE INDEX workspace_active_tasks ON app_core.agent_tasks (principal_id, owner_namespace) WHERE owner_source='workbench' AND state IN ('queued','running','waiting_input');
```

</details>

### `audit_reference_claims`

两类审计共用的原子引用占用表；唯一键在并发插入时阻止跨表同名引用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.audit_reference_claims (audit_ref text COLLATE "C" PRIMARY KEY, owner_kind text NOT NULL CHECK(owner_kind IN ('business','operation')));
```

</details>

### `business_audit_events`

记录会话生命周期和请求拒绝的脱敏审计。认证来源固定为工作台，成功与拒绝事件分别检查字段组合。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.business_audit_events (
        authorization_space_ref TEXT COLLATE "C" NOT NULL,
        audit_ref TEXT COLLATE "C" PRIMARY KEY,
        event_type TEXT COLLATE "C" NOT NULL CHECK(event_type IN (
            'conversation_created', 'conversation_create_denied', 'conversation_deleted',
            'conversation_restored', 'conversation_purged'
        )),
        result TEXT COLLATE "C" NOT NULL CHECK(result IN ('succeeded', 'denied')),
        operation_id TEXT COLLATE "C" NOT NULL,
        trace_id TEXT COLLATE "C" NOT NULL,
        identity_source TEXT COLLATE "C" NOT NULL CHECK(identity_source = 'workbench'),
        identity_partition_ref TEXT COLLATE "C" NOT NULL,
        credential_ref TEXT COLLATE "C" NOT NULL,
        auth_session_ref TEXT COLLATE "C" NOT NULL,
        principal_id TEXT COLLATE "C" NOT NULL,
        org_context_ref TEXT COLLATE "C" NOT NULL,
        department_id TEXT COLLATE "C" NOT NULL,
        permission_epoch TEXT COLLATE "C" NOT NULL,
        object_ref TEXT COLLATE "C" NOT NULL,
        error_code TEXT COLLATE "C" CHECK(error_code IS NULL OR error_code IN ('AUTH_SERVICE_UNAVAILABLE', 'AUTH_SESSION_MISSING', 'AUTH_SESSION_INVALID', 'AUTH_SESSION_EXPIRED', 'AUTH_SESSION_REVOKED', 'AUTH_SESSION_BINDING_MISMATCH', 'REQUEST_BODY_INVALID', 'REQUEST_BODY_TOO_LARGE', 'REQUEST_FIELD_INVALID', 'METHOD_NOT_ALLOWED', 'UNSUPPORTED_MEDIA_TYPE', 'REQUEST_TIMEOUT', 'REQUEST_IDEMPOTENCY_CONFLICT', 'IDEMPOTENCY_CONFLICT', 'IDEMPOTENCY_IN_PROGRESS', 'TASK_NOT_FOUND', 'TASK_CONFLICT', 'MODEL_NOT_CONFIGURED', 'MODEL_TOOLS_REQUIRED', 'MODEL_CONFIGURATION_CONFLICT', 'REQUEST_LEASE_LOST', 'PERMISSION_DENIED', 'PERMISSION_EPOCH_CHANGED', 'SCOPE_DENIED', 'CONVERSATION_NOT_FOUND', 'CONVERSATION_INVALID', 'CONVERSATION_DELETED', 'CONVERSATION_LIMIT_REACHED', 'SSE_CURSOR_INVALID', 'SSE_CURSOR_EXPIRED', 'RATE_LIMITED', 'STORAGE_CAPACITY_EXCEEDED', 'SERVICE_NOT_READY', 'INTERNAL_ERROR')),
        http_status BIGINT CHECK(http_status IS NULL OR http_status BETWEEN 400 AND 599),
        requested_scope_state TEXT COLLATE "C"
            CHECK(requested_scope_state IN ('absent', 'equal', 'narrowed', 'expanded')),
        created_at BIGINT NOT NULL,
        retention_expires_at BIGINT NOT NULL,
        CHECK((event_type IN ('conversation_created', 'conversation_create_denied')) =
              (requested_scope_state IS NOT NULL)),
        CHECK(event_type <> 'conversation_created' OR requested_scope_state <> 'expanded'),
        CHECK((event_type = 'conversation_create_denied') = (result = 'denied')),
        CHECK(
            (result = 'succeeded' AND error_code IS NULL AND http_status IS NULL)
            OR (result = 'denied' AND error_code IS NOT NULL AND http_status IS NOT NULL AND (
                (error_code = 'SCOPE_DENIED' AND http_status = 403 AND requested_scope_state = 'expanded')
                OR (error_code = 'SERVICE_NOT_READY' AND http_status = 503 AND requested_scope_state <> 'expanded')
            ))
        )
    );
CREATE UNIQUE INDEX idx_business_audit_created_object
           ON app_core.business_audit_events (authorization_space_ref, object_ref)
           WHERE event_type = 'conversation_created';
CREATE INDEX idx_business_audit_deleted_object
           ON app_core.business_audit_events (authorization_space_ref, object_ref)
           WHERE event_type = 'conversation_deleted';
CREATE INDEX idx_business_audit_retention
           ON app_core.business_audit_events (retention_expires_at, audit_ref);
CREATE TRIGGER claim_business_audit_reference BEFORE INSERT ON app_core.business_audit_events
 FOR EACH ROW EXECUTE FUNCTION app_core.claim_audit_reference('business');
CREATE TRIGGER release_business_audit_reference AFTER DELETE ON app_core.business_audit_events
 FOR EACH ROW EXECUTE FUNCTION app_core.release_audit_reference();
```

</details>

### `conversation_attachment_chunks`

按原件分块顺序保存的私有二进制内容。原件删除时级联清理。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.conversation_attachment_chunks (
        attachment_ref TEXT NOT NULL REFERENCES app_core.conversation_attachments(attachment_ref) ON DELETE CASCADE,
        part INTEGER NOT NULL CHECK (part>=0), content BYTEA NOT NULL,
        PRIMARY KEY (attachment_ref,part));
```

</details>

### `conversation_attachments`

会话所有者登记的原件、内容身份和回收时间。发送消息时认领。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.conversation_attachments (
        attachment_ref TEXT PRIMARY KEY, authorization_space_ref TEXT NOT NULL, conversation_id TEXT NOT NULL,
        owner_source TEXT NOT NULL CHECK (owner_source = 'workbench'),
        principal_id TEXT NOT NULL, request_key TEXT NOT NULL,
        filename TEXT NOT NULL, media_type TEXT NOT NULL, size_bytes BIGINT NOT NULL CHECK (size_bytes>0),
        expected_sha256 TEXT, sha256 TEXT, state TEXT NOT NULL CHECK (state IN ('pending','ready','attached')),
        expires_at TIMESTAMPTZ, CHECK (state='pending' OR sha256 IS NOT NULL),
        CHECK ((state='attached') = (expires_at IS NULL)),
        UNIQUE (authorization_space_ref, conversation_id, owner_source, principal_id, request_key),
        FOREIGN KEY (authorization_space_ref, conversation_id)
            REFERENCES app_core.conversations(authorization_space_ref, conversation_id) ON DELETE CASCADE);
CREATE INDEX conversation_attachment_expiry ON app_core.conversation_attachments(expires_at)
       WHERE expires_at IS NOT NULL;
```

</details>

### `conversation_operation_admissions`

运维会话的单次准入绑定。保存原场景、目标摘要、身份及硬截止，用于恢复后继续核验；与业务审计引用互斥。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.conversation_operation_admissions (authorization_space_ref TEXT COLLATE "C" NOT NULL, conversation_id TEXT COLLATE "C" NOT NULL, audit_ref TEXT COLLATE "C" NOT NULL UNIQUE, run_ref TEXT COLLATE "C" NOT NULL, target_digest TEXT COLLATE "C" NOT NULL, scenario_ref TEXT COLLATE "C" NOT NULL, identity_source TEXT COLLATE "C" NOT NULL CHECK(identity_source = 'workbench'), principal_id TEXT COLLATE "C" NOT NULL, auth_session_ref TEXT COLLATE "C" NOT NULL, organization_context_ref TEXT COLLATE "C" NOT NULL, original_deadline BIGINT NOT NULL, PRIMARY KEY(authorization_space_ref, conversation_id), FOREIGN KEY(authorization_space_ref, conversation_id) REFERENCES app_core.conversations(authorization_space_ref, conversation_id) ON DELETE CASCADE, CHECK(length(target_digest)=71 AND substr(target_digest,1,7)='sha256:' AND substr(target_digest,8,64) ~ '^[0-9a-f]{64}$'));
CREATE TRIGGER claim_operation_audit_reference BEFORE INSERT ON app_core.conversation_operation_admissions
 FOR EACH ROW EXECUTE FUNCTION app_core.claim_audit_reference('operation');
CREATE TRIGGER release_operation_audit_reference AFTER DELETE ON app_core.conversation_operation_admissions
 FOR EACH ROW EXECUTE FUNCTION app_core.release_audit_reference();
```

</details>

### `conversations`

授权空间内的会话头与约束。保存上下文身份、范围上限、回收站状态、标题及助手消息提交版本，正文和任务分别由从属表保存。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.conversations (
        authorization_space_ref TEXT COLLATE "C" NOT NULL,
        conversation_id TEXT COLLATE "C" NOT NULL,
        context_snapshot_ref TEXT COLLATE "C" NOT NULL,
        context_snapshot_hash TEXT COLLATE "C" NOT NULL,
        audit_ref TEXT COLLATE "C" NOT NULL,
        scope_ceiling_json TEXT COLLATE "C",
        created_at BIGINT NOT NULL,
        updated_at BIGINT NOT NULL,
        deleted_at BIGINT,
        next_sequence BIGINT NOT NULL CHECK(next_sequence >= 0),
        knowledge_scope_json TEXT COLLATE "C",
        title TEXT COLLATE "C" NOT NULL DEFAULT '新对话' CHECK(length(title) BETWEEN 1 AND 20),
        title_seed_message_id TEXT COLLATE "C",
        PRIMARY KEY(authorization_space_ref, conversation_id),
        CONSTRAINT conversations_knowledge_scope_valid CHECK (
            knowledge_scope_json IS NULL
            OR knowledge_scope_json = '{"audience_kind":"platform_public","organization_context_ref":null,"schema_version":1,"use_context":"general_assistance"}'
            OR knowledge_scope_json ~ '^\{"audience_kind":"organization_private","organization_context_ref":"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}","schema_version":1,"use_context":"general_assistance"\}$'
        )
    );
CREATE INDEX idx_conversations_space_deleted_updated
           ON app_core.conversations (authorization_space_ref, deleted_at, updated_at, created_at);
CREATE INDEX idx_conversations_space_deleted_updated_ref
           ON app_core.conversations (authorization_space_ref, deleted_at, updated_at, created_at, conversation_id);
CREATE INDEX idx_conversations_owner_trash ON app_core.conversations (authorization_space_ref,deleted_at,conversation_id) WHERE deleted_at IS NOT NULL;
CREATE INDEX idx_conversations_expired_trash ON app_core.conversations (deleted_at,authorization_space_ref,conversation_id) WHERE deleted_at IS NOT NULL;
CREATE TRIGGER conversations_knowledge_scope_immutable BEFORE UPDATE OF knowledge_scope_json ON app_core.conversations
 FOR EACH ROW EXECUTE FUNCTION app_core.reject_knowledge_scope_change();
```

</details>

### `knowledge_revocations`

按知识空间和资料范围持久保存最高撤权修订；与内容擦除同事务提交，任务和消息写入据此拒绝旧来源迟到回写。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[knowledge_revocations.py](../../src/app/infrastructure/task_store/knowledge_revocations.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.knowledge_revocations (
        space_ref TEXT COLLATE "C" NOT NULL,
        object_kind TEXT COLLATE "C" NOT NULL
            CHECK(object_kind IN ('space','source','source_lineage','source_version','material','knowledge_version')),
        object_ref TEXT COLLATE "C" NOT NULL,
        effect_revision BIGINT NOT NULL CHECK(effect_revision >= 1),
        PRIMARY KEY(space_ref,object_kind,object_ref)
    );
```

</details>

### `message_idempotency_records`

消息请求的执行幂等与恢复事实。持有执行引用、心跳、派发记录和待最终落库内容，结果未知不能被普通重试覆盖。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.message_idempotency_records (
               authorization_space_ref TEXT COLLATE "C" NOT NULL,
               conversation_id TEXT COLLATE "C" NOT NULL,
               operation TEXT COLLATE "C" NOT NULL,
               idempotency_key_ref TEXT COLLATE "C" NOT NULL,
               request_hash TEXT COLLATE "C" NOT NULL,
               status TEXT COLLATE "C" NOT NULL,
               execution_ref TEXT COLLATE "C" NOT NULL
                   CHECK(length(execution_ref) BETWEEN 1 AND 256 AND execution_ref = trim(execution_ref)),
               attempt_count BIGINT NOT NULL DEFAULT 1 CHECK(attempt_count >= 1),
               heartbeat_at BIGINT,
               expires_at BIGINT,
               user_message_id TEXT COLLATE "C",
               assistant_message_id TEXT COLLATE "C",
               response_json TEXT COLLATE "C",
               created_at BIGINT NOT NULL,
               updated_at BIGINT NOT NULL, dispatches_json TEXT COLLATE "C", prepared_finalization_json TEXT COLLATE "C",
               PRIMARY KEY(authorization_space_ref, conversation_id, operation, idempotency_key_ref),
               FOREIGN KEY(authorization_space_ref, conversation_id)
                   REFERENCES app_core.conversations(authorization_space_ref, conversation_id) ON DELETE CASCADE
           );
CREATE UNIQUE INDEX idx_pending_message_finalization ON app_core.message_idempotency_records (authorization_space_ref,conversation_id) WHERE prepared_finalization_json IS NOT NULL AND status!='completed';
CREATE INDEX idx_message_idempotency_expiry
           ON app_core.message_idempotency_records (expires_at, heartbeat_at);
CREATE INDEX idx_message_idempotency_space_updated
           ON app_core.message_idempotency_records (authorization_space_ref, updated_at);
CREATE INDEX message_idempotency_terminal_expiry ON app_core.message_idempotency_records(updated_at)
 WHERE status IN ('completed','failed','abandoned');
```

</details>

### `messages`

会话内已持久化的用户或助手消息投影。正文、展示数据、结束原因及关联计数来自消息提交事务；按消息序列读取。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.messages (
               authorization_space_ref TEXT COLLATE "C" NOT NULL,
               conversation_id TEXT COLLATE "C" NOT NULL,
               message_id TEXT COLLATE "C" NOT NULL,
               message_sequence BIGINT NOT NULL CHECK(message_sequence >= 0),
               role TEXT COLLATE "C" NOT NULL,
               created_at BIGINT NOT NULL,
               finish_reason TEXT COLLATE "C" NOT NULL,
               citation_count BIGINT NOT NULL CHECK(citation_count >= 0),
               task_count BIGINT NOT NULL CHECK(task_count >= 0),
               content_hash TEXT COLLATE "C",
               content_text TEXT COLLATE "C",
               display_json TEXT COLLATE "C" NOT NULL,
               trace_id TEXT COLLATE "C",
               FOREIGN KEY(authorization_space_ref, conversation_id)
                   REFERENCES app_core.conversations(authorization_space_ref, conversation_id) ON DELETE CASCADE,
               PRIMARY KEY(authorization_space_ref, conversation_id, message_id),
               UNIQUE(authorization_space_ref, conversation_id, message_sequence)
           );
CREATE INDEX idx_messages_space_conversation_sequence
           ON app_core.messages (authorization_space_ref, conversation_id, message_sequence);
```

</details>

### `model_configuration_revisions`

本实例支持档位的模型按修订追加生成策略。最新修订只影响后续新任务，历史恢复同样追加记录。

定义与读写实现：[model_configuration.py](../../src/app/infrastructure/model_configuration.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.model_configuration_revisions (model_ref TEXT NOT NULL CHECK(length(model_ref) BETWEEN 1 AND 128), revision BIGINT NOT NULL CHECK(revision > 0), configuration_json TEXT NOT NULL CHECK(octet_length(configuration_json) <= 16384), created_at BIGINT NOT NULL, modified_by TEXT NOT NULL CHECK(length(modified_by) BETWEEN 1 AND 256), PRIMARY KEY(model_ref,revision));
```

</details>

### `model_selection`

实例新任务的默认模型；显式切换与受理共享事务锁。

定义与读写实现：[model_configuration.py](../../src/app/infrastructure/model_configuration.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.model_selection (singleton BOOLEAN PRIMARY KEY CHECK(singleton), model_ref TEXT NOT NULL CHECK(length(model_ref) BETWEEN 1 AND 128));
```

</details>

### `physical_erasure_obligations`

在线逻辑删除同事务登记的物理处理义务；运行身份只能插入/查询，独立维护证明后才能推进状态。

定义与读写实现：[erasure_obligations.py](../../src/app/infrastructure/erasure_obligations.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.physical_erasure_obligations (
        operation_ref TEXT COLLATE "C" PRIMARY KEY,
        scope_json TEXT COLLATE "C" NOT NULL CHECK(scope_json IS JSON),
        created_at_us BIGINT NOT NULL,
        cleanup_revision BIGINT NOT NULL CHECK(cleanup_revision>=1),
        state TEXT COLLATE "C" NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','rewritten','wal_retired'))
    );
CREATE INDEX core_erasure_pending ON app_core.physical_erasure_obligations(state,created_at_us,operation_ref);
```

</details>

### `plugin_configuration_revisions`

本实例各插件完整非秘密策略的追加修订；按插件读取最新修订，部署准入与运行生效状态由宿主另行管理。

定义与读写实现：[policies.py](../../src/app/infrastructure/plugins/policies.py)；[configuration.py](../../src/app/application/plugins/configuration.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.plugin_configuration_revisions (plugin_id TEXT NOT NULL CHECK(length(plugin_id) BETWEEN 1 AND 128), revision BIGINT NOT NULL CHECK(revision > 0), configuration_json TEXT NOT NULL CHECK(octet_length(configuration_json) <= 65536), created_at BIGINT NOT NULL, modified_by TEXT NOT NULL CHECK(length(modified_by) BETWEEN 1 AND 256), PRIMARY KEY(plugin_id,revision));
```

</details>

### `request_concurrency_leases`

请求并发限制的临时持久租约，按限流 scope 和 key 计数；心跳及截止决定占用是否仍有效，维护负责清理。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[request_governance.py](../../src/app/infrastructure/conversation_store/request_governance.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.request_concurrency_leases (
        lease_id TEXT COLLATE "C" NOT NULL,
        scope TEXT COLLATE "C" NOT NULL,
        key TEXT COLLATE "C" NOT NULL,
        heartbeat_at BIGINT NOT NULL,
        expires_at BIGINT NOT NULL,
        PRIMARY KEY(lease_id, scope, key),
        CONSTRAINT request_leases_scope CHECK (
            scope IN ('global','conversation') AND heartbeat_at >= 0 AND expires_at > heartbeat_at
            AND (scope <> 'global' OR key = 'message_send')
        )
    );
CREATE INDEX idx_request_concurrency_leases_expires_at
           ON app_core.request_concurrency_leases (expires_at);
CREATE INDEX idx_request_concurrency_leases_scope_key
           ON app_core.request_concurrency_leases (scope, key, expires_at);
```

</details>

### `request_rate_events`

请求频率限制窗口内的事件记录，按 scope、key 和发生时间计数；旧窗口事件可清理，不是业务审计。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[request_governance.py](../../src/app/infrastructure/conversation_store/request_governance.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.request_rate_events (
        event_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        scope TEXT COLLATE "C" NOT NULL,
        key TEXT COLLATE "C" NOT NULL,
        created_at BIGINT NOT NULL,
        CONSTRAINT request_rate_events_scope CHECK (
            scope IN ('message_token','message_conversation') AND created_at >= 0 AND event_id >= 1
        )
    );
CREATE INDEX idx_request_rate_events_scope_key_time
           ON app_core.request_rate_events (scope, key, created_at);
CREATE INDEX request_rate_events_expiry ON app_core.request_rate_events(created_at);
```

</details>

### `session_facts`

会话内已提取的结构化事实。保留事实类型、版本化载荷和来源文本摘要，供后续请求读取而非另建身份或授权来源。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[conversation_facts.py](../../src/app/infrastructure/conversation_store/conversation_facts.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.session_facts (
               authorization_space_ref TEXT COLLATE "C" NOT NULL,
               conversation_id TEXT COLLATE "C" NOT NULL,
               fact_key TEXT COLLATE "C" NOT NULL,
               fact_kind TEXT COLLATE "C" NOT NULL,
               fact_payload_json TEXT COLLATE "C" NOT NULL,
               source_text_hash TEXT COLLATE "C" NOT NULL,
               updated_at BIGINT NOT NULL,
               PRIMARY KEY(authorization_space_ref, conversation_id, fact_key),
               FOREIGN KEY(authorization_space_ref, conversation_id)
                   REFERENCES app_core.conversations(authorization_space_ref, conversation_id) ON DELETE CASCADE
           );
CREATE INDEX idx_session_facts_space_conversation_kind
           ON app_core.session_facts (authorization_space_ref, conversation_id, fact_kind);
```

</details>

### `storage_metadata`

业务隔离与外部删除账本初始化状态；结构版本、catalog指纹与存储代次由app_ops统一保存。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[app_schema.py](../../src/app/infrastructure/app_schema.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.storage_metadata (
               metadata_key TEXT COLLATE "C" PRIMARY KEY,
               metadata_value TEXT COLLATE "C" NOT NULL
           );
```

</details>

### `workspace_agent_audit`

按修订顺序保留智能体管理动作，不复制配置正文。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)；[agent_directory.py · _editor](../../src/app/infrastructure/agent_directory.py#L172)；[agent_directory.py · _append](../../src/app/infrastructure/agent_directory.py#L156)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.workspace_agent_audit (
        agent_id TEXT COLLATE "C" NOT NULL, revision BIGINT NOT NULL, version BIGINT NOT NULL,
        actor_ref TEXT COLLATE "C" NOT NULL, action TEXT NOT NULL, created_at BIGINT NOT NULL,
        PRIMARY KEY (agent_id, revision),
        FOREIGN KEY (agent_id, version) REFERENCES app_core.workspace_agent_versions
    );
```

</details>

### `workspace_agent_preferences`

按账号分区保存收藏和最近使用，不提供任何授权。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)；[agent_directory.py · _SELECT](../../src/app/infrastructure/agent_directory.py#L32)；[agent_directory.py · PostgresAgentDirectory](../../src/app/infrastructure/agent_directory.py#L199)；[agent_directory.py · admit_agent](../../src/app/infrastructure/agent_directory.py#L343)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.workspace_agent_preferences (
        agent_id TEXT COLLATE "C" NOT NULL REFERENCES app_core.workspace_agents,
        owner_partition TEXT COLLATE "C" NOT NULL, favorite BOOLEAN NOT NULL DEFAULT FALSE, last_used_at BIGINT,
        PRIMARY KEY (owner_partition, agent_id)
    );
```

</details>

### `workspace_agent_selections`

会话下一条消息的默认选择，随会话彻底删除而清理。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)；[agent_directory.py · PostgresAgentDirectory](../../src/app/infrastructure/agent_directory.py#L199)；[agent_directory.py · admit_agent](../../src/app/infrastructure/agent_directory.py#L343)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.workspace_agent_selections (
        authorization_space_ref TEXT COLLATE "C" NOT NULL, conversation_id TEXT COLLATE "C" NOT NULL,
        revision BIGINT NOT NULL CHECK (revision > 0), agent_id TEXT COLLATE "C", version BIGINT,
        preview BOOLEAN NOT NULL DEFAULT FALSE,
        PRIMARY KEY (authorization_space_ref, conversation_id),
        FOREIGN KEY (authorization_space_ref, conversation_id)
            REFERENCES app_core.conversations ON DELETE CASCADE,
        FOREIGN KEY (agent_id, version) REFERENCES app_core.workspace_agent_versions MATCH FULL,
        CHECK (NOT preview OR agent_id IS NOT NULL)
    );
```

</details>

### `workspace_agent_versions`

只追加的配置历史，恢复旧配置会产生新的版本。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)；[agent_directory.py · _editor](../../src/app/infrastructure/agent_directory.py#L172)；[agent_directory.py · _append](../../src/app/infrastructure/agent_directory.py#L156)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.workspace_agent_versions (
        agent_id TEXT COLLATE "C" NOT NULL REFERENCES app_core.workspace_agents,
        version BIGINT NOT NULL CHECK (version > 0), author_ref TEXT COLLATE "C" NOT NULL,
        configuration_json TEXT NOT NULL CHECK (octet_length(configuration_json) <= 131072),
        created_at BIGINT NOT NULL, PRIMARY KEY (agent_id, version)
    );
```

</details>

### `workspace_agents`

智能体的稳定身份和当前版本指针。编辑草稿不会替换已发布版本。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)；[agent_directory.py · PostgresAgentDirectory](../../src/app/infrastructure/agent_directory.py#L199)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.workspace_agents (
        agent_id TEXT COLLATE "C" PRIMARY KEY,
        scope TEXT NOT NULL CHECK (scope IN ('platform','organization','personal')),
        organization_ref TEXT COLLATE "C", creator_ref TEXT COLLATE "C" NOT NULL, owner_partition TEXT COLLATE "C",
        revision BIGINT NOT NULL CHECK (revision > 0), draft_version BIGINT NOT NULL CHECK (draft_version > 0),
        published_version BIGINT, enabled BOOLEAN NOT NULL, created_at BIGINT NOT NULL,
        CHECK ((scope = 'platform') = (organization_ref IS NULL)),
        CHECK ((scope = 'personal') = (owner_partition IS NOT NULL)),
        CHECK (published_version IS NULL OR published_version BETWEEN 1 AND draft_version),
        CHECK (NOT enabled OR published_version IS NOT NULL)
    );
CREATE INDEX workspace_agent_org ON app_core.workspace_agents (scope, organization_ref, owner_partition);
```

</details>

### `workspace_collaboration_runs`

随任务和原消息共同提交的不可变分支回执。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)；[collaboration_store.py · link_branch](../../src/app/infrastructure/collaboration_store.py#L141)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.workspace_collaboration_runs (
        group_ref TEXT COLLATE "C" NOT NULL REFERENCES app_core.workspace_collaborations ON DELETE CASCADE,
        step_key TEXT COLLATE "C" NOT NULL, attempt BIGINT NOT NULL CHECK (attempt BETWEEN 1 AND 4),
        task_ref TEXT COLLATE "C" NOT NULL UNIQUE, receipt_json TEXT NOT NULL, accepted_at BIGINT NOT NULL,
        PRIMARY KEY (group_ref, step_key, attempt)
    );
```

</details>

### `workspace_collaborations`

保存独立工作台的协作任务图、后台执行上限和下次领取时刻。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)；[collaboration_store.py · PostgresGroupRepository](../../src/app/infrastructure/collaboration_store.py#L56)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.workspace_collaborations (
        group_ref TEXT COLLATE "C" PRIMARY KEY,
        authorization_space_ref TEXT COLLATE "C" NOT NULL, principal_id TEXT COLLATE "C" NOT NULL,
        conversation_id TEXT COLLATE "C" NOT NULL, operation_id TEXT COLLATE "C" NOT NULL,
        request_digest TEXT NOT NULL, revision BIGINT NOT NULL CHECK (revision > 0),
        record_json TEXT NOT NULL CHECK (octet_length(record_json) <= 4194304),
        next_tick BIGINT, claim_ref TEXT COLLATE "C", created_at BIGINT NOT NULL,
        FOREIGN KEY (authorization_space_ref, conversation_id)
            REFERENCES app_core.conversations ON DELETE CASCADE,
        UNIQUE (authorization_space_ref, principal_id, operation_id)
    );
CREATE INDEX workspace_group_due ON app_core.workspace_collaborations (next_tick) WHERE next_tick IS NOT NULL;
CREATE INDEX workspace_group_history ON app_core.workspace_collaborations (authorization_space_ref, principal_id, conversation_id, created_at DESC, group_ref DESC);
```

</details>

### `workspace_definition_events`

按空间顺序追加的业务定义变更与试点启停记录。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.workspace_definition_events (
        space_ref TEXT COLLATE "C" NOT NULL,
        revision BIGINT NOT NULL CHECK (revision > 0),
        source_ref TEXT COLLATE "C" NOT NULL,
        version_ref TEXT COLLATE "C" NOT NULL,
        entry_id BIGINT NOT NULL CHECK (entry_id >= 0),
        actor_ref TEXT COLLATE "C" NOT NULL,
        operation_ref TEXT COLLATE "C" NOT NULL,
        request_digest TEXT NOT NULL,
        action TEXT NOT NULL,
        recorded_at TIMESTAMPTZ NOT NULL,
        entry_json TEXT CHECK (octet_length(entry_json) <= 16384),
        PRIMARY KEY (space_ref, revision),
        UNIQUE (space_ref, actor_ref, operation_ref),
        CHECK ((entry_id = 0) = (entry_json IS NULL)),
        CHECK ((entry_id = 0) = (action IN ('enable','disable')))
    );
CREATE INDEX workspace_definition_latest ON app_core.workspace_definition_events
        (space_ref,source_ref,version_ref,entry_id,revision DESC);
```

</details>

### `workspace_planning`

记录自动规划的幂等受理、单次派发及经过校验的结果。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)；[planning_store.py · PostgresPlanningJournal](../../src/app/infrastructure/planning_store.py#L23)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE app_core.workspace_planning (
        authorization_space_ref TEXT COLLATE "C" NOT NULL, principal_id TEXT COLLATE "C" NOT NULL,
        conversation_id TEXT COLLATE "C" NOT NULL, operation_id TEXT COLLATE "C" NOT NULL,
        request_digest TEXT NOT NULL, created_at BIGINT NOT NULL,
        invocation_ref TEXT COLLATE "C" UNIQUE, dispatch_digest TEXT, usage_json TEXT, reply_json TEXT,
        PRIMARY KEY (authorization_space_ref, principal_id, operation_id),
        FOREIGN KEY (authorization_space_ref, conversation_id) REFERENCES app_core.conversations ON DELETE CASCADE,
        CHECK ((invocation_ref IS NULL) = (dispatch_digest IS NULL)),
        CHECK (octet_length(reply_json) <= 2097152)
    );
CREATE INDEX workspace_plan_quota ON app_core.workspace_planning (principal_id, created_at DESC);
```

</details>

## 字段

### `agent_task_answer_events.event_json`

已公开校验的规范事件 JSON；正文按最多 4 KiB 切帧，整批事务提交。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

### `agent_task_answer_events.round_number`

所属任务的固定轮次，其他轮次不可复用本轮游标；独立任务也使用此字段。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

### `agent_task_answer_events.sequence`

本轮单调事件序号，与控制记录同一事务增加。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

### `agent_task_answer_events.task_ref`

原任务引用，与原轮次共同限定草稿、游标和清理范围。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

### `agent_task_answer_streams.closed`

轮次流是否结束；终态只保留有限游标和状态。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

### `agent_task_answer_streams.draft_ref`

活动正文模型调用引用，切换尝试必须撤回旧草稿。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

### `agent_task_answer_streams.minimum_sequence`

当前保留的最小事件序号；格式与归属合法的游标表示最后已读事件，小于此值减一时返回过期，等于此值减一仍可续读。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

### `agent_task_answer_streams.next_sequence`

下一条待写入事件的序号，随提交递增，草稿清理不重置；大于或等于此值的读取游标无效。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

### `agent_task_answer_streams.round_number`

所属任务的固定轮次，其他轮次不可复用本轮游标；独立任务也使用此字段。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

### `agent_task_answer_streams.task_ref`

原任务引用，与原轮次共同限定草稿、游标和清理范围。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

### `agent_task_answer_streams.text_chars`

当前持久草稿的字符计数，上限 64000；清理后归零。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[answer_stream.py](../../src/app/infrastructure/task_store/answer_stream.py)。

### `agent_task_input_receipts.receipt_json`

补答受理的规范 JSON 回执；与任务修订、新执行轮及消息共同提交，重复补答返回原回执。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_task_input_receipts.request_key`

本次补答的幂等请求键，仅在所属任务内唯一。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_task_input_receipts.task_ref`

所属认知任务的稳定引用；关联执行轮、步骤及补答回执，任务物理删除时从属记录级联删除。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_task_rounds.deadline_at_us`

由原轮截止JSON生成的UTC整数微秒，清理与恢复不延长原执行预算。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `agent_task_rounds.outcome_json`

该轮 TaskRoundSnapshot 的规范 JSON 结果；后续补答创建新轮，不改写旧轮观察和结果。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[rows.py](../../src/app/infrastructure/task_store/rows.py)。

### `agent_task_rounds.round_json`

ExecutionRound 的完整规范 JSON，包含原始硬截止、模型调用预约和已消耗预算；恢复使用原值，不重置时间或次数。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[rows.py](../../src/app/infrastructure/task_store/rows.py)。

### `agent_task_rounds.round_number`

任务执行轮序号，从 1 开始；与 task_ref 联合定位已保存的原轮次，不因重启重置。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[rows.py](../../src/app/infrastructure/task_store/rows.py)。

### `agent_task_rounds.task_ref`

所属认知任务的稳定引用；关联执行轮、步骤及补答回执，任务物理删除时从属记录级联删除。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[rows.py](../../src/app/infrastructure/task_store/rows.py)。

### `agent_task_steps.round_number`

任务执行轮序号，从 1 开始；与 task_ref 联合定位已保存的原轮次，不因重启重置。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[rows.py](../../src/app/infrastructure/task_store/rows.py)。

### `agent_task_steps.sequence`

任务内步骤顺序号，从 1 开始；与 task_ref 联合唯一，不按恢复次数重新编号。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[rows.py](../../src/app/infrastructure/task_store/rows.py)。

### `agent_task_steps.step_json`

TaskStep 的完整规范 JSON，保留原生模型轮次和工具收据；读取必须核对任务、步骤引用、轮次及序号，公开进度不直接暴露完整载荷。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[rows.py](../../src/app/infrastructure/task_store/rows.py)。

### `agent_task_steps.step_ref`

任务内稳定步骤引用；唯一约束防止一项原生调用被重复登记为不同步骤。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[rows.py](../../src/app/infrastructure/task_store/rows.py)。

### `agent_task_steps.task_ref`

所属认知任务的稳定引用；关联执行轮、步骤及补答回执，任务物理删除时从属记录级联删除。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[rows.py](../../src/app/infrastructure/task_store/rows.py)。

### `agent_tasks.claim_ref`

当前执行者的租约引用；未领取或释放后为空，必须与 lease_expires_at 同时为空或非空。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.created_at_us`

由原任务JSON创建时刻生成的UTC整数微秒，不单独导入或回写JSON。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `agent_tasks.current_round`

当前执行轮序号，从 1 开始；必须存在对应 agent_task_rounds 记录。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.input_digest`

受理任务输入的规范身份摘要；重复请求必须与原输入相同，不能以同键覆盖另一任务。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.lease_expires_at`

当前执行租约截止，以 UTC Unix epoch 微秒整数保存；与 claim_ref 配对，不能延长原执行轮硬截止。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.owner_namespace`

任务所有者命名空间，来自受信任务归属；与来源及主体共同隔离查询。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.owner_source`

任务所有者的权威来源，从任务快照投影；读取时必须与 payload_json 内 owner.source 一致。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.payload_json`

TaskRun 除 round 外的完整规范 JSON 快照，含身份、输入、当前状态、metadata 和时间事实；轮次在独立表保存。读取必须复核 SQL 投影列，不能把 JSON 当作未经验证的备份。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.principal_id`

受信身份上下文中的主体标识；与身份来源及命名空间共同限定归属。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.request_key`

任务受理幂等键；在同一 owner 来源、命名空间及主体范围内唯一。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.revision`

任务状态的正整数修订号；更新使用比较并交换，旧快照不能覆盖新状态。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.state`

任务当前状态的 SQL 投影；必须与 TaskRun 快照一致，排队、运行和待补答计入活动任务索引。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.task_ref`

所属认知任务的稳定引用；关联执行轮、步骤及补答回执，任务物理删除时从属记录级联删除。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[store.py](../../src/app/infrastructure/task_store/store.py)。

### `agent_tasks.updated_at_us`

由任务JSON更新时间生成的UTC整数微秒，供保留候选范围索引使用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `audit_reference_claims.audit_ref`

跨业务审计与作业受理审计唯一的不可变审计引用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `audit_reference_claims.owner_kind`

原审计类别，仅允许business或operation；由对应插入触发器写入。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `business_audit_events.audit_ref`

业务审计唯一引用；触发器禁止与运维准入复用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.auth_session_ref`

当前认证会话或已持久化任务委托的非秘密引用，用于审计关联；不作为稳定历史归属。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.authorization_space_ref`

授权空间引用由受信身份上下文给出。按 conversation_id 读写或删除会话数据时，须同时限定该授权空间。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.created_at`

记录创建时刻，以 UTC Unix epoch 微秒整数保存。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.credential_ref`

本次受信身份采用的凭据公开引用；不保存凭据本身。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.department_id`

操作时业务身份的部门标识；仅保存脱敏身份关联事实。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.error_code`

拒绝事件的公开安全错误码；成功事件必须为空。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.event_type`

会话创建、删除、恢复、清理或业务拒绝的固定事件类别；合法值由 DDL 约束。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.http_status`

拒绝对应的 HTTP 状态，范围 400 至 599；成功事件必须为空。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.identity_partition_ref`

服务端账号授权分区引用。保留操作发生时的分区，避免调岗后沿用原有访问权。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.identity_source`

受信认证来源，固定为 workbench。结合原账号分区识别历史操作主体。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.object_ref`

审计涉及的业务对象引用；会话生命周期事件使用对应会话引用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.operation_id`

触发审计的公开业务操作标识，用于关联接口行为，不是认知任务引用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.org_context_ref`

操作发生时的账号组织上下文，由服务端授权结果确定。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.permission_epoch`

操作时采用的权限修订标识，用于解释当时的权限判断。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.principal_id`

受信身份上下文中的主体标识；与身份来源及命名空间共同限定归属。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.requested_scope_state`

请求范围相对权威上限的比较结果；创建拒绝中的越界范围记录为 expanded。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.result`

审计结果，只能 succeeded 或 denied；拒绝必须同时提供安全错误码与 HTTP 状态。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.retention_expires_at`

业务审计保留截止，以 UTC Unix epoch 微秒整数保存；清理须同时满足会话关联保留条件。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `business_audit_events.trace_id`

产生本记录的请求链路标识；仅用于追踪，不构成授权或幂等身份。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[business_audit.py](../../src/app/infrastructure/conversation_store/business_audit.py)。

### `conversation_attachment_chunks.attachment_ref`

关联原件，原件与该分块一起回收。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachment_chunks.content`

该序号的一段非空原始字节；单块受附件传输上限约束。恢复按连续序号有界读取至末块，核对总长度和原件摘要。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)；[attachments.py](../../src/app/schemas/attachments.py)。

### `conversation_attachment_chunks.part`

从零开始的连续数据块序号。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.attachment_ref`

服务端分配的稳定附件引用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.authorization_space_ref`

可信会话所属的授权命名空间。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.conversation_id`

附件所属会话，与命名空间共同关联会话。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.expected_sha256`

调用方登记时可选的完整性摘要，用于核对幂等重放。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.expires_at`

未发送草稿的到期时间，已发送原件随会话保留。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.filename`

供对话展示和下载的原始文件名。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.media_type`

登记时声明并在接收原件时检查的媒体类型。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.owner_source`

附件归属主体的认证来源，固定为 workbench。与授权分区、会话、主体和请求键共同限定重复提交。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.principal_id`

可信请求中登记附件的主体。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.request_key`

同一会话主体重复登记原件使用的幂等键。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.sha256`

原件采用时核对的完整内容 SHA-256，以小写十六进制保存。pending 状态与登记的可选声明相同，不代表已存在原件；ready 和 attached 状态须与全部字节重新计算的摘要一致。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.size_bytes`

原件的声明长度，接收必须逐字节匹配。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_attachments.state`

待传输、已接收或已随消息发送的原件状态。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `conversation_operation_admissions.audit_ref`

运维会话准入审计引用；全局唯一且不得与 business_audit_events.audit_ref 碰撞。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversation_operation_admissions.auth_session_ref`

本次操作采用的受信认证会话引用；用于恢复后核权及关联，不存放会话凭据。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversation_operation_admissions.authorization_space_ref`

授权空间引用由受信身份上下文给出。按 conversation_id 读写或删除会话数据时，须同时限定该授权空间。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversation_operation_admissions.conversation_id`

所属会话的服务端引用；须与 authorization_space_ref 联合定位，关联记录随会话物理清理级联删除。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversation_operation_admissions.identity_source`

受信认证来源，固定为 workbench。结合稳定分区核对任务和会话归属。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversation_operation_admissions.organization_context_ref`

准入身份的组织上下文引用；恢复核权时与原任务绑定复核。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversation_operation_admissions.original_deadline`

受理时确定的原执行 UTC 硬截止；恢复或重试不得延长。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversation_operation_admissions.principal_id`

受信身份上下文中的主体标识；与身份来源及命名空间共同限定归属。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversation_operation_admissions.run_ref`

本次运维运行引用；恢复后仍绑定同一次受理，不另起独立授权。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversation_operation_admissions.scenario_ref`

受理的固定运维场景引用；不允许恢复时替换为另一场景。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversation_operation_admissions.target_digest`

运维目标规范身份的带 sha256: 前缀摘要；必须匹配原准入目标。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversations.audit_ref`

创建该会话的审计或运维准入引用；两类引用由互斥触发器防止碰撞。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversations.authorization_space_ref`

授权空间引用由受信身份上下文给出。按 conversation_id 读写或删除会话数据时，须同时限定该授权空间。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversations.context_snapshot_hash`

创建会话采用的上下文快照身份哈希；用于核验快照绑定，不是消息正文摘要。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversations.context_snapshot_ref`

创建会话时采用的权威上下文快照引用；后续操作须保持该会话所属身份边界。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversations.conversation_id`

所属会话的服务端引用；须与 authorization_space_ref 联合定位，关联记录随会话物理清理级联删除。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversations.created_at`

记录创建时刻，以 UTC Unix epoch 微秒整数保存。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversations.deleted_at`

会话移入回收站的 UTC 整数微秒。首次删除取请求时刻与会话最近更新时间中的较晚者。重复删除沿用该值，恢复后清空。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[conversation_facts.py](../../src/app/infrastructure/conversation_store/conversation_facts.py)；[recycle.py](../../src/app/infrastructure/conversation_store/recycle.py)。

### `conversations.knowledge_scope_json`

本会话的规范知识范围 JSON；无知识范围时为空，非空值由知识范围纯函数和触发器校验，不从自由文本重建。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversations.next_sequence`

助手消息提交版本，从 0 开始，每次成功提交递增；冻结计划使用该值比较更新，消息排序由 messages.message_sequence 独立维护。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[unit_of_work.py](../../src/app/infrastructure/conversation_store/unit_of_work.py)。

### `conversations.scope_ceiling_json`

会话受理时固定的业务 scope 上限，使用版本化 JSON；不适用时为空，后续请求只能保持或缩小。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversations.title`

会话展示标题，默认“新对话”，长度 1 至 20 字符；不用于身份或授权判断。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversations.title_seed_message_id`

用于生成当前自动标题的消息引用；尚未选择标题种子时为空，防止重复生成覆盖。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `conversations.updated_at`

最近持久状态更新时间，以 UTC Unix epoch 微秒整数保存；恢复和维护不得使已记录的逻辑时间高水位倒退。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `knowledge_revocations.effect_revision`

同一范围的最高治理生效修订。来源、材料访问变更拒绝较旧结果；空间、来源谱系和版本删除按稳定对象永久阻断，不因更高访问修订恢复。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[knowledge_revocations.py](../../src/app/infrastructure/task_store/knowledge_revocations.py)。

### `knowledge_revocations.object_kind`

撤权对象类型：空间、来源访问、来源谱系删除、来源版本、材料访问或知识版本。访问变更使用其实际对象，操作引用不充当资料范围。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[knowledge_revocations.py](../../src/app/infrastructure/task_store/knowledge_revocations.py)。

### `knowledge_revocations.object_ref`

撤权对象的稳定引用，与对象类型和空间共同定位范围；只有来源和材料访问变更按生效修订比较，空间、来源谱系及版本删除按原对象永久阻断。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[knowledge_revocations.py](../../src/app/infrastructure/task_store/knowledge_revocations.py)。

### `knowledge_revocations.space_ref`

撤权范围所属知识空间，与对象类型、引用共同构成唯一范围。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[knowledge_revocations.py](../../src/app/infrastructure/task_store/knowledge_revocations.py)。

### `message_idempotency_records.assistant_message_id`

本请求持久化的助手消息引用；未完成或尚无助手消息时为空。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.attempt_count`

此幂等请求已开始的执行尝试数，从 1 递增；恢复不覆盖原派发事实。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.authorization_space_ref`

授权空间引用由受信身份上下文给出。按 conversation_id 读写或删除会话数据时，须同时限定该授权空间。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.conversation_id`

所属会话的服务端引用；须与 authorization_space_ref 联合定位，关联记录随会话物理清理级联删除。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.created_at`

记录创建时刻，以 UTC Unix epoch 微秒整数保存。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.dispatches_json`

已发生的模型或工具派发事实，使用版本化 JSON；为空表示尚无持久派发，恢复不能将非空记录抹为未派发。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.execution_ref`

当前执行实例的非空引用；租约更新和最终提交必须仍归该执行所有。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.expires_at`

当前执行租约 UTC 截止；为空时没有可按该列判断的执行截止，清理由状态及原时间事实决定。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.heartbeat_at`

当前执行最近一次心跳 UTC 时刻；未建立心跳时可为空。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.idempotency_key_ref`

本消息请求经验证的幂等键引用；同一键不得绑定不同请求哈希。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.operation`

消息请求的操作类别；与会话和幂等键共同限定重放范围。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.prepared_finalization_json`

准备最终消息提交的版本化 JSON；为空表示尚未准备，同一会话只允许一个未完成的准备记录。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.request_hash`

已受理消息请求的身份哈希；重复提交必须复算并匹配，不能只凭幂等键重放。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.response_json`

完成态可重放响应的版本化 JSON，payload 复用公开 ConversationMessageData；尚未完成时可为空。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.status`

消息执行的持久状态；完成可重放，已派发但无法确定结果时保留 unknown，不能当作未执行重试。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.updated_at`

最近持久状态更新时间，以 UTC Unix epoch 微秒整数保存；恢复和维护不得使已记录的逻辑时间高水位倒退。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `message_idempotency_records.user_message_id`

本请求持久化的用户消息引用；尚未形成消息时为空。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[idempotency.py](../../src/app/infrastructure/conversation_store/idempotency.py)。

### `messages.authorization_space_ref`

授权空间引用由受信身份上下文给出。按 conversation_id 读写或删除会话数据时，须同时限定该授权空间。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `messages.citation_count`

消息引用数量的非负投影；由提交的消息内容计算，不是授权范围大小。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `messages.content_hash`

用户或助手消息正文 UTF-8 字节 SHA-256 的前 24 位十六进制，加 inh_ 前缀；无适用正文时为空。用于内容追溯，不是完整 JSON 快照摘要或安全授权依据。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)；[finalization.py](../../src/app/application/conversation/finalization.py)。

### `messages.content_text`

允许保存的消息正文；无文本内容时可为空，不从展示结构猜测补写。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `messages.conversation_id`

所属会话的服务端引用；须与 authorization_space_ref 联合定位，关联记录随会话物理清理级联删除。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `messages.created_at`

记录创建时刻，以 UTC Unix epoch 微秒整数保存。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `messages.display_json`

消息展示 DTO 的当前版本化 JSON；与正文、引用和任务计数同事务持久化。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `messages.finish_reason`

消息生成或任务投影的结束原因；用于解释是否正常完成、取消或受限终止。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `messages.message_id`

会话内稳定消息引用；与授权空间及会话构成主键。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `messages.message_sequence`

会话内消息的非负顺序号，唯一约束保证历史读取顺序稳定。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `messages.role`

消息作者角色，来自已验证消息 DTO；用于区分用户输入与助手输出。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `messages.task_count`

消息关联任务数量的非负投影；与实际消息 DTO 同时写入。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[persistence.py](../../src/app/infrastructure/conversation_store/persistence.py)。

### `messages.trace_id`

原消息的诊断关联；反馈直接读取本字段，原输入和工具私有正文不进入该引用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[readers.py](../../src/app/infrastructure/conversation_store/readers.py)。

### `model_configuration_revisions.configuration_json`

模型全部可用档位策略的规范 JSON，包括启用状态、默认档位和全部生成参数，不含端点或凭据。

定义与读写实现：[model_configuration.py](../../src/app/infrastructure/model_configuration.py)。

### `model_configuration_revisions.created_at`

策略修订的创建时间，按 UTC 微秒保存。

定义与读写实现：[model_configuration.py](../../src/app/infrastructure/model_configuration.py)。

### `model_configuration_revisions.model_ref`

修订归属的稳定模型登记引用。

定义与读写实现：[model_configuration.py](../../src/app/infrastructure/model_configuration.py)。

### `model_configuration_revisions.modified_by`

实际修改主体；工作台记录账户引用，宿主 CLI 记录 operator_cli，首次初始化记录 installation。

定义与读写实现：[model_configuration.py](../../src/app/infrastructure/model_configuration.py)。

### `model_configuration_revisions.revision`

单调递增修订号；管理员保存使用预期修订检查，避免并发覆盖。

定义与读写实现：[model_configuration.py](../../src/app/infrastructure/model_configuration.py)。

### `model_selection.model_ref`

实例受理新任务时读取的模型引用。

定义与读写实现：[model_configuration.py](../../src/app/infrastructure/model_configuration.py)。

### `model_selection.singleton`

每实例唯一的默认选择行。

定义与读写实现：[model_configuration.py](../../src/app/infrastructure/model_configuration.py)。

### `physical_erasure_obligations.cleanup_revision`

本次义务绑定的原清理修订，必须为正整数。

定义与读写实现：[erasure_obligations.py](../../src/app/infrastructure/erasure_obligations.py)。

### `physical_erasure_obligations.created_at_us`

登记时点的UTC整数微秒；不作为宣称物理完成的证据。

定义与读写实现：[erasure_obligations.py](../../src/app/infrastructure/erasure_obligations.py)。

### `physical_erasure_obligations.operation_ref`

治理操作引用或原对象生命周期摘要，重复清理使用相同稳定引用。

定义与读写实现：[erasure_obligations.py](../../src/app/infrastructure/erasure_obligations.py)。

### `physical_erasure_obligations.scope_json`

规范JSON对象，显式保存资料、会话或任务原身份；不保存待删除正文。

定义与读写实现：[erasure_obligations.py](../../src/app/infrastructure/erasure_obligations.py)。

### `physical_erasure_obligations.state`

pending、rewritten或wal_retired；状态推进只归独立维护身份。

定义与读写实现：[erasure_obligations.py](../../src/app/infrastructure/erasure_obligations.py)。

### `plugin_configuration_revisions.configuration_json`

完整插件策略的 JSON，按 kind 识别配置类型并校验字段；MCP 的端点、查询参数、认证头模板、工具与预算选择受部署准入约束，不保存凭据原文或实际凭据文件引用。

定义与读写实现：[policies.py](../../src/app/infrastructure/plugins/policies.py)；[plugin_configuration.py](../../src/app/schemas/plugin_configuration.py)；[mcp_configuration.py](../../src/app/schemas/mcp_configuration.py)；[configuration.py](../../src/app/infrastructure/plugins/mcp/configuration.py)。

### `plugin_configuration_revisions.created_at`

策略修订的创建时间，按 UTC 整数微秒保存，读取时还原为带时区的时间。

定义与读写实现：[policies.py](../../src/app/infrastructure/plugins/policies.py)。

### `plugin_configuration_revisions.modified_by`

策略修改来源：初始化为 `installation`，工作台策略编辑为账户引用，在线宿主 CLI 为 `operator_cli`。MCP 文件导入为 `mcp-import:<digest>`，digest 是 `[账户引用, 操作 ID]` 规范 JSON 的 SHA-256 摘要，用于按主体查询和重放导入；维护窗口中的 MCP 登记为 `plugin-transition:<operation_id>`，关联原操作 ID。

定义与读写实现：[policies.py](../../src/app/infrastructure/plugins/policies.py)；[plugins.py](../../src/business_workbench/plugins.py)；[control.py](../../src/app/infrastructure/plugins/control.py)；[instances.py](../../src/app/application/plugins/instances.py)；[configuration.py](../../src/app/application/plugins/configuration.py)。

### `plugin_configuration_revisions.plugin_id`

插件在本实例中的稳定标识；同一插件的各次策略修订共享此标识，与修订号共同定位保存记录。

定义与读写实现：[policies.py](../../src/app/infrastructure/plugins/policies.py)。

### `plugin_configuration_revisions.revision`

同一插件单调递增的策略修订号；保存时核对调用方预期修订，冲突不追加，重新应用已保存策略不增加修订。

定义与读写实现：[policies.py](../../src/app/infrastructure/plugins/policies.py)；[configuration.py](../../src/app/application/plugins/configuration.py)。

### `request_concurrency_leases.expires_at`

并发租约过期时刻，以 UTC Unix epoch 微秒整数保存；过期占用可回收。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[request_governance.py](../../src/app/infrastructure/conversation_store/request_governance.py)。

### `request_concurrency_leases.heartbeat_at`

最近续租时刻，以 UTC Unix epoch 微秒整数保存。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[request_governance.py](../../src/app/infrastructure/conversation_store/request_governance.py)。

### `request_concurrency_leases.key`

该限流作用域中的主体键；不跨 scope 合并计数。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[request_governance.py](../../src/app/infrastructure/conversation_store/request_governance.py)。

### `request_concurrency_leases.lease_id`

本次并发占用的随机租约引用；释放与续期只操作所属租约。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[request_governance.py](../../src/app/infrastructure/conversation_store/request_governance.py)。

### `request_concurrency_leases.scope`

限流规则的作用域类别；与 key 共同决定占用计数范围。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[request_governance.py](../../src/app/infrastructure/conversation_store/request_governance.py)。

### `request_rate_events.created_at`

计入频率窗口的发生时刻，以 UTC Unix epoch 微秒整数保存；旧窗口事件可删除。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[request_governance.py](../../src/app/infrastructure/conversation_store/request_governance.py)。

### `request_rate_events.event_id`

PostgreSQL 自动分配的窗口事件行号；只用于该限流事件表，不是业务事件引用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[request_governance.py](../../src/app/infrastructure/conversation_store/request_governance.py)。

### `request_rate_events.key`

频率限制作用域内的主体键；由受信请求治理上下文生成。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[request_governance.py](../../src/app/infrastructure/conversation_store/request_governance.py)。

### `request_rate_events.scope`

请求频率规则的作用域类别；与 key 共同定位速率窗口。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[request_governance.py](../../src/app/infrastructure/conversation_store/request_governance.py)。

### `session_facts.authorization_space_ref`

授权空间引用由受信身份上下文给出。按 conversation_id 读写或删除会话数据时，须同时限定该授权空间。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[conversation_facts.py](../../src/app/infrastructure/conversation_store/conversation_facts.py)。

### `session_facts.conversation_id`

所属会话的服务端引用；须与 authorization_space_ref 联合定位，关联记录随会话物理清理级联删除。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[conversation_facts.py](../../src/app/infrastructure/conversation_store/conversation_facts.py)。

### `session_facts.fact_key`

同一会话内事实条目的稳定键；与授权空间及会话共同定位，可按业务规则更新同键事实。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[conversation_facts.py](../../src/app/infrastructure/conversation_store/conversation_facts.py)。

### `session_facts.fact_kind`

结构化事实类别；决定 fact_payload_json 的版本化 kind 和 DTO 解释。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[conversation_facts.py](../../src/app/infrastructure/conversation_store/conversation_facts.py)。

### `session_facts.fact_payload_json`

事实的版本化 JSON 内容；读取须匹配当前版本及字段 kind，损坏载荷不得回退为空事实。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[conversation_facts.py](../../src/app/infrastructure/conversation_store/conversation_facts.py)。

### `session_facts.source_text_hash`

提取该事实所依据文本的摘要；用于追溯来源，不代表整段会话或当前权限。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[conversation_facts.py](../../src/app/infrastructure/conversation_store/conversation_facts.py)。

### `session_facts.updated_at`

当前会话事实的更新时间，以 UTC Unix epoch 微秒整数保存；写入事实时同步维护会话活动高水位。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[conversation_facts.py](../../src/app/infrastructure/conversation_store/conversation_facts.py)。

### `storage_metadata.metadata_key`

业务隔离或外部删除账本状态；结构版本、实际catalog指纹和存储代次统一在app_ops保存。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[app_schema.py](../../src/app/infrastructure/app_schema.py)。

### `storage_metadata.metadata_value`

业务隔离或外部删除账本状态；结构版本、实际catalog指纹和存储代次统一在app_ops保存。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[app_schema.py](../../src/app/infrastructure/app_schema.py)。

### `workspace_agent_audit.action`

创建、保存、恢复、发布或停用动作。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_audit.actor_ref`

操作账号引用或安装标识。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_audit.agent_id`

操作对应的智能体引用。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_audit.created_at`

管理动作提交时刻，UTC Unix 微秒。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_audit.revision`

管理动作完成后的唯一控制修订。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_audit.version`

本次动作实际采用的配置版本。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_preferences.agent_id`

被收藏或使用的智能体引用。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_preferences.favorite`

该分区是否收藏此条目。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_preferences.last_used_at`

最近一次成功受理的 UTC Unix 微秒，未使用时为空。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_preferences.owner_partition`

该偏好所属的已认证账号分区。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_selections.agent_id`

所选智能体身份，默认通用对话时为空。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_selections.authorization_space_ref`

会话的可信账号归属分区。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_selections.conversation_id`

本分区内的原会话标识。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_selections.preview`

是否为仅管理者能使用的发布前试用。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_selections.revision`

并发保护的选择修订，区别于已受理任务的控制修订。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_selections.version`

所选具体版本，与智能体引用同时为空或非空。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_versions.agent_id`

配置归属的智能体引用。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_versions.author_ref`

保存此版本的账号引用或安装标识。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_versions.configuration_json`

严格校验的指令、介绍、知识范围、能力和资源授权上限，不存访问凭据。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_versions.created_at`

版本保存时刻，UTC Unix 微秒。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_versions.version`

同一智能体内单调递增的配置版本。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agents.agent_id`

安装清单或创建请求生成的稳定身份。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agents.created_at`

创建时刻，UTC Unix 微秒。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agents.creator_ref`

创建账号引用或安装标识，不随编辑转移。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agents.draft_version`

最新保存的配置版本序号。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agents.enabled`

当前是否接受新的正常使用请求。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agents.organization_ref`

组织和个人条目的组织归属，平台条目留空。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agents.owner_partition`

个人条目所属的原账号会话分区，其他条目为空。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agents.published_version`

最近一次发布的配置版本序号，首次发布前为空。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agents.revision`

保存、发布、恢复或停用后递增的并发控制值。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agents.scope`

平台、组织或个人的管理与使用边界。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_collaboration_runs.accepted_at`

任务受理时间的 UTC 微秒数。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaboration_runs.attempt`

用户调整分支后递增的尝试编号。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaboration_runs.group_ref`

所属协作组。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaboration_runs.receipt_json`

记录采用的上游结果版本、摘要及已确认的缺项。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaboration_runs.step_key`

协作计划中的唯一分支键。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaboration_runs.task_ref`

本次实际受理的稳定任务引用。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaborations.authorization_space_ref`

原会话的账号授权分区。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaborations.claim_ref`

调度进程的短期占用引用。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaborations.conversation_id`

原会话的稳定引用。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaborations.created_at`

组创建时间的 UTC 微秒数。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaborations.group_ref`

协作组稳定引用。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaborations.next_tick`

下一次允许调度的时刻，终态为空。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaborations.operation_id`

发起者的幂等操作引用。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaborations.principal_id`

发起协作组的成员引用。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaborations.record_json`

含任务图、分支状态及非秘密身份委托的协作快照。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaborations.request_digest`

原始请求的规范摘要。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_collaborations.revision`

用户控制和调度竞争的递增修订。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_definition_events.action`

候选提交、审核、撤销或空间启停动作。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_definition_events.actor_ref`

本次操作的已认证工作台账号标识。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_definition_events.entry_id`

定义首次提交的修订号，零表示空间试点状态。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_definition_events.entry_json`

当次变更后的定义、出处及审批状态。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_definition_events.operation_ref`

同一操作者重传时复用的请求标识。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_definition_events.recorded_at`

数据库事务记录的变更时刻。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_definition_events.request_digest`

核对重传请求的规范内容与资料范围摘要。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_definition_events.revision`

空间内单调增加的修订号，防止并发覆盖。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_definition_events.source_ref`

所绑定的知识资料标识。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_definition_events.space_ref`

知识口径适用的空间标识。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_definition_events.version_ref`

审核时确认的资料版本。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_planning.authorization_space_ref`

本次协作的账号授权分区。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)。

### `workspace_planning.conversation_id`

所属有效会话。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)。

### `workspace_planning.created_at`

预占规划名额的 UTC 微秒时刻。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)。

### `workspace_planning.dispatch_digest`

派发模型请求的规范摘要。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)。

### `workspace_planning.invocation_ref`

实际模型网关外呼引用，同一操作最多派发一次。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)。

### `workspace_planning.operation_id`

用户发起的规划操作引用。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)。

### `workspace_planning.principal_id`

发起规划的工作台成员引用。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)。

### `workspace_planning.reply_json`

经校验的计划、追问或需要手动处理的原因。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)。

### `workspace_planning.request_digest`

完整用户目标和输入选件的规范摘要。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)。

### `workspace_planning.usage_json`

模型服务实际报告的令牌用量。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)。

## 函数

### `app_core.claim_audit_reference()`

插入审计前以原子唯一约束占用引用，类别来自固定触发器参数。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `app_core.patch_json_fields(text,text[],text[])`

替换已有顶层字段，保留未修改字段的规范原始表示，用于恢复事实CAS。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `app_core.project_json_fields(text,text[])`

移除指定顶层JSON字段并保留剩余原值文本，避免JSONB转换改变浮点/摘要字节。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `app_core.reject_knowledge_scope_change()`

拒绝所有知识范围列更新，包含写入相同值。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `app_core.release_audit_reference()`

原审计删除后同事务释放对应引用占用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `app_core.task_instant_us(text)`

把含时区的原JSON时间转换为UTC整数微秒，用于任务生成列。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `app_core.task_metadata_projection(text)`

只移除任务正文与metadata.history，保留原会话、继承来源和授权定位。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `app_core.task_timestamp_order_v1(text)`

把已校验的原时间表示转换为固定宽度UTC目录排序键，保持微秒精度。

定义与读写实现：[query_indexes.py](../../src/app/infrastructure/task_store/query_indexes.py)。

## 索引

### `agent_task_steps_round_sequence`

可重建查询索引；按任务、执行轮和步骤序号倒序读取安全过程分页，避免扫描其他轮次或加载完整私有日志。

定义与读写实现：[query_indexes.py](../../src/app/infrastructure/task_store/query_indexes.py)；[history_reads.py](../../src/app/infrastructure/task_store/history_reads.py)。

### `agent_tasks_conversation_active`

可重建部分索引；只覆盖 queued、running、waiting_input 活动任务，用于会话活动任务目录。

定义与读写实现：[query_indexes.py](../../src/app/infrastructure/task_store/query_indexes.py)。

### `agent_tasks_conversation_created`

可重建查询索引；在所属主体和会话范围内按创建时刻及任务引用倒序分页。

定义与读写实现：[query_indexes.py](../../src/app/infrastructure/task_store/query_indexes.py)。

### `agent_tasks_conversation_lifecycle`

可重建查询索引；按命名空间和快照中的会话引用定位会话关联任务，供回收与删除使用。

定义与读写实现：[query_indexes.py](../../src/app/infrastructure/task_store/query_indexes.py)。

### `agent_tasks_owner`

按任务权威来源、命名空间、主体及任务引用读取所属任务。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `agent_tasks_owner_created`

可重建查询索引；按归属及规范 UTC 创建时刻和任务引用的组合倒序分页。

定义与读写实现：[query_indexes.py](../../src/app/infrastructure/task_store/query_indexes.py)。

### `agent_tasks_recovery_queued`

按任务引用选取排队恢复候选的部分索引。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `agent_tasks_recovery_running`

按租约到期时间定位运行态恢复候选，不扫描全部历史任务。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `agent_tasks_retention`

按任务更新时间和引用选择有界清理候选；取得锁后重新检查原轮截止及会话关联。

定义与读写实现：[query_indexes.py](../../src/app/infrastructure/task_store/query_indexes.py)。

### `conversation_attachment_expiry`

仅登记未发送草稿的到期时间，供定期回收。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)；[attachments.py](../../src/app/infrastructure/conversation_store/attachments.py)。

### `core_erasure_pending`

按义务状态和登记时间定位维护候选，不证明旧页面或WAL已退休。

定义与读写实现：[erasure_obligations.py](../../src/app/infrastructure/erasure_obligations.py)。

### `idx_business_audit_created_object`

同一授权空间的会话对象只能有一条 conversation_created 审计，保证创建事实唯一。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_business_audit_deleted_object`

按授权空间和对象查找 conversation_deleted 审计，支持回收与恢复核验。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_business_audit_retention`

按保留截止和审计引用稳定选择清理候选。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_conversations_expired_trash`

按软删除时间定位超过回收保留期的会话，供受控物理清理使用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_conversations_owner_trash`

按授权空间列出已软删除会话，服务账户范围内的回收站操作。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_conversations_space_deleted_updated`

按授权空间、回收站状态及更新时间排列会话列表。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_conversations_space_deleted_updated_ref`

在会话时间排序末尾加入会话引用，支持相同时间下的稳定游标分页。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_message_idempotency_expiry`

按执行截止及心跳定位超时消息执行，后续恢复仍检查派发事实。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_message_idempotency_space_updated`

按授权空间和更新时间定位消息幂等记录，用于状态维护。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_messages_space_conversation_sequence`

按授权空间、会话和消息序列读取稳定消息历史。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_pending_message_finalization`

同一授权空间会话最多保留一个尚未完成且已准备最终提交的消息幂等记录。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_request_concurrency_leases_expires_at`

按并发租约过期时刻定位可回收占用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_request_concurrency_leases_scope_key`

在同一限流作用域和主体键内统计尚未过期的并发租约。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_request_rate_events_scope_key_time`

按限流作用域、主体键和时间圈定频率窗口事件。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `idx_session_facts_space_conversation_kind`

按会话隔离范围和事实类别读取已持久化事实。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `message_idempotency_terminal_expiry`

按更新时间定位可清理终态，原冻结计划和派发不确定义务仍受SQL条件保护。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `request_rate_events_expiry`

按微秒时点清理已过频率窗口的短期事件。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `workspace_active_tasks`

并行受理时按账号和会话统计仍在排队、执行或等待补充的任务。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_agent_org`

按平台、组织和个人分区筛选目录，只返回当前账号可管理或可使用的智能体。

定义与读写实现：[agent_directory_ddl.py](../../src/app/infrastructure/agent_directory_ddl.py)。

### `workspace_definition_latest`

按空间和资料版本找到定义的最新修订。

定义与读写实现：[domain_definitions.py](../../src/app/infrastructure/domain_definitions.py)。

### `workspace_group_due`

检索可领取或可接管的协作组。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_group_history`

按会话和归属倒序定位最近的协作图。

定义与读写实现：[collaboration_ddl.py](../../src/app/infrastructure/collaboration_ddl.py)。

### `workspace_plan_quota`

按工作台成员与创建时间核对规划请求限额。

定义与读写实现：[planning_ddl.py](../../src/app/infrastructure/planning_ddl.py)。

## 约束

### `agent_task_answer_events.agent_task_answer_events_task_ref_round_number_fkey`

草稿事件以 (task_ref, round_number) 引用 app_core.agent_task_answer_streams 的同一组键，事件归属该轮正文流；正文流物理删除时级联删除其草稿事件。

定义与读写实现：[app_core_ddl.py · POSTGRES_DDL](../../src/app/infrastructure/app_core_ddl.py#L16)。

### `agent_task_answer_streams.agent_task_answer_streams_task_ref_round_number_fkey`

正文流以 (task_ref, round_number) 引用 app_core.agent_task_rounds 的同一组键，流的游标和活动尝试属于指定任务轮次；该轮物理删除时级联删除正文流。

定义与读写实现：[app_core_ddl.py · POSTGRES_DDL](../../src/app/infrastructure/app_core_ddl.py#L16)。

### `agent_task_input_receipts.agent_task_input_receipts_task_ref_fkey`

补答受理回执以 task_ref 引用 app_core.agent_tasks(task_ref)，回执随所属任务保存；任务物理删除时级联删除其补答回执。

定义与读写实现：[app_core_ddl.py · POSTGRES_DDL](../../src/app/infrastructure/app_core_ddl.py#L16)。

### `agent_task_rounds.agent_task_rounds_task_ref_fkey`

执行轮以 task_ref 引用 app_core.agent_tasks(task_ref)，每轮必须归属一个持久任务；任务物理删除时级联删除其执行轮。

定义与读写实现：[app_core_ddl.py · POSTGRES_DDL](../../src/app/infrastructure/app_core_ddl.py#L16)。

### `agent_task_steps.agent_task_steps_task_ref_round_number_fkey`

步骤以 (task_ref, round_number) 引用 app_core.agent_task_rounds 的同一组键，步骤归属具体任务的具体轮次；该轮物理删除时级联删除其步骤。

定义与读写实现：[app_core_ddl.py · POSTGRES_DDL](../../src/app/infrastructure/app_core_ddl.py#L16)。

### `conversation_attachment_chunks.conversation_attachment_chunks_attachment_ref_fkey`

原件块以 attachment_ref 引用 app_core.conversation_attachments(attachment_ref)，分块必须属于已登记附件；附件登记物理删除时级联删除全部原件块。

定义与读写实现：[app_core_ddl.py · ATTACHMENT_DDL](../../src/app/infrastructure/app_core_ddl.py#L401)。

### `conversation_attachments.conversation_attachments_authorization_space_ref_conversat_fkey`

附件登记以 (authorization_space_ref, conversation_id) 引用 app_core.conversations 的同一组键，附件归属指定授权空间中的会话；会话物理删除时级联删除附件登记，再由分块外键清理原件。

定义与读写实现：[app_core_ddl.py · ATTACHMENT_DDL](../../src/app/infrastructure/app_core_ddl.py#L401)。

### `conversation_operation_admissions.conversation_operation_admiss_authorization_space_ref_conv_fkey`

受理事实以 (authorization_space_ref, conversation_id) 引用 app_core.conversations 的同一组键，确保受理记录归属同一授权空间中的会话；会话物理删除时级联删除其受理事实。

定义与读写实现：[app_core_ddl.py · POSTGRES_DDL](../../src/app/infrastructure/app_core_ddl.py#L16)。

### `conversations.conversations_knowledge_scope_valid`

允许 SQL NULL，或 use_context=general_assistance、schema_version=1 的两种规范 JSON 字节形态：platform_public 的 organization_context_ref 为 JSON null；organization_private 的组织引用为 1–256 个 ASCII 字符，首位为字母或数字，后续只含字母、数字及 ._:-。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `message_idempotency_records.message_idempotency_records_authorization_space_ref_conver_fkey`

消息幂等记录以 (authorization_space_ref, conversation_id) 引用 app_core.conversations 的同一组键，执行及重放记录不能脱离所属授权空间的会话；会话物理删除时级联删除这些幂等记录。

定义与读写实现：[app_core_ddl.py · POSTGRES_DDL](../../src/app/infrastructure/app_core_ddl.py#L16)。

### `messages.messages_authorization_space_ref_conversation_id_fkey`

消息以 (authorization_space_ref, conversation_id) 引用 app_core.conversations 的同一组键，按授权空间和会话共同确定归属；会话物理删除时级联删除其消息。

定义与读写实现：[app_core_ddl.py · POSTGRES_DDL](../../src/app/infrastructure/app_core_ddl.py#L16)。

### `request_concurrency_leases.request_leases_scope`

并发租约只接受 global 或 conversation 作用域；heartbeat_at 不早于 Unix epoch，expires_at 必须晚于心跳时刻。global 作用域的 key 固定为 message_send，确保全局消息并发共用同一计数键。

定义与读写实现：[app_core_ddl.py · POSTGRES_DDL](../../src/app/infrastructure/app_core_ddl.py#L16)。

### `request_rate_events.request_rate_events_scope`

频率事件按账号（message_token）或会话（message_conversation）计数。账号窗口含协作分支，重新登录不重置。创建时间不得早于 Unix 纪元，事件编号至少为 1。

定义与读写实现：[app_core_ddl.py · POSTGRES_DDL](../../src/app/infrastructure/app_core_ddl.py#L16)。

### `session_facts.session_facts_authorization_space_ref_conversation_id_fkey`

会话事实以 (authorization_space_ref, conversation_id) 引用 app_core.conversations 的同一组键，事实只能归属该授权空间中的会话；会话物理删除时级联删除其事实。

定义与读写实现：[app_core_ddl.py · POSTGRES_DDL](../../src/app/infrastructure/app_core_ddl.py#L16)。

## 触发器

### `business_audit_events.claim_business_audit_reference`

插入业务审计前检查运维准入引用是否已占用；冲突时中止该语句，防止反向碰撞。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `business_audit_events.release_business_audit_reference`

删除业务审计时同事务释放原唯一审计引用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `conversation_operation_admissions.claim_operation_audit_reference`

插入运维准入前检查业务审计引用是否已占用；冲突时中止该语句，防止混淆两类当前身份与授权状态。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `conversation_operation_admissions.release_operation_audit_reference`

删除作业受理审计时同事务释放原唯一审计引用。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。

### `conversations.conversations_knowledge_scope_immutable`

拒绝所有针对会话 knowledge_scope_json 列的 UPDATE，包括写入相同值；知识范围只能在创建会话时确定，后续请求不能换绑。

定义与读写实现：[app_core_ddl.py](../../src/app/infrastructure/app_core_ddl.py)。
