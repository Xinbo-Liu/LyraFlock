"""定义运行时唯一诊断事件、凭据脱敏和异常证据合同。

诊断输出仅保存引用、阶段、数量和有界异常位置；模型与资料正文不进入普通日志。
通用凭据转换器供受控序列化使用，不授予原始业务载荷的日志保存权限。模块不依赖
应用实现、日志框架或 Pydantic；应用和运维控制面因此能够共享同一序列化及脱敏语义。
"""

from __future__ import annotations

import base64
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum, StrEnum
from pathlib import PurePath
from typing import Protocol, runtime_checkable
from urllib.parse import unquote_plus

from agent_contracts.foundation.references import is_canonical_base64url_32
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.observability.failure_location import failure_location_record_v1, is_failure_location_record_v1
from agent_contracts.observability.http import (
    STRUCTURED_LOG_BOOLEAN_FIELDS,
    STRUCTURED_LOG_INTEGER_FIELDS,
    STRUCTURED_LOG_REFERENCE_FIELDS,
    STRUCTURED_LOG_STRING_FIELDS,
    http_result_level_v1,
)
from agent_contracts.observability.knowledge_read import KNOWLEDGE_READ_DURATIONS, KNOWLEDGE_READ_METRICS

DIAGNOSTIC_REDACTED_TEXT = "<已脱敏>"
_MAX_DIAGNOSTIC_NESTING_DEPTH = 128


class DiagnosticEventName(StrEnum):
    """跨业务层共享的完整诊断事件名真源。"""

    CONVERSATION_INPUT = "conversation.input"
    MODEL_GATEWAY_PHASE = "model.gateway.phase"
    MODEL_PROVIDER_REQUEST = "model.provider.request"
    MODEL_PROVIDER_RESPONSE = "model.provider.response"
    UPSTREAM_HTTP_REQUEST = "upstream.http.request"
    UPSTREAM_HTTP_RESPONSE = "upstream.http.response"
    OCR_PHASE = "ocr.phase"
    INTERNAL_FAILURE = "internal.failure"
    TASK_AUTHORIZATION = "task.authorization"
    TASK_ANSWER_STREAM = "task.answer.stream"


class ModelGatewayPhase(StrEnum):
    """原生模型网关私有计时阶段；不扩展安装或 HTTP 的运行阶段合同。"""

    TASK_QUEUE_WAIT = "task_queue_wait"
    ADMISSION_WAIT = "admission_wait"
    FIRST_GENERATION = "first_generation"
    FIRST_PUBLIC_CONTENT = "first_public_content"
    TOOL_PARAMETERS_READY = "tool_parameters_ready"
    PROVIDER_EXECUTION = "provider_execution"


ANSWER_STREAM_END_REASONS = frozenset({
    "completed", "tool_turn", "cancelled", "rejected", "failed", "revoked", "interrupted", "truncated",
    "timeout", "conflict", "terminal", "window_expired", "send_timeout", "transport_error", "stream_error",
})


def diagnostic_event_level_v1(event: str, status: str, context: Mapping[str, object]) -> str:
    """按 HTTP、操作或已登记诊断事件的结果确定最低级别。取消仍保留其业务结果。"""
    level = http_result_level_v1(event, status, context)
    if level is not None:
        return level
    if event in DiagnosticEventName:
        if status in {"failed", "error"}:
            return "error"
        if status in {"denied", "rejected", "degraded", "result_unknown"}:
            return "warning"
    return "info"


def stronger_log_level_v1(observed: str, minimum: str) -> str:
    """比较已登记的输出级别与结果要求的最低级别。"""
    order = ("unknown", "debug", "info", "warning", "error", "critical")
    return max((observed, minimum), key=order.index)


_CREDENTIAL_HEADER_NAMES = frozenset(
    {
        "authorization",
        "proxy_authorization",
        "authentication",
        "cookie",
        "set_cookie",
        "x_api_key",
        "api_key",
        "authorization_header",
        "authentication_header",
    }
)
_CREDENTIAL_KEY_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "id_token",
        "token",
        "password",
        "passwd",
        "pwd",
        "passphrase",
        "secret",
        "secret_key",
        "secret_value",
        "credential",
        "client_secret",
        "private_key",
        "bearer",
    }
)
_NON_CREDENTIAL_KEY_SUFFIXES = (
    "_count",
    "_file",
    "_filename",
    "_hash",
    "_id",
    "_path",
    "_ref",
    "_reference",
)
_CREDENTIAL_KEY_SUFFIXES = (
    "_api_key",
    "_access_token",
    "_refresh_token",
    "_id_token",
    "_password",
    "_passwd",
    "_secret",
    "_secret_key",
    "_private_key",
    "_bearer",
    "_token",
    "_cookie",
    "_credential",
    "_passphrase",
    "_authorization",
    "_authentication",
)

# 文本规则只识别赋值语法；键最多含一个空格分隔符，避免长段普通正文产生二次方回溯。
# 凭据身份统一交给 is_diagnostic_credential_key。
_TEXT_KEY = r"[A-Za-z][A-Za-z0-9_-]*(?:[ \t]+[A-Za-z][A-Za-z0-9_-]*)?"
_TEXT_AUTH_SCHEME = r"(?:Bearer|Basic|Token|Api[-_]?Key|Digest|Signature|AWS4-HMAC-SHA256|OAuth)"
_TEXT_QUOTED_VALUE = r""""(?:\\.|[^"\\])*(?:"|\Z)|'(?:\\.|[^'\\])*(?:'|\Z)"""
_TEXT_ATOM_VALUE = r"""[^\s,;&#\]\})"']+"""
_AUTH_PARAMETER = rf"[A-Za-z][A-Za-z0-9_-]*\s*=\s*(?:{_TEXT_QUOTED_VALUE}|{_TEXT_ATOM_VALUE})"
_AUTH_PARAMETERS_PATTERN = re.compile(
    rf"{_TEXT_AUTH_SCHEME}[ \t]+{_AUTH_PARAMETER}(?:[ \t]*,[ \t]*{_AUTH_PARAMETER})*",
    re.IGNORECASE,
)
_TEXT_VALUE_PATTERN = re.compile(
    rf"{_AUTH_PARAMETERS_PATTERN.pattern}|"
    rf"(?:{_TEXT_AUTH_SCHEME}\s+)?(?:{_TEXT_QUOTED_VALUE}|{_TEXT_ATOM_VALUE})",
    re.IGNORECASE,
)
_AUTH_SCHEME_PATTERN = re.compile(r"(?i)(?P<prefix>\b(?P<scheme>bearer|basic)\s+)(?P<value>[A-Za-z0-9._~+/=-]+)")
_EMBEDDED_JSON_START_PATTERN = re.compile(
    r'\{(?=\s*["}])|\[(?=\s*(?:["\[\]{}]|'
    r'(?:-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null)\s*[,\]]))'
)
_TEXT_TOKEN_PATTERN = re.compile(
    rf"""[?&](?P<query_key>[^?&=\s]+)=|\b(?P<key>{_TEXT_KEY})["']?\s*[:=]\s*|"""
    rf"(?P<json>{_EMBEDDED_JSON_START_PATTERN.pattern})",
    re.IGNORECASE,
)

_URL_PASSWORD_PATTERN = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^\s/@:]*:)([^\s/@]+)(@)")
_JWT_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])"
)
KNOWN_PROVIDER_CREDENTIAL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])(?P<value>sk-[A-Za-z0-9_-]{20,}|aiat_[A-Za-z0-9_-]{43}|"
    r"ghp_[A-Za-z0-9]{30,}|AIza[A-Za-z0-9_-]{35}|AKIA[A-Z0-9]{16}|"
    r"(?:xox[baprs]-|glpat-)[A-Za-z0-9_-]{20,}|(?:j2ai|ai2business)_[A-Za-z0-9_-]{16,})"
    r"(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
KNOWN_PROVIDER_CREDENTIAL_MARKERS = (
    "sk-",
    "ghp_",
    "aiat_",
    "aiza",
    "akia",
    "xox",
    "glpat-",
    "j2ai_",
    "ai2business_",
)
_PRIVATE_KEY_BLOCK_PATTERN = re.compile(
    r"(?is)(?P<begin>-----BEGIN (?P<label>(?:(?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY|"
    r"PGP PRIVATE KEY BLOCK))-----)"
    r".*?"
    r"(?P<end>-----END (?P=label)-----|\Z)"
)

_CAMEL_BOUNDARY_PATTERN = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


@dataclass(frozen=True, slots=True)
class UpstreamDiagnosticContext:
    """关联一次上游 HTTP 调用与所属业务操作。"""

    trace_id: str
    operation_id: str
    invocation_ref: str | None = None

    def __post_init__(self) -> None:
        """拒绝缺失或带首尾空白的关联标识。"""

        for field_name, value in (("trace_id", self.trace_id), ("operation_id", self.operation_id)):
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(f"{field_name} 必须是无首尾空白的非空字符串")


@dataclass(frozen=True, slots=True)
class ExceptionDiagnostic:
    """保存限定异常类型、固定说明及不含正文的结构化位置记录。"""

    exception_type: str
    message: str
    traceback: str


@dataclass(frozen=True, slots=True)
class DiagnosticEvent:
    """运行时所有诊断入口共同使用的固定事件。"""

    event_name: str
    trace_id: str
    operation_id: str
    status: str
    context: object = field(default_factory=dict, repr=False)
    exception: BaseException | ExceptionDiagnostic | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """校验固定关联字段，业务上下文的可序列化校验留给 fail-open emitter。"""

        for field_name, value in (
            ("event_name", self.event_name),
            ("trace_id", self.trace_id),
            ("operation_id", self.operation_id),
            ("status", self.status),
        ):
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(f"{field_name} 必须是无首尾空白的非空字符串")


@runtime_checkable
class DiagnosticEmitter(Protocol):
    """诊断事件输出端；实现必须吞掉输出故障并保持业务控制流。"""

    def __call__(self, event: DiagnosticEvent) -> object:
        """尽力输出事件并返回实现自有的健康结果。

        参数:
            event（DiagnosticEvent）表示已经绑定 Trace、操作、状态和诊断元数据的统一事件。

        返回:
            object: 实现自有的健康收据；调用方不得依赖其改变业务控制流。
        """


def is_diagnostic_credential_key(value: object) -> bool:
    """判断映射键是否明确承载凭据值。

    ``token_count``、引用、摘要和凭据文件路径等事实先按后缀排除，避免名称中出现 ``token`` 或
    ``credential`` 就整字段脱敏。

    参数:
        value（object）表示待分类的映射键；非字符串直接视为非凭据键。

    返回:
        bool: 键明确承载认证值、密码、Secret、私钥或 token 内容时返回 ``True``。
    """

    if not isinstance(value, str):
        return False
    normalized = _normalize_diagnostic_key(value)
    if not normalized:
        return False
    if normalized in _CREDENTIAL_HEADER_NAMES:
        return True
    if normalized.endswith(_NON_CREDENTIAL_KEY_SUFFIXES):
        return False
    return normalized in _CREDENTIAL_KEY_NAMES or normalized.endswith(_CREDENTIAL_KEY_SUFFIXES)


def _normalize_diagnostic_key(value: str) -> str:
    """把 snake/kebab/header/camel 命名统一为凭据分类使用的 snake_case。"""

    separated = _CAMEL_BOUNDARY_PATTERN.sub("_", value.strip())
    return re.sub(r"[\s-]+", "_", separated.lower())


def sanitize_diagnostic_text(value: str) -> str:
    """脱敏普通文本及完整 JSON；无法可靠解析的 JSON 使用固定原因标记。

    参数:
        value（str）表示异常消息、日志正文或其他需要做片段级凭据处理的原始文本。

    返回:
        str: 凭据已移除的可编码文本；完整 JSON 允许规范化空白与转义，其余业务值保留。
    """

    # 先在原字符流上定位凭据，避免孤立 surrogate 把同一凭据切开；stdout 前再把无法编码的单个
    # surrogate 收口为替换字符，正常业务文本不做 Unicode 归一化。
    redacted = _sanitize_diagnostic_text_patterns(value)
    return redacted.encode("utf-8", errors="replace").decode("utf-8")


def _sanitize_diagnostic_text_fragments(value: str) -> str:
    """在不改写非凭据字符的前提下执行中央文本凭据规则。"""

    lowered = value.lower()
    redacted = value
    if "-----begin " in lowered and "private key" in lowered:
        redacted = _PRIVATE_KEY_BLOCK_PATTERN.sub(
            lambda matched: (f"{matched.group('begin')}\n{DIAGNOSTIC_REDACTED_TEXT}\n{matched.group('end')}"),
            redacted,
        )
    if "://" in lowered and "@" in lowered:
        redacted = _URL_PASSWORD_PATTERN.sub(rf"\1{DIAGNOSTIC_REDACTED_TEXT}\3", redacted)
    if "bearer" in lowered or "basic" in lowered:
        redacted = _AUTH_SCHEME_PATTERN.sub(_redact_standalone_auth_scheme, redacted)
    if "eyj" in lowered:
        redacted = _JWT_PATTERN.sub(DIAGNOSTIC_REDACTED_TEXT, redacted)
    if any(marker in lowered for marker in KNOWN_PROVIDER_CREDENTIAL_MARKERS):
        redacted = KNOWN_PROVIDER_CREDENTIAL_PATTERN.sub(DIAGNOSTIC_REDACTED_TEXT, redacted)
    return redacted


def _redact_text_value(value: str) -> str:
    """替换已确认的文本凭据值，保留引号及认证 scheme。"""
    quote = value[0] if value.startswith(('"', "'")) else ""
    content = value[1:-1] if quote and value.endswith(quote) else value[1:] if quote else value
    scheme = re.match(rf"{_TEXT_AUTH_SCHEME}\s+", content, re.IGNORECASE)
    prefix = scheme.group(0) if scheme else ""
    return f"{quote}{prefix}{DIAGNOSTIC_REDACTED_TEXT}{quote}"


@dataclass(frozen=True, slots=True)
class _DiagnosticJsonObject:
    """保留原始 JSON 对象的成员顺序与重复键，不赋予业务读取语义。"""

    pairs: list[tuple[str, object]]


@dataclass(frozen=True, slots=True)
class _DiagnosticJsonNumber:
    """保存 JSON 数值原 token，避免浮点舍入、指数溢出和整数位数转换限制。"""

    token: str


def _reject_diagnostic_json_constant(value: str) -> object:
    """拒绝 JSON 标准以外的常量，使无法可靠解码的载荷走隐藏出口。"""

    raise ValueError("invalid_json_constant")


_DIAGNOSTIC_JSON_DECODER = json.JSONDecoder(
    object_pairs_hook=_DiagnosticJsonObject,
    parse_int=_DiagnosticJsonNumber,
    parse_float=_DiagnosticJsonNumber,
    parse_constant=_reject_diagnostic_json_constant,
)
_JSON_WITHHELD = "<已脱敏:json_payload_invalid>"
_JSON_CAPACITY_WITHHELD = "<已脱敏:json_payload_capacity_exceeded>"


def _json_quote(value: str) -> str:
    """编码字符串并转义孤立 surrogate，确保 JSON 边界及 UTF-8 输出有效。"""

    return json.dumps(value, ensure_ascii=False).encode("utf-8", errors="backslashreplace").decode("utf-8")


def _render_diagnostic_json(value: object, *, field_name: str | None, depth: int) -> str:
    """一次递归完成 JSON 脱敏和重编码，键职责跨对象、Header 和嵌套字符串传递。"""

    if is_diagnostic_credential_key(field_name):
        return _json_quote(DIAGNOSTIC_REDACTED_TEXT)
    if depth >= _MAX_DIAGNOSTIC_NESTING_DEPTH:
        raise RecursionError("diagnostic_json_depth")
    if isinstance(value, _DiagnosticJsonObject):
        return "{" + ", ".join(
            _json_quote(_sanitize_diagnostic_text_patterns(key, depth=depth + 1)) + ": "
            + _render_diagnostic_json(item, field_name=key, depth=depth + 1)
            for key, item in value.pairs
        ) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(
            (
                "[" + _json_quote(_sanitize_diagnostic_text_patterns(name, depth=depth + 1)) + ", "
                + _render_diagnostic_json(item[1], field_name=name, depth=depth + 1) + "]"
                if (name := _diagnostic_header_name(item, field_name)) is not None
                else _render_diagnostic_json(item, field_name=None, depth=depth + 1)
            )
            for item in value
        ) + "]"
    if isinstance(value, str):
        return _json_quote(_sanitize_diagnostic_text_patterns(value, field_name=field_name, depth=depth + 1))
    if isinstance(value, _DiagnosticJsonNumber):
        return value.token
    return json.dumps(value, allow_nan=False)


def _sanitize_diagnostic_text_patterns(value: str, *, field_name: str | None = None, depth: int = 0) -> str:
    """完整解码 JSON 根值或文本中的对象/数组，不能确定边界时隐藏该载荷。

    赋值与 JSON 按同一字符顺序读取，字段职责传入 JSON；普通字段不能吞掉值中的下一项赋值。
    JSON 解码使用标准解析器，重编码保留重复成员和数值 token；
    嵌入 JSON 的外部前后文保留，畸形或容量超限片段从开始位置隐藏到末尾。
    """

    if depth >= _MAX_DIAGNOSTIC_NESTING_DEPTH:
        raise RecursionError("diagnostic_text_depth")
    stripped = value.lstrip()
    if stripped.startswith('"') or stripped in ("{", "[") or _EMBEDDED_JSON_START_PATTERN.match(stripped):
        try:
            decoded = _DIAGNOSTIC_JSON_DECODER.decode(stripped)
            return _render_diagnostic_json(decoded, field_name=field_name, depth=depth)
        except RecursionError:
            return _JSON_CAPACITY_WITHHELD
        except ValueError:
            return _JSON_WITHHELD
    parts: list[str] = []
    cursor = 0
    search_from = 0
    while (token := _TEXT_TOKEN_PATTERN.search(value, search_from)) is not None:
        query_key, key = token.group("query_key", "key")
        if query_key is not None:
            key = unquote_plus(query_key)
        elif key is not None and not is_diagnostic_credential_key(key):
            # 自由文本的前导词不是字段的一部分；已识别的双词键（如 private key）保持完整。
            key = key.split()[-1]
        start = token.start() if token.group("json") is not None else token.end()
        is_json = (
            token.group("json") is not None or value[start:start + 1] == '"'
            or _EMBEDDED_JSON_START_PATTERN.match(value, start) is not None
            or (start + 1 == len(value) and value[start] in "{[")
        )
        if is_json:
            parts.append(_sanitize_diagnostic_text_fragments(value[cursor:start]))
            try:
                decoded, end = _DIAGNOSTIC_JSON_DECODER.raw_decode(value, start)
                parts.append(
                    _redact_text_value(value[start:end])
                    if key is not None and is_diagnostic_credential_key(key) and isinstance(decoded, str)
                    else _render_diagnostic_json(decoded, field_name=key or field_name, depth=depth)
                )
            except RecursionError:
                parts.append(_JSON_CAPACITY_WITHHELD)
                return "".join(parts)
            except ValueError:
                parts.append(_JSON_WITHHELD)
                return "".join(parts)
        elif is_diagnostic_credential_key(key) and (matched := _TEXT_VALUE_PATTERN.match(value, start)):
            end = matched.end()
            if query_key is None and _normalize_diagnostic_key(key or "").endswith("cookie"):
                line_end = re.search(r"[\r\n]", value[start:])
                end = start + line_end.start() if line_end else len(value)
            parts.append(_sanitize_diagnostic_text_fragments(value[cursor:start]))
            parts.append(_redact_text_value(value[start:end]))
        else:
            # 只越过普通字段的前缀，保留整段文本供嵌套赋值及 URL userinfo 继续识别。
            search_from = token.end()
            continue
        cursor = search_from = end
    parts.append(_sanitize_diagnostic_text_fragments(value[cursor:]))
    return "".join(parts)


def _redact_standalone_auth_scheme(matched: re.Match[str]) -> str:
    """脱敏 Bearer token，并区分短 Basic 凭据与普通业务短语。"""

    candidate = matched.group("value")
    scheme = matched.group("scheme").lower()
    # Bearer 的 b64token 语法没有最短安全长度，首字母大写或全大写 scheme 后的纯字母短值也必须遮盖。
    # 全小写 ``bearer securities`` 一类自然语言短语没有认证标签时保留；长值、含 token 字符的值，
    # 以及前面已由 Authorization 规则识别的任意大小写 scheme 都不会经此分支放行。
    if scheme == "bearer":
        if matched.group("scheme").islower() and candidate.isalpha() and len(candidate) < 16:
            return matched.group(0)
        return f"{matched.group('prefix')}{DIAGNOSTIC_REDACTED_TEXT}"
    has_credential_shape = len(candidate) >= 16 or not candidate.isalpha()
    if not has_credential_shape:
        try:
            padding = "=" * (-len(candidate) % 4)
            decoded = base64.b64decode(candidate + padding, validate=True)
            has_credential_shape = b":" in decoded
        except ValueError:
            pass
    if not has_credential_shape:
        return matched.group(0)
    return f"{matched.group('prefix')}{DIAGNOSTIC_REDACTED_TEXT}"


def sanitize_diagnostic_value(value: object) -> object:
    """把诊断值转为 JSON 可序列化结构并递归替换凭据。

    支持标量、bytes、Enum、dataclass、Pydantic 模型及 JSON 容器。映射键为凭据时只替换对应值；
    映射与 Header 的 ASCII 字节键沿用文本键职责；有序二元组保持重复项与顺序。
    循环引用使用固定标记，转换故障由调用方 emitter 计入健康。

    参数:
        value（object）表示任意业务 DTO、异常上下文或 JSON 类容器。

    返回:
        object: 已转换为 JSON 可序列化形态并完成递归凭据替换的诊断值。
    """

    return _sanitize_diagnostic_value(value, active_ids=set(), field_name=None, depth=0)


def exception_diagnostic_from_exception(exception: BaseException) -> ExceptionDiagnostic:
    """保存有界原因位置；不调用异常字符串化，也不读取源代码行或局部变量。"""
    exception_type = _project_exception_type(f"{type(exception).__module__}.{type(exception).__qualname__}")
    try:
        location = failure_location_record_v1(exception)
        rendered = (
            json.dumps(location, ensure_ascii=False, separators=(",", ":"))
            if is_failure_location_record_v1(location) else ""
        )
    except BaseException:
        rendered = ""
    return ExceptionDiagnostic(exception_type, "exception_details_withheld", rendered)


def project_exception_metadata_v1(exception: BaseException | ExceptionDiagnostic) -> ExceptionDiagnostic:
    """仅保留合法类型和本协议的位置记录，不传播自由消息或原始 traceback。"""
    if isinstance(exception, BaseException):
        return exception_diagnostic_from_exception(exception)
    exception_type = _project_exception_type(exception.exception_type)
    location = ""
    if isinstance(exception.traceback, str) and len(exception.traceback) <= 8192:
        try:
            record = loads_strict_json(exception.traceback)
            if is_failure_location_record_v1(record):
                location = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        except (ValueError, TypeError):
            pass
    return ExceptionDiagnostic(exception_type, "exception_details_withheld", location)


def _project_exception_type(value: object) -> str:
    """保留有界 ASCII 限定名；局部类、Unicode 类名或非法快照使用固定类型。"""
    if (isinstance(value, str) and len(value) <= 256
            and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)+", value) is not None):
        return value
    return "builtins.Exception"


class GroundedSafetyExit(StrEnum):
    """标识实际执行的安全出口，不表示模型内容或失败异常的摘要。"""

    SOURCE_SELECTION = "source_selection"
    SOURCE_BOUND_OUTPUT = "source_bound_output"
    DOCUMENT_INTERNAL_OUTPUT = "document_internal_output"
    PUBLIC_CONTRACT_OUTPUT = "public_contract_output"
    MODEL_OUTPUT = "model_output"


class GroundedSafetyRuleFamily(StrEnum):
    """只登记受信安全规则家族；没有机器码的失败保持未分类。"""

    ENVIRONMENT_REFERENCE = "environment_reference"
    NORMALIZATION_BOUNDARY = "normalization_boundary"
    SOURCE_BINDING = "source_binding"
    SENSITIVE_OR_INTERNAL = "sensitive_or_internal"
    INTERNAL_DISCLOSURE = "internal_disclosure"
    TEXT_SHAPE = "text_shape"
    UNREGISTERED = "unregistered"


_GROUNDED_SAFETY_FAMILIES = {
    GroundedSafetyExit.SOURCE_SELECTION.value: frozenset({GroundedSafetyRuleFamily.UNREGISTERED.value}),
    GroundedSafetyExit.SOURCE_BOUND_OUTPUT.value: frozenset(family.value for family in (
        GroundedSafetyRuleFamily.ENVIRONMENT_REFERENCE, GroundedSafetyRuleFamily.NORMALIZATION_BOUNDARY,
        GroundedSafetyRuleFamily.SOURCE_BINDING, GroundedSafetyRuleFamily.SENSITIVE_OR_INTERNAL,
        GroundedSafetyRuleFamily.TEXT_SHAPE, GroundedSafetyRuleFamily.UNREGISTERED,
    )),
    GroundedSafetyExit.DOCUMENT_INTERNAL_OUTPUT.value: frozenset(family.value for family in (
        GroundedSafetyRuleFamily.INTERNAL_DISCLOSURE, GroundedSafetyRuleFamily.TEXT_SHAPE,
        GroundedSafetyRuleFamily.UNREGISTERED,
    )),
    GroundedSafetyExit.PUBLIC_CONTRACT_OUTPUT.value: frozenset({GroundedSafetyRuleFamily.UNREGISTERED.value}),
    GroundedSafetyExit.MODEL_OUTPUT.value: frozenset(family.value for family in (
        GroundedSafetyRuleFamily.ENVIRONMENT_REFERENCE, GroundedSafetyRuleFamily.INTERNAL_DISCLOSURE,
        GroundedSafetyRuleFamily.TEXT_SHAPE, GroundedSafetyRuleFamily.UNREGISTERED,
    )),
}


_METADATA_REFERENCE_FIELDS = STRUCTURED_LOG_REFERENCE_FIELDS | frozenset({
    "adapter_ref", "model_config_ref", "request_hash", "provider_input_hash", "input_hash", "target_ref",
    "conversation_id", "user_message_id", "assistant_message_id", "message_id", "execution_ref",
    "operation_ref", "object_ref", "source_ref", "source_version_ref", "space_ref", "authorization_space_ref",
    "tool_call_ref", "context_snapshot_ref", "audit_ref", "idempotency_key_ref", "request_ref",
    "actor_ref", "log_ref", "object_id", "generation_input_digest", "alias_enum_digest", "format_schema_digest",
})
_METADATA_CODE_FIELDS = (STRUCTURED_LOG_STRING_FIELDS - {"message", "logger", "timestamp"}) | frozenset({
    "component", "failure_stage", "terminal_stage", "phase", "reason", "reason_code", "failure_reason", "failure_code",
    "error_code", "upstream_reason", "finish_reason", "invocation_form", "output_format", "model_role",
    "tool_name", "module", "method", "host", "sni", "selected_ip", "media_type", "status", "action",
    "structural_path", "received_type", "end_reason", "deferral_reason", "last_deferral_reason",
    "first_publish_stage", "token_count_source",
})
_METADATA_QUANTITY_FIELDS = STRUCTURED_LOG_INTEGER_FIELDS | KNOWLEDGE_READ_METRICS | frozenset({
    "attempt_count", "measurement_version", "input_message_count", "input_characters", "output_characters",
    "input_token_count", "reserved_output_tokens", "context_token_limit",
    "body_bytes", "publish_count", "model_call_count",
    "content_chunk_count", "safe_characters", "retained_characters",
    "published_characters", "pending_characters", "peak_pending_characters", "incremental_publish_count",
    "publish_interval_count", "publish_interval_max_ms", "attempt_first_content_ms", "attempt_first_publish_ms",
    "content_to_safe_ms", "safe_to_publish_ms", "last_publish_age_ms", "buffer_check_ms", "ready_wait_ms",
    "authorization_ms", "journal_wait_ms", "commit_ms", "final_validation_ms", "deferral_ms",
    "recovery_count", "parsed_characters", "generation_event_count", "provider_precheck_ms",
    "request_first_generation_ms", "request_first_content_ms", "output_token_count", "reasoning_token_count",
    "sse_frame_count", "sse_delta_frame_count", "sse_heartbeat_count", "sse_byte_count",
    "first_delta_send_ms", "send_wait_ms",
    "status_code", "upstream_http_status", "duration_ms", "item_count", "source_count", "citation_count",
    "message_count", "scope_count", "expired_pending_count", "wire_bytes", "unknown_field_count", "claim_count",
    "support_count", "unknown_alias_count",
})


def project_diagnostic_metadata_v1(value: object) -> dict[str, object]:
    """按诊断合同投影少量标量，不展开请求 DTO、正文、Header、任意 JSON 或模型历史。"""
    if not isinstance(value, Mapping):
        raise TypeError("diagnostic metadata must be a mapping")
    result: dict[str, object] = {}
    for name in _METADATA_REFERENCE_FIELDS | _METADATA_CODE_FIELDS:
        item = value.get(name)
        if item is None and name in value:
            result[name] = None
        elif name == "authorization_space_ref":
            if (isinstance(item, str) and is_canonical_base64url_32(item)
                    and sanitize_diagnostic_text(item) == item):
                result[name] = item
        # 标量可含固定脱敏标记；长度仍按完整字符串计算，不接纳其他 Unicode 文本。
        elif (isinstance(item, str) and len(item) <= 256
                and re.fullmatch(r"[A-Za-z0-9_.:/@+=<>%-]{1,256}", item.replace(DIAGNOSTIC_REDACTED_TEXT, "_"))):
            projected = sanitize_diagnostic_text(item)
            if len(projected) <= 256:
                result[name] = projected
    for name in _METADATA_QUANTITY_FIELDS:
        item = value.get(name)
        if (type(item) is int and 0 <= item < 1 << 63
                or name in KNOWLEDGE_READ_DURATIONS and type(item) is float and 0 <= item <= 2**53 - 1):
            result[name] = item
    for name in STRUCTURED_LOG_BOOLEAN_FIELDS | {"complete", "reserved_literal_marker_present"}:
        if type(value.get(name)) is bool:
            result[name] = value[name]
    safety_exit, safety_family = value.get("safety_exit"), value.get("safety_rule_family")
    if (isinstance(safety_exit, str) and isinstance(safety_family, str)
            and safety_family in _GROUNDED_SAFETY_FAMILIES.get(safety_exit, frozenset())):
        result.update(safety_exit=safety_exit, safety_rule_family=safety_family)
    candidates = value.get("dns_candidates")
    if isinstance(candidates, tuple | list) and len(candidates) <= 32 and all(
        isinstance(item, str) and re.fullmatch(r"[0-9A-Fa-f:.]{1,64}", item) for item in candidates
    ):
        result["dns_candidates"] = list(candidates)
    location = value.get("failure_location")
    if is_failure_location_record_v1(location):
        result["failure_location"] = location
    return result


def _sanitize_diagnostic_value(
    value: object,
    *,
    active_ids: set[int],
    field_name: str | None,
    depth: int,
) -> object:
    """递归实现诊断转换，并仅在当前映射键明确为凭据时替换整值。"""

    if field_name is not None and is_diagnostic_credential_key(field_name):
        return DIAGNOSTIC_REDACTED_TEXT
    if depth >= _MAX_DIAGNOSTIC_NESTING_DEPTH:
        return "<嵌套深度超限>"
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        if math.isnan(value):
            return "NaN"
        return "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, str):
        sanitized = _sanitize_diagnostic_text_patterns(value, field_name=field_name, depth=depth)
        return sanitized.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(value, bytes | bytearray | memoryview):
        raw = bytes(value)
        try:
            return _sanitize_diagnostic_text_patterns(
                raw.decode("utf-8"), field_name=field_name, depth=depth,
            ).encode("utf-8", errors="replace").decode("utf-8")
        except UnicodeDecodeError:
            decoded = raw.decode("utf-8", errors="surrogateescape")
            sanitized_raw = _sanitize_diagnostic_text_patterns(decoded, field_name=field_name, depth=depth).encode(
                "utf-8",
                errors="surrogateescape",
            )
            encoded: dict[str, object] = {
                "encoding": "base64",
                "data": base64.b64encode(sanitized_raw).decode("ascii"),
                "byte_count": len(raw),
            }
            if sanitized_raw != raw:
                encoded["credentials_redacted"] = True
            return encoded
    if isinstance(value, Enum):
        return _sanitize_diagnostic_value(
            value.value,
            active_ids=active_ids,
            field_name=field_name,
            depth=depth + 1,
        )
    if isinstance(value, PurePath):
        return sanitize_diagnostic_text(str(value))
    if isinstance(value, BaseException):
        diagnostic = exception_diagnostic_from_exception(value)
        return {
            "exception_type": diagnostic.exception_type,
            "message": diagnostic.message,
            "traceback": diagnostic.traceback,
        }

    identity = id(value)
    if identity in active_ids:
        return "<循环引用>"
    active_ids.add(identity)
    try:
        if isinstance(value, Mapping):
            projected_keys = {key: sanitize_diagnostic_text(key) for key in value if isinstance(key, str)}
            if len(projected_keys) != len(value) or len(set(projected_keys.values())) != len(value):
                return {
                    "encoding": "mapping_entries",
                    "entries": [
                        [
                            (
                                projected_keys[key]
                                if isinstance(key, str)
                                else _sanitize_diagnostic_value(
                                    key,
                                    active_ids=active_ids,
                                    field_name=None,
                                    depth=depth + 1,
                                )
                            ),
                            _sanitize_diagnostic_value(
                                item,
                                active_ids=active_ids,
                                field_name=_diagnostic_field_name(key),
                                depth=depth + 1,
                            ),
                        ]
                        for key, item in value.items()
                    ],
                }
            return {
                projected_keys[key]: _sanitize_diagnostic_value(
                    item,
                    active_ids=active_ids,
                    field_name=key,
                    depth=depth + 1,
                )
                for key, item in value.items()
            }
        if is_dataclass(value) and not isinstance(value, type):
            return {
                item.name: _sanitize_diagnostic_value(
                    getattr(value, item.name),
                    active_ids=active_ids,
                    field_name=item.name,
                    depth=depth + 1,
                )
                for item in fields(value)
            }
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            dumped = model_dump(mode="python", round_trip=True)
            return _sanitize_diagnostic_value(
                dumped,
                active_ids=active_ids,
                field_name=field_name,
                depth=depth + 1,
            )
        if isinstance(value, Sequence):
            return [
                (
                    [
                        sanitize_diagnostic_text(name),
                        _sanitize_diagnostic_value(
                            item[1],
                            active_ids=active_ids,
                            field_name=name,
                            depth=depth + 1,
                        ),
                    ]
                    if (name := _diagnostic_header_name(item, field_name)) is not None
                    else _sanitize_diagnostic_value(
                        item,
                        active_ids=active_ids,
                        field_name=None,
                        depth=depth + 1,
                    )
                )
                for item in value
            ]
        return sanitize_diagnostic_text(repr(value))
    finally:
        active_ids.remove(identity)


def _diagnostic_field_name(value: object) -> str | None:
    """保留文本键；原始传输字节键仅按 ASCII 解码，不通过 repr 或容错解码改变字段职责。"""

    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        try:
            return value.decode("ascii")
        except UnicodeDecodeError:
            return None
    return None


def _diagnostic_header_name(value: object, field_name: str | None) -> str | None:
    """按父字段职责读取一个 Header 名称；异常成员不取消相邻有效项的凭据保护。"""

    if field_name is None:
        return None
    normalized = _normalize_diagnostic_key(field_name)
    if (
        (normalized == "headers" or normalized.endswith("_headers"))
        and isinstance(value, Sequence)
        and not isinstance(value, str | bytes)
        and len(value) == 2
    ):
        return _diagnostic_field_name(value[0])
    return None
