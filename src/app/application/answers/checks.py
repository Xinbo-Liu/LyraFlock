"""校验智能体明确采用的逐项原文声明。核验不会按提问措辞自动增删项目。"""

import re
from collections.abc import Mapping

from agent_contracts.tasks.models import (
    PUBLIC_ANSWER_TEXT_MAX_CHARS,
    AnswerCheck,
    SourceCitation,
    TaskAnswerDeclaration,
    TaskDirectQuote,
    TaskFinish,
    TaskValidationIssue,
)
from app.application.answers.citations import contains_direct_quote
from app.application.answers.quantities import checked_quote_display
from app.application.answers.source_statements import evidence_statements
from app.policies.markdown_output import markdown_append_separator, markdown_literal, markdown_paragraph_texts


def _contains_name(text: str, name: str) -> bool:
    """编号和外文字段仅接受完整词元，不能在较长的另一标识中截取。"""
    token = r"[a-zA-Z0-9_-]"
    left = f"(?<!{token})" if re.match(token, name[:1]) else ""
    right = f"(?!{token})" if re.match(token, name[-1:]) else ""
    return bool(name and re.search(left + re.escape(name) + right, text))


def verify_checks(
    declaration: TaskAnswerDeclaration, statements: tuple[str, ...], citations: Mapping[str, SourceCitation],
) -> TaskValidationIssue | None:
    """事项名须可回指用户原话，每个已核对项须直接绑定包含同一字段的完整原句。"""
    if not declaration.checks:
        return None
    quotes = declaration.direct_quotes
    if declaration.document is None and declaration.calculations:
        return TaskValidationIssue(code="check_calculation_unsupported", field="calculations",
            message="按原句列示的答复不包含推算结果。请在普通正文中说明计算和依据。")
    used: set[int] = set()
    for index, check in enumerate(declaration.checks):
        if (check.name != check.name.strip() or len(check.name.splitlines()) != 1
                or not any(_contains_name(text, check.name) for text in statements)):
            return TaskValidationIssue(code="check_outside_request", field="checks", index=index,
                message="事项名须选自本轮用户消息中的单行文字。无法对应时可改用有出处的普通正文。")
        invalid = [str(pos) for pos in check.quotes if pos >= len(quotes)]
        if invalid:
            if quotes:
                valid = "0" if len(quotes) == 1 else f"0 至 {len(quotes) - 1}"
                hint = f"本次 direct_quotes 有 {len(quotes)} 条原句，可用序号为 {valid}。请按原句顺序重新核对。"
            else:
                hint = "本次 direct_quotes 为空，没有可用序号。请先提交对应原句，缺证项的 quotes 填 []。"
            return TaskValidationIssue(code="check_quote_unknown", field="checks", index=index,
                message=f"checks[{index}].quotes 中的序号 {'、'.join(invalid)} 无效。" + hint)
        for pos in check.quotes:
            item = quotes[pos]
            source = citations.get(item.citation_id)
            if (not source or not source.quote or source.requires_context or source.interpretation
                    or not _contains_name(item.text, check.name)
                    or not any(contains_direct_quote(item.text, sentence)
                               and _contains_name(sentence, check.name)
                               for sentence in evidence_statements(source.quote))):
                return TaskValidationIssue(code="check_source_missing", field="checks", index=index,
                    message="事项与原句必须来自同一条原文，保留原句条件与限定。依据不足时留空该项 quotes。")
            used.add(pos)
    if used != set(range(len(quotes))):
        return TaskValidationIssue(code="check_quote_unused", field="direct_quotes",
            message="只声明明确关联事项的原句，每条原句须由相应的事项采用。")
    return None


def omitted_checks(scope: tuple[str, ...], checks: tuple[AnswerCheck, ...]) -> tuple[str, ...]:
    """仅按明确登记的事项核对范围。引文里出现同名文字不代表已回答该项。"""
    declared = {item.name for item in checks}
    return tuple(name for name in scope if name not in declared)


def check_gap(checks: tuple[AnswerCheck, ...], omitted: tuple[str, ...] = ()) -> str:
    """合并本次明确缺证及改稿漏列的事项，保留各自的声明顺序。"""
    missing = [*(item.name for item in checks if not item.quotes), *omitted]
    return "尚未核实" + "、".join(missing) + "。" if missing else ""


def with_check_notes(body: str, *, scope: tuple[str, ...], gap: str, document: bool) -> str:
    """将报告范围及缺项放入可见正文。文档使用列表，避免改变已确认的自然段数。"""
    notes = []
    if scope and (document or len(scope) > 1):
        notes.append("核查范围包括" + "、".join(scope) + "。")
    if gap:
        notes.append(gap)
    if not notes:
        return body
    existing = markdown_paragraph_texts(body)
    added = [text for item in notes if (text := markdown_literal(item)) not in existing]
    if not added:
        return body
    extra = "\n".join("- " + text for text in added) if document else "\n\n".join(added)
    return body + markdown_append_separator(body) + extra


def cited_quote_body(
    quotes: tuple[TaskDirectQuote, ...], statements: tuple[str, ...], display_units: Mapping[str, str] | None,
) -> str:
    """按每条已采用原句的真实出处列示原话，并保留用户明确要求的等值单位。"""
    parts = []
    for quote in quotes:
        footnote = f"[^{quote.citation_id}]"
        if display := checked_quote_display(quote.text, statements, display_units=display_units):
            parts.append(display + footnote)
        parts.append(f"“{quote.text}”{footnote}")
    return "\n\n".join(parts)


def checked_answer(
    declaration: TaskAnswerDeclaration, statements: tuple[str, ...], *, display_units: Mapping[str, str] | None = None,
) -> TaskFinish | TaskValidationIssue:
    """按已声明的原句与缺项生成正文，随后仍须通过来源与内容校验。"""
    gap = check_gap(declaration.checks)
    limits = tuple(limit for limit in declaration.limitations if limit != gap)
    body = cited_quote_body(declaration.direct_quotes, statements, display_units) or markdown_literal(gap)
    if len(body) > PUBLIC_ANSWER_TEXT_MAX_CHARS:
        return TaskValidationIssue(code="answer_too_long", field="direct_quotes",
                                   message="逐项答复超出正文长度限制，请保留可独立核实的较短原句。")
    return TaskFinish(answer=body, citation_ids=declaration.citation_ids, direct_quotes=declaration.direct_quotes,
                      calculations=declaration.calculations, limitations=limits, checks=declaration.checks,
                      follow_up=declaration.follow_up)
