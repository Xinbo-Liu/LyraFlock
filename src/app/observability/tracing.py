"""生成本地追踪引用，并通过任务上下文传播当前 HTTP 与非 HTTP ``span_id``。"""

from contextvars import Token
from typing import Final
from uuid import uuid4

from agent_contracts.observability.trace_context import HttpSpanContext, current_http_request, current_operation_span
from agent_contracts.observability.trace_context import get_current_parent_span_id as get_current_parent_span_id

TRACE_ID_PREFIX: Final[str] = "trc_"


def create_trace_id() -> str:
    """生成带 ``trc_`` 前缀的随机引用，关联 HTTP、工具、任务、检索与审计记录。"""

    return f"{TRACE_ID_PREFIX}{uuid4().hex}"


def bind_current_http_span_id(span_id: str | None, *, trace_id: str | None = None) -> Token[HttpSpanContext]:
    """同时绑定本次请求的 Trace 和 Span，生成失败时屏蔽外层请求的 Span。"""

    return current_http_request.set((trace_id, span_id))


def reset_current_http_span_id(token: Token[HttpSpanContext]) -> None:
    """使用对应绑定返回的令牌，在同一上下文恢复先前的入站 Span。"""

    current_http_request.reset(token)


def get_current_http_span_id() -> str | None:
    """读取当前上下文的入站 Span；没有入站调用时返回 ``None``。"""

    return current_http_request.get()[1]


def bind_current_operation_span_id(span_id: str) -> Token[str | None]:
    """绑定非 HTTP 操作的 Span，供子调用关联父级；返回在同一上下文恢复外层操作的一次性令牌。"""

    return current_operation_span.set(span_id)


def reset_current_operation_span_id(token: Token[str | None]) -> None:
    """使用对应绑定返回的令牌，在同一上下文恢复外层非 HTTP 操作的 Span。"""

    current_operation_span.reset(token)


def get_current_operation_span_id() -> str | None:
    """读取当前最内层非 HTTP 操作的 Span；尚未绑定时返回 ``None``。"""

    return current_operation_span.get()
