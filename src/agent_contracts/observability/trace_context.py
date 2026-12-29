"""在本地安全引用与 W3C 版本 00 追踪标识之间保持稳定关联。"""

import hashlib
import re
from contextvars import ContextVar
from uuid import uuid4

_PARENT = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")
type HttpSpanContext = tuple[str | None, str | None]
current_http_request: ContextVar[HttpSpanContext] = ContextVar("current_http_request", default=(None, None))
current_operation_span: ContextVar[str | None] = ContextVar("current_operation_span_id", default=None)


def new_span_id() -> str:
    """为一次本地调用生成独立的 Span 引用。"""
    return f"spn_{uuid4().hex}"


def wire_id(reference: str, *, span: bool = False) -> str:
    """原生十六进制 ID 直接互认；历史引用按类型作稳定散列，排除全零标识。"""
    width = 16 if span else 32
    value = reference.removeprefix("spn_" if span else "trc_")
    if re.fullmatch(rf"[0-9a-f]{{{width}}}", value) and int(value, 16):
        return value
    tag = b"span\0" if span else b"trace\0"
    encoded = hashlib.sha256(tag + reference.encode("utf-8")).hexdigest()[:width]
    return encoded if int(encoded, 16) else encoded[:-1] + "1"


def traceparent(trace: str, span: str) -> str:
    """返回本地事件对应的标准传播头，保留默认关闭的外部采样标志。"""
    return f"00-{wire_id(trace)}-{wire_id(span, span=True)}-00"


def inbound_parent(values: list[bytes], trace: str) -> str | None:
    """仅关联同一本地 Trace 的单一有效头；标准头不授予身份或改变公开反馈号。"""
    if len(values) != 1:
        return None
    try:
        match = _PARENT.fullmatch(values[0].decode("ascii"))
    except UnicodeDecodeError:
        return None
    if match and match[1] == wire_id(trace) and int(match[2], 16):
        return match[2]
    return None


def get_current_parent_span_id() -> str | None:
    """子调用继承最内层操作 span，缺省时继承本次入站 HTTP span。"""
    return current_operation_span.get() or current_http_request.get()[1]
