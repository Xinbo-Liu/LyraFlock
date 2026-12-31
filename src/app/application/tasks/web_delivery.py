"""网页查证只采用本任务已读正文。成稿、终态恢复和下载核对同一份收据。"""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.plugins.source_result import SOURCE_RESULT_CONTRACT
from agent_contracts.plugins.web import WEB_PLUGIN_ID, WEB_TOOL_REF, validate_web_result
from agent_contracts.tasks.models import (
    SourceCitation,
    TaskAnswer,
    TaskAnswerDeclaration,
    TaskDirectQuote,
    TaskFinish,
    TaskObservation,
    TaskValidationIssue,
)
from agent_contracts.tasks.outputs import MessageOutput, normalize_markdown
from agent_contracts.tasks.sources import PluginResultSourceBinding
from app.application.answers.citations import (
    number_answer_citations,
    observed_source_citations,
    parse_cited_body,
    quote_body,
)
from app.application.answers.table_evidence import read_rows, review_table
from app.application.answers.visual_evidence import visual_body, visual_readings
from app.application.tasks.attachment_access import ATTACHMENT_DECISION
from app.application.tasks.models import TaskRun
from app.application.tasks.result_evidence import (
    result_evidence_page,
    result_page_receipt,
    result_source_binding,
    web_body_path,
)
from app.application.tasks.tool_results import resolve_result_value
from app.application.tasks.web_authorization import require_web_store, web_selection
from app.policies.markdown_output import markdown_literal, markdown_projection

_LOCAL = "已按你的选择停止后续网页检索。"
TABLE_WEB_NOTICE = "原表单元格与网页引文不能合并排版。"
_TABLE = TABLE_WEB_NOTICE + "网页查证项尚未核实。"
_KNOWLEDGE = "尚未取得要求使用的知识库原句。"
_ATTACHMENT = "尚未取得用于对照的附件原句。"
_VISUAL = "图片中仍有内容未核实。"
_UNSUPPORTED = "只列出已核对的原句，其余要求尚未核实。"
_EMPTY = {
    "已有相同快照，本次未发现新正文。",
    "返回页面未通过来源范围或链接检查。",
    "未检索到匹配网页，不能据此断言相关事实不存在。",
}
# 不能让外部纯文本在 Markdown 中变成链接、嵌入、脚注或 HTML。
_MARKUP = re.compile(r"[\r\n<>\x60]|\[[^\]]*\](?:\(|\[)|\[\^|(?:https?://|www\.)", re.I)


@dataclass(frozen=True, slots=True)
class WebDelivery:
    """本轮查证的可信边界。仅用户明确退出时允许独立的本地结果完成。"""

    task_ref: str
    host: str | None
    reason: str | None = None
    correctable: bool = False

    @property
    def local(self) -> bool:
        """服务失效、未命中或模型没有检索都不代表用户放弃。"""
        return self.reason in {"web_skipped", "web_stopped", "web_local_only"}

    def missing(self, observations: tuple[TaskObservation, ...]) -> str:
        """只按可信调用状态说明缺口，不把上游文本或模型自述当成发布稿。"""
        searches = [o for o in observations if o.tool_ref == WEB_TOOL_REF]
        for item in searches:
            if item.result_payload and isinstance(item.result_payload.value, dict):
                data = item.result_payload.value.get("data")
                if isinstance(data, dict) and data.get("pages"):
                    return "已取得网页快照，但尚未读到能支持结论的原句。"
        if any(o.data.get("result_status") == "degraded" for o in searches):
            return "只取得网页候选，缺少可核验的正文。"
        if searches and all(o.data.get("result_status") == "empty" for o in searches):
            return next((o.text for o in searches if o.text in _EMPTY), "本批未检索到新的可核实正文。")
        if searches and not self.local:
            return "网页检索未完成，尚不能核实所问的外部事实。"
        return "尚未取得可核对的网页原句，不能确认所问的外部事实。"


def quoted_blocks(quotes: tuple[TaskDirectQuote, ...]) -> str:
    """每条原句紧跟自己的脚注，同页的两段也不合并。"""
    return "\n\n".join(quote_body((quote,)) for quote in quotes)


def _sentence(text: str, start: int, end: int, quote: str, truncated: bool) -> bool:
    """对照原快照的实际边界，拒绝把页首半句或被截断的限定语当成完整陈述。"""
    if not quote or _MARKUP.search(quote) or quote.strip() != quote:
        return False
    # 前端以 Markdown 展示。删除线可能抹去否定词，字符实体也可能改变数值。
    literal = f"“{quote}”"
    if markdown_projection(literal).text != literal:
        return False
    position = text.find(quote, start, end)
    while position >= 0:
        stop = position + len(quote)
        left, right = position, stop
        while left and text[left - 1] in " \t":
            left -= 1
        while right < len(text) and text[right] in " \t":
            right += 1
        first = not left or text[left - 1] in "。！？!?\n" or (text[left - 1] == "." and position > left)
        last = (quote[-1] in "。！？!?" or text.startswith("\n", right)
                or (right == len(text) and not truncated) or (quote.endswith(".") and right > stop))
        if first and last:
            return True
        position = text.find(quote, position + 1, end)
    return False


def _verify_page(
    original: TaskObservation, receipt: TaskObservation, binding: PluginResultSourceBinding, web: WebDelivery,
) -> None:
    """从已采用结果按原路径和范围重建收据，来源、字节、快照及数值须全部一致。"""
    page = receipt.data.get("result_page")
    if (not isinstance(page, dict) or not receipt.observation_ref or receipt.reread_of != binding.step_ref
            or binding.task_ref != web.task_ref or binding.plugin_id != WEB_PLUGIN_ID
            or binding.tool_ref != WEB_TOOL_REF or binding.contract_ref != SOURCE_RESULT_CONTRACT
            or original.status != "success" or original.reread_of is not None
            or original.tool_ref != WEB_TOOL_REF or original.result_payload is None
            or result_source_binding(original) != binding):
        raise ValueError("web_receipt_identity_invalid")
    validate_web_result(original.result_payload.value, web.host)
    path = web_body_path(page.get("data_path"))
    start, limit = page.get("start"), page.get("limit")
    if path is None or type(start) is not int or type(limit) is not int or start < 0 or limit <= 0:
        raise ValueError("web_receipt_range_invalid")
    restored = result_evidence_page(original, data_path=path,
        start=start, limit=limit, observation_ref=receipt.observation_ref, expected_binding=binding)
    if restored is None or result_page_receipt(restored) != receipt:
        raise ValueError("web_receipt_content_invalid")


def _original_quote(citation: SourceCitation, quote: str, original: TaskObservation) -> bool:
    """只认原始正文路径，按 UTF-8 字节定位本次模型实际读过的区间。"""
    location = loads_strict_json(citation.locator)
    payload = original.result_payload
    if (not isinstance(location, dict) or location.get("content_kind") != "original"
            or payload is None or citation.requires_context or citation.interpretation):
        return False
    path, url = web_body_path(location.get("data_path")), location.get("source_url")
    left, right = location.get("byte_start"), location.get("byte_end")
    if path is None or type(left) is not int or type(right) is not int or not isinstance(url, str):
        return False
    row = resolve_result_value(payload.value, path[:-1])
    if not isinstance(row, dict) or row.get("url") != url or not isinstance(text := row.get("text"), str):
        return False
    encoded = text.encode()
    if encoded[left:right].decode() != citation.quote:
        return False
    return _sentence(text, len(encoded[:left].decode()), len(encoded[:right].decode()),
                     quote, row.get("truncated") is True)


def checked_web_quotes(
    web: WebDelivery, observations: tuple[TaskObservation, ...], sources: Mapping[str, SourceCitation],
    quotes: tuple[TaskDirectQuote, ...],
) -> frozenset[str]:
    """核对所有采用的网页原句。插件结果不能借用另一任务的历史读取或其他来源身份。"""
    originals = {item.observation_ref: item for item in observations if item.tool_ref == WEB_TOOL_REF}
    verified: set[str] = set()
    for item in observations:
        selected = tuple(q for q in quotes if sources[q.citation_id] in item.citations)
        if not selected:
            continue
        bindings = [b for b in item.source_bindings if isinstance(b, PluginResultSourceBinding)]
        if not bindings:
            continue
        if item.tool_ref != "task.observe" or len(bindings) != 1 or item.reread_of not in originals:
            raise ValueError("web_read_missing")
        original = originals[item.reread_of]
        _verify_page(original, item, bindings[0], web)
        for q in selected:
            if not _original_quote(sources[q.citation_id], q.text, original):
                raise ValueError("web_quote_invalid")
            verified.add(q.citation_id)
    for q in quotes:
        source = sources[q.citation_id]
        if q.citation_id in verified:
            continue
        if (source.interpretation or source.requires_context or not source.quote or '"plugin_result"' in source.locator
                or not _sentence(source.quote, 0, len(source.quote), q.text, False)):
            raise ValueError("web_source_invalid")
    return frozenset(verified)


def web_report(
    web: WebDelivery, observations: tuple[TaskObservation, ...], citations: Mapping[str, SourceCitation],
    quotes: tuple[TaskDirectQuote, ...], *, missing_knowledge: bool, missing_attachments: bool,
    has_limitations: bool, table: bool, local_evidence: bool, visual_gap: bool,
) -> tuple[str, bool] | TaskValidationIssue:
    """给出可直接显示的限定说明及是否尚欠查证。独立的原格排版仍受原表格校验约束。"""
    try:
        selected = frozenset() if table else checked_web_quotes(web, observations, citations, quotes)
    except (ValueError, KeyError, IndexError, TypeError):
        return TaskValidationIssue(code="web_quote_invalid", field="direct_quotes",
            message="请用 task.observe 读取本任务网页正文，选择完整连续的原句，保留条件和否定词，避开链接和排版标记。")
    if not selected and web.correctable and not table:
        return TaskValidationIssue(code="web_read_required", field="direct_quotes",
            message="尚未核对网页原文。已有快照请用 task.observe 补读，已有请求不可重复发送；"
                    "无可用原句时请如实说明缺口。")
    missing: list[str] = []
    if not selected and not (web.local and local_evidence):
        missing.append(_TABLE if table else web.missing(observations))
    if missing_knowledge:
        missing.append(_KNOWLEDGE)
    if missing_attachments:
        missing.append(_ATTACHMENT)
    if visual_gap:
        missing.append(_VISUAL)
    if has_limitations and not missing:
        missing.append(_UNSUPPORTED)
    return (_LOCAL if web.local else "") + "".join(missing), bool(missing)


async def verify_stored_web_outcome(
    store: object, run: TaskRun, answer: TaskAnswer | None, observations: tuple[TaskObservation, ...],
    *, question: bool = False,
) -> None:
    """只有本地交付例外需额外读取原授权。用户的停止决定不能从回答文案推断。"""
    reason = None
    if answer is not None and _LOCAL in answer.text and (selection := web_selection(run)) is not None:
        grant = await require_web_store(store).web_status(run.owner, run.task_ref)
        if grant is None or grant.selection != selection or grant.round_number != run.round.number:
            raise ValueError("web_grant_mismatch")
        reason = grant.reason
    verify_web_outcome(run, answer, observations, question=question, reason=reason)


def verify_web_outcome(
    run: TaskRun, answer: TaskAnswer | None, observations: tuple[TaskObservation, ...], *, question: bool = False,
    reason: str | None = None,
) -> None:
    """阻止恢复、终态写入和下载越过查证。追问只含问题，不与报告一起发布。"""
    selection = web_selection(run)
    if selection is None:
        return
    if question:
        if answer is not None:
            raise ValueError("web_question_report_forbidden")
        return
    if answer is None or len(answer.outputs) != 1 or not isinstance(answer.outputs[0], MessageOutput):
        raise ValueError("web_unverified_output")
    citations, conflicts = observed_source_citations(observations)
    refs = tuple(item.citation_id for item in answer.citations)
    if any(citation.citation_id in conflicts or citations.get(citation.citation_id) != citation
           for citation in answer.citations):
        raise ValueError("web_source_mismatch")
    if not set(q.citation_id for q in answer.direct_quotes).issubset(refs):
        raise ValueError("web_quote_missing")
    delivery = WebDelivery(run.task_ref, selection.host, reason)
    rows = read_rows(observations)
    table = any(q.citation_id in rows for q in answer.direct_quotes)
    selected = frozenset() if table else checked_web_quotes(delivery, observations, citations, answer.direct_quotes)
    visual = ""
    if delivery.local and not table and not selected and (refs or answer.calculations):
        # 用户已经收窄的独立本地输出仍受原校验，不能夹带历史网页或其他插件结果。
        if any('"plugin_result"' in item.locator for item in answer.citations):
            raise ValueError("web_local_result_invalid")
        readings = visual_readings(observations)
        if any(ref in readings for ref in refs):
            facts = TaskAnswerDeclaration(citation_ids=refs, direct_quotes=answer.direct_quotes,
                                          calculations=answer.calculations)
            visual = visual_body(facts, readings)
            if not visual or (answer.partial_reason and answer.calculations):
                raise ValueError("web_visual_invalid")
        elif not answer.partial_reason and answer.text.endswith(_LOCAL):
            return
    if not selected and not answer.partial_reason and not ((table or visual) and delivery.local):
        raise ValueError("web_evidence_required")
    if not visual and (set(refs) != {q.citation_id for q in answer.direct_quotes} or answer.calculations):
        raise ValueError("web_unquoted_evidence")
    suffix = answer.text
    table_gap = ""
    if visual or answer.direct_quotes:
        if table:
            # 原格稿也要从原行重建正文，不能仅凭存在表格来源就放行整段文字。
            source = quote_body(answer.direct_quotes)
            facts = TaskFinish(answer=source, citation_ids=refs, direct_quotes=answer.direct_quotes)
            statements = (run.goal, *(reply.answer for reply in run.user_inputs
                                      if not (reply.selected_option_id or "").startswith(ATTACHMENT_DECISION)))
            issue, table_gap = review_table(facts, rows, statements, set())
            if issue or not set(refs).issubset(rows):
                raise ValueError("web_table_mixed")
        else:
            source = visual or quoted_blocks(answer.direct_quotes)
        body, markers = parse_cited_body(source, citations, frozenset(citations))
        rendered = normalize_markdown(number_answer_citations(body, markers, refs))
        if not (answer.text == rendered or answer.text.startswith(rendered + "\n\n")):
            raise ValueError("web_unverified_statement")
        suffix = answer.text[len(rendered):].strip()
    # 逐项核查与原表列不明可能同时存在，网页缺口说明不能替代其中任何一项。
    gap = next((item for item in answer.limitations if item.startswith("尚未核实")), table_gap)
    if not answer.partial_reason:
        if gap or suffix != (_LOCAL if delivery.local else ""):
            raise ValueError("web_unverified_statement")
        return
    if visual:
        if answer.partial_reason != "visual_incomplete" or suffix != _LOCAL + _VISUAL:
            raise ValueError("web_missing_gap")
        return
    visible_gap = markdown_literal(gap)
    if not suffix or suffix == _LOCAL or not gap.endswith(table_gap) or not suffix.startswith(visible_gap):
        raise ValueError("web_missing_gap")
    suffix = suffix.removeprefix(visible_gap).strip()
    missing = delivery.missing(observations)
    if delivery.local:
        suffix = suffix.removeprefix(_LOCAL)
    elif not selected and not suffix.startswith((_TABLE, missing)):
        raise ValueError("web_missing_gap")
    for note in (missing, _TABLE, _KNOWLEDGE, _ATTACHMENT, _UNSUPPORTED):
        suffix = suffix.removeprefix(note)
    if delivery.local and answer.partial_reason == "visual_incomplete":
        suffix = suffix.removeprefix(_VISUAL)
    if suffix:
        raise ValueError("web_unverified_statement")
