"""工作台 HTTP 查询、路由引用校验和公开请求错误。

请求校验只产生脱敏合同错误，工作台按认证与响应机制映射错误字段。
"""

import re
from typing import Final

from fastapi import Request

from agent_contracts.foundation.safety import normalize_for_safety_detection
from app.application.error_registry import error_spec
from app.schemas.common import (
    canonicalize_safety_text_fragment,
    validate_safe_reference_text,
)
from app.schemas.response import ErrorCode


class ApiRequestError(Exception):
    """HTTP 请求合同错误。

    属性:
        code（ErrorCode）表示统一错误码。
        status_code（int）表示由错误注册表冻结的 HTTP 状态码。
        message（str）表示由错误注册表冻结的公开错误摘要。
        details（dict[str, str] | None）表示可公开字段级详情。
        headers（dict[str, str] | None）表示可公开的附加 HTTP 响应头。
    """

    def __init__(
        self,
        code: ErrorCode,
        details: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        """初始化 API 请求错误。

        参数:
            code（ErrorCode）表示统一错误码。
            details（dict[str, str] | None）表示字段级脱敏错误详情。
            headers（dict[str, str] | None）表示该错误需要附加的公开 HTTP 响应头。
        """

        spec = error_spec(code)
        super().__init__(spec.public_message)
        self.code = code
        self.status_code = spec.http_status
        self.message = spec.public_message
        self.details = details
        self.headers = headers


_FORBIDDEN_AUTH_QUERY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "acl",
        "auth",
        "authorization",
        "department",
        "identity",
        "organization",
        "permission",
        "permissions",
        "principal",
        "scope",
        "scopes",
        "user",
    }
)
_FORBIDDEN_AUTH_QUERY_KEY_FRAGMENTS: Final[tuple[str, ...]] = (
    "apikey",
    "passwd",
    "password",
    "pwd",
    "secret",
    "token",
)


def validate_query_contract(request: Request, allowed_keys: frozenset[str], error_code: ErrorCode) -> None:
    """按单值查询合同拒绝权限字段、未知键和同名覆盖。

    参数:
        request（Request）表示当前 HTTP 请求对象。
        allowed_keys（frozenset[str]）表示当前入口允许出现的查询参数名。
        error_code（ErrorCode）表示未知或重复查询参数应返回的业务错误码。

    返回:
        None: 查询参数全部唯一、在契约内且不包含伪造权限字段时正常返回。

    异常:
        ApiRequestError: 查询串包含重复参数、未声明参数、伪造权限字段或 Secret 形态字段时抛出。
    """

    if any(_is_forbidden_query_key(key) for key in request.query_params):
        raise ApiRequestError(ErrorCode.SCOPE_DENIED)
    if any(key not in allowed_keys for key in request.query_params):
        raise ApiRequestError(
            error_code,
            details={"fields": "unexpected_query_params"},
        )
    if len(request.query_params.multi_items()) != len(request.query_params):
        raise ApiRequestError(error_code, details={"fields": "duplicate_query_params"})


def validate_route_ref(value: str, field_name: str, code: ErrorCode) -> None:
    """校验路由和查询引用字段。

    参数:
        value（str）表示来自 path 或 query 的引用值。
        field_name（str）表示字段名，用于返回脱敏错误详情。
        code（ErrorCode）表示当前入口应使用的错误码。

    返回:
        None: 引用值通过校验时正常返回。

    异常:
        ApiRequestError: 引用为空、含空白、URL、IP、路径或连接串形态时抛出。
    """

    try:
        validate_safe_reference_text(value, field_name)
    except ValueError as exc:
        raise ApiRequestError(code, details={field_name: "unsafe_reference"}) from exc


def _is_forbidden_query_key(key: str) -> bool:
    """判断查询参数名是否属于伪造权限或敏感字段。

    参数:
        key（str）表示原始查询参数名。

    返回:
        bool: 规范化后命中权限字段或敏感片段时返回 `True`。
    """

    canonical_key = canonicalize_safety_text_fragment(key)
    query_tokens = _query_key_tokens(normalize_for_safety_detection(key))
    return (
        canonical_key in _FORBIDDEN_AUTH_QUERY_KEYS
        or any(token in _FORBIDDEN_AUTH_QUERY_KEYS for token in query_tokens)
        or any(fragment in canonical_key for fragment in _FORBIDDEN_AUTH_QUERY_KEY_FRAGMENTS)
    )


def _query_key_tokens(key: str) -> list[str]:
    """按分隔符和驼峰边界拆分查询参数名。

    参数:
        key（str）表示原始查询参数名。

    返回:
        list[str]: 小写 token 列表，用于识别 `user_id`、`departmentId`、`raw_acl` 等权限字段变体。
    """

    with_camel_boundaries = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", key)
    with_initialism_boundaries = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", with_camel_boundaries)
    return [token.lower() for token in re.findall(r"[A-Za-z0-9]+", with_initialism_boundaries)]
