"""在调用方事务中取消会话任务，并按保留期清理无会话关联的任务。"""

from datetime import datetime

from app.application.tasks.models import TaskState
from app.infrastructure.erasure_obligations import record_task_erasure
from app.infrastructure.postgres import PostgresTransaction, utc_microseconds
from app.infrastructure.task_locks import lock_task
from app.infrastructure.task_metadata_sql import TASK_CONVERSATION_SQL
from app.infrastructure.task_store.rows import task_from_row
from app.infrastructure.task_store.store import _replace, _select, close_unadopted_steps


async def cancel_conversation_tasks(
    connection: PostgresTransaction, *, namespace: str, conversation_id: str, now: datetime
) -> int:
    """软删除与所有未完任务失去 claim 同事务提交，迟到结果无法越过删除窗口。"""
    if not connection.in_transaction:
        raise RuntimeError("会话任务取消需要调用方写事务")
    rows = await connection.fetch_all(
        _select()
        + (
            f"WHERE t.owner_namespace=%s AND ({TASK_CONVERSATION_SQL})=%s AND t.state IN "
            "('queued','running','waiting_input')"
        ),
        (namespace, conversation_id),
    )
    for row in rows:
        run = task_from_row(row)
        changed = run.model_copy(
            update={
                "state": TaskState.CANCELLED,
                "claim_ref": None,
                "lease_expires_at": None,
                "question": None,
                "question_options": (),
                "question_step_ref": None,
                "result": None,
                "updated_at": max(now, run.updated_at),
                "reason": "conversation_deleted",
            }
        )
        await close_unadopted_steps(connection, changed, changed.updated_at)
        await _replace(connection, changed, run.revision)
    return len(rows)


async def purge_expired_tasks(connection: PostgresTransaction, *, cutoff: datetime, now: datetime, limit: int) -> int:
    """仅清理没有聊天关联的过期任务；聊天存在时同时保留轮次、来源核权步骤及结果。"""
    if not connection.in_transaction or limit < 1:
        raise ValueError("任务清理需要有界写事务")
    rows = await connection.fetch_all(
        _select(metadata_only=True)
        + (
            "WHERE t.updated_at_us<=%s AND r.deadline_at_us<=%s AND NOT EXISTS (SELECT 1 "
            "FROM conversations c WHERE c.authorization_space_ref=t.owner_namespace AND "
            f"c.conversation_id=({TASK_CONVERSATION_SQL})) "
            "ORDER BY t.updated_at_us,t.task_ref LIMIT %s"
        ),
        (utc_microseconds(cutoff), utc_microseconds(now), limit),
    )
    count = 0
    for row in rows:
        await lock_task(connection, row["task_ref"])
        # 候选选择后等待锁的期间任务可能已续期，取得锁后重新核验完整条件。
        removed = await connection.fetch_one(
            "DELETE FROM agent_tasks t WHERE t.task_ref=%s AND t.updated_at_us<=%s "
            "AND EXISTS (SELECT 1 FROM agent_task_rounds r WHERE r.task_ref=t.task_ref "
            "AND r.round_number=t.current_round AND r.deadline_at_us<=%s) "
            "AND NOT EXISTS (SELECT 1 FROM conversations c WHERE c.authorization_space_ref=t.owner_namespace "
            f"AND c.conversation_id=({TASK_CONVERSATION_SQL})) "
            "RETURNING t.task_ref,t.owner_source,t.owner_namespace,t.principal_id,t.created_at_us,t.revision",
            (row["task_ref"], utc_microseconds(cutoff), utc_microseconds(now)),
        )
        if removed is not None:
            await record_task_erasure(
                connection,
                task_ref=removed["task_ref"],
                owner_source=removed["owner_source"],
                owner_namespace=removed["owner_namespace"],
                principal_id=removed["principal_id"],
                created_at_us=removed["created_at_us"],
                revision=removed["revision"],
                observed_at=now,
            )
            count += 1
    return count
