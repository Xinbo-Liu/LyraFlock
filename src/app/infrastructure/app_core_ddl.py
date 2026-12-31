"""会话和任务共同拥有的 PostgreSQL 静态结构；只由迁移角色安装。"""

from agent_contracts.errors import ErrorCode

_ERROR_CODES_SQL = ", ".join(f"'{code.value}'" for code in ErrorCode)
_PUBLIC_SCOPE_JSON = (
    '{"audience_kind":"platform_public","organization_context_ref":null,'
    '"schema_version":1,"use_context":"general_assistance"}'
)
_PRIVATE_SCOPE_PATTERN = (
    r'^\{"audience_kind":"organization_private",'
    r'"organization_context_ref":"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}",'
    r'"schema_version":1,"use_context":"general_assistance"\}$'
)

POSTGRES_DDL: tuple[str, ...] = (
    f"""CREATE TABLE app_core.business_audit_events (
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
        error_code TEXT COLLATE "C" CHECK(error_code IS NULL OR error_code IN ({_ERROR_CODES_SQL})),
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
    )""",
    f"""CREATE TABLE app_core.conversations (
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
            OR knowledge_scope_json = '{_PUBLIC_SCOPE_JSON}'
            OR knowledge_scope_json ~ '{_PRIVATE_SCOPE_PATTERN}'
        )
    )""",
    (
        "CREATE TABLE app_core.conversation_operation_admissions "
        '(authorization_space_ref TEXT COLLATE "C" NOT NULL, conversation_id TEXT COLLATE "C" NOT NULL, '
        'audit_ref TEXT COLLATE "C" NOT NULL UNIQUE, run_ref TEXT COLLATE "C" NOT NULL, target_digest TEXT COLLATE "C" '
        'NOT NULL, scenario_ref TEXT COLLATE "C" NOT NULL, identity_source TEXT COLLATE "C" NOT NULL '
        "CHECK(identity_source = 'workbench'), principal_id TEXT COLLATE \"C\" NOT NULL, "
        'auth_session_ref TEXT COLLATE "C" NOT NULL, organization_context_ref TEXT COLLATE "C" NOT NULL, '
        "original_deadline BIGINT NOT NULL, PRIMARY KEY(authorization_space_ref, "
        "conversation_id), FOREIGN KEY(authorization_space_ref, conversation_id) "
        "REFERENCES app_core.conversations(authorization_space_ref, conversation_id) "
        "ON DELETE CASCADE, CHECK(length(target_digest)=71 AND "
        "substr(target_digest,1,7)='sha256:' AND substr(target_digest,8,64) ~ "
        "'^[0-9a-f]{64}$'))"
    ),
    (
        "CREATE TABLE app_core.message_idempotency_records (\n               "
        'authorization_space_ref TEXT COLLATE "C" NOT NULL,\n               conversation_id TEXT COLLATE "C" '
        'NOT NULL,\n               operation TEXT COLLATE "C" NOT NULL,\n               '
        'idempotency_key_ref TEXT COLLATE "C" NOT NULL,\n               request_hash TEXT COLLATE "C" NOT '
        'NULL,\n               status TEXT COLLATE "C" NOT NULL,\n               execution_ref '
        'TEXT COLLATE "C" NOT NULL\n                   CHECK(length(execution_ref) BETWEEN 1 AND '
        "256 AND execution_ref = trim(execution_ref)),\n               attempt_count "
        "BIGINT NOT NULL DEFAULT 1 CHECK(attempt_count >= 1),\n               "
        "heartbeat_at BIGINT,\n               expires_at BIGINT,\n               "
        'user_message_id TEXT COLLATE "C",\n               assistant_message_id TEXT COLLATE "C",\n            '
        '   response_json TEXT COLLATE "C",\n               created_at BIGINT NOT NULL,\n          '
        '     updated_at BIGINT NOT NULL, dispatches_json TEXT COLLATE "C", '
        'prepared_finalization_json TEXT COLLATE "C",\n               PRIMARY '
        "KEY(authorization_space_ref, conversation_id, operation, "
        "idempotency_key_ref),\n               FOREIGN KEY(authorization_space_ref, "
        "conversation_id)\n                   REFERENCES "
        "app_core.conversations(authorization_space_ref, conversation_id) ON DELETE "
        "CASCADE\n           )"
    ),
    (
        "CREATE UNIQUE INDEX idx_pending_message_finalization ON "
        "app_core.message_idempotency_records "
        "(authorization_space_ref,conversation_id) WHERE prepared_finalization_json "
        "IS NOT NULL AND status!='completed'"
    ),
    (
        "CREATE TABLE app_core.messages (\n               authorization_space_ref "
        'TEXT COLLATE "C" NOT NULL,\n               conversation_id TEXT COLLATE "C" NOT NULL,\n               '
        'message_id TEXT COLLATE "C" NOT NULL,\n               message_sequence BIGINT NOT NULL '
        'CHECK(message_sequence >= 0),\n               role TEXT COLLATE "C" NOT NULL,\n           '
        '    created_at BIGINT NOT NULL,\n               finish_reason TEXT COLLATE "C" NOT '
        "NULL,\n               citation_count BIGINT NOT NULL CHECK(citation_count >= "
        "0),\n               task_count BIGINT NOT NULL CHECK(task_count >= 0),\n      "
        '         content_hash TEXT COLLATE "C",\n               content_text TEXT COLLATE "C",\n              '
        ' display_json TEXT COLLATE "C" NOT NULL,\n               trace_id TEXT COLLATE "C",\n               '
        "FOREIGN KEY(authorization_space_ref, conversation_id)\n                   "
        "REFERENCES app_core.conversations(authorization_space_ref, conversation_id) "
        "ON DELETE CASCADE,\n               PRIMARY KEY(authorization_space_ref, "
        "conversation_id, message_id),\n               "
        "UNIQUE(authorization_space_ref, conversation_id, message_sequence)\n         "
        "  )"
    ),
    """CREATE TABLE app_core.request_concurrency_leases (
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
    )""",
    """CREATE TABLE app_core.request_rate_events (
        event_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        scope TEXT COLLATE "C" NOT NULL,
        key TEXT COLLATE "C" NOT NULL,
        created_at BIGINT NOT NULL,
        CONSTRAINT request_rate_events_scope CHECK (
            scope IN ('message_token','message_conversation') AND created_at >= 0 AND event_id >= 1
        )
    )""",
    (
        "CREATE TABLE app_core.session_facts (\n               "
        'authorization_space_ref TEXT COLLATE "C" NOT NULL,\n               conversation_id TEXT COLLATE "C" '
        'NOT NULL,\n               fact_key TEXT COLLATE "C" NOT NULL,\n               fact_kind '
        'TEXT COLLATE "C" NOT NULL,\n               fact_payload_json TEXT COLLATE "C" NOT NULL,\n             '
        '  source_text_hash TEXT COLLATE "C" NOT NULL,\n               updated_at BIGINT NOT '
        "NULL,\n               PRIMARY KEY(authorization_space_ref, conversation_id, "
        "fact_key),\n               FOREIGN KEY(authorization_space_ref, "
        "conversation_id)\n                   REFERENCES "
        "app_core.conversations(authorization_space_ref, conversation_id) ON DELETE "
        "CASCADE\n           )"
    ),
    (
        'CREATE TABLE app_core.storage_metadata (\n               metadata_key TEXT COLLATE "C" '
        'PRIMARY KEY,\n               metadata_value TEXT COLLATE "C" NOT NULL\n           )'
    ),
    (
        "CREATE UNIQUE INDEX idx_business_audit_created_object\n           ON "
        "app_core.business_audit_events (authorization_space_ref, object_ref)\n       "
        "    WHERE event_type = 'conversation_created'"
    ),
    (
        "CREATE INDEX idx_business_audit_deleted_object\n           ON "
        "app_core.business_audit_events (authorization_space_ref, object_ref)\n       "
        "    WHERE event_type = 'conversation_deleted'"
    ),
    (
        "CREATE INDEX idx_business_audit_retention\n           ON "
        "app_core.business_audit_events (retention_expires_at, audit_ref)"
    ),
    (
        "CREATE INDEX idx_conversations_space_deleted_updated\n           ON "
        "app_core.conversations (authorization_space_ref, deleted_at, updated_at, "
        "created_at)"
    ),
    (
        "CREATE INDEX idx_conversations_space_deleted_updated_ref\n           ON "
        "app_core.conversations (authorization_space_ref, deleted_at, updated_at, "
        "created_at, conversation_id)"
    ),
    (
        "CREATE INDEX idx_conversations_owner_trash ON app_core.conversations "
        "(authorization_space_ref,deleted_at,conversation_id) WHERE deleted_at IS "
        "NOT NULL"
    ),
    (
        "CREATE INDEX idx_conversations_expired_trash ON app_core.conversations "
        "(deleted_at,authorization_space_ref,conversation_id) WHERE deleted_at IS "
        "NOT NULL"
    ),
    (
        "CREATE INDEX idx_message_idempotency_expiry\n           ON "
        "app_core.message_idempotency_records (expires_at, heartbeat_at)"
    ),
    (
        "CREATE INDEX idx_message_idempotency_space_updated\n           ON "
        "app_core.message_idempotency_records (authorization_space_ref, updated_at)"
    ),
    (
        "CREATE INDEX idx_messages_space_conversation_sequence\n           ON "
        "app_core.messages (authorization_space_ref, conversation_id, "
        "message_sequence)"
    ),
    (
        "CREATE INDEX idx_request_concurrency_leases_expires_at\n           ON "
        "app_core.request_concurrency_leases (expires_at)"
    ),
    (
        "CREATE INDEX idx_request_concurrency_leases_scope_key\n           ON "
        "app_core.request_concurrency_leases (scope, key, expires_at)"
    ),
    (
        "CREATE INDEX idx_request_rate_events_scope_key_time\n           ON "
        "app_core.request_rate_events (scope, key, created_at)"
    ),
    (
        "CREATE INDEX idx_session_facts_space_conversation_kind\n           ON "
        "app_core.session_facts (authorization_space_ref, conversation_id, fact_kind)"
    ),
    (
        'CREATE TABLE app_core.knowledge_revocations (\n        space_ref TEXT COLLATE "C" NOT '
        'NULL,\n        object_kind TEXT COLLATE "C" NOT NULL\n            CHECK(object_kind IN '
        "('space','source','source_lineage','source_version','material','knowledge_ve"
        'rsion\')),\n        object_ref TEXT COLLATE "C" NOT NULL,\n        effect_revision BIGINT '
        "NOT NULL CHECK(effect_revision >= 1),\n        PRIMARY "
        "KEY(space_ref,object_kind,object_ref)\n    )"
    ),
    """CREATE FUNCTION app_core.task_instant_us(value text) RETURNS bigint
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
        SELECT (EXTRACT(EPOCH FROM value::timestamptz)*1000000)::bigint
        $$""",
    """CREATE TABLE app_core.agent_tasks (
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
    )""",
    (
        "CREATE INDEX agent_tasks_owner ON app_core.agent_tasks (\n        "
        "owner_source, owner_namespace, principal_id, task_ref\n    )"
    ),
    """CREATE TABLE app_core.agent_task_rounds (
        task_ref TEXT COLLATE "C" NOT NULL,
        round_number BIGINT NOT NULL CHECK(round_number >= 1),
        round_json TEXT COLLATE "C" NOT NULL CHECK(round_json IS JSON),
        outcome_json TEXT COLLATE "C" NOT NULL CHECK(outcome_json IS JSON),
        deadline_at_us BIGINT GENERATED ALWAYS AS (
            app_core.task_instant_us(round_json::json #>> '{deadline_at}')
        ) STORED NOT NULL,
        PRIMARY KEY(task_ref, round_number),
        FOREIGN KEY(task_ref) REFERENCES app_core.agent_tasks(task_ref) ON DELETE CASCADE
    )""",
    (
        'CREATE TABLE app_core.agent_task_steps (\n        task_ref TEXT COLLATE "C" NOT NULL,\n   '
        "     sequence BIGINT NOT NULL CHECK(sequence >= 1),\n        round_number "
        'BIGINT NOT NULL CHECK(round_number >= 1),\n        step_ref TEXT COLLATE "C" NOT NULL,\n  '
        '      step_json TEXT COLLATE "C" NOT NULL CHECK(step_json IS JSON),\n        PRIMARY '
        "KEY(task_ref, sequence),\n        UNIQUE(task_ref, step_ref),\n        "
        "FOREIGN KEY(task_ref, round_number)\n            REFERENCES "
        "app_core.agent_task_rounds(task_ref, round_number) ON DELETE CASCADE\n    )"
    ),
    """CREATE TABLE app_core.task_web_authorizations (
        task_ref TEXT COLLATE "C" PRIMARY KEY REFERENCES app_core.agent_tasks(task_ref) ON DELETE CASCADE,
        grant_ref TEXT COLLATE "C" NOT NULL UNIQUE,
        ledger_json TEXT COLLATE "C" NOT NULL
            CHECK(ledger_json IS JSON OBJECT WITH UNIQUE KEYS AND octet_length(ledger_json) <= 65536)
    )""",
    (
        'CREATE TABLE app_core.agent_task_input_receipts (\n        task_ref TEXT COLLATE "C" NOT '
        'NULL,\n        request_key TEXT COLLATE "C" NOT NULL,\n        receipt_json TEXT COLLATE "C" NOT NULL '
        "CHECK(receipt_json IS JSON),\n        PRIMARY KEY(task_ref, request_key),\n   "
        "     FOREIGN KEY(task_ref) REFERENCES app_core.agent_tasks(task_ref) ON "
        "DELETE CASCADE\n    )"
    ),
    (
        'CREATE TABLE app_core.agent_task_answer_streams (\n        task_ref TEXT COLLATE "C" NOT '
        "NULL,\n        round_number BIGINT NOT NULL CHECK(round_number >= 1),\n       "
        " next_sequence BIGINT NOT NULL CHECK(next_sequence >= 1),\n        "
        "minimum_sequence BIGINT NOT NULL CHECK(minimum_sequence >= 1 AND "
        'minimum_sequence <= next_sequence),\n        draft_ref TEXT COLLATE "C",\n        '
        "text_chars BIGINT NOT NULL CHECK(text_chars >= 0 AND text_chars <= 64000),\n "
        "       closed BIGINT NOT NULL DEFAULT 0 CHECK(closed IN (0,1)),\n        "
        "PRIMARY KEY(task_ref, round_number),\n        FOREIGN KEY(task_ref, "
        "round_number) REFERENCES app_core.agent_task_rounds(task_ref, round_number) "
        "ON DELETE CASCADE\n    )"
    ),
    (
        'CREATE TABLE app_core.agent_task_answer_events (\n        task_ref TEXT COLLATE "C" NOT '
        "NULL,\n        round_number BIGINT NOT NULL,\n        sequence BIGINT NOT "
        'NULL CHECK(sequence >= 1),\n        event_json TEXT COLLATE "C" NOT NULL '
        "CHECK(event_json IS JSON),\n        PRIMARY KEY(task_ref, round_number, "
        "sequence),\n        FOREIGN KEY(task_ref, round_number) REFERENCES "
        "app_core.agent_task_answer_streams(task_ref, round_number)\n            ON "
        "DELETE CASCADE\n    )"
    ),
    (
        "CREATE FUNCTION app_core.project_json_fields(raw text, excluded text[]) "
        "RETURNS text\nLANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$\n SELECT '{' "
        "|| COALESCE(string_agg(to_json(item.key)::text || ':' || item.value::text, "
        "',' ORDER BY item.key COLLATE \"C\"), '') || '}'\n FROM json_each(raw::json) "
        "AS item WHERE NOT item.key = ANY(excluded)\n$$"
    ),
    (
        "CREATE FUNCTION app_core.patch_json_fields(raw text, names text[], "
        "values_json text[]) RETURNS text\nLANGUAGE sql IMMUTABLE STRICT PARALLEL "
        "SAFE AS $$\n SELECT '{' || COALESCE(string_agg(to_json(item.key)::text || "
        "':' ||\n CASE WHEN array_position(names,item.key) IS NOT NULL THEN "
        "values_json[array_position(names,item.key)] ELSE item.value::text END,\n ',' "
        "ORDER BY item.key COLLATE \"C\"), '') || '}' FROM json_each(raw::json) AS "
        "item\n$$"
    ),
    (
        'CREATE TABLE app_core.audit_reference_claims (audit_ref text COLLATE "C" PRIMARY KEY, '
        "owner_kind text NOT NULL CHECK(owner_kind IN ('business','operation')))"
    ),
    (
        "CREATE FUNCTION app_core.claim_audit_reference() RETURNS trigger LANGUAGE "
        "plpgsql AS $$\n BEGIN\n INSERT INTO "
        "app_core.audit_reference_claims(audit_ref,owner_kind) VALUES "
        "(NEW.audit_ref, TG_ARGV[0]);\n RETURN NEW;\n END $$"
    ),
    (
        "CREATE TRIGGER claim_business_audit_reference BEFORE INSERT ON "
        "app_core.business_audit_events\n FOR EACH ROW EXECUTE FUNCTION "
        "app_core.claim_audit_reference('business')"
    ),
    (
        "CREATE TRIGGER claim_operation_audit_reference BEFORE INSERT ON "
        "app_core.conversation_operation_admissions\n FOR EACH ROW EXECUTE FUNCTION "
        "app_core.claim_audit_reference('operation')"
    ),
    (
        "CREATE FUNCTION app_core.release_audit_reference() RETURNS trigger LANGUAGE "
        "plpgsql AS $$\n BEGIN DELETE FROM app_core.audit_reference_claims WHERE "
        "audit_ref=OLD.audit_ref; RETURN OLD; END $$"
    ),
    (
        "CREATE TRIGGER release_business_audit_reference AFTER DELETE ON "
        "app_core.business_audit_events\n FOR EACH ROW EXECUTE FUNCTION "
        "app_core.release_audit_reference()"
    ),
    (
        "CREATE TRIGGER release_operation_audit_reference AFTER DELETE ON "
        "app_core.conversation_operation_admissions\n FOR EACH ROW EXECUTE FUNCTION "
        "app_core.release_audit_reference()"
    ),
    (
        "CREATE FUNCTION app_core.reject_knowledge_scope_change() RETURNS trigger "
        "LANGUAGE plpgsql AS $$\n BEGIN RAISE EXCEPTION USING ERRCODE='23514', "
        "MESSAGE='knowledge_scope_immutable'; END $$"
    ),
    (
        "CREATE TRIGGER conversations_knowledge_scope_immutable BEFORE UPDATE OF "
        "knowledge_scope_json ON app_core.conversations\n FOR EACH ROW EXECUTE "
        "FUNCTION app_core.reject_knowledge_scope_change()"
    ),
    ("CREATE INDEX agent_tasks_recovery_queued ON app_core.agent_tasks(task_ref) " "WHERE state='queued' "),
    (
        "CREATE INDEX agent_tasks_recovery_running ON "
        "app_core.agent_tasks(lease_expires_at,task_ref) WHERE state='running' "
    ),
    "CREATE INDEX request_rate_events_expiry ON app_core.request_rate_events(created_at)",
    (
        "CREATE INDEX message_idempotency_terminal_expiry ON "
        "app_core.message_idempotency_records(updated_at)\n WHERE status IN "
        "('completed','failed','abandoned')"
    ),
    (
        "CREATE FUNCTION app_core.task_metadata_projection(raw text) RETURNS text\n   "
        " LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$\n    SELECT "
        "app_core.patch_json_fields(\n        "
        "app_core.project_json_fields(raw,ARRAY['result','question','question_options','user_inputs','ru"
        "ntime_state']),\n        ARRAY['metadata'],\n        "
        "ARRAY[app_core.project_json_fields(raw::json #>> "
        "'{metadata}',ARRAY['history'])])\n    $$"
    ),
)

ATTACHMENT_DDL = (
    """CREATE TABLE app_core.conversation_attachments (
        attachment_ref TEXT PRIMARY KEY, authorization_space_ref TEXT NOT NULL, conversation_id TEXT NOT NULL,
        owner_source TEXT NOT NULL CHECK (owner_source = 'workbench'),
        principal_id TEXT NOT NULL, request_key TEXT NOT NULL,
        filename TEXT NOT NULL, media_type TEXT NOT NULL, size_bytes BIGINT NOT NULL CHECK (size_bytes>0),
        expected_sha256 TEXT, sha256 TEXT, state TEXT NOT NULL CHECK (state IN ('pending','ready','attached')),
        expires_at TIMESTAMPTZ, CHECK (state='pending' OR sha256 IS NOT NULL),
        CHECK ((state='attached') = (expires_at IS NULL)),
        UNIQUE (authorization_space_ref, conversation_id, owner_source, principal_id, request_key),
        FOREIGN KEY (authorization_space_ref, conversation_id)
            REFERENCES app_core.conversations(authorization_space_ref, conversation_id) ON DELETE CASCADE)""",
    """CREATE INDEX conversation_attachment_expiry ON app_core.conversation_attachments(expires_at)
       WHERE expires_at IS NOT NULL""",
    """CREATE TABLE app_core.conversation_attachment_chunks (
        attachment_ref TEXT NOT NULL REFERENCES app_core.conversation_attachments(attachment_ref) ON DELETE CASCADE,
        part INTEGER NOT NULL CHECK (part>=0), content BYTEA NOT NULL,
        PRIMARY KEY (attachment_ref,part))""",
)
