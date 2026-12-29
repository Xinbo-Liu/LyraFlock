"""服务端 SafeRef、受管存储与日志关联引用的公共边界。"""

from __future__ import annotations

import base64
import re
from types import MappingProxyType
from typing import Final

from agent_contracts.foundation.safety import validate_safe_reference_text

WIRE_SAFE_REFERENCE_MAX_LENGTH: Final[int] = 256
WIRE_IDEMPOTENCY_REFERENCE_MAX_LENGTH: Final[int] = 128
WIRE_DIGEST_MIN_LENGTH: Final[int] = 43
WIRE_DIGEST_MAX_LENGTH: Final[int] = 128
WIRE_DIGEST_PATTERN_TEXT: Final[str] = r"^[A-Za-z0-9_-]+$"
_WIRE_DIGEST_PATTERN: Final[re.Pattern[str]] = re.compile(WIRE_DIGEST_PATTERN_TEXT)
_WIRE_SAFE_REFERENCE_FIRST_CHARACTER_CLASS: Final[str] = "A-Za-z0-9"
_WIRE_SAFE_REFERENCE_REMAINING_CHARACTER_CLASS: Final[str] = "A-Za-z0-9._:-"
WIRE_SAFE_REFERENCE_PATTERN_TEXT: Final[str] = (
    rf"^[{_WIRE_SAFE_REFERENCE_FIRST_CHARACTER_CLASS}]"
    rf"[{_WIRE_SAFE_REFERENCE_REMAINING_CHARACTER_CLASS}]*$"
)
WIRE_SAFE_REFERENCE_PATH_SEGMENT_PATTERN_TEXT: Final[str] = (
    rf"[{_WIRE_SAFE_REFERENCE_FIRST_CHARACTER_CLASS}]"
    rf"[{_WIRE_SAFE_REFERENCE_REMAINING_CHARACTER_CLASS}]"
    rf"{{0,{WIRE_SAFE_REFERENCE_MAX_LENGTH - 1}}}"
)
_WIRE_SAFE_REFERENCE_PATTERN: Final[re.Pattern[str]] = re.compile(WIRE_SAFE_REFERENCE_PATTERN_TEXT)
MANAGED_STORAGE_REFERENCE_MAX_LENGTH: Final[int] = 128
MANAGED_STORAGE_REFERENCE_PATTERN_TEXT: Final[str] = (
    rf"^[A-Za-z0-9][A-Za-z0-9._~-]"
    rf"{{0,{MANAGED_STORAGE_REFERENCE_MAX_LENGTH - 1}}}$"
)
_MANAGED_STORAGE_REFERENCE_PATTERN: Final[re.Pattern[str]] = re.compile(
    MANAGED_STORAGE_REFERENCE_PATTERN_TEXT
)
_STRUCTURED_LOG_REFERENCE_PATTERNS: Final[MappingProxyType[str, re.Pattern[str]]] = MappingProxyType(
    {
        "conversation_ref": re.compile(r"^conv_[0-9a-f]{32}$"),
        "message_ref": re.compile(r"^msg_[0-9a-f]{32}$"),
        "execution_ref": re.compile(r"^(?:lease_[0-9a-f]{32}|worker_[A-Za-z0-9_-]{22})$"),
        "idempotency_ref": re.compile(r"^idems_[0-9a-f]{32}$"),
        "invocation_ref": re.compile(r"^(?:minv|tcall|rres)_[0-9a-f]{32}$"),
        "agent_task_ref": re.compile(r"^task_[A-Za-z0-9_-]{1,120}$"),
        "step_ref": re.compile(r"^(?:step|call)_[A-Za-z0-9_-]{1,128}$"),
        "result_ref": re.compile(r"^(?:mout|rres)_[0-9a-f]{32}$"),
        "event_ref": re.compile(r"^evt_[0-9a-f]{32}$"),
        "audit_ref": re.compile(r"^(?:aud|aa)_[0-9a-f]{32}$"),
        "snapshot_ref": re.compile(r"^(?:ctxs|snap)_[0-9a-f]{32}$"),
    }
)


def is_wire_safe_reference(
    value: object,
    *,
    maximum: int = WIRE_SAFE_REFERENCE_MAX_LENGTH,
) -> bool:
    """判断值是否符合冻结 SafeRef 的 ASCII 字符和长度闭集。

    参数:
        value（object）表示来自配置、wire、存储或领域对象的未信任候选值。
        maximum（int）表示当前字段允许的最大长度；必须位于 1～256。

    返回:
        bool: 值为字符串、长度位于 1～``maximum`` 且满足冻结字符规则时返回 ``True``。

    异常:
        ValueError: 调用方提供的 ``maximum`` 超出冻结 SafeRef 上限时抛出。
    """

    if isinstance(maximum, bool) or not 1 <= maximum <= WIRE_SAFE_REFERENCE_MAX_LENGTH:
        raise ValueError("SafeRef 字段上限必须位于 1～256")
    return (
        isinstance(value, str)
        and 1 <= len(value) <= maximum
        and _WIRE_SAFE_REFERENCE_PATTERN.fullmatch(value) is not None
    )


def is_wire_digest_reference(value: object) -> bool:
    """判断不透明摘要是否符合冻结 wire 的字符和长度闭集，不推断上游摘要算法。

    参数:
        value（object）表示原认证通道提供的摘要，不裁剪、解码或重写其身份。

    返回:
        bool: 43～128 个 Base64URL 字符均合法，包括以连字符或下划线开头的摘要。
    """
    return (
        isinstance(value, str)
        and WIRE_DIGEST_MIN_LENGTH <= len(value) <= WIRE_DIGEST_MAX_LENGTH
        and _WIRE_DIGEST_PATTERN.fullmatch(value) is not None
    )


def is_canonical_base64url_32(value: object) -> bool:
    """校验 32 字节数据的规范无填充 Base64URL 编码，适用于摘要与随机令牌。"""

    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is None:
        return False
    try:
        decoded = base64.b64decode(value + "=", altchars=b"-_", validate=True)
    except ValueError:
        return False
    return len(decoded) == 32 and base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") == value


def is_safe_trace_reference(value: object) -> bool:
    """判断值是否可作为跨层传播和日志关联的 Trace。

    参数:
        value（object）表示来自 HTTP、存储或运维查询的未信任 Trace 候选值。

    返回:
        bool: 值同时满足 SafeRef 字符闭集，且不是凭据、路径、连接串或环境位置
        形态时返回 ``True``。

    安全:
        Trace 是关联键而非秘密载体。本边界阻止调用方把形式上也符合 SafeRef 的
        ``aiat_*``、JWT 或连接材料绑定为 Trace，避免请求、日志与 evidence 对同一值
        采用不同安全语义。
    """

    if not is_wire_safe_reference(value):
        return False
    try:
        validate_safe_reference_text(value, "trace_id")
    except ValueError:
        return False
    return True


def is_managed_storage_reference(value: object) -> bool:
    """判断值是否符合应用存储控制面引用闭集。

    参数:
        value（object）表示代次、实例、备份组或运维状态中的未信任引用。

    返回:
        bool: 值以 ASCII 字母数字开头、总长不超过 128，且后续只含字母数字、点、下划线、
        波浪线或连字符时返回 ``True``。
    """

    return isinstance(value, str) and _MANAGED_STORAGE_REFERENCE_PATTERN.fullmatch(value) is not None


def is_structured_log_reference(field_name: object, value: object) -> bool:
    """按日志字段的对象类型校验安全关联引用。

    参数:
        field_name（object）表示结构化日志协议中的字段名。
        value（object）表示尚未信任的引用候选。

    返回:
        bool: 已登记业务对象字段满足其不可预测前缀与固定长度时返回 ``True``；Trace、Span、HTTP
        操作目录等非业务对象引用仍按通用 SafeRef 校验；字段名或值类型错误时返回 ``False``。

    安全:
        精确前缀阻止调用方把用户原文、上游地址或任意幂等键伪装成可关联对象写入日志；本函数不
        解析、缩短或散列输入，生产调用方必须提供已经生成的安全引用。
    """

    if not isinstance(field_name, str):
        return False
    if field_name == "trace_id":
        return is_safe_trace_reference(value)
    pattern = _STRUCTURED_LOG_REFERENCE_PATTERNS.get(field_name)
    if pattern is None:
        return is_wire_safe_reference(value)
    return isinstance(value, str) and pattern.fullmatch(value) is not None


__all__ = [
    "MANAGED_STORAGE_REFERENCE_MAX_LENGTH",
    "MANAGED_STORAGE_REFERENCE_PATTERN_TEXT",
    "WIRE_SAFE_REFERENCE_MAX_LENGTH",
    "WIRE_SAFE_REFERENCE_PATH_SEGMENT_PATTERN_TEXT",
    "WIRE_SAFE_REFERENCE_PATTERN_TEXT",
    "is_canonical_base64url_32",
    "is_managed_storage_reference",
    "is_safe_trace_reference",
    "is_structured_log_reference",
    "is_wire_safe_reference",
    "validate_safe_reference_text",
]
