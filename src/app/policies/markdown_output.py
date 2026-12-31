"""提取 Markdown 实际文字与公开链接属性；原生 HTML 保留字面值。"""

import re
from collections.abc import Callable
from copy import copy
from html import unescape
from html.entities import html5
from string import punctuation
from types import ModuleType
from typing import NamedTuple
from urllib.parse import quote

from markdown_it import MarkdownIt
from markdown_it.common.utils import UNESCAPE_ALL_RE
from markdown_it.helpers import parseLinkDestination, parseLinkLabel, parseLinkTitle
from markdown_it.helpers.parse_link_destination import _Result
from markdown_it.helpers.parse_link_title import _State
from markdown_it.parser_block import ParserBlock
from markdown_it.rules_block import StateBlock, fence
from markdown_it.rules_inline import (
    StateInline,
    autolink,
    backtick,
    emphasis,
    escape,
    fragments_join,
    link,
    newline,
    strikethrough,
)
from markdown_it.token import Token
from markdown_it.utils import EnvType

_LITERAL_ESCAPES = str.maketrans({c: "\\" + c for c in punctuation})


def markdown_literal(text: str) -> str:
    """将独立的纯文本字段嵌入 Markdown，保留标点原义。"""
    return text.translate(_LITERAL_ESCAPES)


def markdown_paragraph_texts(value: str) -> set[str]:
    """取顶层正文段和列表项的原始行内文本，用于去重独立说明。代码和引述不能代替披露。"""
    tokens = _PARSER.parse(value)
    return {inline.content for index, inline in enumerate(tokens)
            if inline.type == "inline" and index and tokens[index - 1].type == "paragraph_open"
            and (inline.level == 1 or inline.level == 3 and tokens[index - 2].type == "list_item_open")}


class _MarkdownParser(MarkdownIt):
    def validateLink(self, url: str) -> bool:
        """先识别链接结构；是否公开目标由与前端一致的 URI 边界决定。"""
        return True

    def normalizeLink(self, url: str) -> str:
        """目的地址先做 URI 编码，再按 HTML 属性上下文解码一次；百分号保留原义。"""
        return _attribute_entities(quote(url, safe=";/?:@&=+$,-_.!~*'()#%"))

    def normalizeLinkText(self, url: str) -> str:
        """链接标签不额外做百分号或域名解码；实体仍由显示投影还原。"""
        return url


class _MarkdownBlockState(StateBlock):
    """仅在解析代码围栏时使用前端的尾随空格规则。"""

    parsing_fence = False

    def skipSpaces(self, pos: int) -> int:
        return self.skipCharsStr(pos, " ") if self.parsing_fence else super().skipSpaces(pos)


class _MarkdownBlockParser(ParserBlock):
    """沿用原规则及终止条件，仅保存解析器已计算的列表续行缩进。"""

    def __init__(self, parser: ParserBlock) -> None:
        self.ruler = parser.ruler

    def parse(self, src: str, md: MarkdownIt, env: EnvType, outTokens: list[Token]) -> list[Token] | None:
        if not src:
            return None
        state = _MarkdownBlockState(src, md, env, outTokens)
        self.tokenize(state, state.line, state.lineMax)
        return state.tokens

    def tokenize(self, state: StateBlock, startLine: int, endLine: int) -> None:
        if state.tokens and state.tokens[-1].type == "list_item_open":
            state.tokens[-1].meta["public_content_indent"] = state.blkIndent
        super().tokenize(state, startLine, endLine)


def _parse_fence(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """结束围栏尾部只接受空格，与 MarkdownText 的解析边界一致。"""
    if not isinstance(state, _MarkdownBlockState):
        return fence(state, start, end, silent)
    state.parsing_fence = True
    try:
        return fence(state, start, end, silent)
    finally:
        state.parsing_fence = False


_ATTRIBUTE_ENTITY = re.compile(r"&(?:#[Xx][a-fA-F0-9]+|#[0-9]+|[A-Za-z][A-Za-z0-9]*);?")


def _attribute_entities(value: str) -> str:
    """属性中的未知名称保持原文；无分号旧名称只在允许的后续字符前解码。"""
    def decode(match: re.Match[str]) -> str:
        original = match.group(0)
        name = original[1:]
        if name.startswith("#"):
            return unescape(original)
        following = value[match.end():match.end() + 1]
        if not name.endswith(";") and (following == "=" or (following.isascii() and following.isalnum())):
            return original
        return html5.get(name, original)
    return _ATTRIBUTE_ENTITY.sub(decode, value)


def _link_destination(source: str, position: int, maximum: int) -> _Result:
    """原解析器确定目的片段；只还原 Markdown 转义，属性编码由 normalizeLink 处理。"""
    result = parseLinkDestination(source, position, maximum)
    if result.ok:
        raw = source[position:result.pos]
        if raw.startswith("<"):
            raw = raw[1:-1]
        result.str = UNESCAPE_ALL_RE.sub(lambda match: match.group(1) or match.group(0), raw)
    return result


_MARKED_ENTITY = re.compile(r"&(?:#\d{1,7}|#[Xx][a-fA-F0-9]{1,6}|\w+);", re.ASCII)
# 原引用身份最多 256 字符；前瞻保留嵌套候选的起点，不重复长扫描。
SOURCE_CITATION_PATTERN = re.compile(r"(?=(\[\^([^\]\r\n]{1,256})\]))")


def parse_source_citation(state: StateInline, silent: bool) -> bool:
    """标准链接优先；原来源标记记录位置，代码与转义沿用原生规则。"""
    if silent:
        return False
    match = SOURCE_CITATION_PATTERN.match(state.src, state.pos)
    if match is None:
        return False
    token = state.push("source_citation", "", 0)
    token.content = match[2]
    token.meta["start"] = match.start(1)
    state.pos = match.end(1)
    return True


def _link_title(source: str, position: int, maximum: int, prev_state: _State | None = None) -> _State:
    """标题只解前端保留的完整实体；跨行引用仍由原 helper 判定边界。"""
    result = parseLinkTitle(source, position, maximum, prev_state)
    if result.ok or result.can_continue:
        raw = source[position + (prev_state is None):result.pos - 1 if result.ok else maximum]
        raw = UNESCAPE_ALL_RE.sub(lambda match: match.group(1) or match.group(0), raw)
        text = _MARKED_ENTITY.sub(lambda match: _attribute_entities(match.group(0)), raw)
        result.str = ("" if prev_state is None else prev_state.str) + text
    return result


def _link_label(state: StateInline, start: int, disableNested: bool = False) -> int:
    """保留原规则的标签终点供失败链接调度重核，不再次扫描标签或推断嵌套语法。"""
    end = parseLinkLabel(state, start, disableNested)
    state.env["public_link_label"] = (id(state.tokens), start, end)
    return end


def _retain_inline_source(
    rule: Callable[[StateInline, bool], bool], token_types: tuple[str, ...],
) -> Callable[[StateInline, bool], bool]:
    """由原解析规则记录真实消费范围，保留代码分隔符及链接的原始拼写。"""
    def parse(state: StateInline, silent: bool) -> bool:
        start, token_start, pending = state.pos, len(state.tokens), state.pending
        delimiter_start = len(state.delimiters)
        matched = rule(state, silent)
        label = state.env.get("public_link_label")
        if (rule is link and not silent and not matched and isinstance(label, tuple)
                and label[:2] == (id(state.tokens), start)):
            end = label[2]
            closing = ("]" if end < 0 else ")" if state.src[end + 1:end + 2] == "("
                       else "(" if end + 1 == state.posMax else "")
            state.env.setdefault("public_link_closers", {}).setdefault(id(state.tokens), closing)
        if matched and not silent:
            for delimiter in state.delimiters[delimiter_start:]:
                if delimiter.open or state.pos == state.posMax:
                    state.tokens[delimiter.token].meta["public_closing"] = chr(delimiter.marker)
            emitted = state.tokens[token_start:]
            token = next((item for item in emitted if item.type in token_types), None)
            if token is not None:
                if token.type in {"softbreak", "hardbreak"} and state.src[start] == "\n":
                    # 换行规则会从 pending 移走行尾空格；消费范围以它实际保留的前文为准。
                    flushed = emitted[0].content if emitted[0].type == "text" else ""
                    start -= len(pending) - len(flushed)
                token.meta["public_source"] = state.src[start:state.pos]
        return matched
    return parse


def _retain_pending_closing(state: StateInline) -> None:
    """文本合并保留首个未决单元的解析提示；不改变原规则的 token 与层级处理。"""
    closing: str | None = None
    for token in state.tokens:
        if token.type != "text":
            closing = None
            continue
        if closing is None and _UNRESOLVED_INLINE.search(token.content):
            closing = token.meta.get("public_closing", "")
        if closing is not None:
            token.meta["public_closing"] = closing
    fragments_join(state)


_PARSER = _MarkdownParser("commonmark", {
    "breaks": True, "tasklists": True, "strikethrough_single_tilde": True,
}).enable(("table", "strikethrough")).disable("text_join")
_PARSER.block = _MarkdownBlockParser(_PARSER.block)
_PARSER.block.ruler.at("fence", _parse_fence, {
    "alt": [name for name in _PARSER.block.ruler.get_all_rules()
            if fence in _PARSER.block.ruler.getRules(name)],
})
for _name, _rule, _token_types in (
    ("backticks", backtick, ("code_inline",)), ("link", link, ("link_open",)),
    ("autolink", autolink, ("link_open",)), ("newline", newline, ("softbreak", "hardbreak")),
    ("escape", escape, ("hardbreak",)),
    ("emphasis", emphasis.tokenize, ()), ("strikethrough", strikethrough.tokenize, ()),
):
    _PARSER.inline.ruler.at(_name, _retain_inline_source(_rule, _token_types))
_PARSER.inline.ruler2.at("fragments_join", _retain_pending_closing)
# 实例自己的 helper 副本同时覆盖行内与引用式链接，不修改库的全局解析行为。
_LINK_HELPERS = ModuleType("public_markdown_link_helpers")
_LINK_HELPERS.__dict__.update(vars(_PARSER.helpers), parseLinkDestination=_link_destination,
                             parseLinkTitle=_link_title, parseLinkLabel=_link_label)
_PARSER.helpers = _LINK_HELPERS
# MarkdownText 使用 DOMPurify 的 URI 规则；被净化移除的目标不属于显示视图。
_PUBLIC_URI = re.compile(
    r"^(?:(?:(?:f|ht)tps?|mailto|tel|callto|sms|cid|xmpp|matrix):|[^a-z]|[a-z+.\-]+(?:[^a-z+.\-:]|$))",
    re.IGNORECASE,
)
_URI_SPACE = re.compile(r"[\x00-\x20\u00a0\u1680\u180e\u2000-\u2029\u205f\u3000]")


class MarkdownProjection(NamedTuple):
    """显示正文、独立属性，以及可证明覆盖原文的行内片段。"""

    text: str
    attributes: tuple[str, ...]
    source_parts: tuple[tuple[str, str], ...] | None


class MarkdownPrefix(NamedTuple):
    """结构稳定的前缀及下一次解析提示；零长度表示尚无稳定前缀。"""

    characters: int
    projection: MarkdownProjection
    paragraph_start: int | None
    pending_block: str
    closing: str
    content_indent: int | None


def _inline_parts(children: list[Token]) -> tuple[tuple[str, str], ...] | None:
    """只接受保有完整原文片段的 token；不能重建时不猜测来源偏移。"""
    parts: list[tuple[str, str]] = []
    for child in children:
        if child.type == "text":
            parts.append((child.content, child.content))
        elif child.type == "text_special":
            parts.append((child.markup, child.content))
        elif child.type in {"em_open", "em_close", "strong_open", "strong_close", "s_open", "s_close"}:
            parts.append((child.markup, ""))
        else:
            return None
    return tuple(parts)


def _document_headings(tokens: list[Token]) -> tuple[tuple[str, str], ...]:
    """读取文档顶层标题的标签与行内可见文字。"""
    return tuple((heading.tag, _project_tokens(inline.content, [inline]).text)
                 for heading, inline in zip(tokens, tokens[1:], strict=False)
                 if heading.type == "heading_open" and heading.level == 0 and inline.type == "inline")


def document_paragraphs(value: str) -> tuple[int, tuple[tuple[str, int], ...]]:
    """按实际 Markdown 区块统计全文和每一主节的自然段，子节正文归入所属主节。"""
    tokens = _PARSER.parse(value)
    outline = _document_headings(tokens)
    level = min((tag for tag, _ in outline[1:]), default=None)
    headings = iter(outline)
    counts: list[int] = []
    labels: list[str] = []
    total = 0
    for opening, inline in zip(tokens, tokens[1:], strict=False):
        if opening.level != 0 or inline.type != "inline":
            continue
        if opening.type == "heading_open":
            tag, label = next(headings)
            if tag == level:
                labels.append(label)
                counts.append(0)
        elif opening.type == "paragraph_open":
            # 软换行仍在同一段。图片及其附带说明、代码、脚注标记都不能充当正文。
            parts = inline.children or ()
            if any(part.type == "image" for part in parts) or re.match(r"^\[\^[^\]\n]+\]:", inline.content):
                continue
            text = "".join(part.content for part in parts if part.type == "text")
            if any(char.isalnum() for char in re.sub(r"\[\^[^\]\n]+\]", "", text)):
                total += 1
                if counts:
                    counts[-1] += 1
    return total, tuple(zip(labels, counts, strict=True))


def document_heading_spec(expected: str) -> tuple[str | None, str]:
    """已声明的 ATX 标题保留层级，普通标题文字按字面展示。"""
    marked = _document_headings(_PARSER.parse(expected)) if expected.lstrip(" ").startswith("#") else ()
    return marked[0] if marked and marked[0][1] else (None, expected)


def document_outline_mismatch(value: str, title: str, headings: tuple[str, ...]) -> tuple[str, int | None] | None:
    """定位首个未满足的主标题或已声明的章节，章节序号对应原声明数组。"""
    tokens = _PARSER.parse(value)
    if not headings and tokens and all(token.type in {"fence", "code_block"} for token in tokens):
        return None
    outline = _document_headings(tokens)
    if not outline or outline[0] != ("h1", title):
        return "title", None
    remaining = iter(outline)
    for index, expected in enumerate(headings):
        # 声明是单行名称。只有真实的 ATX 标题行指定层级，C#、#标签等按字面核对。
        tag, text = document_heading_spec(expected)
        if not any(label == text and (tag is None or tag == level) for level, label in remaining):
            return "headings", index
    return None


def markdown_projection(value: str) -> MarkdownProjection:
    """保留代码和 HTML 的字面内容；表格单元格及区块间不拼成一个连续词。"""
    return _project_tokens(value, _PARSER.parse(value))


def _fence_closed(token: Token) -> bool:
    """解析器的行范围包含开围栏，显式闭合时还包含一行结束围栏。"""
    assert token.map is not None
    content_lines = token.content.count("\n") + int(bool(token.content) and not token.content.endswith("\n"))
    return token.map[1] - token.map[0] == content_lines + 2


def markdown_table_body_rows(value: str) -> set[int]:
    """定位可独立移除的顶层表格数据行，保留表头、分隔、嵌套容器和代码。"""
    return {i for token in _PARSER.parse(value) if token.type == "tbody_open" and token.level == 1 and token.map
            for i in range(*token.map)}


def markdown_append_separator(value: str) -> str:
    """后接独立区块时，显式结束原本由文末闭合的顶层代码围栏。"""
    tokens = _PARSER.parse(value)
    if tokens and (last := tokens[-1]).type == "fence" and last.level == 0 and not _fence_closed(last):
        return ("" if value.endswith(("\n", "\r")) else "\n") + last.markup + "\n\n"
    return "\n\n"


def _list_content_indent(tokens: list[Token], level: int) -> int | None:
    item = next((token for token in reversed(tokens)
                 if token.type == "list_item_open" and token.level == level + 1), None)
    indent = item.meta.get("public_content_indent") if item is not None else None
    return indent if type(indent) is int else None


def markdown_line_hint(value: str) -> tuple[str, str, int | None]:
    """单行沿用区块规则识别类型、标记和列表缩进；只供调度，不提取安全投影。"""
    tokens: list[Token] = []
    _PARSER.block.parse(value.replace("\0", "\ufffd"), _PARSER, {}, tokens)
    if not tokens:
        return "", "", None
    first = tokens[0]
    return first.type, first.markup, _list_content_indent(tokens, first.level)


_UNRESOLVED_INLINE = re.compile(r"[\\&*_`~\[<|]")
_DOCUMENT_CONTEXT_INLINE = re.compile(r"[\[<]")
_OPEN_BLOCK_PREFIX = re.compile(r" {0,3}(?:[+-][ \t]*|[0-9]{1,9}(?:[.)][ \t]*)?)\Z")
_STABLE_BLOCKS = frozenset({
    "paragraph_open", "paragraph_close", "inline", "heading_open", "heading_close",
    "bullet_list_open", "bullet_list_close", "ordered_list_open", "ordered_list_close",
    "list_item_open", "list_item_close", "hr", "blockquote_open", "blockquote_close",
    "table_open", "table_close", "thead_open", "thead_close", "tbody_open", "tbody_close",
    "tr_open", "tr_close", "th_open", "th_close", "td_open", "td_close", "fence", "code_block",
})
_STABLE_INLINE = frozenset({
    "text", "text_special", "em_open", "em_close", "strong_open", "strong_close",
    "link_open", "link_close", "code_inline", "softbreak", "hardbreak", "s_open", "s_close",
})


def _document_context_pending(text: str, references: frozenset[str]) -> bool:
    """原生文字 token 中的完整已核引用不依赖后置定义，其余链接和 HTML 仍等待。"""
    if not references:
        return _DOCUMENT_CONTEXT_INLINE.search(text) is not None
    start = 0
    for match in SOURCE_CITATION_PATTERN.finditer(text):
        following = text[match.end(1):match.end(1) + 1]
        if (match.start(1) < start or match[2] not in references or _DOCUMENT_CONTEXT_INLINE.search(match[2])
                or following == "(" or (following == "[" and SOURCE_CITATION_PATTERN.match(text, match.end(1)) is None)
                or (match.start(1) == 0 and following == ":")):
            continue
        if _DOCUMENT_CONTEXT_INLINE.search(text, start, match.start(1)):
            return True
        start = match.end(1)
    return _DOCUMENT_CONTEXT_INLINE.search(text, start) is not None


def _stable_tokens(tokens: list[Token], *, closed: bool, references: frozenset[str]) -> bool:
    """已闭合区块仍核对文档级歧义，完整来源标记沿其实际行内边界处理。"""
    return all(token.type in _STABLE_BLOCKS and all(
        child.type in _STABLE_INLINE
        and (child.type != "text" or not (
            _document_context_pending(child.content, references) if closed
            else _UNRESOLVED_INLINE.search(child.content)
        ))
        for child in token.children or ()
    ) for token in tokens)


def _stable_inline_prefix(children: list[Token]) -> tuple[list[Token], tuple[tuple[str, str], ...]]:
    """仅在可回溯原文的完整行内单元之间截取；未闭合单元不拆开。"""
    selected: list[Token] = []
    parts: list[tuple[str, str]] = []
    raw: list[str] = []
    displayed: list[str] = []
    depth = committed = index = 0
    while index < len(children):
        child = children[index]
        group = [child]
        index += 1
        stop = False
        if child.type == "text":
            unresolved = _UNRESOLVED_INLINE.search(child.content)
            if unresolved is not None:
                if depth or not unresolved.start():
                    break
                child = copy(child)
                child.content = child.content[:unresolved.start()]
                group = [child]
                stop = True
            original = child.content
            rendered = _MARKED_ENTITY.sub(lambda match: unescape(match.group(0)), original)
        elif child.type == "text_special":
            original, rendered = child.markup, child.content
        elif child.type in {"em_open", "em_close", "strong_open", "strong_close", "s_open", "s_close"}:
            original, rendered = child.markup, ""
            depth += child.nesting
        elif child.type in {"code_inline", "link_open", "softbreak", "hardbreak"}:
            captured = child.meta.get("public_source")
            if not isinstance(captured, str):
                break
            original = captured
            rendered = "\n" if child.type in {"softbreak", "hardbreak"} else child.content
            if child.type == "link_open":
                while index < len(children):
                    closing = children[index]
                    group.append(closing)
                    index += 1
                    if closing.type == "link_close" and closing.level == child.level:
                        break
                else:
                    break
                inline = Token("inline", "", 0)
                inline.children = group
                rendered = _project_tokens("", [inline], strip=False).text
        else:
            break
        selected.extend(group)
        raw.append(original)
        displayed.append(rendered)
        if not depth:
            parts.append(("".join(raw), "".join(displayed)))
            raw.clear()
            displayed.clear()
            committed = len(selected)
        if stop:
            break
    return selected[:committed], tuple(parts)


def _inline_prefix_end(source: str, offsets: list[int], inline: Token, raw: str) -> int | None:
    """按解析器给出的行内容定位原文，保留换行拼写与段落行首被忽略的空白。"""
    assert inline.map is not None
    content_lines = inline.content.split("\n")
    end = 0
    for index, prefix in enumerate(raw.split("\n")):
        expected = content_lines[index]
        line = inline.map[0] + index
        actual = source[offsets[line]:offsets[line + 1]].rstrip("\r\n")
        column = actual.find(expected)
        if (column < 0 or actual[:column].strip(" \t") or not expected.startswith(prefix)
                or actual[column + len(expected):].strip(" \t")):
            return None
        end = offsets[line] + column + len(prefix)
    return end


def _pending_inline_closing(children: list[Token], environment: dict[str, object]) -> str:
    """仅首个未决单元可唤醒重核；显示字面标记不借用后续格式的闭合。"""
    link_level: int | None = None
    for child in children:
        if link_level is not None:
            if child.type == "link_close" and child.level == link_level:
                link_level = None
            continue
        if child.type == "link_open":
            link_level = child.level
            continue
        if child.type not in _STABLE_INLINE:
            return ""
        match = _UNRESOLVED_INLINE.search(child.content) if child.type == "text" else None
        if match is None:
            continue
        tail, marker = child.content[match.start():], match.group()
        if marker in "*_~":
            return marker if child.meta.get("public_closing") == marker else ""
        if marker == "`":
            return tail[:len(tail) - len(tail.lstrip("`"))]
        if marker == "&":
            return ";" if ";" not in tail else ""
        if marker == "[":
            closers = environment.get("public_link_closers")
            closing = closers.get(id(children)) if isinstance(closers, dict) else None
            return closing if isinstance(closing, str) else ""
        if marker == "<":
            return ">" if ">" not in tail else ""
        return ""
    return ""


def stable_markdown_projection(
    value: str, previous: str, *, protected_references: frozenset[str] = frozenset(),
) -> MarkdownPrefix:
    """推进可证明稳定的顶层和行内前缀；未决语义只扣住所属尾部。"""
    # 已发布的前字仅恢复分隔符的左右关系；哨兵阻止把行中片段误判为区块开头。
    prefix = "\ufffd" + previous if previous and previous not in "\r\n" else ""
    source = prefix + value
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # 未结束行的编号或列表标记仍可能成为列表；标记后的水平空白不能证明结构稳定。
    environment: dict[str, object] = {}
    tokens = _PARSER.parse(source, environment)
    if environment.get("references"):
        return MarkdownPrefix(0, MarkdownProjection("", (), None), None, "document", "", None)
    offsets = [0, *(match.end() for match in re.finditer(r"\r\n|\r|\n", source)), len(source)]
    groups: list[list[Token]] = []
    depth = 0
    for token in tokens:
        if not depth:
            groups.append([])
        groups[-1].append(token)
        depth += token.nesting
    selected: list[Token] = []
    end = 0
    paragraph_start: int | None = None
    pending_block = closing = ""
    content_indent: int | None = None
    for index, group in enumerate(groups):
        first, last = group[0], index == len(groups) - 1
        assert first.map is not None
        # 已结束区块中的字面标记不能被后续区块闭合；引用和 HTML 仍保留文档上下文。
        closed = not last or (first.type in {"heading_open", "hr"} and source.endswith(("\n", "\r")))
        open_line = bool(last and _OPEN_BLOCK_PREFIX.fullmatch(lines[-1]))
        if first.type == "fence":
            stable = _fence_closed(first) and first.map[1] < len(lines)
        elif last and (open_line or group[-1].type in {
            "bullet_list_close", "ordered_list_close", "blockquote_close", "table_close", "code_block",
        } or (first.type in {"heading_open", "hr"} and not source.endswith(("\n", "\r")))):
            stable = False
        else:
            stable = _stable_tokens(group, closed=closed, references=protected_references)
        if stable:
            selected.extend(group)
            paragraph_start = offsets[first.map[0]] if first.type == "paragraph_open" else None
            next_map = groups[index + 1][0].map if not last else None
            end = offsets[next_map[0]] if next_map is not None else len(source)
            continue
        pending_block = first.type
        closing = first.markup if first.type in {"fence", "bullet_list_open", "ordered_list_open"} else (
            _pending_inline_closing(group[1].children or [], environment) if first.type == "paragraph_open" else ""
        )
        if first.type in {"bullet_list_open", "ordered_list_open"}:
            content_indent = _list_content_indent(group, first.level)
            items = [position for position, token in enumerate(group)
                     if token.type == "list_item_open" and token.level == first.level + 1]
            boundary = 0
            for start, following in zip(items, items[1:], strict=False):
                if not _stable_tokens(group[start:following], closed=True, references=protected_references):
                    break
                boundary = following
            if boundary:
                following_item = group[boundary]
                assert following_item.map is not None
                selected.extend((*group[:boundary], group[-1]))
                end = offsets[following_item.map[0]]
                paragraph_start = None
        if first.type == "paragraph_open" and not open_line:
            inline = group[1]
            children, parts = _stable_inline_prefix(inline.children or [])
            raw = "".join(original for original, _ in parts)
            start = offsets[first.map[0]]
            raw_end = _inline_prefix_end(source, offsets, inline, raw) if raw else None
            if raw_end is not None:
                partial = copy(inline)
                partial.children = children
                selected.extend((first, partial, group[-1]))
                end = raw_end
                paragraph_start = start
                if not source[end:].strip():
                    pending_block = closing = ""
        break
    if end <= len(prefix):
        return MarkdownPrefix(0, MarkdownProjection("", (), None), None, pending_block, closing, content_indent)
    candidate = source[:end]
    projection = _project_tokens(candidate, selected)
    if prefix and not projection.text.startswith(prefix):
        return MarkdownPrefix(0, MarkdownProjection("", (), None), None, pending_block, closing, content_indent)
    # 保留来源可证的完整行内单元。文字片段中的安全切点能留下相同的两种视图上下文。
    inline_tokens = [token for token in selected if token.type == "inline"]
    parts = _stable_inline_prefix(inline_tokens[0].children or [])[1] if len(inline_tokens) == 1 else ()
    displayed = "".join(text for _, text in parts)
    if "".join(raw for raw, _ in parts) != candidate or displayed.strip() != projection.text:
        parts = ()
        displayed = projection.text
        displayed += candidate[len(candidate.rstrip()):]
    elif prefix:
        raw, text = parts[0]
        parts = (((raw[len(prefix):], text[len(prefix):]), *parts[1:])
                 if raw == text and len(raw) >= len(prefix) else ())
    return MarkdownPrefix(end - len(prefix), MarkdownProjection(
        displayed[len(prefix):], projection.attributes, parts or None,
    ), None if paragraph_start is None else max(0, paragraph_start - len(prefix)),
        pending_block, closing, content_indent)


def _project_tokens(value: str, tokens: list[Token], *, strip: bool = True) -> MarkdownProjection:
    """全文与稳定片段共用同一显示投影，不重复解析同一组 token。"""
    text: list[str] = []
    attributes: list[str] = []
    inline: list[Token] = []
    for token in tokens:
        if token.type == "inline":
            inline.append(token)
            for child in token.children or []:
                if child.type == "text":
                    text.append(_MARKED_ENTITY.sub(lambda match: unescape(match.group(0)), child.content))
                elif child.type in {"text_special", "code_inline", "html_inline"}:
                    text.append(child.content)
                elif child.type in {"softbreak", "hardbreak"}:
                    text.append("\n")
                elif child.type == "link_open":
                    title, href = child.attrGet("title"), child.attrGet("href")
                    if isinstance(title, str) and title:
                        attributes.append(title)
                    if isinstance(href, str) and href and _PUBLIC_URI.match(_URI_SPACE.sub("", href)):
                        attributes.append(href)
                # 图片整体不展示，不能把替代文字接入正文。
        elif token.type in {"fence", "code_block", "html_block"}:
            text.extend((token.content, "\n"))
        elif token.block and (token.nesting == -1 or token.type == "hr"):
            text.append("\n")
    rendered = "".join(text)
    if strip:
        rendered = rendered.strip()
    parts = _inline_parts(inline[0].children or []) if len(inline) == 1 else None
    if (parts is None or attributes or "".join(raw for raw, _ in parts) != value
            or "".join(display for _, display in parts) != rendered):
        parts = None
    return MarkdownProjection(rendered, tuple(attributes), parts)
