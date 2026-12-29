"""自动规划请求与模型派发台账。只落盘规范请求摘要及已验证计划，不保存原模型回复。"""

PLANNING_DDL = (
    """CREATE TABLE app_core.workspace_planning (
        authorization_space_ref TEXT COLLATE "C" NOT NULL, principal_id TEXT COLLATE "C" NOT NULL,
        conversation_id TEXT COLLATE "C" NOT NULL, operation_id TEXT COLLATE "C" NOT NULL,
        request_digest TEXT NOT NULL, created_at BIGINT NOT NULL,
        invocation_ref TEXT COLLATE "C" UNIQUE, dispatch_digest TEXT, usage_json TEXT, reply_json TEXT,
        PRIMARY KEY (authorization_space_ref, principal_id, operation_id),
        FOREIGN KEY (authorization_space_ref, conversation_id) REFERENCES app_core.conversations ON DELETE CASCADE,
        CHECK ((invocation_ref IS NULL) = (dispatch_digest IS NULL)),
        CHECK (octet_length(reply_json) <= 2097152)
    )""",
    "CREATE INDEX workspace_plan_quota ON app_core.workspace_planning (principal_id, created_at DESC)",
)
