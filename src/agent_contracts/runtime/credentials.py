"""定义 AI access token 形态、中立敏感凭证值及认证请求头名称边界。

本模块不读取环境或文件，也不理解 Bearer、API key、SDK token 等认证协议。组合根从受控 Secret 文件
构造凭证；模型提供方注册表裁决凭证是否必需、可选或禁用，只有所选
具体实现可以把值映射为自身认证字段。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Final

UPSTREAM_CREDENTIAL_MAX_BYTES: Final[int] = 8 * 1024
_HEADER_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}")
_FORBIDDEN_HEADER_NAMES: Final[frozenset[str]] = frozenset(
    {
        "accept",
        "accept-encoding",
        "cf-connecting-ip",
        "connection",
        "content-encoding",
        "content-length",
        "content-type",
        "cookie",
        "expect",
        "forwarded",
        "host",
        "location",
        "origin",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "true-client-ip",
        "upgrade",
        "user-agent",
        "via",
        "x-client-ip",
        "x-real-ip",
    }
)


def validate_sensitive_header_name(value: object) -> str:
    """校验认证头名并返回大小写规范名；路由、正文定界和代理字段由传输层独占。"""
    if not isinstance(value, str) or not _HEADER_NAME_PATTERN.fullmatch(value):
        raise ValueError("provider 敏感请求头名称非法")
    normalized = value.casefold()
    if (
        normalized in _FORBIDDEN_HEADER_NAMES
        or normalized.startswith("proxy-")
        or normalized.startswith("sec-")
        or normalized.startswith("x-forwarded-")
    ):
        raise ValueError("provider 敏感请求头不得覆盖安全客户端固定边界")
    return normalized


@dataclass(frozen=True, slots=True)
class SensitiveCredential:
    """组合根读取、但不解释认证协议的中立凭证。

    字段:
        value（str）表示私密文件中的单个 UTF-8 凭证；字段不会进入 ``repr``。

    安全不变量:
        凭证不能为空、不能含控制字符或首尾空白，UTF-8 编码后不得超过 8 KiB。只有具体实现可以调用
        :meth:`reveal`；对象不进入配置诊断、readiness、公开 DTO 或日志。
    """

    value: str = field(repr=False)

    def __post_init__(self) -> None:
        """校验敏感值的有界文本结构。

        异常:
            ValueError: 值不是无首尾空白的非空文本、含控制字符或 UTF-8 字节数超过 8 KiB 时抛出。
        """

        if not isinstance(self.value, str) or not self.value or self.value != self.value.strip():
            raise ValueError("上游凭证必须是无首尾空白的非空文本")
        if any(ord(character) < 0x20 or ord(character) == 0x7F for character in self.value):
            raise ValueError("上游凭证不得包含控制字符")
        if len(self.value.encode("utf-8")) > UPSTREAM_CREDENTIAL_MAX_BYTES:
            raise ValueError("上游凭证超过安全大小上限")

    def reveal(self) -> str:
        """仅向具体 provider 或 adapter 实现返回原始凭证。

        返回:
            str: 经过结构校验的原始敏感值。
        """

        return self.value


__all__ = [
    "SensitiveCredential",
    "UPSTREAM_CREDENTIAL_MAX_BYTES",
    "validate_sensitive_header_name",
]
