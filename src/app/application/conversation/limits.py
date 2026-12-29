"""集中声明并校验会话分页、消息执行、幂等租约、消息预留和保留时间等应用层限制。

公开分页上限来自 ``app.schemas.limits``。组合根通过 ``ConversationServiceLimits`` 给会话服务提供
窗口与时长设置，内存和 PostgreSQL 读取共用同一项窗口校验。
"""

from dataclasses import dataclass, fields

from agent_contracts.observability.audit import AUDIT_RETENTION_SECONDS
from app.application.conversation.errors import ConversationServiceError
from app.schemas.limits import (
    CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT,
    CONVERSATION_LIST_MAX_LIMIT,
)
from app.schemas.response import ErrorCode


def window_limit_error(limit: int, max_limit: int | None = None) -> str | None:
    """返回会话分页窗口的公开字段错误，合法的正整数窗口返回空值。"""
    if isinstance(limit, bool) or not isinstance(limit, int):
        return "not_integer"
    if limit < 1:
        return "too_small"
    if max_limit is not None and limit > max_limit:
        return f"max_{max_limit}"
    return None


def ensure_window_limit(limit: int, field_name: str, max_limit: int | None = None) -> None:
    """存储读取前校验正整数窗口，应用服务另传公开上限。"""
    error = window_limit_error(limit, max_limit)
    if error is not None:
        raise ConversationServiceError(ErrorCode.CONVERSATION_INVALID, details={field_name: error})


@dataclass(frozen=True)
class ConversationServiceLimits:
    """会话应用服务的窗口、TTL 与 deadline 配置。

    字段:
        conversation_list_max_limit（int）表示历史列表单页上限。
        conversation_detail_max_message_limit（int）表示详情消息单页上限。
        message_idempotency_retention_seconds（int）表示完成或失败幂等记录保留秒数。
        message_idempotency_in_progress_ttl_seconds（int）表示 execution 可被接管前的无心跳秒数。
        message_execution_deadline_seconds（int）表示消息受理及回执提交的请求截止秒数。
        audit_retention_seconds（int）表示业务脱敏审计固定保留秒数。
    """

    conversation_list_max_limit: int = CONVERSATION_LIST_MAX_LIMIT
    conversation_detail_max_message_limit: int = CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT
    message_idempotency_retention_seconds: int = 604_800
    message_idempotency_in_progress_ttl_seconds: int = 180
    message_execution_deadline_seconds: int = 45
    audit_retention_seconds: int = AUDIT_RETENTION_SECONDS
    workbench_conversation_active_tasks: int = 4
    workbench_account_active_tasks: int = 6

    def __post_init__(self) -> None:
        """拒绝会破坏有界读取、保留或接管语义的配置。

        异常:
            ValueError: 任一窗口超出公开 wire 范围，或 TTL/deadline 低于允许下限时抛出。
        """

        if self.audit_retention_seconds != AUDIT_RETENTION_SECONDS:
            raise ValueError("audit_retention_seconds 必须精确为固定七天")
        for setting in fields(ConversationServiceLimits):
            value = getattr(self, setting.name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{setting.name} 必须为整数")
        if not 0 <= self.workbench_conversation_active_tasks <= 32:
            raise ValueError("工作台会话活动任务上限必须在 0 到 32 范围内")
        if not 1 <= self.workbench_account_active_tasks <= 128:
            raise ValueError("工作台账号活动任务上限必须在 1 到 128 范围内")
        if not 1 <= self.conversation_list_max_limit <= CONVERSATION_LIST_MAX_LIMIT:
            raise ValueError("conversation_list_max_limit 必须位于公开 wire 窗口内")
        if not 1 <= self.conversation_detail_max_message_limit <= CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT:
            raise ValueError("conversation_detail_max_message_limit 必须位于公开 wire 窗口内")
        if self.message_idempotency_retention_seconds < 60:
            raise ValueError("message_idempotency_retention_seconds 不得小于 60")
        if self.message_idempotency_in_progress_ttl_seconds < 30:
            raise ValueError("message_idempotency_in_progress_ttl_seconds 不得小于 30")
        if self.message_execution_deadline_seconds < 1:
            raise ValueError("message_execution_deadline_seconds 必须大于 0")
