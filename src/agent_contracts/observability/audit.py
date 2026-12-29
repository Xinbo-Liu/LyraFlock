"""认证与业务存储共用的纯标准库审计值闭集。

本模块只定义持久化 Schema、应用写入端与离线 evidence 读取端必须一致解释的枚举和字段闭集；它不
依赖应用模型、数据库驱动或部署 I/O，因此宿主控制入口在 ``python -S`` 下也能安全导入同一真源。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, Literal

# auth 与 business audit 的写入、启动复核和 evidence 索引投影必须使用同一时间窗口；
# 该窗口不是一般业务 TTL，其他业务记录不得借用它表达各自的清理策略。
AUDIT_RETENTION_SECONDS: Final[int] = 7 * 24 * 60 * 60


def has_exact_audit_retention_window(
    created_at: object,
    retention_expires_at: object,
) -> bool:
    """判断两个有时区时刻是否形成固定七天审计保留窗口。

    参数:
        created_at（object）表示审计事件发生时刻候选。
        retention_expires_at（object）表示该审计行允许物理清理的时刻候选。

    返回:
        bool: 两个值均为有时区 ``datetime``，且按绝对时刻计算恰好相差固定七天时返回 ``True``。

    时间不变量:
        比较 datetime 表示的瞬时差，不比较 ISO 8601 文本或 UTC offset 字面；因此表示同一瞬时的不同
        合法时区写法不会被误判为损坏。
    """

    if not isinstance(created_at, datetime) or not isinstance(retention_expires_at, datetime):
        return False
    if (
        created_at.tzinfo is None
        or created_at.utcoffset() is None
        or retention_expires_at.tzinfo is None
        or retention_expires_at.utcoffset() is None
    ):
        return False
    try:
        return retention_expires_at.astimezone(UTC) - created_at.astimezone(UTC) == timedelta(
            seconds=AUDIT_RETENTION_SECONDS
        )
    except (OverflowError, ValueError):
        return False


type AccountAction = Literal["account_created", "identity_changed", "password_changed", "password_reset"]


class BusinessAuditEventType(StrEnum):
    """业务存储允许保存的审计事件闭集。"""

    CONVERSATION_CREATED = "conversation_created"
    CONVERSATION_CREATE_DENIED = "conversation_create_denied"
    CONVERSATION_DELETED = "conversation_deleted"
    CONVERSATION_RESTORED = "conversation_restored"
    CONVERSATION_PURGED = "conversation_purged"


class BusinessAuditResult(StrEnum):
    """业务审计事件的稳定结果闭集。"""

    SUCCEEDED = "succeeded"
    DENIED = "denied"


class RequestedScopeComparison(StrEnum):
    """请求范围与当前服务端授权范围的集合关系。"""

    ABSENT = "absent"
    EQUAL = "equal"
    NARROWED = "narrowed"
    EXPANDED = "expanded"


__all__ = [
    "AccountAction",
    "BusinessAuditEventType",
    "BusinessAuditResult",
    "RequestedScopeComparison",
    "AUDIT_RETENTION_SECONDS",
    "has_exact_audit_retention_window",
]
