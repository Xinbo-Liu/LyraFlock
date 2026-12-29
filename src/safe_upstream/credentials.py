"""安全出站边界使用的受控敏感请求头。

本模块不读取环境或文件，也不理解 Bearer、API Key 等具体认证协议。具体 provider adapter 把中立凭证
映射为本模块校验的请求头；通用 HTTP 客户端只消费不可变的 ``SensitiveRequestHeaders``，避免认证配置
演变成可覆盖 Host、媒体类型或代理边界的任意 header 字典。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

from agent_contracts.runtime.credentials import validate_sensitive_header_name

_MAX_SENSITIVE_HEADER_COUNT: Final[int] = 8
_MAX_SENSITIVE_HEADER_BYTES: Final[int] = 8 * 1024


@dataclass(frozen=True, slots=True, init=False)
class SensitiveRequestHeaders:
    """provider adapter 交付的不可变敏感请求头，保留原名称，值不进入 repr。

    只补充认证材料或经调用合同验证的关联头；Host、媒体类型、长度、Accept、编码、Cookie、
    代理/转发和逐跳头由安全客户端独占。
    """

    _items: tuple[tuple[str, str], ...] = field(repr=False)

    def __init__(self, headers: object, *, max_total_bytes: int = _MAX_SENSITIVE_HEADER_BYTES) -> None:
        """校验并冻结 adapter 提供的 Mapping；不读取环境或凭据文件。

        非映射、非法名称或值、重复头、越权覆盖、数量或总字节超限均抛出 ValueError。
        """

        if not isinstance(headers, Mapping):
            raise ValueError("provider 敏感请求头必须是映射")
        if type(max_total_bytes) is not int or not 0 < max_total_bytes <= 32 * 1024:
            raise ValueError("provider 敏感请求头预算非法")
        if len(headers) > _MAX_SENSITIVE_HEADER_COUNT:
            raise ValueError("provider 敏感请求头数量超过安全上限")
        normalized_names: set[str] = set()
        frozen_items: list[tuple[str, str]] = []
        total_bytes = 0
        for raw_name, raw_value in headers.items():
            normalized_name = validate_sensitive_header_name(raw_name)
            if not isinstance(raw_value, str) or not raw_value:
                raise ValueError("provider 敏感请求头值必须是非空文本")
            if normalized_name in normalized_names:
                raise ValueError("provider 敏感请求头名称重复")
            if any(
                (ord(character) < 0x20 and character != "\t") or ord(character) == 0x7F
                for character in raw_value
            ):
                raise ValueError("provider 敏感请求头值不得包含控制字符")
            value_bytes = len(raw_value.encode("utf-8"))
            if value_bytes > _MAX_SENSITIVE_HEADER_BYTES:
                raise ValueError("provider 单个敏感请求头超过安全上限")
            total_bytes += len(raw_name.encode("ascii")) + value_bytes
            if total_bytes > max_total_bytes:
                raise ValueError("provider 敏感请求头总大小超过安全上限")
            normalized_names.add(normalized_name)
            frozen_items.append((raw_name, raw_value))
        object.__setattr__(self, "_items", tuple(frozen_items))

    def items(self) -> tuple[tuple[str, str], ...]:
        """返回已验证、无重复且不可变的 header 名称和值，供安全客户端合并。"""

        return self._items
