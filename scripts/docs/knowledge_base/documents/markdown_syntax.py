"""按 Markdown 结构解析合同中的当前引用、表格、链接与锚点。"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token

from scripts.docs.knowledge_base.documents.paths import CONTRACT_RELATIVE_PATH
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    contains_han,
    resolve_json_pointer,
)
from scripts.docs.markdown_text import inline_text, iter_heading_sections

type MarkdownTable = tuple[int, tuple[str, ...], tuple[tuple[str, ...], ...]]

_BREAK_PATTERN = re.compile(r"\s*<br\s*/?>\s*", re.IGNORECASE)
_TABLE_DELIMITER_PATTERN = re.compile(r":?-{3,}:?")
_MARKDOWN = MarkdownIt("commonmark").enable("table")
_CODE_FIELD = re.compile(r"`[A-Za-z_][A-Za-z0-9_.:-]*`")
_PARSE_SCOPE: ContextVar[dict[str, tuple[Token, ...] | None] | None] = ContextVar("markdown_parse_scope", default=None)


@contextmanager
def markdown_parse_scope(sources: Iterable[str]) -> Iterator[None]:
    """在一次校验内保留指定正文的只读语法树；退出释放本次引用，最近全文另由有界缓存复用。"""
    parent = _PARSE_SCOPE.get()
    state = {source: parent.get(source) if parent is not None else None for source in sources}
    token = _PARSE_SCOPE.set(state)
    try:
        yield
    finally:
        _PARSE_SCOPE.reset(token)


@lru_cache(maxsize=16)
def _parse_markdown_blocks(source: str) -> tuple[Token, ...]:
    """有界复用任意 Markdown 输入的只读块节点，包含需要检查链接的历史引文。"""
    return tuple(_MARKDOWN.parse(source))


@lru_cache(maxsize=16)
def _parse_document_blocks(source: str) -> tuple[Token, ...]:
    """按完整内容保留最近 16 份声明正文，避免大量章节片段挤掉跨校验可复用的语法树。"""
    return _parse_markdown_blocks(source)


def _markdown_blocks(source: str) -> tuple[Token, ...]:
    """优先读取本次校验的正文解析，其余临时片段只进入有界缓存。"""
    scope = _PARSE_SCOPE.get()
    if scope is None or source not in scope:
        return _parse_markdown_blocks(source)
    blocks = scope[source]
    if blocks is None:
        blocks = _parse_document_blocks(source)
        scope[source] = blocks
    return blocks


@lru_cache(maxsize=16)
def current_markdown_blocks(source: str) -> tuple[Token, ...]:
    """共享当前正文的只读块节点，排除历史引文；有界缓存按完整正文失效。"""
    blocks: list[Token] = []
    quotation_depth = 0
    for token in _markdown_blocks(source):
        if token.type == "blockquote_open":
            quotation_depth += 1
        elif token.type == "blockquote_close":
            quotation_depth -= 1
        elif not quotation_depth:
            blocks.append(token)
    return tuple(blocks)


def _inline_tokens(blocks: Iterable[Token]) -> Iterator[Token]:
    """按渲染顺序交付正文行内节点；图片描述只作为替代文字。"""
    for block in blocks:
        if block.type == "inline":
            yield from block.children or ()


def markdown_code_references(source: str) -> tuple[str, ...]:
    """提取当前正文中的行内机器值，历史引文和代码示例不能替代正式说明。"""
    return tuple(token.content for token in _inline_tokens(current_markdown_blocks(source))
                 if token.type == "code_inline")


@lru_cache(maxsize=16)
def candidate_markdown_pointers(source: str, *, path: str) -> tuple[str, ...]:
    """提取正文对包根候选锁的引用。链接按文档位置解析，行内代码另支持候选指针简写。"""
    pointers: list[str] = []
    for token in _inline_tokens(current_markdown_blocks(source)):
        if token.type == "code_inline":
            reference = token.content
        elif token.type == "link_open" and isinstance(target := token.attrGet("href"), str):
            reference = target
        else:
            continue
        if "#" not in reference:
            continue
        try:
            parsed = urlsplit(reference)
        except ValueError:
            # 行内示例可以包含任意文本，实际链接另由文档链接校验定位。
            continue
        if parsed.scheme or parsed.netloc or parsed.query or not parsed.fragment.startswith(("/", "%2F", "%2f")):
            continue
        try:
            raw_path = unquote(parsed.path, errors="strict")
        except UnicodeDecodeError:
            # 路径无法指向候选锁。实际链接由包内链接检查报告，普通行内代码保留为示例。
            continue
        shorthand = token.type == "code_inline" and raw_path in {"", "candidate-lock.json"}
        if shorthand or _document_target_path(path, raw_path) == "candidate-lock.json":
            pointers.append("#" + _link_component(parsed.fragment, path))
    return tuple(pointers)


@lru_cache(maxsize=16)
def _visible_links(source: str) -> tuple[str, ...]:
    """按完整正文复用可见链接，保留引文内链接检查并排除代码与注释伪装。"""

    links: list[str] = []
    for token in _inline_tokens(_markdown_blocks(source)):
        if token.type != "link_open":
            continue
        target = token.attrGet("href")
        if isinstance(target, str):
            links.append(target)
    return tuple(links)


class _AnchorParser(HTMLParser):
    """从实际 HTML 标签读取显式锚点及块内行号，注释不贡献锚点。"""

    def __init__(self) -> None:
        """初始化保留锚点出现次序的 HTML 解析器。"""
        super().__init__(convert_charrefs=True)
        self.anchors: list[tuple[int, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """收集元素 id 与链接 name，不去重以便调用者识别重复身份。"""
        for key, value in attrs:
            if value and (key == "id" or (tag == "a" and key == "name")):
                self.anchors.append((self.getpos()[0], value))


@lru_cache(maxsize=16)
def explicit_anchor_lines(source: str) -> tuple[tuple[int, str], ...]:
    """读取当前显式锚点；行内 HTML 由所属正文块定位，HTML 块保留内部行号。"""
    anchors: list[tuple[int, str]] = []
    for token in current_markdown_blocks(source):
        if token.map is None:
            continue
        if token.type == "html_block":
            parser = _AnchorParser()
            parser.feed(token.content)
            anchors.extend((token.map[0] + line, anchor) for line, anchor in parser.anchors)
        elif token.type == "inline":
            for child in token.children or ():
                if child.type == "html_inline":
                    parser = _AnchorParser()
                    parser.feed(child.content)
                    anchors.extend((token.map[0] + 1, anchor) for _, anchor in parser.anchors)
    return tuple(anchors)


@lru_cache(maxsize=16)
def heading_sections(source: str) -> tuple[tuple[int, int, str], ...]:
    """由实际标题节点统一生成起始行、标题级别和唯一 GitHub 片段。"""

    return tuple(iter_heading_sections(current_markdown_blocks(source)))


def _document_anchors(source: str, *, path: str) -> frozenset[str]:
    """从当前正文收集显式和标题锚点，示例不登记，同文档身份不得重复。"""
    anchors = [anchor for _, anchor in explicit_anchor_lines(source)]
    anchors.extend(slug for _, _, slug in heading_sections(source))
    if len(anchors) != len(set(anchors)):
        raise KnowledgeContractError(f"Markdown 包含重复锚点: {path}")
    return frozenset(anchors)


def _document_target_path(current_path: str, raw_path: str) -> str:
    """空路径指向本文，其他路径相对于本文所在目录解析。"""
    return posixpath.normpath(posixpath.join(posixpath.dirname(current_path), raw_path)) if raw_path else current_path


def _link_component(value: str, document: str) -> str:
    """按 UTF-8 还原本地路径或片段，编码错误定位到引用所在文档。"""
    try:
        return unquote(value, errors="strict")
    except UnicodeDecodeError as error:
        raise KnowledgeContractError(f"{document} 的 Markdown 本地引用包含无效 UTF-8 百分号编码") from error


def normalize_local_target(current_path: str, target: str) -> tuple[str, str | None] | None:
    """解析包内链接；仓库其他职责面的引用交由公共文档链接检查器核对。"""

    try:
        parsed = urlsplit(target)
    except ValueError as error:
        raise KnowledgeContractError(f"{current_path} 的 Markdown 链接格式无效") from error
    if parsed.scheme in {"http", "https", "mailto"}:
        return None
    if parsed.scheme or parsed.netloc or parsed.query:
        raise KnowledgeContractError(f"Markdown 本地链接含不支持的 scheme、主机或 query: {target}")
    raw_path = _link_component(parsed.path, current_path)
    if raw_path.startswith("/") or "\\" in raw_path:
        raise KnowledgeContractError(f"Markdown 本地链接必须是 POSIX 相对路径: {target}")
    normalized = _document_target_path(current_path, raw_path)
    if normalized == ".." or normalized.startswith("../"):
        repository_path = posixpath.normpath(posixpath.join(CONTRACT_RELATIVE_PATH.as_posix(), normalized))
        if repository_path == ".." or repository_path.startswith("../"):
            raise KnowledgeContractError(f"Markdown 链接越过仓库根: {target}")
        # 安装脚本和工作台说明不属于可独立分发的合同包，不能要求其复制进合同目录。
        return None
    return normalized, _link_component(parsed.fragment, current_path) if parsed.fragment else None


def _validate_links(
    sources: Mapping[str, str],
    candidate: Mapping[str, Any],
    anchors: Mapping[str, frozenset[str]],
) -> None:
    """验证包内路径、Markdown 片段和候选指针；仓库外部引用复用公共链接检查。"""

    known_paths = set(sources) | {"candidate-lock.json"}
    for current_path, source in sources.items():
        for target in _visible_links(source):
            normalized = normalize_local_target(current_path, target)
            if normalized is None:
                continue
            target_path, fragment = normalized
            if target_path not in known_paths:
                raise KnowledgeContractError(f"Markdown 链接目标不存在: {current_path} -> {target}")
            if target_path == "candidate-lock.json":
                if fragment:
                    resolve_json_pointer(candidate, f"#{fragment}", label=f"{current_path} 链接")
                continue
            if fragment and fragment not in anchors[target_path]:
                raise KnowledgeContractError(f"Markdown 锚点不存在: {current_path} -> {target}")


def _table_cells(blocks: Iterator[Token]) -> list[list[Token]]:
    """从已打开的表格读到结束节点，按行保留解析器已解出的单元格。"""
    rows: list[list[Token]] = []
    for token in blocks:
        if token.type == "table_close":
            break
        if token.type == "tr_open":
            rows.append([])
        elif token.type == "inline":
            rows[-1].append(token)
    return rows


@lru_cache(maxsize=16)
def markdown_tables(
    source: str,
    *,
    path: str,
) -> tuple[MarkdownTable, ...]:
    """按完整正文和诊断路径有限复用不可变 GFM 表格，核对原始行列并排除历史与示例。"""

    lines = source.splitlines()
    tables: list[MarkdownTable] = []
    blocks = iter(current_markdown_blocks(source))
    for token in blocks:
        if token.type != "table_open" or token.map is None:
            continue
        index, end = token.map
        header = split_markdown_row(lines[index])
        delimiter = split_markdown_row(lines[index + 1])
        if header is None or delimiter is None or not is_table_delimiter(delimiter, width=len(header)):
            continue
        rendered = _table_cells(blocks)
        plain_header = tuple(inline_text(cell) for cell in rendered[0])
        if not plain_header or any(not contains_han(cell) for cell in plain_header):
            raise KnowledgeContractError(f"{path}:{index + 1} 表头每列必须包含中文职责名")
        rows: list[tuple[str, ...]] = []
        cursor = index + 2
        while cursor < end:
            row = split_markdown_row(lines[cursor])
            if row is None:
                break
            if len(row) != len(header):
                raise KnowledgeContractError(f"{path}:{cursor + 1} Markdown 表格列数与表头不一致")
            rows.append(row)
            cursor += 1
        if not rows:
            raise KnowledgeContractError(f"{path}:{index + 1} Markdown 表格不得为空")
        code_first_cells = sum(_CODE_FIELD.fullmatch(row[0].strip()) is not None for row in rows)
        if code_first_cells * 2 >= len(rows) and not any(
            re.search(r"中文(?:字段|名称|含义|名)", cell) for cell in plain_header
        ):
            names_object_fields = any(
                re.search(r"(?:机器|英文|JSON|API|SQL|数据库)?(?:字段|属性|键)(?:名|代码)?", cell)
                for cell in plain_header
            )
            semantic_matrix = any(
                re.search(r"场景|职责|目的|条件|结果|状态|说明|处理|约束|行为|策略|角色|阶段|使用方|阻断|证据", cell)
                for cell in plain_header[1:]
            ) and any(contains_han(inline_text(cell)) for row in rendered[1:len(rows) + 1] for cell in row[1:])
            if names_object_fields or not semantic_matrix:
                raise KnowledgeContractError(f"{path}:{index + 1} 机器字段表缺少中文字段列")
        tables.append((index + 1, header, tuple(rows)))
    return tuple(tables)


def split_markdown_row(line: str) -> tuple[str, ...] | None:
    """解析单行 GFM 表格并保留转义竖线的字面内容。

    参数:
        line（str）表示待识别的单行 Markdown 原文。

    返回:
        tuple[str, ...] | None: 成表时返回按顺序清理空白的单元格，否则返回空值。
    """

    stripped = line.strip()
    if "\\" not in stripped:
        cells = stripped.split("|")
    else:
        cells = []
        start = 0
        # 转义对整体跳过，保留原反斜线。单独命中的竖线才是列边界。
        for token in re.finditer(r"\\.|\|", stripped):
            if token[0] == "|":
                cells.append(stripped[start:token.start()])
                start = token.end()
        cells.append(stripped[start:])
    if len(cells) == 1:
        return None
    if not cells[0]:
        cells.pop(0)
    if not cells[-1]:
        cells.pop()
    return tuple(cell.strip() for cell in cells) or ("",)


def is_table_delimiter(cells: tuple[str, ...], *, width: int) -> bool:
    """判断单元格是否构成与表头等宽的 GFM 分隔行。

    参数:
        cells（tuple[str, ...]）表示候选分隔行已经拆分的单元格。
        width（int）表示相邻表头要求的精确列数。

    返回:
        bool: 列数一致且每格均为合法 GFM 分隔符时为真。
    """

    return len(cells) == width and all(_TABLE_DELIMITER_PATTERN.fullmatch(cell) for cell in cells)


def split_registry_values(value: str) -> tuple[str, ...]:
    """解析注册表单元格中用 ``<br>`` 分隔的非空机器值。

    参数:
        value（str）表示合同注册表中可能包含多个机器值的单元格原文。

    返回:
        tuple[str, ...]: 保持登记顺序并移除完整代码边界的非空机器值。
    """

    values = tuple(_strip_code_span(item.strip()) for item in _BREAK_PATTERN.split(value))
    if not values or any(not item for item in values):
        raise KnowledgeContractError("合同索引多值单元格不得为空")
    return values


def _strip_code_span(value: str) -> str:
    """移除单层完整行内代码边界并保留机器值。"""

    stripped = value.strip()
    if len(stripped) >= 2 and stripped.startswith("`") and stripped.endswith("`"):
        return stripped[1:-1]
    return stripped
