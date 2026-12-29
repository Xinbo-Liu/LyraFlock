"""从 Python 模块说明、Markdown 开篇和源码头注释提取仓库导航使用的职责文字。"""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from markdown_it import MarkdownIt
from markdown_it.token import Token

from scripts.common.repository_files import HeaderStyle, is_dockerfile_path

_MARKDOWN_BLOCKS: Final[MarkdownIt] = MarkdownIt("commonmark").disable(["inline", "text_join"])
_MARKDOWN_INLINE: Final[MarkdownIt] = MarkdownIt("commonmark")
_LINE_COMMENTS: Final[dict[HeaderStyle, tuple[re.Pattern[str], str]]] = {
    "c": (re.compile(r"^\s*//(?![/!])\s?(?P<body>.*)$"), "文件"),
    "hash": (re.compile(r"^\s*#\s?(?P<body>.*)$"), "文件"),
    "sql": (re.compile(r"^\s*--(?!-)\s?(?P<body>.*)$"), "SQL "),
    "batch": (re.compile(r"^\s*(?:REM(?:\s+|$)|::\s?)(?P<body>.*)$", re.IGNORECASE), "批处理"),
}
_DOCKER_PARSER_DIRECTIVE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^\s*#\s*(?:syntax|escape|check)=",
    re.IGNORECASE,
)
_POWERSHELL_REQUIRES_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^\s*#requires(?:\s|$)",
    re.IGNORECASE,
)
_MARKDOWN_TABLE_DELIMITER_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$"
)
_PURE_COMMENT_DIRECTIVE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?:"
    r"@[-A-Za-z0-9_]+(?:\s|$)"
    r"|<?reference(?:\s|$)"
    r"|(?:eslint|stylelint)(?:-|\s|$)"
    r"|(?:shellcheck|hadolint|yamllint|markdownlint|cspell)(?:-|\s|$)"
    r"|prettier-ignore(?:\s|$)"
    r"|(?:istanbul|c8)\s+ignore(?:\s|$)"
    r"|(?:noinspection|noqa)(?:\s|$)"
    r"|type\s*:\s*ignore(?:\[|$)"
    r"|(?:coding|encoding)\s*[:=]"
    r"|requires(?:\s|$)"
    r"|language\s*="
    r")",
    re.IGNORECASE,
)
_PLACEHOLDER_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?:(?:TODO|TBD|placeholder)\b" r"|(?:待办|待补充|待完善|占位)(?:说明)?(?:\s|[:：\-—]|$)).*$",
    re.IGNORECASE,
)
_CJK_SOFTBREAK_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])")
_CLOSING_PUNCTUATION_SOFTBREAK_PATTERN: Final[re.Pattern[str]] = re.compile(r"\s+(?=[，。；：！？、）》】])")
_OPENING_PUNCTUATION_SOFTBREAK_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?<=[（《【])\s+")
_CJK_PUNCTUATION_TRAILING_SOFTBREAK_PATTERN: Final[re.Pattern[str]] = re.compile(r"(?<=[，。；：！？、])\s+")


def _normalize_prose_softbreaks(value: str) -> str:
    """将连续空白折成一个空格，移除汉字之间及中文标点边界的空格。"""

    normalized = " ".join(value.split())
    normalized = _CJK_SOFTBREAK_PATTERN.sub("", normalized)
    normalized = _CLOSING_PUNCTUATION_SOFTBREAK_PATTERN.sub("", normalized)
    normalized = _OPENING_PUNCTUATION_SOFTBREAK_PATTERN.sub("", normalized)
    return _CJK_PUNCTUATION_TRAILING_SOFTBREAK_PATTERN.sub("", normalized)


def first_docstring_paragraph(docstring: str) -> str:
    """合并说明中首个非空段落的各行。纯空白说明返回空字符串。"""

    paragraph: list[str] = []
    for raw_line in docstring.strip().splitlines():
        line = raw_line.strip()
        if not line:
            break
        paragraph.append(line)
    return _normalize_prose_softbreaks(" ".join(paragraph))


def python_module_responsibility(path: Path, source: str) -> str:
    """取模块 docstring 的首段。源码语法错误或首段为空时，以包含文件路径的 ValueError 报告。"""

    try:
        tree = ast.parse(source, filename=path.as_posix())
    except SyntaxError as exc:
        raise ValueError(f"Python 源码无法解析: {path.as_posix()}:{exc.lineno or 1}") from exc
    docstring = ast.get_docstring(tree, clean=True)
    responsibility = first_docstring_paragraph(docstring or "")
    if not responsibility:
        raise ValueError(f"Python 模块缺少具体职责说明: {path.as_posix()}")
    return responsibility


def markdown_title_and_responsibility(path: Path, source: str) -> tuple[str, str]:
    """取首个可见顶层 H1 和紧随其后的用途段。遇到下一标题、列表、引用、代码块或表格前仍无用途段时报告路径。"""

    env: dict[str, object] = {}
    tokens = _MARKDOWN_BLOCKS.parse(source, env)
    title, heading_close_index = _markdown_title_from_tokens(path, tokens, env)

    for index in range(heading_close_index, len(tokens) - 1):
        token = tokens[index]
        if token.type in {
            "blockquote_open",
            "bullet_list_open",
            "code_block",
            "fence",
            "heading_open",
            "ordered_list_open",
            "table_open",
        }:
            break
        if token.type != "paragraph_open" or token.level != 0:
            continue
        inline = tokens[index + 1]
        if any(_MARKDOWN_TABLE_DELIMITER_PATTERN.fullmatch(line) is not None for line in inline.content.splitlines()):
            break
        responsibility = _markdown_inline_visible_text(inline, env)
        if responsibility:
            return title, responsibility
    raise ValueError(f"Markdown H1 后缺少具体用途段: {path.as_posix()}")


def markdown_title(path: Path, source: str) -> str:
    """返回首个可见顶层 H1 的文字。缺少标题时以 ValueError 报告文件路径。"""

    env: dict[str, object] = {}
    tokens = _MARKDOWN_BLOCKS.parse(source, env)
    title, _ = _markdown_title_from_tokens(path, tokens, env)
    return title


def _markdown_title_from_tokens(
    path: Path,
    tokens: Sequence[Token],
    env: dict[str, object],
) -> tuple[str, int]:
    """用全文链接定义解析顶层 H1，返回首个非空标题及其闭合标记索引。"""

    for index, token in enumerate(tokens[:-1]):
        if token.type != "heading_open" or token.tag != "h1" or token.level != 0:
            continue
        inline = tokens[index + 1]
        title = _markdown_inline_visible_text(inline, env)
        if title:
            return title, index + 2
    raise ValueError(f"Markdown 缺少非空 H1 标题: {path.as_posix()}")


def source_header_responsibility(path: Path, source: str, style: HeaderStyle) -> str:
    """按文件语法合并首段注释中的职责文字，跳过工具指令、占位语和文件名。缺少具体说明时报告路径。"""

    if style in {"markdown", "python"}:
        raise ValueError(f"{style} 应使用专用职责解析器: {path.as_posix()}")
    lines = source.splitlines()
    start = _first_content_index(path, style, lines)
    if start is None:
        raise ValueError(f"文件缺少职责头: {path.as_posix()}")
    responsibility_lines = []
    for raw in _header_comment_bodies(path, style, lines, start):
        body = raw.strip().lstrip("*").strip()
        if (body and not _PURE_COMMENT_DIRECTIVE_PATTERN.match(body)
                and not _PLACEHOLDER_PATTERN.fullmatch(body) and not _is_filename_only(path, body)):
            responsibility_lines.append(body)
    responsibility = _normalize_prose_softbreaks(" ".join(responsibility_lines))
    if not responsibility:
        raise ValueError(f"文件头缺少具体职责说明: {path.as_posix()}")
    return responsibility


def _markdown_inline_visible_text(token: Token, env: dict[str, object]) -> str:
    """按全文链接定义解析选中段落的可见文字、行内代码和换行，省略图片与 HTML 装饰。"""
    inline = _MARKDOWN_INLINE.parseInline(token.content, env)[0]
    pieces: list[str] = []
    for child in inline.children or ():
        if child.type in {"text", "code_inline"}:
            pieces.append(child.content)
        elif child.type in {"softbreak", "hardbreak"}:
            pieces.append(" ")
    return _normalize_prose_softbreaks("".join(pieces))


def _first_content_index(path: Path, style: HeaderStyle, lines: Sequence[str]) -> int | None:
    """返回前置声明后的首条非空行下标。仅有声明和空白时返回 None。"""

    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index >= len(lines):
        return None
    first = lines[index].strip()
    if (
        (style in {"c", "hash"} and first.startswith("#!"))
        or (style == "html" and re.fullmatch(r"<!doctype\s+html\s*>", first, re.IGNORECASE))
        or (style == "batch" and re.fullmatch(r"@echo\s+off", first, re.IGNORECASE))
    ):
        index += 1
    while index < len(lines) and not lines[index].strip():
        index += 1
    is_powershell = path.suffix.casefold() in {".ps1", ".psm1"}
    if style == "hash" and is_powershell:
        while index < len(lines) and _POWERSHELL_REQUIRES_PATTERN.match(lines[index]):
            index += 1
            while index < len(lines) and not lines[index].strip():
                index += 1
    if style == "hash" and is_dockerfile_path(path):
        while index < len(lines) and _DOCKER_PARSER_DIRECTIVE_PATTERN.match(lines[index]):
            index += 1
            while index < len(lines) and not lines[index].strip():
                index += 1
    return index if index < len(lines) else None


def _header_comment_bodies(
    path: Path,
    style: HeaderStyle,
    lines: Sequence[str],
    start: int,
) -> tuple[str, ...]:
    """读取首个连续行注释或定界注释块，保留正文顺序，遇到代码即结束行注释。"""

    if style == "html":
        return _delimited_comment_bodies(path, lines, start, "<!--", "-->")
    syntax = _LINE_COMMENTS.get(style)
    if syntax is None:
        raise ValueError(f"不支持的职责头语法 {style}: {path.as_posix()}")
    pattern, label = syntax
    bodies = []
    for index in range(start, len(lines)):
        match = pattern.match(lines[index])
        if match is None:
            break
        bodies.append(match["body"])
    if bodies:
        return tuple(bodies)
    if style == "c":
        return _delimited_comment_bodies(path, lines, start, "/*", "*/")
    raise ValueError(f"{label}首条语义内容不是职责注释: {path.as_posix()}")


def _delimited_comment_bodies(
    path: Path,
    lines: Sequence[str],
    start: int,
    opening: str,
    closing: str,
) -> tuple[str, ...]:
    """读取起止定界符之间的文字。起始符缺失、块未闭合或闭合符后还有正文时报告文件路径。"""

    first = lines[start].lstrip()
    if not first.startswith(opening):
        raise ValueError(f"文件首条语义内容不是职责注释: {path.as_posix()}")
    bodies: list[str] = []
    current = first[len(opening) :]
    index = start
    while True:
        if closing in current:
            body, _separator, suffix = current.partition(closing)
            bodies.append(body)
            if suffix.strip():
                raise ValueError(f"职责块闭合符后不得包含语义内容: {path.as_posix()}")
            return tuple(bodies)
        bodies.append(current)
        index += 1
        if index >= len(lines):
            raise ValueError(f"职责块未闭合: {path.as_posix()}")
        current = lines[index].strip()


def _is_filename_only(path: Path, body: str) -> bool:
    """识别单独的文件名、主名或仓库相对路径，包括带引号或文件名标签的写法。"""

    names = {path.name.casefold(), path.stem.casefold(), path.as_posix().casefold()}
    text = body.strip().strip("`'\"").strip()
    if text.casefold() in names:
        return True
    label = re.match(r"^(?:file(?:name)?|文件(?:名)?)\s*[:：]?\s*", text, re.IGNORECASE)
    return label is not None and text[label.end():].strip("`'\"").strip().casefold() in names
