"""读取有界上游响应，核验媒体类型并解码严格 JSON 对象。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from agent_contracts.foundation.strict_json import loads_strict_json

_UTF8_CHARSETS = frozenset(("utf-8", "utf8", '"utf-8"', '"utf8"'))


class _ResponseBodyTooLargeError(ValueError):
    """响应体超过读取上限，不保留或复制部分正文。"""


class _StrictJsonRootNotObjectError(ValueError):
    """严格 JSON 解码成功但根节点不是 object。"""


def is_json_content_type(raw_value: str) -> bool:
    """接受 application/json 及 application/*+json，允许扩展参数和一个可选的 UTF-8 字符集。"""
    media, *parameters = raw_value.split(";")
    media = media.strip()
    if not media.isascii():
        return False
    media = media.lower()
    if media != "application/json" and not (media.startswith("application/") and media.endswith("+json")):
        return False
    has_charset = False
    for parameter in parameters:
        name, equals, value = parameter.partition("=")
        name = name.strip()
        if not equals or not name or not name.isascii():
            return False
        if name.lower() == "charset":
            if has_charset or value.strip().lower() not in _UTF8_CHARSETS:
                return False
            has_charset = True
    return True


def is_stream_content_type(raw_value: str, *media_types: str) -> bool:
    """匹配流格式及可选的单个 UTF-8 字符集，字符集名称可加双引号。"""
    media, separator, parameter = raw_value.partition(";")
    if not raw_value.isascii() or media.strip().lower() not in media_types:
        return False
    if not separator:
        return True
    name, _, value = parameter.partition("=")
    return name.strip().lower() == "charset" and value.strip().lower() in _UTF8_CHARSETS


def decode_strict_json_object(text: object) -> dict[str, Any]:
    """解码严格 JSON 对象，保留字段顺序。重复键、非有限数及非法 JSON 抛出 ValueError。

    根节点不是对象时抛出独立异常，供传输入口报告原因。
    """
    parsed = loads_strict_json(text)
    if not isinstance(parsed, dict):
        raise _StrictJsonRootNotObjectError("JSON 根节点必须是 object")
    return parsed


async def _read_limited_body(source: AsyncIterator[bytes], max_bytes: int) -> bytes:
    """按解压后字节累计读取并返回完整正文，超限立即停止。

    超限抛出 _ResponseBodyTooLargeError；其他迭代异常原样传播。
    """

    chunks: list[bytes] = []
    total = 0
    async for chunk in source:
        total += len(chunk)
        if total > max_bytes:
            raise _ResponseBodyTooLargeError("响应体超过读取限额")
        chunks.append(chunk)
    return b"".join(chunks)
