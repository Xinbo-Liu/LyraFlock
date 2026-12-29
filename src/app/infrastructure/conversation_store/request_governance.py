"""PostgreSQL 消息准入、频率窗口和成对租约；一次短事务完成全局并发裁决。"""

from __future__ import annotations

import math

from app.application.request_governance import LocalRequestGovernanceConfig, RateLimitRejection, RequestGovernanceLease
from app.infrastructure.app_schema import validate_current_schema
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.common import validate_safe_reference_text


def _reference(value: str) -> None:
    """拒绝空引用和控制字符，限制持久治理键长度。"""
    if not isinstance(value, str) or not 1 <= len(value) <= 256:
        raise ValueError("请求治理引用长度非法")
    validate_safe_reference_text(value, "request_governance.reference")


def _micros(seconds: float) -> int:
    """应用端口沿用 Unix 秒，只有持久列采用整数微秒。"""
    if isinstance(seconds, bool) or not isinstance(seconds, int | float) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError("请求治理时间必须为有限数值")
    return round(seconds * 1_000_000)


class PostgresRequestGovernanceStore:
    """全局锁只覆盖预算短事务，不覆盖模型、工具或任务执行。"""

    def __init__(self, database: PostgresDatabase) -> None:
        """构造不访问网络；数据库生命周期由组合根管理。"""
        self._database = database

    async def astart(self) -> None:
        """核对当前会话域的结构、版本与存储代次。"""
        await validate_current_schema(self._database)

    async def acquire_message_send(
        self,
        *,
        config: LocalRequestGovernanceConfig,
        account_key: str,
        conversation_id: str,
        now_seconds: float,
        lease_id: str,
    ) -> RequestGovernanceLease | RateLimitRejection:
        """检查频率和并发配额后建立全局、会话两条租约，整个裁决不可穿透。"""
        for value in (account_key, conversation_id, lease_id):
            _reference(value)
        observed = _micros(now_seconds)
        window = config.message_rate_window_seconds * 1_000_000
        async with self._database.transaction() as conn:
            await conn.lock("request-governance", "message_send")
            row = await conn.fetch_one(
                (
                    "SELECT MAX(created_at) AS high FROM request_rate_events WHERE "
                    "(scope='message_token' AND key=%s) OR (scope='message_conversation' AND "
                    "key=%s)"
                ),
                (account_key, conversation_id),
            )
            logical = max(observed, row["high"] if row and row["high"] is not None else observed)
            await conn.execute("DELETE FROM request_rate_events WHERE created_at<=%s", (observed - window,))
            await conn.execute(
                (
                    "DELETE FROM request_rate_events WHERE created_at<=%s AND "
                    "((scope='message_token' AND key=%s) OR (scope='message_conversation' AND "
                    "key=%s))"
                ),
                (logical - window, account_key, conversation_id),
            )
            await conn.execute(
                (
                    "DELETE FROM request_concurrency_leases WHERE lease_id IN (SELECT lease_id "
                    "FROM request_concurrency_leases WHERE expires_at<=%s OR "
                    "(scope='conversation' AND key=%s AND expires_at<=%s))"
                ),
                (observed, conversation_id, logical),
            )
            for scope, key, limit, code in (
                (
                    "message_token",
                    account_key,
                    config.message_account_rate_limit_per_minute,
                    "account_message_rate_limited",
                ),
                (
                    "message_conversation",
                    conversation_id,
                    config.message_conversation_rate_limit_per_minute,
                    "conversation_message_rate_limited",
                ),
            ):
                events = await conn.fetch_one(
                    (
                        "SELECT COUNT(*) AS count,MIN(created_at) AS oldest FROM request_rate_events "
                        "WHERE scope=%s AND key=%s"
                    ),
                    (scope, key),
                )
                assert events is not None
                if events["count"] >= limit:
                    retry = min(
                        config.message_rate_window_seconds,
                        max(1, math.ceil((window - logical + events["oldest"]) / 1_000_000)),
                    )
                    return RateLimitRejection(retry, code)
            for scope, key, limit, code in (
                (
                    "conversation",
                    conversation_id,
                    config.message_conversation_concurrency_limit,
                    "conversation_message_in_flight",
                ),
                (
                    "global",
                    "message_send",
                    config.message_global_concurrency_limit,
                    "service_message_concurrency_limited",
                ),
            ):
                count = await conn.fetch_one(
                    "SELECT COUNT(*) AS count FROM request_concurrency_leases " "WHERE scope=%s AND key=%s",
                    (scope, key),
                )
                assert count is not None
                if count["count"] >= limit:
                    return RateLimitRejection(1, code)
            for scope, key in (("message_token", account_key), ("message_conversation", conversation_id)):
                await conn.execute(
                    "INSERT INTO request_rate_events(scope,key,created_at) VALUES (%s,%s,%s)", (scope, key, logical)
                )
            expires = logical + config.message_concurrency_lease_seconds * 1_000_000
            for scope, key in (("global", "message_send"), ("conversation", conversation_id)):
                await conn.execute(
                    (
                        "INSERT INTO request_concurrency_leases(lease_id,scope,key,heartbeat_at,expir"
                        "es_at) VALUES (%s,%s,%s,%s,%s)"
                    ),
                    (lease_id, scope, key, logical, expires),
                )
            return RequestGovernanceLease(lease_id=lease_id)

    async def release_message_send(self, lease_id: str) -> None:
        """原子删除两条租约，重复释放保持幂等。"""
        _reference(lease_id)
        async with self._database.transaction() as conn:
            await conn.lock("request-governance", "message_send")
            await conn.execute("DELETE FROM request_concurrency_leases WHERE lease_id=%s", (lease_id,))

    async def renew_message_send(self, *, lease_id: str, now_seconds: float, lease_seconds: int) -> bool:
        """按心跳高水位续期；观察到过期后删除双行，时钟回拨不能复活。"""
        _reference(lease_id)
        if type(lease_seconds) is not int or lease_seconds < 1:
            raise ValueError("请求治理租约秒数必须为正整数")
        observed = _micros(now_seconds)
        async with self._database.transaction() as conn:
            await conn.lock("request-governance", "message_send")
            rows = await conn.fetch_all(
                (
                    "SELECT heartbeat_at,expires_at FROM request_concurrency_leases WHERE "
                    "lease_id=%s ORDER BY scope,key FOR UPDATE"
                ),
                (lease_id,),
            )
            if len(rows) != 2:
                return False
            logical = max(observed, *(row["heartbeat_at"] for row in rows))
            if any(row["expires_at"] <= logical for row in rows):
                await conn.execute("DELETE FROM request_concurrency_leases WHERE lease_id=%s", (lease_id,))
                return False
            expires = max(logical + lease_seconds * 1_000_000, *(row["expires_at"] for row in rows))
            changed = await conn.execute(
                "UPDATE request_concurrency_leases SET heartbeat_at=%s,expires_at=%s " "WHERE lease_id=%s",
                (logical, expires, lease_id),
            )
            return changed == 2
