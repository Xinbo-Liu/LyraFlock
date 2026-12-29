"""提供会话计数准入、幂等终态保留和请求治理临时状态清理的无提交纯 SQL 原语。

调用方持有事务；本模块不调度、不提交事务，也不执行 ``VACUUM``。
周期清理由 ``PostgresConversationStore.run_storage_maintenance`` 编排，各原语按自身条件清理。
"""

from collections.abc import Sequence
from datetime import datetime, timedelta

from app.infrastructure.conversation_store.json_codec import dump_datetime
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.postgres.values import required_record_integer
from app.schemas.common import now_utc


async def conversation_record_counts(
    connection: PostgresTransaction, authorization_space_ref: str, conversation_id: str
) -> int:
    """只计算持久消息数量；正文流有独立的每轮有限保留边界。"""
    row = await connection.fetch_one(
        ("SELECT COUNT(*) AS message_count FROM messages WHERE " "authorization_space_ref=%s AND conversation_id=%s"),
        (authorization_space_ref, conversation_id),
    )
    if row is None:
        raise RuntimeError("无法读取会话记录计数")
    return required_record_integer(row["message_count"], "messages.count")


async def delete_conversation_governance_state(connection: PostgresTransaction, governance_keys: Sequence[str]) -> int:
    """按会话治理键删除会话限流事件及同一租约的全部行，返回实际删除行数。账号限流事件按自身窗口到期。"""
    await connection.lock("request-governance", "message_send")
    if not governance_keys:
        return 0
    keys = list(governance_keys)
    events = await connection.execute(
        "DELETE FROM request_rate_events WHERE scope='message_conversation' AND key=ANY(%s)", (keys,),
    )
    leases = await connection.execute(
        """DELETE FROM request_concurrency_leases WHERE lease_id IN (
               SELECT lease_id FROM request_concurrency_leases WHERE scope='conversation' AND key=ANY(%s)
           )""",
        (keys,),
    )
    return max(events, 0) + max(leases, 0)


async def delete_expired_governance_state(connection: PostgresTransaction, current_time: datetime) -> int:
    """清理过期租约和滑出一分钟窗口的限流事件。

    参数:
        connection（PostgresTransaction）表示调用方持有的事务连接。
        current_time（datetime）表示本轮统一 UTC 时间。

    返回:
        int: 删除的临时治理行数。
    """
    deleted = 0
    await connection.lock("request-governance", "message_send")
    now_us = dump_datetime(current_time)
    cursor = await connection.execute(
        "DELETE FROM request_rate_events WHERE created_at <= %s", (now_us - 60_000_000,)
    )
    deleted += max(cursor, 0)
    cursor = await connection.execute("DELETE FROM request_concurrency_leases WHERE expires_at <= %s", (now_us,))
    deleted += max(cursor, 0)
    return deleted


async def delete_expired_message_idempotency(
    connection: PostgresTransaction,
    retention_seconds: int,
    *,
    current_time: datetime | None = None,
    limit: int = 1000,
    key: tuple[str, str, str, str] | None = None,
) -> int:
    """删除普通消息过期终态；知识提交与其客户端完成行随原会话或 T0 清除。

    参数:
        connection（PostgresTransaction）表示调用方持有的事务连接。
        retention_seconds（int）表示终态保留秒数。
        current_time（datetime | None）表示维护轮次已有统一时点；请求清理时采样当前时间。
        key（tuple[str, str, str, str] | None）限定已锁定的 owner、会话、操作与幂等键；为空时批量清理。

    返回:
        int: 实际删除的普通终态数量；不含知识完成或尚待对账的行。

    安全:
        处理中保留原执行及用户关联；只有未派发且无冻结计划时才可失败结清或接管，未知义务不能清理。
    """
    cutoff = (current_time or now_utc()) - timedelta(seconds=retention_seconds)
    if limit < 1:
        raise ValueError("幂等清理数量必须为正")
    scope = "" if key is None else (
        "AND (authorization_space_ref,conversation_id,operation,idempotency_key_ref)=(%s,%s,%s,%s) "
    )
    cursor = await connection.execute(
        (
            "WITH candidates AS (SELECT authorization_space_ref,conversation_id,operation"
            ",idempotency_key_ref FROM message_idempotency_records WHERE status IN "
            "('completed','failed','abandoned') AND updated_at<=%s AND "
            "prepared_finalization_json IS NULL AND (status IN ('completed','abandoned') "
            f"OR dispatches_json IS NULL) {scope}ORDER BY updated_at LIMIT %s FOR UPDATE SKIP "
            "LOCKED) DELETE FROM message_idempotency_records i USING candidates c WHERE "
            "(i.authorization_space_ref,i.conversation_id,i.operation,i.idempotency_key_r"
            "ef)=(c.authorization_space_ref,c.conversation_id,c.operation,c.idempotency_k"
            "ey_ref)"
        ),
        (dump_datetime(cutoff), *(key or ()), limit),
    )
    return max(cursor, 0)
