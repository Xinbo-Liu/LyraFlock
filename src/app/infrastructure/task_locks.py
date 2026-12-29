"""会话与任务共享的 PostgreSQL 业务锁及确定的加锁顺序。"""

from app.application.tasks.models import TaskOwner, TaskRun
from app.infrastructure.postgres import PostgresRow, PostgresTransaction
from app.infrastructure.task_metadata_sql import CONVERSATION_SQL

CONVERSATION_STATE_BY_OWNER = (
    "SELECT created_at,updated_at,deleted_at,next_sequence FROM app_core.conversations "
    "WHERE authorization_space_ref=%s AND conversation_id=%s"
)


async def lock_knowledge_projection(connection: PostgresTransaction, *, shared: bool = False) -> None:
    """先于会话和任务锁取得投影屏障；写入共享，撤权及恢复独占。"""
    await connection.lock("knowledge-projection", "all", shared=shared)


async def lock_conversation(
    connection: PostgresTransaction, space_ref: str, conversation_id: str,
) -> PostgresRow | None:
    """先锁会话身份，再锁已有行并返回时间与提交序号。尚未创建时只持有身份锁。"""
    await connection.lock("conversation", space_ref + "\n" + conversation_id)
    return await connection.fetch_one(CONVERSATION_STATE_BY_OWNER + " FOR UPDATE", (space_ref, conversation_id))


async def lock_task(connection: PostgresTransaction, task_ref: str) -> None:
    """任务创建前和已存在时使用同一身份锁；行锁保护当前轮和步骤序号。"""
    await connection.lock("task", task_ref)
    await connection.fetch_one("SELECT task_ref FROM agent_tasks WHERE task_ref=%s FOR UPDATE", (task_ref,))


async def lock_task_context(connection: PostgresTransaction, owner: TaskOwner, task_ref: str) -> None:
    """先会话后任务锁定原归属，随后正式读取再次验证 owner 和 revision。"""
    row = await connection.fetch_one(
        (
            f"SELECT {CONVERSATION_SQL} AS "
            "conversation_id FROM agent_tasks WHERE task_ref=%s AND owner_source=%s AND "
            "owner_namespace=%s AND principal_id=%s"
        ),
        (task_ref, owner.source, owner.namespace, owner.principal_id),
    )
    if row is not None and row["conversation_id"] is not None:
        await lock_conversation(connection, owner.namespace, row["conversation_id"])
    await lock_task(connection, task_ref)


async def lock_task_admission(connection: PostgresTransaction, run: TaskRun) -> None:
    """不存在的请求键也有跨进程锁，重复请求仍由持久唯一约束作最终裁决。"""
    conversation_id = run.conversation_id
    if isinstance(conversation_id, str):
        await lock_conversation(connection, run.owner.namespace, conversation_id)
    await connection.lock(
        "task-request", "\n".join((run.owner.source, run.owner.namespace, run.owner.principal_id, run.request_key))
    )
    await lock_task(connection, run.task_ref)
