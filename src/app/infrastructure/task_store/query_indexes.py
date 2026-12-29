"""任务目录的 PostgreSQL 排序表达式与查询索引。"""

from app.infrastructure.task_metadata_sql import CONVERSATION_SQL

TASK_TIMESTAMP_ORDER_FUNCTION = "app_core.task_timestamp_order_v1"


def task_directory_order_expression(table_alias: str = "") -> str:
    """完整时间与引用组合键使用索引范围查询；别名不来自请求。"""
    if table_alias not in {"", "t"}:
        raise ValueError("任务目录表别名非法")
    prefix = f"{table_alias}." if table_alias else ""
    return (
        f"({TASK_TIMESTAMP_ORDER_FUNCTION}"
        "("
        f"{prefix}"
        "payload_json::json #>> '{created_at}')||'|'||"
        f"{prefix}"
        'task_ref) COLLATE "C"'
    )


_ORDER = task_directory_order_expression()
_CONVERSATION = f"({CONVERSATION_SQL})"
POSTGRES_QUERY_DDL: tuple[str, ...] = (
    (
        "CREATE FUNCTION app_core.task_timestamp_order_v1(value text) RETURNS text\n  "
        "  LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$\n    SELECT "
        "to_char(value::timestamptz AT TIME ZONE "
        "'UTC','YYYY-MM-DD\"T\"HH24:MI:SS.US')||'+00:00'\n    $$"
    ),
    (
        "CREATE INDEX agent_tasks_conversation_lifecycle ON app_core.agent_tasks "
        "(owner_namespace,"
        f"{_CONVERSATION}"
        ",task_ref)"
    ),
    (
        "CREATE INDEX agent_tasks_owner_created ON app_core.agent_tasks "
        "(owner_source,owner_namespace,principal_id,("
        f"{_ORDER}"
        ") DESC)"
    ),
    (
        "CREATE INDEX agent_tasks_conversation_created ON app_core.agent_tasks "
        "(owner_source,owner_namespace,principal_id,"
        f"{_CONVERSATION}"
        ",("
        f"{_ORDER}"
        ") DESC)"
    ),
    (
        "CREATE INDEX agent_tasks_conversation_active ON app_core.agent_tasks "
        "(owner_source,owner_namespace,principal_id,"
        f"{_CONVERSATION}"
        ",("
        f"{_ORDER}"
        ") DESC) WHERE state IN ('queued','running','waiting_input')"
    ),
    (
        "CREATE INDEX agent_task_steps_round_sequence ON "
        "app_core.agent_task_steps(task_ref,round_number,sequence DESC)"
    ),
    "CREATE INDEX agent_tasks_retention ON app_core.agent_tasks(updated_at_us,task_ref)",
)
