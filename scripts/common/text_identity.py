"""提供 Markdown 物理行切分和可见字符安全检查。"""

from __future__ import annotations

import re
import unicodedata


def commonmark_physical_lines(source: str) -> tuple[str, ...]:
    """按 CommonMark 的 CRLF、LF 或 CR 切分物理行并保留行尾。"""

    return tuple(
        match.group()
        for match in re.finditer(r"[^\r\n]*(?:\r\n|\r|\n|$)", source)
        if match.start() != match.end()
    )


def is_unsafe_visible_text_character(character: str) -> bool:
    """判断单个字符是否会形成控制、不可见或视觉换行注入。

    参数:
        character（str）表示待检查的单个 Unicode 字符。

    返回:
        bool: Unicode 控制类、格式类、代理类、未分配类或行/段分隔符返回真。

    异常:
        ValueError: 调用方传入的不是单个字符时抛出。
    """

    if len(character) != 1:
        raise ValueError("可见文字安全检查必须接收单个字符")
    return unicodedata.category(character).startswith("C") or character in {
        "\u2028",
        "\u2029",
    }


def contains_unsafe_visible_text(value: str) -> bool:
    """判断文字是否含控制、不可见或可伪造物理行的 Unicode 字符。

    参数:
        value（str）表示待用于路径、诊断或 Markdown 可视标签的文字。

    返回:
        bool: 文字含不安全 Unicode 字符时返回真，否则返回假。
    """

    return any(is_unsafe_visible_text_character(character) for character in value)
