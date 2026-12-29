"""解析 README 首行声明的通用文档生命周期元数据。

生命周期由首行唯一的规范 HTML 注释声明，代码示例不参与判定。路径规则、发布选择和父级
继承由调用方计算，不在此处推断。
"""

from __future__ import annotations

import re
from enum import StrEnum
from pathlib import Path
from typing import Final

from markdown_it import MarkdownIt

_MARKDOWN_PARSER: Final[MarkdownIt] = MarkdownIt("commonmark")
_LIFECYCLE_KEY: Final[str] = "document-lifecycle"


class ReadmeLifecycle(StrEnum):
    """README 的活动、冻结和归档状态；只读状态可由显式元数据声明。"""

    ACTIVE = "active"
    FROZEN = "frozen"
    ARCHIVE = "archive"


_READONLY_LIFECYCLES: Final[tuple[ReadmeLifecycle, ...]] = (
    ReadmeLifecycle.FROZEN,
    ReadmeLifecycle.ARCHIVE,
)
_CANDIDATE_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"<!--\s*{_LIFECYCLE_KEY}(?![\w-])", re.IGNORECASE | re.ASCII,
)
_DECLARATION_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"<!-- {_LIFECYCLE_KEY}: (?P<lifecycle>{'|'.join(lifecycle.value for lifecycle in _READONLY_LIFECYCLES)}) -->"
    r"(?=\r|\n|\Z)"
)


def parse_readme_lifecycle_metadata(path: Path, source: str) -> ReadmeLifecycle | None:
    """读取首行唯一的只读声明。正文提及保留键时，按 Markdown 语法区分注释与代码示例。

    无声明时返回 None。声明重复、位置或格式错误时抛出含文档路径的 ValueError。
    """

    if _LIFECYCLE_KEY not in source.lower():
        return None
    declarations = 0
    for token in _MARKDOWN_PARSER.parse(source):
        if token.type == "html_block":
            declarations += len(_CANDIDATE_PATTERN.findall(token.content))
        elif token.type == "inline":
            declarations += sum(
                len(_CANDIDATE_PATTERN.findall(child.content))
                for child in token.children or ()
                if child.type == "html_inline"
            )
    if declarations == 0:
        return None
    if declarations != 1:
        raise ValueError(
            "document-lifecycle 元数据必须唯一且位于 README 物理首行: "
            f"{path.as_posix()}"
        )
    match = _DECLARATION_PATTERN.match(source)
    if match is None:
        raise ValueError(
            "document-lifecycle 元数据必须使用规范格式并位于 README 物理首行: "
            f"{path.as_posix()}"
        )
    return ReadmeLifecycle(match.group("lifecycle"))
