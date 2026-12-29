"""协作图随所属会话清理。分支受理回执和任务、消息写在同一事务内。"""

COLLABORATION_DDL = (
    """CREATE TABLE app_core.workspace_collaborations (
        group_ref TEXT COLLATE "C" PRIMARY KEY,
        authorization_space_ref TEXT COLLATE "C" NOT NULL, principal_id TEXT COLLATE "C" NOT NULL,
        conversation_id TEXT COLLATE "C" NOT NULL, operation_id TEXT COLLATE "C" NOT NULL,
        request_digest TEXT NOT NULL, revision BIGINT NOT NULL CHECK (revision > 0),
        record_json TEXT NOT NULL CHECK (octet_length(record_json) <= 4194304),
        next_tick BIGINT, claim_ref TEXT COLLATE "C", created_at BIGINT NOT NULL,
        FOREIGN KEY (authorization_space_ref, conversation_id)
            REFERENCES app_core.conversations ON DELETE CASCADE,
        UNIQUE (authorization_space_ref, principal_id, operation_id)
    )""",
    """CREATE TABLE app_core.workspace_collaboration_runs (
        group_ref TEXT COLLATE "C" NOT NULL REFERENCES app_core.workspace_collaborations ON DELETE CASCADE,
        step_key TEXT COLLATE "C" NOT NULL, attempt BIGINT NOT NULL CHECK (attempt BETWEEN 1 AND 4),
        task_ref TEXT COLLATE "C" NOT NULL UNIQUE, receipt_json TEXT NOT NULL, accepted_at BIGINT NOT NULL,
        PRIMARY KEY (group_ref, step_key, attempt)
    )""",
    "CREATE INDEX workspace_group_due ON app_core.workspace_collaborations (next_tick) WHERE next_tick IS NOT NULL",
    "CREATE INDEX workspace_group_history ON app_core.workspace_collaborations "
    "(authorization_space_ref, principal_id, conversation_id, created_at DESC, group_ref DESC)",
)
