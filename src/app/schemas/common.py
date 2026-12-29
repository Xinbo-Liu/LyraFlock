"""提供拒绝额外字段的公共 Schema 基类、线缆安全引用、公开文本校验、公开错误字段分类与 UTC 时间规范化。"""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import Enum
from types import UnionType
from typing import Annotated, Any, Final, Literal, TypeAliasType, Union, get_args, get_origin

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    WithJsonSchema,
    model_validator,
)

from agent_contracts.foundation.references import (
    WIRE_IDEMPOTENCY_REFERENCE_MAX_LENGTH,
    WIRE_SAFE_REFERENCE_MAX_LENGTH,
    WIRE_SAFE_REFERENCE_PATTERN_TEXT,
    is_wire_safe_reference,
)
from agent_contracts.foundation.safety import (
    contains_public_environment_ref as _contains_public_environment_ref,
)
from agent_contracts.foundation.safety import (
    contains_sensitive_text as _contains_contract_sensitive_text,
)
from agent_contracts.foundation.safety import (
    normalize_for_safety_detection as _normalize_for_safety_detection,
)
from agent_contracts.foundation.safety import (
    validate_safe_reference_text as _validate_contract_safe_reference_text,
)
from agent_contracts.foundation.strict_json import validate_json_path

_SENSITIVE_ERROR_DETAIL_KEY_FRAGMENTS: tuple[str, ...] = (
    "authorization",
    "connectionstring",
    "password",
    "passwd",
    "secret",
    "stack",
    "token",
    "traceback",
)
_INTERNAL_ERROR_DETAIL_KEYS: frozenset[str] = frozenset(
    {
        "adapterrequest",
        "adapterresponse",
        "internalobject",
        "rawprompt",
        "requestbody",
        "responsebody",
    }
)
_ERROR_DETAIL_PATH_SEPARATOR_PATTERN = re.compile(r"[.\[\]]+")
_PUBLIC_ERROR_DETAIL_KEY_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_.\[\]-]{0,127}")
# 基础类型集合由所有字段共享。
_WIRE_BOOL_TYPES: Final[frozenset[type[object]]] = frozenset({bool})
_WIRE_INT_TYPES: Final[frozenset[type[object]]] = frozenset({int})
_WIRE_NUMBER_TYPES: Final[frozenset[type[object]]] = frozenset({int, float})
_WIRE_STRING_TYPES: Final[frozenset[type[object]]] = frozenset({str})
_WIRE_NULL_TYPES: Final[frozenset[type[object]]] = frozenset({type(None)})
_SENSITIVE_LOG_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bauthorization\s*[:=]?\s*(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE),
    re.compile(r"\b(?:bearer|basic)\s*[:=]\s*[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(
        r"\b(?:token|secret|password|passwd|pwd|api\s*[_-]?\s*key|access\s*[_-]?\s*token|"
        r"refresh\s*[_-]?\s*token|authorization|cookie|jwt)\s*[:=]\s*[^,\s;]+",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:token|secret|password|passwd|pwd|api\s*[_-]?\s*key|access\s*[_-]?\s*token|"
        r"refresh\s*[_-]?\s*token|authorization|cookie|jwt)\s+[A-Za-z0-9._~+/=-]{12,}",
        re.IGNORECASE,
    ),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])", re.IGNORECASE),
)


class StrictSchema(BaseModel):
    """所有 Schema 的严格基类。

    约束:
        未声明字段默认拒绝；JSON Schema 声明为整数、数值、布尔或固定字面量的字段必须使用对应
        原始 JSON 基础类型，禁止把字符串、浮点整数或 ``0/1`` 宽松转换后伪装为合法 wire 值。
    """

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _reject_primitive_coercion(cls, value: object) -> object:
        """在 Pydantic 宽松解析前执行公共 wire 基础类型检查。

        参数:
            value（object）表示尚未由当前模型解析的 Python/JSON 输入；内部已有模型实例保持原样。

        返回:
            object: 字段基础类型与注解一致时返回原输入，不复制或规范化任何业务值。

        异常:
            ValueError: 任一已提供字段依赖 Pydantic 的整数、浮点、布尔或字面量强制转换时抛出。

        安全:
            错误只包含字段路径，不回显原值，避免认证引用、用户文本或诊断内容进入异常。
        """

        if not isinstance(value, Mapping):
            return value
        for field_name, field_info in cls.model_fields.items():
            if field_name in value:
                _require_exact_wire_primitives(
                    value[field_name],
                    field_info.annotation,
                    field_name,
                )
        return value


def _require_exact_wire_primitives(value: object, annotation: object, field_path: str) -> None:
    """递归拒绝容器内外与类型注解不一致的可强制转换基础值。

    参数:
        value（object）表示当前字段或容器成员的未解析输入。
        annotation（object）表示 Pydantic 字段保留的运行时类型注解。
        field_path（str）表示不含字段值的稳定错误定位路径。

    返回:
        None: 注解不属于基础 wire 类型，或输入使用其声明的精确 JSON 类型时返回。

    异常:
        ValueError: 基础类型、固定字面量类型或其列表/字典成员依赖宽松转换时抛出。

    说明:
        RFC 3339 时间和字符串枚举仍由各自专用校验器解析；本函数只收紧 JSON Schema 已能无歧义
        表达的 string/integer/number/boolean/null 类型。``number`` 按 JSON Schema 语义接受整数。
    """

    if type(value) is annotation or annotation is object or annotation is Any:
        return
    annotation = _unwrap_wire_annotation(annotation)
    origin = get_origin(annotation)
    if origin in (UnionType, Union):
        branches = tuple(branch for branch in get_args(annotation) if branch is not type(None))
        if value is None and len(branches) != len(get_args(annotation)):
            return
        if len(branches) == 1:
            _require_exact_wire_primitives(value, branches[0], field_path)
            return
    if origin is list:
        if isinstance(value, list):
            item_annotation = get_args(annotation)[0]
            for index, item in enumerate(value):
                _require_exact_wire_primitives(item, item_annotation, f"{field_path}[{index}]")
        return
    if origin is tuple:
        if isinstance(value, list | tuple):
            item_annotations = get_args(annotation)
            if len(item_annotations) == 2 and item_annotations[1] is Ellipsis:
                for index, item in enumerate(value):
                    _require_exact_wire_primitives(item, item_annotations[0], f"{field_path}[{index}]")
            elif len(item_annotations) == len(value):
                for index, (item, item_annotation) in enumerate(zip(value, item_annotations, strict=True)):
                    _require_exact_wire_primitives(item, item_annotation, f"{field_path}[{index}]")
        return
    if origin is dict:
        if isinstance(value, Mapping):
            key_annotation, item_annotation = get_args(annotation)
            for key, item in value.items():
                _require_exact_wire_primitives(key, key_annotation, f"{field_path}.<key>")
                _require_exact_wire_primitives(item, item_annotation, f"{field_path}[value]")
        return
    allowed_types = _exact_wire_primitive_types(annotation)
    if allowed_types is not None and type(value) not in allowed_types:
        raise ValueError(f"{field_path} 必须使用 JSON Schema 声明的原始基础类型")


def _unwrap_wire_annotation(annotation: object) -> object:
    """展开命名类型别名及 ``Annotated``，使容器成员执行同一原始 JSON 类型检查。

    参数:
        annotation（object）表示可能带 Pydantic 约束元数据的字段注解。

    返回:
        object: 最外层不是类型别名或 ``Annotated`` 的注解。
    """

    current = annotation
    while True:
        if isinstance(current, TypeAliasType):
            current = current.__value__
        elif get_origin(current) is Annotated:
            current = get_args(current)[0]
        else:
            return current


def _exact_wire_primitive_types(annotation: object) -> frozenset[type[object]] | None:
    """提取已展开注解的纯基础类型联合，避免重复展开当前层并反复分配固定集合。

    参数:
        annotation（object）表示已经移除最外层类型别名及 ``Annotated`` 的字段注解。

    返回:
        frozenset[type[object]] | None: 基础类型或其纯联合返回允许类型；包含模型、枚举、时间等需
        专用解析的注解返回 ``None``。JSON ``number`` 对应的 ``float`` 同时允许 Python ``int``。
    """

    if annotation is bool:
        return _WIRE_BOOL_TYPES
    if annotation is int:
        return _WIRE_INT_TYPES
    if annotation is float:
        return _WIRE_NUMBER_TYPES
    if annotation is str:
        return _WIRE_STRING_TYPES
    if annotation is type(None):
        return _WIRE_NULL_TYPES
    origin = get_origin(annotation)
    if origin is Literal:
        literal_types: set[type[object]] = set()
        for item in get_args(annotation):
            literal_types.add(type(item))
            if isinstance(item, Enum):
                enum_value_type = type(item.value)
                if enum_value_type not in {bool, int, float, str, type(None)}:
                    return None
                literal_types.add(enum_value_type)
        return frozenset(literal_types)
    if origin not in (UnionType, Union):
        return None
    collected: set[type[object]] = set()
    for branch in get_args(annotation):
        branch_types = _exact_wire_primitive_types(_unwrap_wire_annotation(branch))
        if branch_types is None:
            return None
        collected.update(branch_types)
    return frozenset(collected)


def _validate_wire_datetime_input(value: object) -> object:
    """在 Pydantic 宽松时间解析前拒绝数字和越界字符串。

    参数:
        value（object）表示外部 JSON 值或应用内部已构造的 ``datetime``。

    返回:
        object: 内部 datetime 原样保留；20～40 字符的 RFC 3339 候选字符串交给 Pydantic 解析。

    异常:
        ValueError: 外部值不是字符串、字符串长度越界时抛出，避免 Unix 时间戳被隐式接受。
    """

    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not 20 <= len(value) <= 40:
        raise ValueError("wire datetime 必须是 20～40 字符的 date-time 字符串")
    return value


def _validate_wire_datetime_timezone(value: datetime) -> datetime:
    """要求 wire date-time 带可计算的时区偏移。

    参数:
        value（datetime）表示已经完成字符串解析的时间值。

    返回:
        datetime: 保持原时区与精度的合法时间值。

    异常:
        ValueError: 时间没有时区或无法计算 UTC 偏移时抛出。
    """

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("wire datetime 必须包含时区")
    return value


def _validate_wire_reference(value: str, info: ValidationInfo) -> str:
    """引用类型统一执行公开安全语义；可选值和集合成员由各自注解展开。"""
    return validate_safe_reference_text(value, info.field_name or "reference")


JsonValuePath = Annotated[list[str | Annotated[int, Field(ge=0)]], BeforeValidator(validate_json_path)]


SafeReferenceText = Annotated[str, Field(min_length=1), AfterValidator(_validate_wire_reference)]


type WireDateTime = Annotated[
    datetime,
    BeforeValidator(_validate_wire_datetime_input),
    AfterValidator(_validate_wire_datetime_timezone),
    WithJsonSchema({"type": "string", "minLength": 20, "maxLength": 40, "format": "date-time"}),
]
type WireSafeRef = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=WIRE_SAFE_REFERENCE_MAX_LENGTH,
        pattern=WIRE_SAFE_REFERENCE_PATTERN_TEXT,
    ),
    AfterValidator(_validate_wire_reference),
]
type WireIdempotencyRef = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=WIRE_IDEMPOTENCY_REFERENCE_MAX_LENGTH,
        pattern=WIRE_SAFE_REFERENCE_PATTERN_TEXT,
    ),
    AfterValidator(_validate_wire_reference),
]


def now_utc() -> datetime:
    """生成带 UTC 时区的当前时间。

    返回:
        datetime: 带 `UTC` 时区信息的当前时间，用于响应体、健康检查和审计摘要。
    """

    return datetime.now(UTC)


def validate_safe_reference_text(value: str, field_name: str) -> str:
    """按中央 SafeRef 安全语义与应用公开环境策略校验引用。

    参数:
        value（str）表示需要写入契约对象的引用文本。
        field_name（str）表示当前字段名，用于形成明确的校验错误。

    返回:
        str: 未改写且通过凭据形态、环境引用和日志敏感形态检查的安全引用文本。

    异常:
        ValueError: 当 `value` 为空，或包含空白、URL、IP、host:port、系统路径、代码路径、
            配置路径、连接串、Bearer、Basic、token、password、cookie、api key 或 JWT 形态时抛出。
    """

    normalized = _validate_contract_safe_reference_text(value, field_name)
    if contains_sensitive_log_text(normalized):
        raise ValueError(f"{field_name} 不得包含 URL、IP、host:port、系统路径、代码路径、配置路径、连接串或凭据形态")
    return normalized


def validate_wire_safe_reference_text(value: str, field_name: str) -> str:
    """按冻结 SafeRef 的 ASCII、长度与安全语义校验引用。

    参数:
        value（str）表示外部 wire 或动态 JSON object 中的引用值。
        field_name（str）表示脱敏字段定位。

    返回:
        str: 同时满足 1～256 字符、ASCII pattern 与环境安全检查的原值。

    异常:
        ValueError: 长度、字符闭集或环境安全检查失败时抛出。
    """

    if not is_wire_safe_reference(value):
        raise ValueError(f"{field_name} 不符合 SafeRef 契约")
    return validate_safe_reference_text(value, field_name)


def validate_public_text_no_environment_ref(value: str, field_name: str) -> str:
    """校验公开文本不包含真实环境、系统路径或代码路径形态。

    参数:
        value（str）表示需要对外展示的普通文本，允许包含自然语言空白和普通斜杠表达。
        field_name（str）表示当前字段名，用于形成明确的校验错误。

    返回:
        str: 原始公开文本；函数只做安全校验，不裁剪正文内部空白。

    异常:
        ValueError: 当文本为空，或包含 URL、IP、host:port、系统路径、代码路径、配置路径、
            连接串形态时抛出。
    """

    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} 不能为空")
    if _contains_public_environment_ref(_normalize_for_safety_detection(normalized)):
        raise ValueError(f"{field_name} 不得包含 URL、IP、host:port、系统路径、代码路径、配置路径或连接串")
    return value


def contains_sensitive_log_text(value: str) -> bool:
    """判断文本是否包含不得进入日志的敏感形态。

    参数:
        value（str）表示准备写入运行日志、观测事件或前端诊断日志的文本。

    返回:
        bool: 规范化后命中 URL、IP、连接串、系统路径、Bearer、Basic、token、password、cookie、api key
        或 JWT 形态时返回 `True`；未命中时返回 `False`。
    """

    normalized = _normalize_for_safety_detection(value)
    # 环境检测再次规范化，处理零宽字符删除后形成的组合序列。
    return (
        _contains_contract_sensitive_text(normalized)
        or _contains_public_environment_ref(_normalize_for_safety_detection(normalized))
        or any(pattern.search(normalized) for pattern in _SENSITIVE_LOG_TEXT_PATTERNS)
    )


def canonicalize_safety_text_fragment(value: str) -> str:
    """把安全治理文本规范化为片段匹配形态。

    参数:
        value（str）表示需要做片段命中的字段名或公开文本。

    返回:
        str: 经 Unicode 归一化、零宽字符删除、非字母数字分隔符移除并转小写后的文本。
    """

    return _canonicalize_normalized_safety_text_fragment(
        _normalize_for_safety_detection(value)
    )


def _canonicalize_normalized_safety_text_fragment(value: str) -> str:
    """移除已经完成 Unicode 安全归一化的文本分隔符并统一大小写。

    参数:
        value（str）表示已经完成 Unicode 与零宽字符安全归一化的文本。

    返回:
        str: 仅保留字母数字并转为小写的匹配片段。
    """

    return "".join(char.lower() for char in value if char.isalnum())


def classify_error_detail_key(value: str) -> Literal["internal", "sensitive"] | None:
    """分类不得进入公开错误字段路径或详情的内部、敏感键。

    参数:
        value（str）表示公开错误详情或字段路径中的候选键。

    返回:
        Literal['internal', 'sensitive'] | None: 完整键或点号、数组路径片段命中内部键时返回
        ``internal``，命中敏感片段返回 ``sensitive``，可公开键返回 ``None``。
    """

    normalized = _normalize_for_safety_detection(value)
    canonical_key = _canonicalize_normalized_safety_text_fragment(normalized)
    canonical_path_parts = (
        _canonicalize_normalized_safety_text_fragment(part)
        for part in _ERROR_DETAIL_PATH_SEPARATOR_PATTERN.split(normalized)
    )
    if canonical_key in _INTERNAL_ERROR_DETAIL_KEYS or any(
        part in _INTERNAL_ERROR_DETAIL_KEYS for part in canonical_path_parts
    ):
        return "internal"
    if any(fragment in canonical_key for fragment in _SENSITIVE_ERROR_DETAIL_KEY_FRAGMENTS):
        return "sensitive"
    return None


def validate_public_error_detail_key(value: str) -> str:
    """校验公开错误详情键或字段路径的形态与安全语义。

    参数:
        value（str）表示准备进入错误响应体的固定详情键或 Pydantic 字段路径。

    返回:
        str: 未裁剪、未改写且可安全公开的原键。

    异常:
        ValueError: 键为空、含首尾空白、超出字段路径字符闭集，或命中内部、敏感及环境引用时抛出。
    """

    if not value or value.strip() != value or _PUBLIC_ERROR_DETAIL_KEY_PATTERN.fullmatch(value) is None:
        raise ValueError("details 字段名不符合冻结契约")
    rejection = classify_error_detail_key(value)
    if rejection == "internal":
        raise ValueError(f"details 不得包含内部字段 {value}")
    if rejection == "sensitive":
        raise ValueError(f"details 不得包含敏感字段 {value}")
    return validate_public_text_no_environment_ref(value, "details.key")
