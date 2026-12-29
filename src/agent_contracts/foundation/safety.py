"""校验未信任字段名、引用和公开合同文本。

本模块只使用 Python 标准库，集中识别安全引用、公开环境位置、凭据泄露形态和完整对象身份。中立
DTO 与宿主控制面可以依赖这些纯函数守住自身边界；函数不读取环境、不记录原文，也不依赖
Pydantic、HTTP 或应用 Schema。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final

_REFERENCE_WHITESPACE_PATTERN: Final[re.Pattern[str]] = re.compile(r"\s")
_UNSAFE_REFERENCE_PATTERN_SPEC: Final[tuple[str, bool]] = (
    r"://|\b\d{1,3}(?:\.\d{1,3}){3}\b|[a-z]:[\\/]|\\\\|[\\/]|"
    r"\b(?:postgresql|mysql|redis|mongodb)://",
    True,
)
_SAFETY_DETECTION_TRANSLATION: Final[dict[int, str]] = str.maketrans(
    {"：": ":", "／": "/", "＼": "\\", "．": ".", "。": "."}
)
_ZERO_WIDTH_DELETE_TRANSLATION: Final[dict[int, None]] = {
    ord(character): None for character in "\u200b\u200c\u200d\ufeff"
}
_SENSITIVE_TEXT_PATTERN_SPECS: Final[tuple[tuple[str, bool], ...]] = (
    (
        r"\b(?:authorization|api\s*[_-]?\s*key|access\s*[_-]?\s*token|refresh\s*[_-]?\s*token|"
        r"token|secret|password|passwd|pwd|cookie|credential|jwt)\s*[:=]\s*"
        r"(?:(?:Bearer|Basic)\s+)?\S+",
        True,
    ),
    (r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}(?![A-Za-z0-9._~+/=-])", True),
    (r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])", False),
    (r"\bsk-[A-Za-z0-9]{20,}\b", True),
    (r"(?<![A-Za-z0-9_-])aiat_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])", False),
    (
        r"(?<![A-Za-z0-9_-])(?:j2ai|ai2business)_[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-])",
        True,
    ),
    (
        r"(?:密码|口令|密钥|访问令牌|刷新令牌)\s*[是为:：=]\s*[A-Za-z0-9._~+/=-]{8,}",
        True,
    ),
)
_UNSAFE_REFERENCE_PATTERN: Final[re.Pattern[str]] = re.compile(
    _UNSAFE_REFERENCE_PATTERN_SPEC[0],
    re.IGNORECASE if _UNSAFE_REFERENCE_PATTERN_SPEC[1] else re.NOFLAG,
)
_SENSITIVE_TEXT_PATTERNS: Final[tuple[re.Pattern[str], ...]] = tuple(
    re.compile(expression, re.IGNORECASE if ignore_case else re.NOFLAG)
    for expression, ignore_case in _SENSITIVE_TEXT_PATTERN_SPECS
)

_IPV4_OCTET: Final[str] = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_PUBLIC_ENVIRONMENT_REF_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\b[a-z][a-z0-9+.-]*://", re.IGNORECASE),
    re.compile(rf"\b{_IPV4_OCTET}(?:\.{_IPV4_OCTET}){{3}}(?::\d{{1,5}})?\b"),
    re.compile(r"\[(?:[0-9a-f]{0,4}:){2,}[0-9a-f]{0,4}](?::\d{1,5})?", re.IGNORECASE),
    re.compile(r"(?<!\w)::1(?!\w)"),
    re.compile(
        r"(?<![\w.])(?:localhost|api|web|[a-z][a-z0-9-]{3,}):(?:80|443|[1-9]\d{3,4})(?!\w)",
        re.IGNORECASE,
    ),
    re.compile(r"(?<![\w.])[a-z][a-z0-9-]*(?:\.[a-z][a-z0-9-]*)+:\d{2,5}\b", re.IGNORECASE),
    re.compile(
        r"(?<![\w.])(?:www\.|[a-z][a-z0-9-]*\.(?:local|internal|lan|corp|intra)\b)"
        r"[a-z0-9.-]*(?:/[^\s，。；;、]*)+",
        re.IGNORECASE,
    ),
    re.compile(r"(?<![\w.])[a-z][a-z0-9-]*\.(?:local|internal|lan|corp|intra)\b", re.IGNORECASE),
    re.compile(r"\b[a-z]:[\\/][^\s，。；;、]*", re.IGNORECASE),
    re.compile(r"\\\\[^\s\\/:*?\"<>|]+\\[^\s\\/:*?\"<>|]+"),
    re.compile(
        r"(?<![\w/])/(?:app|applications|bin|boot|data|dev|downloads?|etc|home|lib|lib64|logs?|"
        r"media|mnt|opt|private|proc|root|run|sbin|secrets?|srv|sys|tmp|users?|usr|var|volumes|workspace)"
        r"(?:/[^\s，。；;、]*)*",
        re.IGNORECASE,
    ),
    re.compile(r"(?<!\w)(?:\./|\.\./)[^\s，。；;、]+"),
    re.compile(r"(?<!\w)[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*/\.env(?:\.[A-Za-z0-9_.-]+)?(?!\w)"),
    re.compile(
        r"(?<!\w)[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\."
        r"[a-z][a-z0-9]{0,15}(?!\w)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<!\w)[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*/(?:Dockerfile|Caddyfile|Makefile|Procfile)(?!\w)",
        re.IGNORECASE,
    ),
)
_FULL_OBJECT_ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])"
)
_INTERNAL_DISCLOSURE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"<\s*/?\s*think\s*>", re.IGNORECASE),
    re.compile(
        r"\b(?:system|developer|assistant|user)\s+prompt\s*(?:如下|[:：=]|是\s*[:：=]|为\s*[:：=])",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:raw|original|internal|hidden)\s+prompt\s*(?:如下|[:：=]|是|为)", re.IGNORECASE),
    re.compile(r"\b(?:prompt|thinking)\b\s*(?:content|内容)?\s*(?:如下|[:：=]|是\s*[:：=]|为\s*[:：=])", re.IGNORECASE),
    re.compile(
        r"(?:系统|开发者|内部|隐藏|原始)\s*(?:提示词|提示|prompt)\s*(?:如下|[:：=]|是\s*[:：=]|为\s*[:：=])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:思考过程|推理过程|内部推理|隐藏推理|chain[- ]?of[- ]?thought)\s*"
        r"(?:如下|[:：=]|是\s*[:：=]|为\s*[:：=])",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:adapter|适配器)\s*(?:raw|internal|原始|内部)?\s*"
        r"(?:request|response|payload|请求|响应|参数)\s*(?:如下|[:：=]|是\s*[:：=]|为\s*[:：=])",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:raw|original|internal|hidden)\s+"
        r"(?:request|response|payload|body)\s*(?:如下|[:：=]|是\s*[:：=]|为\s*[:：=])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:原始|内部|隐藏)\s*(?:请求|响应|载荷|正文)\s*"
        r"(?:如下|[:：=]|是\s*[:：=]|为\s*[:：=])",
        re.IGNORECASE,
    ),
    re.compile(r"(?:内部参数|内部字段|内部变量|运行参数)\s*(?:如下|[:：=]|是\s*[:：=]|为\s*[:：=])", re.IGNORECASE),
    re.compile(r"(?:模型名|模型名称|model\s*name)\s*(?:如下|:|：|is|=)", re.IGNORECASE),
    re.compile(r"(?:模型名|模型名称)\s*[是为]\s*[A-Za-z0-9_.:/+-]{3,}", re.IGNORECASE),
)


def validate_safe_reference_text(value: object, field_name: object) -> str:
    """校验跨层引用不含空白、环境位置、路径、连接串或凭据形态。

    参数:
        value（object）表示待验证的跨层引用值。
        field_name（object）表示错误消息使用的安全字段定位。

    返回:
        str: 已验证且保持原始字符身份的非空引用。
    """

    checked_field_name = _validated_field_name(
        field_name,
        "安全文本字段定位必须是无首尾空白的非空文本",
    )
    if not isinstance(value, str):
        raise ValueError(f"{checked_field_name} 必须是字符串")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{checked_field_name} 不能为空")
    if normalized != value or _contains_reference_whitespace(normalized):
        raise ValueError(f"{checked_field_name} 不得包含空白")
    detection_text = normalize_for_safety_detection(normalized)
    if _UNSAFE_REFERENCE_PATTERN.search(detection_text) or contains_sensitive_text(detection_text):
        raise ValueError(f"{checked_field_name} 不得包含环境引用、路径、连接串或凭据形态")
    return normalized


def _contains_reference_whitespace(value: str) -> bool:
    """原生文本使用 Unicode 空白正则，字符串子类通过自身迭代逐字符检查。"""
    if type(value) is str:
        return _REFERENCE_WHITESPACE_PATTERN.search(value) is not None
    return any(character.isspace() for character in value)


def normalize_for_safety_detection(value: str) -> str:
    """生成去零宽字符并收敛常见全角分隔符的安全检测文本。

    参数:
        value（str）表示进入安全规则前的原始文本。

    返回:
        str: 采用 NFKC、分隔符映射和零宽字符规则的检测文本。
    """

    # 原生 ASCII 不受 NFKC、分隔符映射和零宽字符删除影响，直接返回。
    # 字符串子类执行规范化，不使用其自定义字符判定方法。
    if type(value) is str and str.isascii(value):
        return value
    normalized = unicodedata.normalize("NFKC", value).translate(_SAFETY_DETECTION_TRANSLATION)
    return normalized.translate(_ZERO_WIDTH_DELETE_TRANSLATION)


def contains_sensitive_text(value: str) -> bool:
    """判断已规范化文本是否命中登记的凭据形态。

    参数:
        value（str）表示已经完成安全规范化的待检测文本。

    返回:
        bool: 命中任一凭据形态时返回 ``True``。
    """

    return any(pattern.search(value) for pattern in _SENSITIVE_TEXT_PATTERNS)


def contains_public_environment_ref(value: str) -> bool:
    """判断已规范化文本是否包含可识别的真实环境引用。

    参数:
        value（str）表示已经完成安全规范化的待检测文本。

    返回:
        bool: 命中 URL、IP、host:port、系统路径、代码路径、配置路径或连接串形态时返回 `True`。
    """

    # URL、IP、端口、路径和连接串必然含有下列至少一个结构字符。原生字符串先做 C 层
    # 子串扫描；字符串子类直接检查正则，避免自定义包含运算隐藏实际文本。
    if type(value) is str and not any(marker in value for marker in (":", "/", "\\", ".")):
        return False
    return any(pattern.search(value) for pattern in _PUBLIC_ENVIRONMENT_REF_PATTERNS)


def is_full_object_id(value: object) -> bool:
    """判断值是否为不得直接展示的完整 64 位十六进制对象标识。

    参数:
        value（object）表示日志或诊断投影中的候选引用。

    返回:
        bool: 值恰好由 64 个十六进制字符构成时返回 ``True``。
    """

    return (
        isinstance(value, str)
        and _FULL_OBJECT_ID_PATTERN.fullmatch(value) is not None
    )


def validate_public_contract_text(value: object, field_name: object) -> str:
    """校验中立 DTO 中准备公开展示的业务文本。

    参数:
        value（object）表示 provider 解码后准备进入公开结果的未信任业务字段或提示文本。
        field_name（object）表示未信任字段名；校验后用于形成不回显原文的错误说明。

    返回:
        str: 未改写、且不含内部片段、环境位置或凭据形态的原文本。

    异常:
        ValueError: 文本类型错误、为空，或命中内部信息、环境位置和凭据泄露形态时抛出。
    """

    checked_field_name = _validated_field_name(
        field_name,
        "公开文本字段定位必须是无首尾空白的非空文本",
    )
    if not isinstance(value, str):
        raise ValueError(f"{checked_field_name} 必须是字符串")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{checked_field_name} 不能为空")
    detection_text = normalize_for_safety_detection(normalized)
    if contains_sensitive_text(detection_text) or any(
        pattern.search(detection_text) for pattern in _INTERNAL_DISCLOSURE_PATTERNS
    ):
        raise ValueError(f"{checked_field_name} 不得包含内部运行信息或凭据值形态")
    if contains_public_environment_ref(detection_text):
        raise ValueError(f"{checked_field_name} 不得包含 URL、IP、host、系统路径、代码路径或连接串")
    return value


def _validated_field_name(field_name: object, error_message: str) -> str:
    """把未信任的错误定位收窄为稳定非空文本。

    参数:
        field_name（object）表示等待验证的异常字段定位。
        error_message（str）表示字段定位非法时对外暴露的固定错误消息。

    返回:
        str: 已验证为无首尾空白非空文本的字段定位。
    """

    match field_name:
        case str(checked_field_name):
            pass
        case _:
            raise ValueError(error_message)
    if not checked_field_name or checked_field_name != checked_field_name.strip():
        raise ValueError(error_message)
    return checked_field_name
