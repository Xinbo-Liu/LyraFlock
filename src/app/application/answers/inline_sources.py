"""将作者的正文或逐项判断绑定到本次可见的原片段，生成独立于展示编号的引用声明。"""

import re
from bisect import bisect_left
from collections.abc import Collection, Mapping
from typing import Literal

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.tasks.models import (
    ANSWER_CITATIONS_MAX,
    ANSWER_DIRECT_QUOTES_MAX,
    CITATION_QUOTE_MAX_CHARS,
    PUBLIC_ANSWER_TEXT_MAX_CHARS,
    SourceCitation,
    TaskAnswerDeclaration,
    TaskDirectQuote,
    TaskObservation,
    TaskValidationIssue,
)
from app.application.answers.citations import (
    answer_citations,
    answer_literal_ranges,
    cited_filenames_match,
    contains_direct_quote,
    identifier_tokens,
    observed_source_citations,
)
from app.application.answers.evidence import INSUFFICIENT_EVIDENCE
from app.application.answers.quantities import bound_dimensions, explicit_dimensions

_QUOTE_MARK = re.compile('[“”"「」『』]')
_QUOTE_TEXT = r'([^“”"「」『』\r\n]+)'
_INLINE_QUOTE = re.compile("|".join(left + _QUOTE_TEXT + right for left, right in ('“”', '""', '「」', '『』')))


def inline_quotations(text: str, citation_starts: list[int] | None = None) -> list[tuple[str, int]] | int:
    """返回正文引语及右界，或需要显式声明的位置。无脚注的引用块仍按作者正文核验。"""
    if ">" not in text and not _QUOTE_MARK.search(text):
        return []
    masked = None
    for kind, start, end in answer_literal_ranges(text, blockquotes=True):
        if kind == "blockquote_open":
            # 结构化陈述整项都选有来源；普通正文只有块内脚注才将这个引用块归给原件。
            if citation_starts is None:
                return start
            index = bisect_left(citation_starts, start)
            if index < len(citation_starts) and citation_starts[index] < end:
                return start
            continue
        if masked is None:
            masked = list(text)
        masked[start:end] = "\n" * (end - start)
    if masked is not None:
        text = "".join(masked)
    quotes = []
    offset = 0
    for match in _INLINE_QUOTE.finditer(text):
        if stray := _QUOTE_MARK.search(text, offset, match.start()):
            return stray.start()
        quotes.append((next(group for group in match.groups() if group is not None), match.end()))
        offset = match.end()
    if stray := _QUOTE_MARK.search(text, offset):
        return stray.start()
    return quotes


def statement_schema(
    shown: Collection[str], *, forms: tuple[str, ...] = (), assess_coverage: bool = False,
) -> str:
    """限定可见原文。选定知识资料时，先区分能够回答、需要补读和依据不足。"""
    fields: dict[str, object] = {}
    if forms:
        fields["form"] = {"type": "string", "enum": list(forms),
                          "description": ("保留转述，不可把整句原文当作转述。" if forms == ("paraphrase",)
                                          else "转述用 paraphrase。逐字引用用 quote，text 填连续原文或留空摘录整段。")}
    fields["source"] = {"type": "string", "enum": list(shown)}
    if assess_coverage:
        fields["subject"] = {"type": "string", "maxLength": 128}
    fields["text"] = {"type": "string"}
    statement = {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}
    if assess_coverage:
        fields["field"] = {"type": "string", "minLength": 1, "maxLength": 128,
                           "description": "有明确字段时，填写用户和同条原文共同写出的完整字段名称。"}
    properties: dict[str, object] = {}
    if assess_coverage:
        # 用单个互斥的结果表达判断，避免先承诺依据不足、随后又提交有效陈述。
        properties["result"] = {"anyOf": [
            {"type": "array", "items": statement, "minItems": 1, "maxItems": 256},
            {"type": "string", "enum": ["insufficient", "read_more"]},
        ]}
    else:
        properties["statements"] = {"type": "array", "items": statement}
    return dumps_canonical_json({"type": "object", "properties": properties,
                                 "required": list(properties), "additionalProperties": False})


def _statement_quotes(text: str, passage: str, filename: str | None) -> tuple[str, list[str]] | None:
    """文件名仅可匹配本行的原件元数据。确实出现在正文里的引文一律保留。"""
    found = inline_quotations(text)
    if isinstance(found, int):
        return None
    quotes: list[str] = []
    labels: list[tuple[int, int]] = []
    for quote, end in found:
        if contains_direct_quote(passage, quote):
            quotes.append(quote)
        elif quote == filename:
            labels.append((end - len(quote) - 2, end))
        else:
            return None
    if labels:
        # 文件名与自动添加的前缀使用相同格式。替换前后不能让其他文字进入代码区间。
        spans = [(start, end) for _, start, end in answer_literal_ranges(text)]
        chars = list(text)
        for start, end in labels:
            chars[start] = chars[end - 1] = "`"
        text = "".join(chars)
        if [(start, end) for _, start, end in answer_literal_ranges(text)] != sorted(spans + labels):
            return None
    return text, quotes


def _subject_matches(subject: str, context: tuple[str, ...], passage: str) -> bool:
    """核对用户所指的对象。允许编号和名称换序，不把文件名当成与正文冲突的证据。"""
    def codes(value: str) -> set[str]:
        return {v for v in identifier_tokens(value) if any(c.isalpha() for c in v)}

    goal = context[0].casefold()
    subject, passage = subject.casefold(), passage.casefold()
    requested = codes(goal)
    actual = codes(passage)
    if requested and requested.isdisjoint(actual):
        return False
    if not subject:
        return requested <= actual
    if named := codes(subject):
        # 编号要逐字匹配，随编号一起给出的名称也必须能从同一问句或明确回指中找到。
        return named <= actual and any(
            named <= codes(text) and all(part in text for part in subject.split())
            for text in (item.casefold() for item in context)
        )
    return subject in passage and any(subject in item.casefold() for item in context)


def _original_sentence(text: str, passage: str) -> bool:
    """只核实完整连续句界。不得从否定或带条件的句子中截取局部当作独立结论。"""
    pairs = {"“": "”", '"': '"', "「": "」", "『": "』"}
    if text and text[0] in pairs and text.endswith(pairs[text[0]]):
        text = text[1:-1]
    if not text.strip():
        return False
    start = r"(?:^|(?<=[。！？!?；;\n])|(?<=\.)[ \t])[ \t]*"
    end = r"(?=[ \t]*(?:[。！？!?；;\n]|$)|\.(?:\s|$))" if text[-1] not in "。！？!?；;" else ""
    if text.endswith("."):
        end = r"(?=\s|$)"
    return re.search(start + re.escape(text) + end, passage) is not None


def _same_statement(text: str, passage: str) -> bool:
    """只拦截整段照抄的转述声明。空白或句末标点的变化不能把原文变成转述。"""
    marks = '“”"「」『』'
    endings = marks + "。！？.!?"
    return "".join(text.split()).lstrip(marks).rstrip(endings) == "".join(passage.split()).lstrip(marks).rstrip(endings)


def sourced_statements(
    answer: str, markers: Mapping[str, str], originals: Mapping[str, tuple[str, str]],
    observations: tuple[TaskObservation, ...], *, cover_all_sources: bool = True, forms: tuple[str, ...] = (),
    selected_context: tuple[str, ...] = (),
) -> tuple[str, TaskAnswerDeclaration] | Literal["needs_evidence"] | None:
    """将作者的陈述绑定到实际选用的片段，原文与数量仍须通过最终核验。"""
    try:
        document = loads_strict_json(answer)
        expected = {"result"} if selected_context else {"statements"}
        if not markers or not isinstance(document, dict) or document.keys() != expected:
            return None
        statements = document["result" if selected_context else "statements"]
        if selected_context:
            if statements == "insufficient":
                return (INSUFFICIENT_EVIDENCE, TaskAnswerDeclaration(
                    limitations=("尚未取得可核实的答案，不能据此判断其他内容中是否有相关记录。",)))
            if statements == "read_more":
                return "needs_evidence"
        if not isinstance(statements, list) or len(statements) > 256:
            return None
        if not statements:
            return None if selected_context else "needs_evidence"
        # 标题、正文和数值共用成功观察的同一版本。冲突的标识不按出现次序取舍。
        observed, conflicts = observed_source_citations(observations)
        passages = {key: c.quote for key, c in observed.items() if c.quote and not c.requires_context
                    and originals.get(key) == (c.source_ref, c.source_version_ref)}
        dimensions = explicit_dimensions(selected_context[0]) if selected_context else set()
        selected_lines: set[tuple[str, str]] = set()
        refs: list[str] = []
        quotes: list[TaskDirectQuote] = []
        lines: list[str] = []
        table_names = {
            c.citation_id: c.source_label for item in observations for c in item.citations
            if item.tool_ref == "knowledge.search" and item.status == "success" and not forms
            and c.sheet and c.row and c.quote and not c.requires_context and not c.interpretation
            and c.source_label and c.source_label.isprintable()
            and c.source_label == c.source_label.strip() and "`" not in c.source_label and "[^" not in c.source_label
            and originals.get(c.citation_id) == (c.source_ref, c.source_version_ref)
        }
        multiple_files = len(set(originals.values())) > 1
        keys = {"form", "text", "source"} if forms else {"text", "source"}
        if selected_context:
            keys.add("subject")
        for statement in statements:
            if not isinstance(statement, dict) or not (statement.keys() == keys or (
                    selected_context and statement.keys() == keys | {"field"})):
                return None
            text, source = statement["text"], statement["source"]
            if not isinstance(text, str) or not isinstance(source, str) or source not in markers:
                return None
            ref = markers[source]
            if ref in conflicts:
                return None
            # 整段引用由服务端从原文填入。数值核对和最终正文必须使用同一段文字。
            if forms and statement["form"] == "quote" and not text:
                text = passages.get(ref, "")
            if selected_context:
                subject = statement["subject"]
                if (not isinstance(subject, str) or subject != subject.strip() or len(subject) > 128
                        or ref not in passages):
                    return None
                if not _subject_matches(subject, selected_context, passages[ref]):
                    return None
                field = statement.get("field", "")
                if "field" in statement and (not isinstance(field, str) or not field.strip() or len(field) > 128
                        or field not in selected_context[0] or field not in passages[ref] or field not in text):
                    return None
                verified = bound_dimensions(text, passages[ref], question=selected_context[0],
                                            subject=subject, field_name=field)
                if verified is None or (not verified and not _original_sentence(text, passages[ref])):
                    return None
                dimensions.difference_update(verified)
            if forms:
                form = statement["form"]
                if form not in forms:
                    return None
                passage = passages.get(ref, "")
                if form == "quote":
                    if (not text.strip() or text not in passage or len(text) > CITATION_QUOTE_MAX_CHARS
                            or _QUOTE_MARK.search(text)):
                        return None
                    text = f"“{text}”"
                elif form != "paraphrase" or _same_statement(text, passage):
                    return None
            if not text.strip() or text != text.strip() or len(text.splitlines()) != 1 or "[^" in text:
                return None
            name = table_names.get(ref)
            resolved = _statement_quotes(text, passages.get(ref, ""), name)
            if resolved is None:
                return None
            text, extracted = resolved
            if name and not cited_filenames_match(text, (name,), extracted):
                return None
            if selected_context:
                # 同一片段的一句原文可能覆盖多个所问字段。先逐项核对对象和读数，再合并相同的展示行。
                if (ref, text) in selected_lines:
                    continue
                selected_lines.add((ref, text))
            if len(quotes) + len(extracted) > ANSWER_DIRECT_QUOTES_MAX:
                return None
            quotes.extend(TaskDirectQuote(citation_id=ref, text=q) for q in extracted)
            refs.append(ref)
            prefix = f"`{name}` " if multiple_files and name and name not in text else ""
            lines.append(f"- {prefix}{text} [^{ref}]")
        result = "\n".join(lines)
        if (dimensions or len(result) > PUBLIC_ANSWER_TEXT_MAX_CHARS
                or any(ref not in originals for ref in refs)
                or cover_all_sources and {originals[ref] for ref in refs} != set(originals.values())
                or [marker.reference for marker in answer_citations(result)] != refs):
            return None
        return result, TaskAnswerDeclaration(citation_ids=tuple(dict.fromkeys(refs)), direct_quotes=tuple(quotes))
    except ValueError:
        return None


def source_markers(
    observations: tuple[TaskObservation, ...], originals: Mapping[str, tuple[str, str]],
) -> dict[str, str]:
    """按同版片段首次出现的位置分配稳定的短脚注，避开已占用的真实来源身份。"""
    if not originals:
        return {}
    identities = {c.citation_id for item in observations for c in item.citations}
    markers: dict[str, str] = {}
    for group, observation in enumerate(observations, 1):
        for index, citation in enumerate(observation.citations, 1):
            alias = f"s{group}.{index}"
            if (alias not in identities
                    and originals.get(citation.citation_id) == (citation.source_ref, citation.source_version_ref)):
                markers.setdefault(citation.citation_id, alias)
    return markers


def declared_markers(observations: tuple[TaskObservation, ...], selected: Collection[str]) -> dict[str, str]:
    """拟稿和交付共用选定来源的短脚注。不可见、歧义和未选来源没有可用别名。"""
    if not selected:
        return {}
    originals, _ = observed_source_citations(observations)
    return source_markers(observations, {
        ref: (c.source_ref, c.source_version_ref) for ref in selected if (c := originals.get(ref))
        and not c.requires_context and (c.quote or c.interpretation)
    })


def _ocr_block(citation: SourceCitation) -> bool:
    """核对单图文字块的实际页码和定位，排除普通附件和缺少位置的片段。"""
    if not citation.quote or citation.interpretation:
        return False
    try:
        locator = loads_strict_json(citation.locator)
    except ValueError:
        return False
    return bool(isinstance(locator, dict) and locator.get("locator_kind") == "attachment"
                and locator.get("method") == "ocr" and type(locator.get("page")) is int and locator["page"] == 1
                and isinstance(box := locator.get("bbox"), list) and len(box) == 4
                and all(type(value) is int and value >= 0 for value in box)
                and box[0] < box[2] and box[1] < box[3])


def visual_statement_markers(
    observations: tuple[TaskObservation, ...], originals: Mapping[str, tuple[str, str]],
) -> dict[str, str]:
    """逐项转述只用于一次完整的 OCR 读取。看图依据须从原始回执取回。"""
    if len(observations) != 1 or len(set(originals.values())) != 1:
        return {}
    item, = observations
    if (item.tool_ref != "attachment.read" or item.status != "success" or item.required_disclosures
            or item.limitations or item.data.get("next_read") or item.calculations or item.reread_of
            or not item.citations or len(item.citations) > 32
            or any(c.requires_context or originals.get(c.citation_id) != (c.source_ref, c.source_version_ref)
                   for c in item.citations)):
        return {}
    if item.data.get("visual_attempt"):
        return {}
    if (item.data.get("images") != {"total": 1, "read": 1}
          or item.data.get("offset") != 0 or item.data.get("page") != 1
          or not all(_ocr_block(c) for c in item.citations)):
        return {}
    return {f"[^{alias}]": ref for ref, alias in source_markers(observations, originals).items()}


def bind_answer_markers(answer: str, short_refs: Mapping[str, str]) -> str:
    """只展开 Markdown 中实际采用的短脚注，原始依据、普通正文和代码内容沿用原文。"""
    aliases = {alias: ref for ref, alias in short_refs.items()}
    if not aliases:
        return answer
    try:
        markers = answer_citations(answer)
        parts: list[str] = []
        start = 0
        for marker in markers:
            parts.extend((answer[start:marker.start],
                          f"[^{aliases.get(marker.reference, marker.reference)}]"))
            start = marker.end
        parts.append(answer[start:])
        result = "".join(parts)
        if result != answer and tuple(item.reference for item in answer_citations(result)) != tuple(
            aliases.get(item.reference, item.reference) for item in markers
        ):
            return answer
        return result
    except ValueError:
        return answer


def inline_declaration(
    answer: str, originals: Mapping[str, tuple[str, str]], observations: tuple[TaskObservation, ...],
    *, cover_all_sources: bool = True,
) -> TaskAnswerDeclaration | TaskValidationIssue:
    """从实际脚注和逐字原文形成声明。无法绑定时定位作者需要修订的正文。"""
    def issue(code: str, message: str, offset: int | None = None) -> TaskValidationIssue:
        line = len(re.findall(r"\r\n?|\n", answer[:offset])) + 1 if offset is not None else None
        return TaskValidationIssue(code=code, field="answer", message=message, line_number=line)

    try:
        markers = answer_citations(answer)
    except ValueError:
        return issue("citation_conflict", "请将可见原文的脚注直接写在正文，移除冲突的链接定义。")
    selected = tuple(dict.fromkeys(marker.reference for marker in markers))
    if unknown := next((m for m in markers if m.reference not in originals), None):
        return issue("citation_unknown", "此行脚注无法对应本轮原件。请采用相应原文的 answer_marker。", unknown.start)
    if (not selected or len(selected) > ANSWER_CITATIONS_MAX
            or cover_all_sources and {originals[ref] for ref in selected} != set(originals.values())):
        return issue("citation_required", "请在各份材料的事实、原数值和单位后紧跟该段的 answer_marker。"
                     "不要把脚注集中列在文末。")
    quotes: list[TaskDirectQuote] = []
    starts = [marker.start for marker in markers]
    extracted = inline_quotations(answer, starts)
    if isinstance(extracted, int):
        return issue("inline_quote_structure", "逐字引语请使用成对引号和原文脚注。"
                     "已标出处的块引文、跨代码或嵌套引语可改为转述或显式声明。", extracted)
    if extracted:
        passages = {c.citation_id: c.quote for item in observations for c in item.citations if c.quote}
        for quote, end in extracted:
            index = bisect_left(starts, end)
            refs: tuple[str, ...] = selected if len(selected) == 1 else ()
            if index < len(markers):
                marker = markers[index]
                gap = answer[end:marker.start]
                if not gap.strip("。！？!?；;. \t"):
                    gap = ""
                if not re.search(r"[。！？!?；;\r\n]|\.(?:\s|$)", gap):
                    refs = tuple(m.reference for m in markers[index:] if m.passage == marker.passage)
            reference = next((ref for ref in refs if contains_direct_quote(passages.get(ref, ""), quote)), None)
            if (reference is None or not quote.strip() or len(quote) > CITATION_QUOTE_MAX_CHARS
                    or len(quotes) == ANSWER_DIRECT_QUOTES_MAX):
                offset = end - len(quote) - 1
                return issue("inline_quote_unbound", "该行引语不能绑定到实际所引原文。请核对原句和对应脚注。", offset)
            quotes.append(TaskDirectQuote(citation_id=reference, text=quote))
    return TaskAnswerDeclaration(citation_ids=selected, direct_quotes=tuple(quotes))
