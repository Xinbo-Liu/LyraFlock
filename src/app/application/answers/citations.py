"""按 Markdown 行内引用绑定原片段身份，并只替换引用标记生成公开展示编号。"""

import re
from bisect import bisect_left
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import groupby

from markdown_it import MarkdownIt
from markdown_it.common.utils import normalizeReference
from markdown_it.helpers import parseLinkLabel
from markdown_it.rules_inline import StateInline, backtick, image, link
from markdown_it.utils import EnvType

from agent_contracts.tasks.models import (
    SourceCitation,
    TaskDirectQuote,
    TaskObservation,
)
from app.policies.markdown_output import SOURCE_CITATION_PATTERN, markdown_projection, parse_source_citation


def quote_body(quotes: Iterable[TaskDirectQuote]) -> str:
    """按选择次序排版原句或原格。只有同一来源的相邻引文共用脚注，仍须核对最终正文。"""
    lines = []
    for ref, group in groupby(quotes, key=lambda q: q.citation_id):
        text = "　".join(f"“{item.text}”" for item in group)
        lines.append(f"- {text} [^{ref}]")
    return "\n".join(lines)


def identifier_tokens(value: str) -> set[str]:
    """提取带数字的完整标记。单个数字也按完整编号匹配，不能借用其他编号或坐标的尾数。"""
    return {word for word in (item.rstrip(".") for item in re.findall(r"[A-Za-z0-9_+./-]+", value))
            if len(word) <= 128 and any(c.isdigit() for c in word)}


@dataclass(frozen=True, slots=True)
class AnswerCitation:
    """原标记的身份和位置。passage 是同一 Markdown 区块中由该组标记注明出处的正文范围。"""

    reference: str
    start: int
    end: int
    passage: tuple[int, int] = field(default=(0, 0), compare=False)


# 仅识别知识库支持的原件格式。裸扩展名和较长的单词不是对某份文件的指称。
_SOURCE_FILE_END = re.compile(r"(?<=[^\s.])\.(?:xlsx|docx|pdf|png|jpe?g)(?![a-z0-9_])", re.I | re.ASCII)
_FILE_INTRO = ("在", "见", "为", "是", "和", "及", "与", "或", "于", "据", "自", "从", "以", "查看", "文件名", "文件")


def cited_filenames_match(text: str, names: tuple[str, ...], quotes: Iterable[str]) -> bool:
    """逐处核对表格脚注前的显式文件名。已核过的原句可提到其他文件，不能给原句外的归属作证。"""
    if not _SOURCE_FILE_END.search(text):
        return True
    for quote in quotes:
        if _SOURCE_FILE_END.search(quote):
            for left, right in ("“”", '""', "「」", "『』"):
                text = text.replace(left + quote + right, " ")
    # 名称本身可以含多个后缀。从右侧核对完整名称，同一名称内的后缀只处理一次。
    boundary = len(text)
    labels = sorted(names, key=len, reverse=True)
    for match in reversed(tuple(_SOURCE_FILE_END.finditer(text))):
        if match.end() > boundary:
            continue
        for name in labels:
            start = match.end() - len(name)
            if not name or start < 0 or not text.startswith(name, start):
                continue
            # 不能把另一份更长文件名的尾部当成相同原件，例如“副本清单.xlsx”和“清单.xlsx”。
            if (not start or not (text[start - 1].isalnum() or text[start - 1] in "_-.")
                    or text.endswith(_FILE_INTRO, 0, start)):
                boundary = start
                break
        else:
            return False
    return True


def conflicting_table_filename(
    body: str, markers: tuple[AnswerCitation, ...], citations: Mapping[str, SourceCitation],
    knowledge: frozenset[str], quotes: tuple[TaskDirectQuote, ...],
) -> int | None:
    """按脚注共同覆盖的段落核对普通正文和结构化回答，返回首个不符段落的起点。"""
    for _, group in groupby(markers, lambda m: m.passage):
        bound = tuple(group)
        start, end = bound[0].passage
        refs = {m.reference for m in bound}
        if not any(citations[r].sheet and citations[r].row for r in refs & knowledge):
            continue
        names = tuple(citations[r].source_label or "" for r in refs)
        if not cited_filenames_match(body[start:end], names, (q.text for q in quotes if q.citation_id in refs)):
            return start
    return None


class CitationConflict(ValueError):
    """引用结构的冲突位置；错误不携带来源正文、身份或链接目标。"""

    def __init__(self, line: int) -> None:
        super().__init__("正文引用定义与实际来源冲突")
        self.line = line


class _CitationParser(MarkdownIt):
    def validateLink(self, url: str) -> bool:
        """链接结构由原生语法识别，公开目标的安全性由输出策略裁决。"""
        return True


def _code_span(state: StateInline, silent: bool) -> bool:
    """保留原生行内代码的分隔符位置，正文中的同名示例仍能逐处区分。"""
    start, count = state.pos, len(state.tokens)
    matched = backtick(state, silent)
    if len(state.tokens) > count and state.tokens[-1].type == "code_inline":
        state.tokens[-1].meta["span"] = (start, state.pos)
    return matched


def _link_span(state: StateInline, silent: bool) -> bool:
    """保留链接显示文字，记录链接目标、标题或第二个引用标签占用的原文位置。"""
    start = state.pos
    matched = link(state, silent)
    if matched and not silent and state.env.get("quote_source"):
        label_end = parseLinkLabel(state, start, True)
        if label_end >= 0 and label_end + 1 < state.pos:
            state.tokens[-1].meta["hidden"] = (label_end, state.pos)
    return matched


def _image_span(state: StateInline, silent: bool) -> bool:
    """工作台不显示图片语法内的替代文字。"""
    start = state.pos
    matched = image(state, silent)
    if matched and not silent and state.env.get("quote_source"):
        state.tokens[-1].meta["hidden"] = (start, state.pos)
    return matched


_MARKDOWN = _CitationParser("commonmark")
_MARKDOWN.inline.ruler.at("backticks", _code_span)
_MARKDOWN.inline.ruler.at("link", _link_span)
_MARKDOWN.inline.ruler.at("image", _image_span)
_MARKDOWN.inline.ruler.after("link", "source_citation", parse_source_citation)
CITED_ORIGIN = r"(?:取自|来自|来源于|引自|出自)"
_SOURCE_DEFINITION = re.compile(r"^ {0,3}\[\^([^\]\r\n]{1,256})\]:[ \t]*(\S[^\r\n]*)", re.M)
_DELIMITERS = re.compile(r"[`!\])]")


def _line_starts(text: str) -> list[int]:
    return [0, *(match.end() for match in re.finditer(r"\r\n?|\n", text)), len(text)]


def _delimiters(text: str, start: int, end: int, inline: str) -> dict[int, int]:
    """列表和块引文可能去掉行首前缀，按原顺序将行内分隔符对应回正文位置。"""
    local = [m.start() for m in _DELIMITERS.finditer(inline)]
    original = [m.start() for m in _DELIMITERS.finditer(text, start, end)]
    # 有序列表会从行内文本前移除 1) 等前缀，末尾的链接右括号仍按原位置匹配。
    original = original[max(0, len(original) - len(local)):]
    if len(local) != len(original) or any(inline[i] != text[j] for i, j in zip(local, original, strict=True)):
        return {}
    return dict(zip(local, original, strict=True))


def quote_source_text(text: str) -> str:
    """只在引文核对视图中等长遮去隐藏内容。全文解析保留段外定义和同源脚注原始偏移。"""
    if not any(marker in text for marker in ("](", "][", "]:")):
        return text
    env: EnvType = {"quote_source": True}
    lines = _line_starts(text)
    chars = list(text)
    for token in _MARKDOWN.parse(text, env):
        hidden = [child.meta["hidden"] for child in token.children or () if "hidden" in child.meta]
        if token.map and hidden:
            positions = _delimiters(text, lines[token.map[0]], lines[token.map[1]], token.content)
            if not positions:
                raise ValueError("Markdown 链接无法定位")
            for begin, stop in hidden:
                start, end = positions[begin], positions[stop - 1] + 1
                chars[start:end] = "\0" * (end - start)
    for definition in (*env.get("references", {}).values(), *env.get("duplicate_refs", ())):
        start, end = (lines[i] for i in definition["map"])
        chars[start:end] = "\0" * (end - start)
    return "".join(chars)


def answer_literal_ranges(text: str, *, blockquotes: bool = False) -> Iterator[tuple[str, int, int]]:
    """定位代码和按需识别的块引文，保留 Markdown 原字符位置。"""
    if not (blockquotes and ">" in text) and not any(marker in text for marker in ("`", "~~~", "    ", "\t")):
        return
    lines = _line_starts(text)
    for token in _MARKDOWN.parse(text):
        if not token.map:
            continue
        start, end = (lines[i] for i in token.map)
        if token.type in {"fence", "code_block"} or (blockquotes and token.type == "blockquote_open"):
            yield token.type, start, end
        elif spans := [item.meta["span"] for item in token.children or () if item.type == "code_inline"]:
            if not (ticks := _delimiters(text, start, end, token.content)):
                continue
            for begin, stop in spans:
                yield "code_inline", ticks[begin], ticks[stop - 1] + 1


def answer_code_ranges(text: str) -> Iterator[tuple[int, int]]:
    """数量核验使用的代码原区间，含多行行内代码、围栏与缩进代码。"""
    for _, start, end in answer_literal_ranges(text):
        yield start, end


def answer_block_lines(text: str) -> dict[int, tuple[int, int]]:
    """按原行返回正文起点和所属区块末端。列表编号属于排版，新标题结束前文的出处。"""
    lines = _line_starts(text)
    blocks: dict[int, tuple[int, int]] = {}
    for token in _MARKDOWN.parse(text):
        if not token.map:
            continue
        first, last = token.map
        if token.level == 0 and (token.type in {"fence", "code_block"} or
                                 token.nesting == 1 and token.type != "heading_open"):
            blocks.update((lines[i], (lines[i], lines[last])) for i in range(first, last))
        elif token.type == "list_item_open" and token.info:
            start, end = blocks[lines[first]]
            marker = token.info + token.markup
            offset = text.index(marker, start, lines[first + 1])
            blocks[lines[first]] = offset + len(marker), end
    return blocks


@dataclass(slots=True)
class AnswerHeading:
    """标题首行、后文起点及所属章节的终点均按 Markdown 原字符定位。"""

    start: int
    body_start: int
    scope_end: int
    title: str
    document_title: bool = False


def answer_heading_ranges(text: str, *, document_title: str | None = None) -> list[AnswerHeading]:
    """按原序返回 Markdown 标题的起点、后文起点、范围终点和行内原文。"""
    lines = _line_starts(text)
    tokens = _MARKDOWN.parse(text)
    containers: list[tuple[int, int, list[tuple[int, AnswerHeading]]]] = [(-1, len(text), [])]
    ranges: list[AnswerHeading] = []
    for index, token in enumerate(tokens):
        if token.nesting < 0:
            if containers[-1][0] == token.level:
                containers.pop()
            continue
        if not token.map:
            continue
        if token.type != "heading_open":
            if token.nesting > 0:
                containers.append((token.level, lines[token.map[1]], []))
            continue
        _, scope_end, headings = containers[-1]
        boundary = lines[token.map[0]]
        level = int(token.tag[1:])
        while headings and headings[-1][0] >= level:
            _, previous = headings.pop()
            previous.scope_end = boundary
        body_start = lines[token.map[1]]
        envelope = False
        if token.level == 0 and document_title is not None:
            envelope = level == 1 and markdown_projection(text[boundary:body_start]).text == document_title
            document_title = None
        heading = AnswerHeading(boundary, body_start, scope_end, tokens[index + 1].content, envelope)
        headings.append((level, heading))
        ranges.append(heading)
    return ranges


def answer_prose_blocks(text: str, *, headings: bool = True) -> Iterator[tuple[int, str]]:
    """取得作者正文的原字符区间，排除 Markdown 引用块和代码块，核对陈述时可排除标题。"""
    lines = _line_starts(text)
    quote_depth = 0
    tokens = _MARKDOWN.parse(text)
    for index, token in enumerate(tokens):
        if token.tag == "blockquote":
            quote_depth += token.nesting
        elif (token.type == "inline" and not quote_depth and token.map
              and (headings or tokens[index - 1].type != "heading_open")):
            start, end = (lines[i] for i in token.map)
            yield start, text[start:end]


def preserve_list_structure(text: str, retained: list[str]) -> bool:
    """移除整项后沿用原有序列表的起始编号。仍有子项或后续段落时交回作者修订。"""
    orders: dict[int, tuple[int, bool]] = {}
    for token in _MARKDOWN.parse(text):
        if token.type == "ordered_list_open":
            orders[token.level + 1] = int(str(token.attrs.get("start", 1))), False
        elif token.type == "ordered_list_close":
            orders.pop(token.level + 1)
        elif token.type == "list_item_open" and token.map:
            first, end = token.map
            line = retained[first]
            if not line and any(row.strip() for row in retained[first + 1:end]):
                return False
            if token.info and token.level in orders:
                ordinal, moved = orders[token.level]
                if line and moved:
                    start = line.index(token.info + token.markup)
                    retained[first] = line[:start] + str(ordinal) + line[start + len(token.info):]
                orders[token.level] = ordinal + bool(line), moved or not line
    return True


def quote_positions(text: str, quote: str, passage: tuple[int, int]) -> Iterator[int]:
    """在已统一空格的正文中定位引文；跨区块引文的末字须在同源脚注范围内。"""
    start, end = passage
    pos = text.find(quote, max(0, start - len(quote) + 1), end)
    while pos >= 0 and quote:
        yield pos
        pos = text.find(quote, pos + len(quote), end)


def contains_direct_quote(text: str, quote: str, passages: Iterable[tuple[int, int]] | None = None) -> bool:
    """逐字比较仅等价处理普通空格与不换行空格。"""
    text, quote = text.replace("\u00a0", " "), quote.replace("\u00a0", " ")
    if passages is None:
        return quote in text
    return any(next(quote_positions(text, quote, p), None) is not None for p in passages)


def cited_quote_ranges(text: str, quotes: tuple[TaskDirectQuote, ...],
                       passages: Mapping[str, list[tuple[int, int]]]) -> Iterator[tuple[int, int]]:
    """逐一给出同源脚注范围内的逐字引文区间，保留原始偏移与各段独立边界。"""
    normalized = text.replace("\u00a0", " ")
    for q in quotes:
        literal = q.text.replace("\u00a0", " ")
        for passage in passages.get(q.citation_id, ()):
            for pos in quote_positions(normalized, literal, passage):
                yield pos, pos + len(literal)


def without_cited_quotes(text: str, quotes: tuple[TaskDirectQuote, ...],
                         passages: Mapping[str, list[tuple[int, int]]]) -> str:
    """只遮去脚注已绑定的逐字引述，同一句在未引用处仍是作者自己的陈述。"""
    chars = list(text)
    for start, end in cited_quote_ranges(text, quotes, passages):
        chars[start:end] = re.sub(r"[^\r\n]", " ", text[start:end])
    return "".join(chars)


def observed_source_citations(observations: Iterable[TaskObservation]) -> tuple[dict[str, SourceCitation], set[str]]:
    """仅成功观察的唯一原文可用于证据核验。"""
    citations: dict[str, SourceCitation] = {}
    conflicts: set[str] = set()
    for observation in observations:
        if observation.status == "success":
            index_citations(citations, conflicts, observation.citations)
    return citations, conflicts


def index_citations(
    citations: dict[str, SourceCitation], conflicts: set[str], sources: Iterable[SourceCitation],
) -> None:
    """重复原文可重放。同一标识出现不同内容后，后续读取也不能单方面解除歧义。"""
    for source in sources:
        ref = source.citation_id
        if ref not in conflicts and citations.setdefault(ref, source) != source:
            conflicts.add(ref)
            del citations[ref]


def parse_cited_body(
    text: str, citations: Mapping[str, SourceCitation], protected: frozenset[str],
) -> tuple[str, tuple[AnswerCitation, ...]]:
    """核对末尾来源清单，并返回同一份正文及其中的真实行内引用。"""
    if "]:" not in text or "[^" not in text:
        return text, answer_citations(text, protected_references=protected)
    lines = re.split(r"(?<=\n)|(?<=\r)(?!\n)", text)
    env: EnvType = {}
    tokens = _MARKDOWN.parse(text, env)
    # CommonMark 单行链接定义，以及标签含空格时仍作为普通文字呈现的引用清单。代码示例保留。
    visible = {d["map"][0] for d in (*env.get("references", {}).values(), *env.get("duplicate_refs", ()))
               if d["map"][1] == d["map"][0] + 1}
    for token in tokens:
        if (token.type == "inline" and token.level == 1 and token.map and token.children
                and all(child.type in {"text", "softbreak", "source_citation"} for child in token.children)):
            visible.update(range(*token.map))
    refs: dict[str, int] = {}
    first = len(lines)
    for index in reversed(range(len(lines))):
        line = lines[index].rstrip("\r\n")
        if not line.strip():
            first = index
            continue
        definition = _SOURCE_DEFINITION.fullmatch(line)
        if not definition or index not in visible:
            break
        ref, description = definition[1], definition[2].rstrip()
        source = citations.get(ref)
        if (source is None or source.requires_context or not source.source_label or not any(
            description in (f"{source.source_label}（{identity}）", f"{source.source_label} ({identity})",
                            f"{source.source_label}({identity})")
            for identity in (source.source_ref, source.source_version_ref)
        )):
            raise CitationConflict(index + 1)
        refs[ref] = index + 1
        first = index
    body = "".join(lines[:first]).rstrip("\r\n") if refs else text
    markers = answer_citations(body, protected_references=protected)
    missing = refs.keys() - {marker.reference for marker in markers}
    if missing:
        raise CitationConflict(min(refs[ref] for ref in missing))
    return body, markers


def answer_citations(text: str, *, protected_references: frozenset[str] = frozenset()) -> tuple[AnswerCitation, ...]:
    """同次解析核对来源身份未被链接定义占用，再将真实行内引用映射回原文字符范围。"""
    candidates = tuple(AnswerCitation(match[2], match.start(1), match.end(1))
                       for match in SOURCE_CITATION_PATTERN.finditer(text))
    if not candidates and not protected_references:
        return ()
    environment: EnvType = {}
    tokens = _MARKDOWN.parse(text, environment)
    definitions = environment.get("references", {})
    # 定义可能吞掉全部行内引用；必须在零引用返回及未使用来源收敛之前核对。
    conflicts = [definitions[label]["map"][0] + 1 for reference in protected_references
                 if (label := normalizeReference(f"^{reference}")) in definitions]
    if conflicts:
        raise CitationConflict(min(conflicts))
    if not candidates:
        return ()
    starts = tuple(candidate.start for candidate in candidates)
    lines = _line_starts(text)
    selected: list[AnswerCitation] = []
    for token in tokens:
        citations = tuple(child for child in token.children or () if child.type == "source_citation")
        if not citations:
            continue
        if token.map is None:
            raise ValueError("无法定位 Markdown 引用原文")
        first = bisect_left(starts, lines[token.map[0]])
        last = bisect_left(starts, lines[token.map[1]])
        source = candidates[first:last]
        inline = tuple(SOURCE_CITATION_PATTERN.finditer(token.content))
        # 代码、HTML 和链接中的候选也参与对应；只选择原生行内引用 token。
        # NUL 沿原生 normalize 等长替换，原文字符位置保持不变。
        if tuple(match[1] for match in inline) != tuple(
            text[item.start:item.end].replace("\0", "\ufffd") for item in source
        ):
            raise ValueError("Markdown 引用原文与行内位置不一致")
        positions = {match.start(1): item for match, item in zip(inline, source, strict=True)}
        previous_end = lines[token.map[0]]
        passage = (previous_end, previous_end)
        for index, child in enumerate(citations):
            marker = positions[child.meta["start"]]
            if index == 0 or text[previous_end:marker.start].strip(" \t,，、"):
                passage = (previous_end, marker.start)
            selected.append(AnswerCitation(marker.reference, marker.start, marker.end, passage))
            previous_end = marker.end
    return tuple(sorted(selected, key=lambda item: item.start))


def cited_passages(
    body: str, sources: tuple[SourceCitation, ...],
) -> Iterator[tuple[int, str, str, tuple[SourceCitation, ...]]]:
    """按已编号的真实脚注交付其正文、标记和所指片段。"""
    for (start, end), markers in groupby(answer_citations(body), key=lambda item: item.passage):
        group = tuple(markers)
        yield start, body[start:end], body[end:group[-1].end], tuple(sources[int(m.reference) - 1] for m in group)


def number_answer_citations(text: str, markers: tuple[AnswerCitation, ...], references: tuple[str, ...]) -> str:
    """按来源列表编号，并确认每处编号仍绑定原位置；其他正文逐字保留。"""
    numbers = {reference: index + 1 for index, reference in enumerate(references)}
    parts: list[str] = []
    expected: list[AnswerCitation] = []
    position, offset = 0, 0
    for marker in markers:
        number = str(numbers[marker.reference])
        rendered = f"[^{number}]"
        start = marker.start + offset
        expected.append(AnswerCitation(number, start, start + len(rendered)))
        parts.extend((text[position:marker.start], rendered))
        offset += len(rendered) - (marker.end - marker.start)
        position = marker.end
    parts.append(text[position:])
    numbered = "".join(parts)
    if numbered != text and answer_citations(numbered) != tuple(expected):
        raise ValueError("展示编号与 Markdown 链接定义冲突")
    return numbered
