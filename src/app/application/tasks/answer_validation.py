"""恢复完整回答声明，并核对来源、行内引用、逐字引文、计算记录与公开文本。"""

from collections.abc import Mapping
from dataclasses import asdict, replace
from decimal import Decimal
from hashlib import sha256

from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json
from agent_contracts.tasks.models import (
    PUBLIC_ANSWER_TEXT_MAX_CHARS,
    CalculationRecord,
    TaskAnswer,
    TaskAnswerDeclaration,
    TaskDeliveryGap,
    TaskFinish,
    TaskObservation,
    TaskValidationIssue,
)
from agent_contracts.tasks.outputs import (
    DocumentOutput,
    OutputTextTooLong,
    TaskOutput,
    markdown_output,
    normalize_markdown,
)
from app.application.answers.attachment_claims import unread_attachment_reference
from app.application.answers.attachment_coverage import attachment_disclosures, unavailable_visual_binding
from app.application.answers.checks import check_gap, verify_checks
from app.application.answers.citations import (
    CitationConflict,
    answer_citations,
    conflicting_table_filename,
    contains_direct_quote,
    number_answer_citations,
    parse_cited_body,
    without_cited_quotes,
)
from app.application.answers.document_requirements import document_count_issue
from app.application.answers.evidence import (
    INSUFFICIENT_EVIDENCE,
    VISUAL_INCONCLUSIVE,
    VISUAL_UNAVAILABLE,
    AnswerEvidence,
    unused_source_issue,
)
from app.application.answers.policy import AnswerReview
from app.application.answers.quantities import quantity_issue
from app.application.answers.table_evidence import read_rows, review_table
from app.application.answers.visual_evidence import visual_issue, visual_readings
from app.application.collaboration.delivery import calendar_issue, delivery_limits
from app.application.tasks.ports import TaskAnswerValidatorPort
from app.application.tasks.result_cards import observation_result_cards
from app.application.tasks.result_evidence import result_citation_read_arguments
from app.application.tasks.web_delivery import TABLE_WEB_NOTICE, WebDelivery, quoted_blocks, web_report
from app.policies.assistant_output import (
    PublicAssistantOutputError,
    validate_public_assistant_content_fields,
    validate_public_assistant_content_join,
    validate_public_assistant_content_security,
    validate_public_assistant_markdown_security,
)
from app.policies.markdown_output import document_outline_mismatch, markdown_literal
from app.policies.task_output import validate_published_content, validate_task_answer_content
from app.schemas.citations import validate_source_citation_content
from app.schemas.collaboration import BranchSummary


def _required_disclosures(observations: tuple[TaskObservation, ...], extra: tuple[str, ...] = ()) -> tuple[str, ...]:
    """保留实际能力声明的必要来源限制；普通检索缺口仍由模型在综合时判断。"""
    disclosures: dict[str, str] = {}
    for observation_index, observation in enumerate(observations):
        for index, value in enumerate(observation.required_disclosures):
            disclosures.setdefault(value, f"source_disclosure.{observation_index}.{index}")
    for index, value in enumerate(extra):
        disclosures.setdefault(value, f"attachment_disclosure.{index}")
    try:
        validate_public_assistant_content_fields(
            ((name, value) for value, name in disclosures.items()), "source_disclosure")
    except PublicAssistantOutputError as error:
        raise PublicAssistantOutputError(error.field_name, error.reason,
            "已采用来源的必要限制包含不能公开的内容。",
            rule_id=error.rule_id, match_count=error.match_count, field_group=error.field_group,
            risk_counts=error.risk_counts,
            remediation="已采用来源的必要限制不能公开；重写正文或重新读取相同内容不能修复。"
                "请说明来源限制需要修正，不得删除必要披露或回显原文。") from None
    return tuple(disclosures)


def _bounded_answer_issues(issues: list[TaskValidationIssue]) -> tuple[TaskValidationIssue, ...]:
    """普通声明问题合并同类定位；安全来源保留原身份，数量由已选来源合同约束。"""
    if len(issues) <= 32:
        return tuple(issues)
    security = tuple(issue for issue in issues if issue.rule_id is not None)
    groups: dict[tuple[str, str, str], list[TaskValidationIssue]] = {}
    for issue in issues:
        if issue.rule_id is None:
            groups.setdefault((issue.code, issue.field, issue.message), []).append(issue)
    return (*security, *(items[0] if len(items) == 1 else replace(items[0], index=None,
        message=f"{items[0].message}（该字段共有 {len(items)} 项出现此问题，请核对全部同类条目。）")
        for items in groups.values()))


def _calculation_markers(
    text: str, decision: TaskFinish, records: Mapping[str, CalculationRecord], protected: frozenset[str],
) -> str:
    """将已声明且核实的运算脚注展开为其实际原文，代码、冲突身份和未知记录交由原校验器处理。"""
    if not decision.calculations or "[^" not in text:
        return text
    selected = set(decision.citation_ids)
    aliases: dict[str, str] = {}
    for declared in decision.calculations:
        ref = declared.calculation_ref
        actual = records.get(ref)
        if (ref in protected or not actual or not actual.citation_ids or not selected.issuperset(actual.citation_ids)
                or Decimal(actual.value) != Decimal(declared.value) or actual.unit != declared.unit):
            continue
        aliases[ref] = "".join(f"[^{item}]" for item in actual.citation_ids)
    if not aliases:
        return text
    chunks: list[str] = []
    cursor = 0
    size = len(text)
    for mark in answer_citations(text, protected_references=protected.union(aliases)):
        replacement = aliases.get(mark.reference)
        if replacement is not None:
            size += len(replacement) - (mark.end - mark.start)
            if size > PUBLIC_ANSWER_TEXT_MAX_CHARS:
                return text
            chunks.extend((text[cursor:mark.start], replacement))
            cursor = mark.end
    return "".join((*chunks, text[cursor:]))


def _delivery_gap(
    decision: TaskAnswerDeclaration, observations: tuple[TaskObservation, ...], selected: tuple[str, ...], *,
    missing_check: bool, knowledge_missing: bool,
) -> TaskDeliveryGap | None:
    """以采纳的回执判定未交付项。一般范围说明、局部阅读和已有替代依据的失败不表明任务未完成。"""
    if decision.follow_up:
        return None
    if missing_check or knowledge_missing:
        return "evidence_incomplete"
    has_evidence = bool(selected or decision.calculations)
    for item in observations:
        if item.tool_ref != "attachment.read" or not item.data.get("visual_attempt"):
            continue
        images = item.data.get("images")
        if isinstance(images, dict) and images.get("read") == item.data["visual_attempt"]:
            continue
        if not has_evidence or any(c.citation_id in selected and c.interpretation for c in item.citations):
            return "visual_incomplete"
    if not has_evidence and any(item.tool_ref in {"agent.read", "agent.wait"} and item.status == "success"
                                and item.data.get("adopted_child_status") in ("blocked", "failed")
                                for item in observations):
        return "evidence_incomplete"
    if not has_evidence and observations and decision.limitations:
        return "evidence_incomplete"
    return None


async def validate_task_answer(
    decision: TaskAnswerDeclaration | TaskFinish, *,
    observations: tuple[TaskObservation, ...],
    is_root: bool, validator: TaskAnswerValidatorPort | None = None,
    knowledge_unavailable: bool = False, knowledge_scope_selected: bool = False, knowledge_required: bool = False,
    knowledge_citation_ids: frozenset[str] = frozenset(),
    attachment_refs: tuple[str, ...] = (),
    attachment_labels: Mapping[str, str] | None = None,
    review: AnswerReview | None = None,
    user_statements: tuple[str, ...] = (),
    branch: BranchSummary | None = None,
    web: WebDelivery | None = None,
) -> tuple[TaskAnswer | None, tuple[TaskValidationIssue, ...]]:
    """按本轮实际观察核验依据和正文，公开答复使用同一套引用与安全检查。"""
    issues: list[TaskValidationIssue] = []
    requirements = review.requirements if review else None
    evidence = review.observed if review else AnswerEvidence.read(observations)
    if evidence.observations != observations:
        raise ValueError("task_answer_observation_mismatch")
    citations, conflicting_citations = evidence.citations, evidence.conflicts
    complete = isinstance(decision, TaskFinish)
    raw_answer = decision.answer if isinstance(decision, TaskFinish) else ""
    declared_limits = decision.limitations
    validate_task_answer_content(answer=raw_answer, limitations=decision.limitations,
                                 direct_quotes=decision.direct_quotes, calculations=decision.calculations)
    if plan := decision.document:
        validate_task_answer_content(answer=plan.message or "",
                                     limitations=(plan.title, *plan.headings),
                                     direct_quotes=(), calculations=())
    if conflicting_citations:
        issues.append(TaskValidationIssue(code="citation_conflict", field="observations.citations",
            message="来源引用号发生冲突，请重新读取并选择唯一来源。"))
    for index, reference in enumerate(decision.citation_ids):
        if reference in conflicting_citations:
            continue
        if reference not in citations:
            issues.append(TaskValidationIssue(code="citation_unknown", field="citation_ids", index=index,
                message="该 citation_ids 项不是本次观察提供的来源引用，请选择原引用号。"))
        elif citations[reference].requires_context:
            selected_source = citations[reference]
            read = next(
                (
                    arguments
                    for observation in observations
                    if selected_source in observation.citations
                    if (arguments := result_citation_read_arguments(selected_source, observation)) is not None
                ),
                None,
            )
            arguments_text = dumps_canonical_json(read)
            if len(arguments_text) > 1000:
                arguments_text = "采用该引用原观察提供的 read_arguments"
            message = ("该引用是外部结果的摘要，不能作为原文依据；请用 task.observe 读取同一结果字段："
                       + arguments_text + "。仅采用已读 original 引用；若该快照只有摘要，说明无法取得原文。"
                       "不要将外部引用交给 knowledge.read。" if read is not None else
                       "该引用仅提供检索位置，请用 knowledge.read 的 citation_id 读取其知识原文上下文，"
                       "并采用阅读结果的引用号。")
            issues.append(TaskValidationIssue(code="citation_context_required", field="citation_ids", index=index,
                message=message))
    calculations: dict[str, CalculationRecord] = {}
    for observation in observations:
        if observation.status == "success":
            for record in observation.calculations:
                if record.calculation_ref in calculations and calculations[record.calculation_ref] != record:
                    raise ValueError("task_calculation_identity_conflict")
                calculations[record.calculation_ref] = record
    required = {quote.citation_id for quote in decision.direct_quotes}
    for calculation in decision.calculations:
        if observed := calculations.get(calculation.calculation_ref):
            required.update(observed.citation_ids)
    selected = tuple(dict.fromkeys(decision.citation_ids))
    answer_text = raw_answer
    quote_passages: dict[str, list[tuple[int, int]]] = {}
    try:
        protected = frozenset(citations).union(selected, conflicting_citations)
        if isinstance(decision, TaskFinish):
            raw_answer = _calculation_markers(raw_answer, decision, calculations, protected)
        citation_body, markers = parse_cited_body(raw_answer, citations, protected) if complete else (raw_answer, ())
        marked = {marker.reference for marker in markers}
        if not marked <= set(selected):
            issues.append(TaskValidationIssue(code="citation_unknown", field="answer",
                message="正文引用须写为 [^原citation_id]，并属于 citation_ids；不能填写文件编号或自行编排展示序号。"))
        for index, reference in enumerate(decision.citation_ids):
            if complete and reference in required and reference in citations and reference not in marked:
                issues.append(TaskValidationIssue(code="citation_required", field="citation_ids", index=index,
                    message="该片段是直接引文或计算的必要依据，请在对应正文后写 [^原citation_id]；"
                            "不能只移除来源声明。"))
        # 引文核对最终交付文本；未知引用已报告问题，不对未绑定的标记生成编号。
        if complete and marked <= set(selected):
            # 正文决定实际采用的普通来源；引文和计算依赖不能随冗余声明被删掉。
            # 下方仍核验全部原声明的来源与公开内容，收敛不能掩盖无效或不安全输入。
            selected = tuple(reference for reference in selected if reference in marked or reference in required)
            answer_text = number_answer_citations(citation_body, markers, selected)
            if decision.direct_quotes:
                for marker in markers:
                    quote_passages.setdefault(marker.reference, []).append(marker.passage)
    except ValueError as error:
        markers = ()
        line = error.line if isinstance(error, CitationConflict) else None
        issues.append(TaskValidationIssue(code="citation_conflict", field="answer",
            index=line - 1 if line is not None else None, line_number=line,
            message=(f"正文第 {line} 行：" if line is not None else "")
                    + "引用与脚注定义或呈现位置冲突，请移除冲突定义或调整正文，保留同段正确的来源标记。"))
    for index, quote in enumerate(decision.direct_quotes):
        quoted_source = citations.get(quote.citation_id)
        if quoted_source is None and quote.citation_id not in conflicting_citations:
            issues.append(TaskValidationIssue(code="quote_reference_unknown", field="direct_quotes",
                index=index, message="该直接引文的 citation_id 不属于本次观察，请使用原来源引用。"))
        if quote.citation_id not in decision.citation_ids:
            issues.append(TaskValidationIssue(code="quote_reference_not_selected", field="direct_quotes",
                index=index, message="该直接引文引用未纳入 citation_ids，请保留其原来源。"))
        # 原文比较依赖唯一来源；引用不存在或冲突时不对任意候选片段作结论。
        if quoted_source is not None:
            if quoted_source.quote is None:
                issues.append(TaskValidationIssue(code="quote_source_unavailable", field="direct_quotes",
                    index=index, message="该来源尚未提供可逐字核验的原文，请先读取原文。"))
            elif not contains_direct_quote(quoted_source.quote, quote.text):
                issues.append(TaskValidationIssue(code="quote_not_in_source", field="direct_quotes",
                    index=index, message="该项 text 未逐字出现在对应来源原文中（仅 U+00A0 与 U+0020 空格一对一等价）。"
                    "请核对文字、数字、标点、空白数量及实际采用的来源。"))
        if complete and not contains_direct_quote(answer_text, quote.text):
            issues.append(TaskValidationIssue(code="quote_not_in_answer", field="direct_quotes", index=index,
                message="该项 text 未逐字出现在 answer 正文中（仅 U+00A0 与 U+0020 空格一对一等价）。"
                        "请核对文字、数字、标点和空白数量。"
                        "请保留已承诺的逐字原文和相应脚注。"))
        # 跨段引文可以从更早的区块开始，末字必须落在该来源标记所指的正文内。
        elif (passages := quote_passages.get(quote.citation_id)) and not contains_direct_quote(
            raw_answer, quote.text, passages,
        ):
            issues.append(TaskValidationIssue(code="citation_required", field="direct_quotes", index=index,
                message="请在逐字引文之后、同一正文区块内标记该引文的原 citation_id。"
                        "核对重复陈述的事实，使每处标记都指向支持该陈述的片段。"))
    clocks = tuple(obs for obs in observations if obs.tool_ref == "calendar.query" and obs.status == "success")
    if branch is not None or clocks:
        # 时钟只引述当地日期。与日期连用的星期仍是作者的断言，须连同日期核对。
        clock_refs = {c.citation_id for obs in clocks for c in obs.citations if c.source_ref == "system_clock"}
        other_quotes = {ref: spans for ref, spans in quote_passages.items() if ref not in clock_refs}
        dated = (without_cited_quotes(raw_answer, decision.direct_quotes, other_quotes)
                 if other_quotes else raw_answer)
        if clock_refs and markers:
            # 日期与星期之间可以有脚注。仅隐藏解析器识别的标记，保留原始行号和正文。
            chars = list(dated)
            for marker in markers:
                if marker.reference in clock_refs:
                    chars[marker.start:marker.end] = " " * (marker.end - marker.start)
            dated = "".join(chars)
        if calendar := calendar_issue(dated):
            issues.append(calendar)
    if plan and review and review.unread_attachments:
        author_text = (without_cited_quotes(raw_answer, decision.direct_quotes, quote_passages)
                       if quote_passages else raw_answer)
        fields = (("answer", None, author_text), ("document.message", None, plan.message or ""),
                  *(("limitations", i, value) for i, value in enumerate(declared_limits)))
        for field, field_index, text in fields:
            if ref := unread_attachment_reference(text, review.unread_attachments):
                issues.append(TaskValidationIssue(code="selected_attachment_reported_missing",
                    field=field, index=field_index,
                    message=f"本轮已随附该文件，尚无读取回执。请用 attachment.read 读取 attachment_ref={ref}，"
                            "或如实说明文件已随附但内容尚未核验。"))
    checked_sources: set[str] = set()
    for index, reference in enumerate(decision.citation_ids):
        source = citations.get(reference)
        if source is None or reference in conflicting_citations:
            continue
        identity = sha256(canonical_json_bytes({name: value for name, value in asdict(source).items()
            if name not in {"citation_id", "requires_context"}})).hexdigest()
        try:
            if identity in checked_sources:
                validate_public_assistant_content_security(source.citation_id, f"citation_content.{index}.citation_id")
                continue
            checked_sources.add(identity)
            validate_source_citation_content(source, f"citation_content.{index}")
        except PublicAssistantOutputError as error:
            issues.append(TaskValidationIssue(code="citation_content_unsafe", field="citation_ids", index=index,
                rule_id=error.rule_id, match_count=error.match_count, source_identity=identity,
                risk_counts=error.risk_counts,
                message="所选引用包含不应公开的内容，请移除该引用或改选可公开的来源片段；"
                    "重新读取相同片段不能修复。" + error.remediation))
    for index, calculation in enumerate(decision.calculations):
        observed = calculations.get(calculation.calculation_ref)
        if observed is None:
            issues.append(TaskValidationIssue(code="calculation_unknown", field="calculations", index=index,
                message="该计算引用不存在，请先调用计算工具或引用原计算记录。"))
            continue
        if Decimal(calculation.value) != Decimal(observed.value):
            issues.append(TaskValidationIssue(code="calculation_value_mismatch", field="calculations", index=index,
                message="该项 value 与原计算记录不一致，请采用原计算数值。"))
        if calculation.unit != observed.unit:
            issues.append(TaskValidationIssue(code="calculation_unit_mismatch", field="calculations", index=index,
                message="该项 unit 与原计算记录不一致，请采用原计算单位。"))
        if any(reference not in decision.citation_ids for reference in observed.citation_ids):
            issues.append(TaskValidationIssue(code="calculation_citation_missing", field="calculations",
                index=index,
                message="该计算的原来源未全部纳入 citation_ids，请保留原计算依赖引用。"))
    disclosures = _required_disclosures(observations, attachment_disclosures(observations, selected,
        evidence.attachments,
        attachment_refs=attachment_refs if is_root else (),
        attachment_labels=attachment_labels) if complete else ())
    if issues:
        return None, _bounded_answer_issues(issues)
    if (decision.document is None and decision.checks and decision.citation_ids
            and all(citations[ref].interpretation and not citations[ref].quote for ref in decision.citation_ids)):
        return None, (TaskValidationIssue(code="check_visual_evidence", field="checks",
            message="本次所选片段均为画面解读。请保留实际采用的 citation_ids，省略 checks 和 body_complete，"
                    "在随后生成的正文逐项转述并标注出处。需要逐字原文时可补读 OCR。"),)
    adopted_sources = tuple(citations[ref] for ref in selected)
    statements = requirements.statements if requirements else user_statements
    adopted_calculations = tuple(calculations[item.calculation_ref] for item in decision.calculations)
    mismatch_at = conflicting_table_filename(citation_body, markers, citations, knowledge_citation_ids,
                                              decision.direct_quotes)
    if mismatch_at is not None:
        return None, (TaskValidationIssue(code="citation_filename_mismatch", field="answer",
            line_number=citation_body.count("\n", 0, mismatch_at) + 1,
            message="正文文件名与所引表格不符。请逐条核对文件名和脚注，移除没有对应原文的陈述。"),)
    rows = read_rows(observations)
    calculated_refs = {ref for calculation in adopted_calculations for ref in calculation.citation_ids}
    readings = visual_readings(observations)
    if issue := visual_issue(decision, readings):
        return None, (issue,)
    issue, table_gap = review_table(decision, rows, statements, calculated_refs)
    if issue:
        return None, (issue,)
    if any(q.citation_id in rows for q in decision.direct_quotes):
        disclosures = (*disclosures, "由智能体选列。地址和原值取自原表，有同列参照时一并列出。")
    if plan and (issue := document_count_issue(plan, statements,
                                             normalize_markdown(answer_text) if complete else None)):
        return None, (issue,)
    if issue := verify_checks(decision, statements, citations):
        return None, (issue,)
    if web is not None and decision.document is not None:
        return None, (TaskValidationIssue(code="web_document_unsupported", field="document",
            message="网页查证只交付逐段带脚注的消息。请用 task.prepare_answer 选原句，不附文档或历史报告。"),)
    if not complete:
        return None, ()
    if (not (decision.follow_up or selected or decision.calculations)
            and any(item.tool_ref in {"agent.read", "agent.wait"} and item.status == "success"
                    and item.data.get("adopted_child_status") == "waiting_input" for item in observations)):
        return None, (TaskValidationIssue(code="child_needs_input", field="answer",
            message="本轮委派仍需补充信息。请提问，或用另外取得的依据交付可核部分。"),)
    if plan is not None and (mismatch := document_outline_mismatch(answer_text, plan.title, plan.headings)):
        field, heading_index = mismatch
        message = ("正文第一行用 # 加空格和 document.title 声明的标题。" if heading_index is None else
                   f"在前序章节后单独一行写出 document.headings[{heading_index}] 对应的标题。"
                   "显示文字和已指定的层级须与声明一致。未指定层级时可用 ## 加空格和标题，"
                   "加粗文字不能代替标题。章节内容另起一行。")
        issues.append(TaskValidationIssue(code="document_headings_missing", field=f"document.{field}",
                                          index=heading_index, message=message))
    cards, card_limits = observation_result_cards(observations) if is_root else ((), ())
    if (knowledge_scope_selected and is_root and requirements and requirements.previous_inputs is not None
            and plan is None and not (selected or decision.calculations or cards)):
        source_note = ("本次回答未采用知识库资料。第三方信息未经核实。" if knowledge_unavailable
                       else "本轮正文未引用外部资料。")
        disclosures = (*disclosures, source_note)
    elif knowledge_unavailable and not knowledge_citation_ids.intersection(selected):
        disclosures = (*disclosures, "本次回答未采用知识库资料。")
    missing_knowledge = knowledge_required and not knowledge_citation_ids.intersection(selected)
    if missing_knowledge and not decision.follow_up and not (decision.limitations and observations):
        return None, (TaskValidationIssue(code="knowledge_evidence_required", field="citation_ids",
            message="本次要求使用知识库。请读取并引用可核原文，确实没有依据时说明未核实项，不能用其他来源代替。"),)
    gap = " ".join(x for x in (check_gap(decision.checks), table_gap) if x)
    message_gap = markdown_literal(gap) if plan is None else ""
    value_notes: list[str] = []
    original_positions = raw_answer.startswith(citation_body)
    issue = quantity_issue(citation_body, markers, observations, adopted_calculations, citations=citations,
                           document_title=plan.title if plan is not None else None,
                           disclosures=value_notes,
                           cells={ref: row.excerpts for ref, row in rows.items() if row and ref in selected},
                           direct_quotes=decision.direct_quotes,
                           previous_inputs=(requirements.previous_inputs if is_root and requirements
                                            and plan is None else None),
                           user_statements=requirements.statements if requirements else user_statements,
                           display_units=requirements.display_units if requirements else None,
                           requested_fields=tuple(check.name for check in decision.checks))
    if issue:
        issues.append(issue if original_positions else replace(issue, line_number=None))
    if issues:
        return None, tuple(issues)
    if decision.citation_ids and not selected:
        return None, (unused_source_issue("正文没有引用已声明的任何来源。请在有依据的陈述后保留 [^原citation_id]。"
                                         "若实际不采用这些来源，请重新声明所用依据，并如实说明材料未用于结论。"),)
    partial_reason = _delivery_gap(decision, observations, selected, missing_check=bool(gap),
                                   knowledge_missing=missing_knowledge)
    if web is not None and not decision.follow_up:
        # 先保留全部原始错误，再从已核引文构造发布稿。其他来源、历史和工具成功不能替代网页查证。
        # 唯一要求是当前无法排版的混合表格时，只交付固定说明，不触发一次补查。
        table_notice = not (selected or adopted_calculations) and raw_answer.strip() == TABLE_WEB_NOTICE
        table = any(q.citation_id in rows for q in decision.direct_quotes)
        local = bool(selected or adopted_calculations) and not any(
            '"plugin_result"' in source.locator for source in adopted_sources)
        quoted = {q.citation_id for q in decision.direct_quotes}
        attachments = {c.citation_id for item in observations if item.tool_ref == "attachment.read"
                       for c in item.citations}
        local_only = web.local and local
        visual_gap = local_only and partial_reason == "visual_incomplete"
        report = web_report(web, observations, citations, decision.direct_quotes,
            missing_knowledge=knowledge_required and not knowledge_citation_ids.intersection(
                selected if local_only else quoted),
            missing_attachments=bool(attachment_refs) and not attachments.intersection(
                selected if local_only else quoted),
            has_limitations=bool(declared_limits) and not gap, table=table or table_notice, local_evidence=local,
            visual_gap=visual_gap)
        if isinstance(report, TaskValidationIssue):
            return None, (report,)
        note, incomplete = report
        if incomplete:
            partial_reason = partial_reason or "evidence_incomplete"
        # 本地视觉正文已由 visual_issue 逐行核过，图片未完全读清时仍保留可复核的原图条目。
        local_visual = visual_gap and not adopted_calculations and any(ref in readings for ref in selected)
        if not (table or (local_only and not partial_reason) or local_visual):
            selected = tuple(ref for ref in selected if ref in quoted)
            adopted_sources = tuple(citations[ref] for ref in selected)
            decision = replace(decision, calculations=(), citation_ids=selected)
            adopted_calculations = ()
            value_notes = []
            answer_text = ""
            if quoted:
                source_text = quoted_blocks(decision.direct_quotes)
                body_text, cited = parse_cited_body(source_text, citations, frozenset(citations))
                answer_text = number_answer_citations(body_text, cited, selected)
                issue = quantity_issue(body_text, cited, observations, (), citations=citations, disclosures=value_notes,
                    cells={}, direct_quotes=decision.direct_quotes, user_statements=statements,
                    display_units=requirements.display_units if requirements else None,
                    requested_fields=tuple(check.name for check in decision.checks))
                if issue:
                    return None, (issue,)
        # 自由填报的限制不直接展示。事项名来自用户原话且已由 verify_checks 核过。
        declared_limits = ()
        message_gap = "\n\n".join(part for part in (message_gap, note) if part)
        if not answer_text:
            answer_text = message_gap
    if web is None and not (selected or adopted_calculations or gap) and partial_reason:
        # 只有状态、没有事实时，不让自由正文夹带一个未核结论或伪造的文档。
        if plan and (missing_knowledge or partial_reason == "visual_incomplete"):
            return None, (TaskValidationIssue(code="document_evidence_missing", field="document",
                                message="尚无能支持该文件的证据，请先补读或说明缺少的资料。"),)
        if partial_reason == "visual_incomplete":
            answer_text = (VISUAL_UNAVAILABLE if all(unavailable_visual_binding(o) for o in observations)
                           else VISUAL_INCONCLUSIVE)
        elif not plan:
            answer_text = INSUFFICIENT_EVIDENCE
    body = normalize_markdown(answer_text)
    if message_gap and body != message_gap:
        body = f"{body}\n\n{message_gap}"
    limits = tuple(dict.fromkeys((*declared_limits, *((gap,) if gap else ()), *card_limits, *disclosures,
                                *value_notes, *delivery_limits(branch))))
    if body != raw_answer:
        validate_public_assistant_markdown_security(body, "answer")
    if body != raw_answer or limits != declared_limits:
        validate_public_assistant_content_join((body, *limits), "answer_content", markdown_first=True)
    outputs: tuple[TaskOutput, ...]
    if plan is not None:
        title = plan.title
        notes = (markdown_output(plan.message),) if plan.message is not None else ()
        document = markdown_output(body, title=title)
        assert isinstance(document, DocumentOutput)
        outputs = (*notes, replace(document, citation_ids=selected, limitation_indexes=tuple(range(len(limits)))))
    else:
        outputs = (markdown_output(body),)
    # 最终交付才取得输出身份，并按实际正文、标题和说明合计容量。
    try:
        answer = TaskAnswer(outputs=outputs, citations=adopted_sources, limitations=limits, cards=cards,
                            direct_quotes=decision.direct_quotes, calculations=decision.calculations,
                            partial_reason=partial_reason)
    except OutputTextTooLong:
        if plan is not None and len(body) <= PUBLIC_ANSWER_TEXT_MAX_CHARS:
            return None, (TaskValidationIssue(code="answer_too_long", field="document",
                message="文档及说明超过本轮可交付长度，请缩短正文或会话说明。"),)
        if message_gap and len(answer_text) <= PUBLIC_ANSWER_TEXT_MAX_CHARS:
            return None, (TaskValidationIssue(code="answer_too_long", field="direct_quotes",
                message="逐项报告和必要说明超出正文长度限制，请选择足以支持各项的较短原句。"),)
        return None, (TaskValidationIssue(code="answer_too_long", field="answer",
            message="正文及其展示脚注编号超过长度限制，请缩短正文并保留所用来源。"),)
    if plan is not None:
        validate_published_content(answer.outputs, limitations=answer.limitations, direct_quotes=answer.direct_quotes,
                                   calculations=answer.calculations)
    errors = () if validator is None else await validator.validate(
        answer, observations,
    )
    return answer, (() if not errors else (TaskValidationIssue(code="additional_validation_failed", field="answer",
        message="扩展答复校验未通过，请根据原资料核对答复。"),))
