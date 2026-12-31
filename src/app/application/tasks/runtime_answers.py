"""统一处理回答准备、草稿、补答与最终校验。"""

import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from functools import cache, partial
from hashlib import sha256

from pydantic import JsonValue, TypeAdapter

from agent_contracts.runtime.native_model import (
    ModelMessage,
    ToolCall,
    read_json_object,
)
from agent_contracts.runtime.schema_fields import SchemaFields
from agent_contracts.tasks.models import (
    TASK_QUESTION_MAX_LENGTH,
    TaskAnswer,
    TaskAnswerDeclaration,
    TaskAnswerEvidence,
    TaskAskUser,
    TaskFinish,
    TaskObservation,
    TaskQuestionOption,
    TaskValidationIssue,
)
from agent_contracts.tasks.outputs import PUBLIC_ANSWER_TEXT_MAX_CHARS, DocumentPlan
from agent_runtime.state import JobStatus, RuntimeJob, ToolResult
from app.application.answers.checks import checked_answer, omitted_checks
from app.application.answers.citations import AnswerCitation, parse_cited_body, quote_body
from app.application.answers.document_requirements import (
    DocumentSections,
    confirm_count_scope,
    document_summary,
    structure,
    unaddressed_counts,
)
from app.application.answers.evidence import (
    VISUAL_INCONCLUSIVE,
    AnswerEvidence,
    requires_answer_declaration,
)
from app.application.answers.inline_sources import (
    bind_answer_markers,
    declared_markers,
    inline_declaration,
    source_markers,
    sourced_statements,
    statement_schema,
    visual_statement_markers,
)
from app.application.answers.policy import AnswerReview
from app.application.answers.quantities import may_contain_quantity, quantity_issue
from app.application.answers.table_evidence import TableSelection, TableSelectionError, needs_table_review, read_rows
from app.application.answers.visual_evidence import visual_body, visual_readings
from app.application.collaboration.execution import permits_document
from app.application.tasks.answer_draft import (
    AnswerDraftPublisher,
    corrected_draft,
    draft_revision_request,
    draft_source_body,
    prepared_answer_body,
)
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.attachment_access import ATTACHMENT_DECISION
from app.application.tasks.clarification import replayed_question
from app.application.tasks.control_tool_specs import (
    ANSWER_DECLARATION,
    EXPAND_TOOLS,
    PREPARATIONS,
    TaskAnswerPreparation,
    TaskDocumentPreparation,
    read_task_answer_declaration,
)
from app.application.tasks.delegation import delegation_anchor_ref
from app.application.tasks.models import QUESTION_OUTCOME, TaskQuestionOutcome
from app.application.tasks.observation_progress import observation_digest
from app.application.tasks.observation_projection import (
    initial_search_calls,
    pending_result_reads,
    upload_statement_view,
)
from app.application.tasks.output_rejection import (
    parameter_issue,
    rejected_output,
)
from app.application.tasks.ports import (
    TaskAnswerValidatorPort,
)
from app.application.tasks.runtime_evidence import (
    CHECK_DECISION,
    COUNT_SCOPE,
    DOCUMENT_DECISION,
    NAME_FILTER_GUIDANCE,
    PARAPHRASE_ONLY,
    RESERVED_DECISIONS,
    STATEMENT_FORMS,
    RuntimeEvidence,
    answer_preparation,
    has_answer_text,
    has_document_supplement,
    missing_declaration,
    prior_preparation,
    receipt_revision,
    selectable_rows,
    uses_check_layout,
    withdrawal_option,
)
from app.application.tasks.runtime_journal import ApplicationRuntimeJournal
from app.application.tasks.upload_questions import (
    UploadQuestionSources,
    only_unmatched_names,
    selected_question_context,
)
from app.observability.events import try_monotonic_start_ns
from app.policies.assistant_output import PublicAssistantOutputError
from app.policies.task_output import validate_task_question_content

_NAME_FILTER_STATUS = "本次按文件名或来源名称筛选，没有找到匹配项。未检索正文，无法据此判断资料中是否有相关内容。"

_ANSWER = TypeAdapter(TaskAnswer)


class RuntimeAnswers:
    """选择依据、检查声明并在验证通过后结束草稿。"""

    def __init__(self, journal: ApplicationRuntimeJournal, evidence: RuntimeEvidence,
                 validator: TaskAnswerValidatorPort | None) -> None:
        self.evidence = evidence
        self.journal = journal
        self.validator = validator
        self._drafts: dict[str, AnswerDraftPublisher | None] = {}

    def reject(self, job: RuntimeJob, tool_ref: str, arguments: object, *, category: str,
                issues: list[dict[str, JsonValue]], message: str, repetition_key: str | None = None,
                replace_line: int | None = None, editable_document: bool = False,
                retry_preparation: str | None = None, attempt: str | None = None,
                input_field: str | None = None) -> ToolResult:
        """应用解释拒绝原因，执行核心只消费中立结果与暂停状态。"""
        return rejected_output(job=job, round_number=self.journal.run.round.number, steps=self.journal.steps,
                               tool_ref=tool_ref, arguments=arguments, category=category,
                               issues=issues, message=message, repetition_key=repetition_key, attempt=attempt,
                               input_field=input_field,
                               draft_ref=self.journal.active_models.get(job.job_ref), replace_line=replace_line,
                               editable_document=editable_document, retry_preparation=retry_preparation)

    def _reject_clarification_replay(
        self, job: RuntimeJob, text: str, call: ToolCall, *, field: str,
    ) -> ToolResult | None:
        """根任务的补答约束同时用于追问与最终正文，不把根问答施加给独立子任务。"""
        answered = replayed_question(text, self.journal.run.user_inputs, steps=self.journal.steps,
            allow_reassessment=field == "question") if job.parent_ref is None else None
        if answered is None:
            return None
        return self.reject(job, call.tool_ref, read_json_object(call.arguments_json),
            category="clarification_replay", issues=[{
                "code": "answered_question_repeated", "field": field,
                "question_step_ref": answered.question_step_ref,
                "answered_round_number": answered.round_number,
            }], message="该文本重复了当前补答对应的原问题。请结合原问题处理补答；"
                "收到补答不表示问题已解决，若仍缺少必要信息，请说明具体缺口后通过 task.ask_user 澄清。"
                "最终正文应回应原目标或解释限制，不能只回放原问题。",
            repetition_key=answered.question_step_ref)

    def _guard_document(self, job: RuntimeJob, call: ToolCall, plan: DocumentPlan | None) -> ToolResult | None:
        """改稿不能遗失原要求。变更已有结构须有后续用户输入和与变更范围相符的真实选择。"""
        accepted = self.evidence.accepted_document(job)
        run = self.journal.run
        if not accepted:
            if job.parent_ref is not None:
                return None
            agreed = self.evidence.confirmed_count_scope
            missing = unaddressed_counts(plan, self.evidence.answers.statements) if plan is not None else ""
            ambiguous = plan is not None and confirm_count_scope(plan)
            if (not agreed and not ambiguous and not missing
                    and (plan is not None or not self.evidence.unresolved_document())):
                return None
            if missing and not agreed and not self.evidence.unresolved_document():
                return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                    issues=[{"code": "document_count_unaddressed", "field": "document.counts"}],
                    message=f"原话含{missing}，计划尚未涉及。请核对原文并补齐明确要求及范围。"
                            "背景、近似量和已取消要求不要填入。仍有未决项时再次提交计划，由用户确认。")
            scope = json.dumps(
                (run.task_ref, structure(plan), missing, self.evidence.answers.statements), ensure_ascii=False,
            )
            approve = COUNT_SCOPE + sha256(scope.encode()).hexdigest()[:40]
            if agreed == approve:
                return None
            detail = f"原文提到了{missing}，下面的计划没有限定{missing}。" if missing else ""
            if ambiguous:
                detail += "请确认段数范围。全文统计包括前言，每节段数按主节分别统计。"
            question = detail + "是否按以下要求交稿？\n\n" + document_summary(plan)
            if not agreed and call.tool_ref == "task.prepare_document" and len(question) <= 4000:
                options = (TaskQuestionOption(option_id=DOCUMENT_DECISION + "recheck", label="重新核对要求"),
                           TaskQuestionOption(option_id=approve, label="按此计划交稿" if missing else "同时采用"))
                waiting = self.wait_for_input(job, call, TaskQuestionOutcome(question=question, options=options))
                return replace(waiting, rejected=True)
            return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                issues=[{"code": "document_count_scope", "field": "document.counts"}],
                message="请重新核对文档结构和计数范围。不可省略已确认的要求。")
        if structure(accepted[1]) == structure(plan):
            return None
        step, previous = accepted
        first, next_plan = document_summary(previous), document_summary(plan)
        question = f"是否调整已接受的文档要求？\n\n原要求　{first}\n\n新要求　{next_plan}"
        if run.user_inputs and run.user_inputs[-1].round_number >= step.round_number and len(question) <= 4000:
            last = run.user_inputs[-1]
            scope = json.dumps((step.step_ref, structure(previous), structure(plan)), ensure_ascii=False)
            approve = DOCUMENT_DECISION + sha256(scope.encode()).hexdigest()[:40]
            if self.evidence.answered and self.evidence.answered[-1][0] == last and last.question == question:
                if last.selected_option_id == approve:
                    return None
            elif call.tool_ref in PREPARATIONS and not (last.selected_option_id or "").startswith(RESERVED_DECISIONS):
                options = (TaskQuestionOption(option_id=DOCUMENT_DECISION + "keep", label="保留原要求"),
                           TaskQuestionOption(option_id=approve, label="按新要求调整"))
                waiting = self.wait_for_input(job, call, TaskQuestionOutcome(question=question, options=options))
                return replace(waiting, rejected=True)
        return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                            issues=[{"code": "document_requirement_lost", "field": "document"}],
                            message="请按已受理的文档要求继续。正文修订不得省略文件、已定章节或数量。")

    def _reject_row(
        self, fields: Callable[[], SchemaFields], job: RuntimeJob, call: ToolCall, preparation: TaskAnswerPreparation,
        evidence: AnswerEvidence, issue: TaskValidationIssue,
    ) -> ToolResult:
        """只反馈本次工具可写的字段和已授权的选项。纠错按拒绝的原行计，不按瞬时引用编号计。"""
        assert issue.index is not None
        selection = preparation.rows[issue.index]
        available = selectable_rows(evidence, read_rows(evidence.observations))
        current = available.get(selection.citation_id)
        part = "citation_id" if issue.field == "citation_ids" else "cells"
        path = ("rows", issue.index, part) if available else ()
        field = parameter_issue(path, fields())["field"]
        previous = evidence.citations.get(selection.citation_id)
        candidates = [current] if current else []
        if previous and not current and selection.citation_id not in evidence.conflicts:
            candidates = [row for row in available.values() if (
                row.source.space_ref, row.source.source_ref, row.source.source_version_ref,
                row.source.sheet, row.source.row
            ) == (previous.space_ref, previous.source_ref, previous.source_version_ref, previous.sheet, previous.row)]
        hints = [row.source.citation_id + " / " + "、".join(tuple(row.values)[:12])
                 for row in candidates or list(available.values())[:6]]
        message = ("当前有效引用与本行可选地址（节选）：" + "；".join(hints) if hints
                   else "暂无可核对的完整原行，请先核对来源或说明缺口。")
        detail = asdict(issue)
        attempt = None
        if current and part == "cells":
            source = current.source
            # 仅在原行签名、版本、权限与内容均已由 read_rows 核对后使用，绝不替代重新授权。
            identity = observation_digest([source.space_ref, source.source_ref, source.source_version_ref,
                                           source.sheet, source.row, current.excerpts])
            detail["source_identity"] = identity
            attempt = observation_digest([identity, sorted(selection.cells), sorted(selection.columns)])
        return self.reject(job, call.tool_ref, {}, category="answer_declaration", issues=[detail],
                            message=message, attempt=attempt, input_field=str(field))

    def _require_row_selection(
        self, job: RuntimeJob, tool: str, claim: TaskAnswerEvidence, observations: tuple[TaskObservation, ...],
    ) -> ToolResult | None:
        """新引文和正文自动绑定都不能代替选格。已按原行生成的声明按原协议回放。"""
        if not claim.direct_quotes:
            return None
        rows = read_rows(observations)
        if not any(quote.citation_id in rows for quote in claim.direct_quotes):
            return None
        field = "answer" if tool == "assistant.text" else "rows" if tool == "task.prepare_answer" else "direct_quotes"
        return self.reject(job, tool, {}, category="answer_declaration",
            issues=[{"code": "table_record_required", "field": field}],
            message="表格原值须从完整原行用 task.prepare_answer 的 rows 选取对象格和数据格。")

    async def prepare_answer(
        self, job: RuntimeJob, preparation: TaskAnswerPreparation, call: ToolCall,
        fields: Callable[[], SchemaFields],
    ) -> ToolResult:
        """先核可提前判定的依据；同次响应的完整正文或逐项核查稿进入校验，其余进入正文生成。"""
        if isinstance(preparation, TaskDocumentPreparation) and not permits_document(
            self.evidence.branch, root=job.parent_ref is None,
        ):
            return self.reject(job, call.tool_ref, {}, category="parameters",
                issues=[{"code": "document_not_available", "field": "document"}],
                message="此步骤只提交聊天正文。请按本步要求交付可供后续使用的内容。")
        if preparation.checks and set(self.evidence.check_scope(job, withdrawn=True)).intersection(
            item.name for item in preparation.checks
        ):
            return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                issues=[{"code": "check_withdrawn", "field": "checks"}],
                message="请移除用户已确认撤回的事项，并仅关联仍需核查的原句。")
        if revision := preparation.scope_revision:
            removed = omitted_checks(self.evidence.check_scope(job), preparation.checks)
            question = "是否从本次核查中撤回以下事项？\n" + "\n".join("· " + name for name in removed)
            if revision != self.evidence.scope_revision(job) or not removed or len(question) > TASK_QUESTION_MAX_LENGTH:
                return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                    issues=[{"code": "scope_revision_invalid", "field": "scope_revision"}],
                    message="仅首次声明可逐字引用本轮补答提议撤回事项。请保留其他事项，范围过长时请拆分。")
            step_ref = self.journal.tool_step_ref(job, call.call_ref)
            options = (TaskQuestionOption(option_id=CHECK_DECISION + "keep", label="保留原核查范围"),
                       TaskQuestionOption(option_id=withdrawal_option(step_ref), label="撤回所列事项"))
            waiting = self.wait_for_input(job, call, TaskQuestionOutcome(question=question, options=options))
            return replace(waiting, rejected=True)
        if isinstance(preparation, TaskDocumentPreparation) and preparation.reuse_document is not None:
            if conflict := self.evidence.document_reuse_issue(job):
                return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                                    issues=[{"code": conflict.code, "field": conflict.field}], message=conflict.message)
            document = self.evidence.documents.get(preparation.reuse_document) if job.parent_ref is None else None
            if (document is None or preparation.document is not None or preparation.citation_ids
                    or preparation.checks or preparation.direct_quotes or preparation.calculations
                    or preparation.rows or preparation.limitations or preparation.follow_up
                    or job.messages[-1].content_text.strip()):
                return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                    issues=[{"code": "document_selection_invalid", "field": "reuse_document"}],
                    message="请从当前会话候选中选择原报告地址并单独提交，不附正文或新的依据。")
            return ToolResult("原报告可供下载。", outcome=JobStatus.COMPLETED,
                              outcome_json=_ANSWER.dump_json(TaskAnswer(outputs=(document,))).decode())
        observations = self.journal.observations(job)
        if rejected := self._require_row_selection(job, call.tool_ref, preparation, observations):
            return rejected
        try:
            if (preparation.rows or preparation.quotes_only) and job.messages[-1].content_text.strip():
                raise ValueError("selection_mixed")
            decision = preparation.declaration(observations)
        except TableSelectionError as error:
            code, field, hint = {
                "invalid_table_selection": ("table_selection_invalid", "citation_ids",
                    "行引用已失效、冲突或重复。请核对当前可用引用，同一行只选一次。"),
                "invalid_table_cell": ("table_cell_invalid", "direct_quotes",
                    "地址重复或不在当前行。选择本行原格，不填写表头地址。"),
                "table_selection_too_long": ("table_selection_too_long", "direct_quotes",
                    "所选单元格及其表头超过交付容量，请缩小范围。"),
            }[str(error)]
            return self._reject_row(fields, job, call, preparation, AnswerEvidence.read(observations),
                                    TaskValidationIssue(code=code, field=field, index=error.index, message=hint))
        except ValueError:
            if preparation.quotes_only:
                return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                    issues=[{"code": "selection_invalid", "field": "quotes_only"}],
                    message="请只从已读原文中选择整条 citation_ids 或连续节选 direct_quotes，"
                            "不附正文、其他来源、计算或核对项。")
            return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                issues=[{"code": "selection_invalid", "field": "rows" if preparation.rows else "citation_ids"}],
                message=("请从当前 rows 的 citation_id 选项选行。同一行回读后使用最新有效引用，"
                         "对象格和所需数据格都应属于该行。只提交 rows，不附正文。"
                         if preparation.rows else "请核对本轮的原始记录和引用。"))
        if decision.follow_up and job.parent_ref is not None:
            return self.reject(job, call.tool_ref, {}, category="parameters",
                issues=[{"code": "child_follow_up", "field": "follow_up"}],
                message="需要澄清的内容应作为子任务的问题交给协调者。")
        prior = self._last_preparation(job, current_step=self.journal.tool_step_ref(job, call.call_ref))
        if prior:
            previous = prior.declaration(observations)
            supplied = read_json_object(call.arguments_json)
            # 核查事项跨多次修订汇集，在全文校验时逐项披露未核部分。
            for name in ("direct_quotes", "calculations", "follow_up"):
                if (getattr(previous, name) and not getattr(decision, name)
                        and (name not in supplied or not decision.limitations)):
                    return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                        issues=[{"code": "evidence_revision_incomplete", "field": name}],
                        message=f"请保留原 {name}。需撤回时请明确清空该字段，并在 limitations 说明不能核实的部分。")
            if previous.citation_ids and not decision.citation_ids and not decision.limitations:
                return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                    issues=[{"code": "citation_required", "field": "citation_ids"}],
                    message="请保留仍采用的依据。撤回结论时请在 limitations 写明限制。")
        review = self.evidence.answer_review(job, observations, document=decision.document is not None)
        _, issues = await validate_task_answer(decision, observations=observations, table_selections=preparation.rows,
                                               is_root=job.parent_ref is None, review=review,
                                               check_scope=self.evidence.check_scope(job) if decision.checks else ())
        if issues:
            security = any(issue.rule_id for issue in issues)
            if (preparation.rows and not security and len(issues) == 1 and issues[0].index is not None
                    and issues[0].code.startswith("table_")):
                return self._reject_row(fields, job, call, preparation, review.observed, issues[0])
            return self.reject(job, call.tool_ref, read_json_object(call.arguments_json),
                category="output_security" if security else "answer_declaration",
                issues=[asdict(issue) for issue in issues], message="回答依据需要修正，请按字段核对原来源与计算。")
        if change := self._guard_document(job, call, decision.document):
            return change
        if only_unmatched_names(observations):
            if (decision != TaskAnswerDeclaration() or preparation.body_complete
                    or job.messages[-1].content_text.strip()):
                return self.reject(job, call.tool_ref, read_json_object(call.arguments_json),
                    category="answer_declaration", issues=[{"code": "catalog_name_only", "field": "answer"}],
                    message="目前只有文件名筛选结果。请先检索正文，或仅声明目录结果。")
            return ToolResult("只确认本次名称筛选没有匹配。",
                              response_context_json=ANSWER_DECLARATION.dump_json(decision).decode())
        picture = visual_body(decision, visual_readings(observations))
        if picture and job.messages[-1].content_text.strip():
            return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                                issues=[{"code": "visual_selection_only", "field": "citation_ids"}],
                                message="采用图像条目时由系统按引用和定位生成正文，请勿另附文字。")
        if preparation.rows and needs_table_review(preparation.rows, prior.rows if prior else (), observations):
            return ToolResult("选格与原行一致，尚未交付。请从用户原问重新逐项核对每个对象、比较项、排除项"
                              "和计量口径，再与整行表头及已选格对照。遗漏、多选或错选时请纠正。"
                              "确认后用 task.prepare_answer 重新提交完整 rows，不附正文。口径不明时请追问。")
        if uses_check_layout(decision) or preparation.rows or preparation.quotes_only or picture:
            return ToolResult("依据已登记，进入交付核验。",
                              response_context_json=ANSWER_DECLARATION.dump_json(decision).decode())
        instructions = ["回答依据已确认。正文仍须完整核验，不调用工具、不输出内部分析。"
            + ("同次正文作为答复开头保留；下一次只从原文末尾续写其余内容，前后合并后应能独立回答原问题。"
               if job.messages[-1].content_text.strip() and not preparation.body_complete else
               "需要生成时，请直接写能独立回答原问题的完整正文，不只给收尾或引用其他未交付草稿。")]
        if decision.document:
            instructions.append("直接生成文档源稿，主标题文字与 title 相同。已声明的必备章节按顺序及指定层级书写，"
                                "按照 counts 核对正文。自然段间留空行。会话说明单独交付。")
        if decision.citation_ids:
            instructions.append("每项事实后使用对应来源的 answer_marker。未提供短标记时写 [^原citation_id]。"
                "不自行编号或列脚注清单；除引用标记外不展示内部标识。区分原文、摘要和假设，保留时间、单位、范围及排除项。")
        if decision.direct_quotes:
            instructions.append("完整答复须逐字包含每项 direct_quotes 的 text，保留开头已有的引文不重复生成。"
                "来源标记放在引文末尾的同一段内。"
                "同一事实出现在摘要和引文时，两处都引用支持该事实的原片段。仅 U+00A0 与 U+0020 空格一对一等价。")
        if decision.calculations:
            instructions.append("完整答复中的计算结果须关联必要依据，说明原数值与派生指标的区别，保留口径、假设与排除项。")
        return ToolResult("".join(instructions), response_context_json=ANSWER_DECLARATION.dump_json(decision).decode())

    async def receive_content(
        self, job: RuntimeJob, text: str, check: Callable[[], Awaitable[None]],
    ) -> None:
        """仅向根任务发布已核权的草稿分片。仍待声明依据的正文留到全文校验。"""
        if job.parent_ref is not None:
            return
        reference = self.journal.active_models[job.job_ref]
        if reference not in self._drafts:
            # 一个根任务同一时刻只生成一个正文；旧尝试内容不留在进程缓冲中。
            # 模型调用期间已采用事实不变，避免逐 token 重建观察；授权仍逐批实时执行。
            self._drafts.clear()
            observations = self.journal.observations(job)
            run = self.journal.run
            # 事先选定依据不等于最终陈述已核验。受保护内容、文件及改稿只通过已持久化的结果交付。
            declaration = (read_task_answer_declaration(job.response_context_json)
                           if job.response_context_json is not None else None)
            protected = (requires_answer_declaration(observations)
                         or any(o.tool_ref in {"agent.read", "agent.wait"} for o in observations)
                         or run.inherited_bindings or run.knowledge.mode == "required"
                         or run.attachments.approved or run.knowledge.explicit
                         or run.knowledge.upload or self.evidence.branch is not None
                         or (declaration and declaration != TaskAnswerDeclaration())
                         or self.evidence.unresolved_document()
                         or (declaration is None and self.evidence.requires_selection(job, observations)))
            publisher = None
            if not protected and not draft_revision_request(job.messages[-1]):
                prepared = answer_preparation(job, observations)
                publisher = AnswerDraftPublisher(self.journal.write_answer_stream, reference, check,
                    retained_prefix=prepared.prefix if prepared else "", observation=self.journal.answer_observation)
            self._drafts[reference] = publisher
        publisher = self._drafts[reference]
        if publisher is not None:
            await publisher.receive(text)
        elif text and self.journal.answer_observation is not None:
            observed = self.journal.answer_observation
            now = try_monotonic_start_ns()
            observed.received(len(text), now)
            observed.buffer(released=0, reason="answer_declaration", recoveries=0, parsed=0, now=now)

    def _last_preparation(
        self, job: RuntimeJob, *, current_step: str | None = None,
    ) -> TaskAnswerPreparation | None:
        """回读本成员本轮成功的准备调用，保留原始选列。取得新的结果页或业务观察后重新选据。"""
        for step in reversed(self.journal.steps):
            if (step.kind not in {"tool", "delegation"} or step.step_ref == current_step
                    or step.round_number != self.journal.run.round.number
                    or step.parent_step_ref != delegation_anchor_ref(job)):
                continue
            if step.state != "completed" or step.result_json is None:
                return None
            receipt = self.journal.step_observation(step)
            if (receipt.tool_ref in {"agent.read_context", EXPAND_TOOLS.tool_ref}
                    or (receipt.tool_ref == "task.observe" or receipt.reread_of)
                    and "result_page" not in receipt.data):
                continue
            if receipt.status == "rejected":
                continue
            if receipt.status != "success" or receipt.tool_ref not in PREPARATIONS:
                return None
            return prior_preparation(step, receipt)
        return None

    def _render_draft(self, layout: DocumentSections, reference: str, source: str) -> str:
        """修订行号指向同一稿件的用户可见 Markdown。只解释当次实际派发的分节协议。"""
        return layout.render(source) if self.evidence.sent_schema(reference, layout.schema()) else source

    def _printed_tool_call(self, text: str, model_ref: str) -> bool:
        """只识别该次请求中开放的工具名和一份完整 JSON 参数组成的裸正文。"""
        fields = text.split(maxsplit=1)
        if len(fields) != 2 or fields[1][0] not in '{"[':
            return False
        try:
            json.loads(fields[1])
        except (ValueError, RecursionError):
            return False
        step = next(step for step in reversed(self.journal.steps) if step.step_ref == model_ref)
        return any(spec["tool_ref"] == fields[0] for spec in json.loads(step.input_json).get("tools", ()))

    def prepared_without_text(self, job: RuntimeJob) -> bool:
        """按明确选择从原始回执排版，恢复时重核观察与声明。"""
        if job.response_context_json is None or len(job.calls) != 1:
            return False
        if job.calls[0].call.tool_ref == "attachment.read":
            return True  # 完整回执在 answer_preparation 中与本轮采用记录比对。
        if job.calls[0].call.tool_ref not in PREPARATIONS:
            return False
        declaration = read_task_answer_declaration(job.response_context_json)
        selected = read_json_object(job.calls[0].call.arguments_json)
        if selected.get("rows") or selected.get("quotes_only") is True:
            return True
        observations = self.journal.observations(job)
        return (uses_check_layout(declaration) or bool(visual_body(declaration, visual_readings(observations)))
                or declaration == TaskAnswerDeclaration() and only_unmatched_names(observations))

    def _resolve_sources(
        self, job: RuntimeJob, message: ModelMessage, observations: tuple[TaskObservation, ...],
        review: AnswerReview, body_text: str, *, revised: bool,
    ) -> tuple[str, str, TaskAnswerDeclaration | None] | ToolResult:
        """正文没有预先声明时，仅按该次派发的结构解析并核对来源。"""
        declaration: TaskAnswerDeclaration | None = None
        answer_text = body_text
        reference = self.journal.active_models[job.job_ref]
        originals: dict[str, tuple[str, str]] = {}
        if (declaration is None and job.parent_ref is None and not message.tool_calls
                and (receipts := receipt_revision(job.messages[job.initial_message_count:-1],
                                                   observations, self.journal))
                and self.evidence.sent_schema(reference, receipts.schema())):
            corrected = receipts.read(answer_text)
            if corrected is None:
                self._drafts.pop(reference, None)
                return self.reject(job, "assistant.text", {}, category="answer_declaration",
                    issues=[{"code": "receipt_answer_invalid", "field": "answer"}],
                    message="未能核对答复的依据，请使用实际回执提交引用和计算记录。")
            body_text, declaration = corrected
            answer_text = body_text
        active = job.messages[job.initial_message_count:-1]
        retrieved = (self.evidence.unselected_knowledge_sources(job, observations)
                     if declaration is None and missing_declaration(active) else {})
        if (declaration is None and not message.tool_calls
                and answer_text.lstrip().startswith("{")
                and (matches := retrieved or self.evidence.statement_originals(job, observations))):
            markers = {f"[^{alias}]": ref for ref, alias in source_markers(observations, matches).items()}
            complete_set = bool(self.journal.run.attachments.approved)
            forms: tuple[str, ...] = STATEMENT_FORMS if complete_set else ()
            if complete_set and self.evidence.sent_schema(reference, statement_schema(markers, forms=PARAPHRASE_ONLY)):
                forms = PARAPHRASE_ONLY
            schema = statement_schema(markers, forms=forms, assess_coverage=bool(retrieved))
            if self.evidence.sent_schema(reference, schema):
                error = ("source_statement_invalid" if retrieved else
                         "attachment_statement_invalid" if complete_set else
                         "snapshot_statement_invalid")
                stated = sourced_statements(answer_text, markers, matches, observations,
                                            cover_all_sources=complete_set, forms=forms,
                                            selected_context=(self.journal.run.goal,) if retrieved else ())
                if not isinstance(stated, tuple):
                    self._drafts.pop(reference, None)
                    if stated == "needs_evidence":
                        return ToolResult("请按问题继续补读或使用工具，充分核对后再声明依据。")
                    return self.reject(job, "assistant.text", {}, category="answer_declaration",
                        issues=[{"code": error, "field": "result" if retrieved else "statements"}],
                        message="请核对每项陈述、所问对象和原文出处。")
                answer_text, declaration = stated
        if (declaration is None and job.parent_ref is None and not message.tool_calls
                and any(o.tool_ref == "attachment.read" for o in observations)):
            run = self.journal.run
            if (not run.source_scope and not run.plugin_ids
                    and run.knowledge.mode != "required" and not run.knowledge.upload
                    and (review.observed.visual_model_unavailable(run.metadata) or all(
                        o.tool_ref == "attachment.read" and o.status == "unavailable"
                        and o.data.get("visual_frame_digest") and o.source_bindings and not o.citations
                        for o in observations))):
                # 没有图像证据可引用。只提交平台核实过的状态，丢弃未声明依据的模型草稿。
                answer_text = VISUAL_INCONCLUSIVE
                declaration = TaskAnswerDeclaration()
            originals = review.observed.attachment_originals(())
            if (originals and answer_text.lstrip().startswith("{")
                    and (markers := visual_statement_markers(observations, originals))
                    and self.evidence.sent_schema(reference, statement_schema(markers))):
                stated = sourced_statements(answer_text, markers, originals, observations)
                if not isinstance(stated, tuple):
                    self._drafts.pop(reference, None)
                    if stated == "needs_evidence":
                        return ToolResult("请按问题继续使用工具，充分核对后再答复。")
                    return self.reject(job, "assistant.text", {}, category="answer_declaration",
                        issues=[{"code": "visual_statement_invalid", "field": "statements"}],
                        message="请转述实际读到的图像内容，每一项使用相应的图像脚注。")
                answer_text, declaration = stated
            if originals and declaration is None:
                answer_text = bind_answer_markers(answer_text, source_markers(observations, originals))
                cited = inline_declaration(answer_text, originals, observations)
                if isinstance(cited, TaskValidationIssue):
                    self._drafts.pop(reference, None)
                    return self.reject(job, "assistant.text", {}, category="answer_declaration",
                        issues=[asdict(cited)], message=cited.message, replace_line=cited.line_number
                        if revised or body_text == draft_source_body(job, len(job.messages) - 1)
                        else None)
                declaration = cited
        if declaration is None and job.parent_ref is None:
            target = self.evidence.selected_documents()
            if target is not None and (upload_originals := target.original_citations(observations)):
                aliases = source_markers(observations, upload_originals)
                supplemented = has_document_supplement(active, target, observations)
                candidate = answer_text.strip()
                if candidate.startswith("```json\n") and candidate.endswith("\n```"):
                    candidate = candidate[8:-4].strip()
                require_each = isinstance(target, UploadQuestionSources)
                if candidate.startswith("{") and (view := upload_statement_view(
                    initial_search_calls(job.messages, job.initial_message_count), observations,
                    upload_originals, aliases, source_scope=target.source_refs, supplemented=supplemented,
                )) is not None and (require_each or self.evidence.sent_schema(
                        reference, statement_schema(view.markers, assess_coverage=True))):
                    assess = not require_each
                    run = self.journal.run
                    scope = selected_question_context(run.goal, run.metadata.get("history")) if assess else ()
                    stated = sourced_statements(candidate, view.markers, upload_originals, observations,
                                                cover_all_sources=require_each, selected_context=scope)
                    if not isinstance(stated, tuple):
                        self._drafts.pop(self.journal.active_models[job.job_ref], None)
                        # 本轮明确要求重新判断时，允许模型改为申请补读。已退回的草稿不能视为一次补读。
                        if stated == "needs_evidence" and (assess or not has_answer_text(active)):
                            return ToolResult("请继续检索或按原观察补读，取得充分依据后调用 task.prepare_answer。")
                        field = "result" if assess else "statements"
                        rule = "覆盖每份上传文件。" if require_each else "只引用与所问对象相符的资料。"
                        if assess:
                            rule += "result 只能选带 subject 和来源的陈述数组、insufficient 或 read_more。"
                        return self.reject(job, "assistant.text", {}, category="completion_protocol",
                            issues=[{"code": "source_statement_invalid", "field": field}],
                            message="逐项提供 text 和对应原文的 source 标记，直接引用须与所选原文一致。" + rule)
                    answer_text, declaration = stated
                elif require_each or (self.journal.run.model_binding is not None
                                      and not self.journal.run.model_binding.structured_output
                                      and not candidate.startswith("{")):
                    answer_text = bind_answer_markers(answer_text, aliases)
                    cited = inline_declaration(answer_text, upload_originals, observations,
                                               cover_all_sources=require_each)
                    if isinstance(cited, TaskAnswerDeclaration):
                        declaration = cited
        if (declaration is None and not message.tool_calls and job.parent_ref is None
                and (calculation := review.observed.scalar_calculation(answer_text)) is not None):
            declaration = TaskAnswerDeclaration(calculations=(calculation,))
        return body_text, answer_text, declaration

    async def finalize(
        self, job: RuntimeJob, message: ModelMessage, can_read_attachments: Callable[[], bool],
    ) -> ToolResult:
        """核验正文与已声明的依据。上传根任务可随正文提交所选版本的原文引用。"""
        observations = self.journal.observations(job)
        root = job.parent_ref is None
        prior = self._last_preparation(job) if job.response_context_json is None else None
        reusable = prior.declaration(observations) if prior else None
        if reusable and reusable.direct_quotes and read_rows(observations).keys() & set(reusable.citation_ids):
            return self.reject(job, "assistant.text", {}, category="completion_protocol",
                               issues=[{"code": "table_review_required", "field": "answer"}],
                               message="选格尚待复核。请用 task.prepare_answer 重新提交完整 rows，或向用户追问。")
        declaration = (read_task_answer_declaration(job.response_context_json)
                       if job.response_context_json is not None else reusable)
        # 普通消息的自动排版只属于原工具响应。改写正文仍须核验相同事项与逐字引文。
        auto_checks = reusable is None and uses_check_layout(declaration)
        prepared = answer_preparation(job, observations)
        name_only = declaration == TaskAnswerDeclaration() and only_unmatched_names(observations)
        record_answer = bool(message.tool_calls and prepared and self.prepared_without_text(job)
                             and not name_only and not uses_check_layout(declaration))
        if (message.tool_calls and prepared is not None and not prepared.complete
                and not uses_check_layout(declaration) and not name_only and not record_answer):
            return ToolResult("答复开头已保存，尚待核验。请按准备结果中的开头继续补齐正文，不重复开头；"
                              "前后合并后须能独立回答原问题。", response_context_json=job.response_context_json)
        prefix = prepared.prefix if prepared is not None and not message.tool_calls else ""
        body_text = prepared_answer_body(prefix, message.content_text)
        editable_document = root and declaration is not None and declaration.document is not None
        reference = self.journal.active_models[job.job_ref]
        revision = None
        assembled = False
        if root and not message.tool_calls and job.messages[-1] == message:
            layout = DocumentSections.from_plan(declaration.document) if declaration and declaration.document else None
            assembled = layout is not None and self.evidence.sent_schema(reference, layout.schema())
            try:
                if layout is not None and assembled:
                    body_text = layout.render(body_text)
                else:
                    revision = corrected_draft(job, render=partial(self._render_draft, layout) if layout else None)
            except (ValueError, RecursionError):
                if assembled:
                    return self.reject(job, "assistant.text", {"answer": body_text}, category="completion_protocol",
                        issues=[{"code": "document_sections_invalid", "field": "document.headings"}],
                        message="未能按已定章节核实各段归属。请保留原提纲和依据，按标题提交完整 Markdown 稿。")
                return self.reject(job, "assistant.text", {}, category="completion_protocol",
                    issues=[{"code": "document_revision_invalid", "field": "answer"}],
                    message="稿件版本、行号或原文不匹配。请沿用原依据提交完整正文。")
            if revision is not None:
                body_text = revision
        answer_text = body_text
        if declaration and not message.tool_calls and job.response_context_json is not None:
            answer_text = bind_answer_markers(body_text, declared_markers(observations, declaration.citation_ids))
        review = self.evidence.answer_review(job, observations, document=bool(declaration and declaration.document))
        if declaration is None:
            resolved = self._resolve_sources(
                job, message, observations, review, body_text, revised=revision is not None,
            )
            if isinstance(resolved, ToolResult):
                return resolved
            body_text, answer_text, declaration = resolved
            if declaration and (rejected := self._require_row_selection(
                    job, "assistant.text", declaration, observations)):
                self._drafts.pop(reference, None)
                return rejected
        declared = declaration is not None
        declaration = declaration or TaskAnswerDeclaration()
        requirements = review.requirements
        if auto_checks or name_only or record_answer:
            prepared_call = message.tool_calls[0] if len(message.tool_calls) == 1 else None
            if prepared is None or prepared_call is None or job.messages[prepared.receipt_index - 1] != message:
                raise ValueError("task_answer_preparation_invalid")
            if record_answer:
                answer_text = (visual_body(declaration, visual_readings(observations))
                               or quote_body(declaration.direct_quotes))
            elif name_only:
                answer_text = _NAME_FILTER_STATUS
        if auto_checks:
            report = checked_answer(declaration, requirements.statements, display_units=requirements.display_units)
            if isinstance(report, TaskValidationIssue):
                return self.reject(job, "task.prepare_answer", {}, category="answer_declaration",
                                    issues=[asdict(report)], message=report.message)
            decision = report
        else:
            if len(answer_text) > PUBLIC_ANSWER_TEXT_MAX_CHARS:
                return self.reject(job, "assistant.text", {}, category="answer_declaration",
                    issues=[{"code": "answer_too_long", "field": "answer"}],
                    message="完整排版结果超出正文容量。请在保留要求和依据的前提下精简，无法满足时说明限制。")
            decision = TaskFinish(answer=answer_text, citation_ids=declaration.citation_ids,
                direct_quotes=declaration.direct_quotes, calculations=declaration.calculations,
                limitations=declaration.limitations, checks=declaration.checks, document=declaration.document,
                follow_up=declaration.follow_up)
        call = ToolCall(call_ref=reference, tool_ref="assistant.text",
                        arguments_json=json.dumps(asdict(decision), ensure_ascii=False))
        publisher = self._drafts.pop(reference, None)
        if publisher is not None and not publisher.matches(message.content_text):
            raise ValueError("answer_stream_final_content_mismatch")
        if message.tool_calls:
            # 工具轮的增量已撤回；原正文只作为待核候选，不能续用已作废草稿的发布游标。
            publisher = None
        elif self._printed_tool_call(body_text, reference):
            return self.reject(job, call.tool_ref, {}, category="completion_protocol",
                issues=[{"code": "native_tool_call_required", "field": "tool_calls"}],
                message="工具名称和参数写在正文中不会执行。需要查阅时请发起原生工具调用，再按结果回答。"
                        "若用户要看调用示例，请用代码块标明示例。")
        knowledge_unavailable, knowledge_citation_ids = self.evidence.knowledge_evidence(job)
        repeated = self._reject_clarification_replay(job, decision.answer, call, field="answer")
        if repeated is not None:
            return repeated
        if not declared and self.evidence.requires_selection(job, observations):
            if only_unmatched_names(observations):
                return self.reject(job, "assistant.text", {}, category="completion_protocol",
                    issues=[{"code": "catalog_name_only", "field": "answer"}], message=NAME_FILTER_GUIDANCE)
            if pending_result_reads(job.messages[job.initial_message_count:-1], observations):
                return self.reject(job, "assistant.text", {}, category="completion_protocol",
                    issues=[{"code": "result_read_required", "field": "answer"}],
                    message="尚未读取返回值。先用 pending_result_reads 的参数调用 task.observe。"
                            "如果只报告执行状态，请用 task.prepare_answer 明确声明依据。")
            return self.reject(job, "assistant.text", {"answer": message.content_text}, category="completion_protocol",
                issues=[{"code": "prepare_required", "field": "answer"}],
                message="这份草稿尚未声明实际采用的依据，已撤回。请保留必要的限制。")
        if root:
            if change := self._guard_document(job, call, decision.document):
                return change
            await self.journal.begin_answer_validation(job, evidence=job.response_context_json or "{}")
        return await self._validate(
            job, call, decision, observations, review, publisher, body_text,
            knowledge_unavailable=knowledge_unavailable, knowledge_citation_ids=knowledge_citation_ids,
            name_only=name_only, editable_document=editable_document, revised=assembled or revision is not None,
            table_selections=prepared.rows if prepared else (),
            can_read_attachments=can_read_attachments,
        )

    async def _validate(
        self, job: RuntimeJob, call: ToolCall, decision: TaskFinish, observations: tuple[TaskObservation, ...],
        review: AnswerReview, publisher: AnswerDraftPublisher | None, body_text: str, *,
        knowledge_unavailable: bool, knowledge_citation_ids: frozenset[str], name_only: bool,
        table_selections: tuple[TableSelection, ...],
        editable_document: bool, revised: bool, can_read_attachments: Callable[[], bool],
    ) -> ToolResult:
        """正式校验过程中保留计时、失败反馈与草稿发布顺序。"""
        root = job.parent_ref is None
        attachment_refs = self.journal.run.attachments.approved
        available = attachment_refs
        attachment_labels = {ref: f"本轮附件 {index + 1}" for index, ref in enumerate(available)}
        started = try_monotonic_start_ns()
        try:
            branch = self.evidence.branch if root else None
            validate = partial(validate_task_answer, observations=observations, table_selections=table_selections,
                branch=branch.summary if branch is not None else None,
                is_root=job.parent_ref is None, validator=self.validator, knowledge_unavailable=knowledge_unavailable,
                knowledge_required=(root and not name_only
                                    and self.journal.run.knowledge.mode == "required"),
                disclose_unused_sources=(self.journal.run.knowledge.enabled and (
                    review.requirements.previous_inputs is not None
                    or self.journal.run.knowledge.explicit and bool(self.journal.run.source_scope))),
                knowledge_citation_ids=knowledge_citation_ids, attachment_labels=attachment_labels,
                attachment_refs=attachment_refs,
                review=review, check_scope=self.evidence.check_scope(job))
            answer, issues = await validate(decision)
            if answer is None or issues:
                if (root and available and not review.observed.citations and issues
                        and all(i.code == "citation_unknown" for i in issues)
                        and can_read_attachments()):
                    return self.reject(job, call.tool_ref, decision,
                        category="answer_declaration", issues=[asdict(issue) for issue in issues],
                        message="本次没有已读来源，上轮脚注无法重复使用。需要引用附件时请先取得本轮读取授权，"
                                "用本轮读取的资料和真实工具结果重新交付。")
                line = issues[0].line_number if len(issues) == 1 else None
                can_edit = bool(root and (editable_document or line is not None) and issues and all(
                    i.field in {"answer", "document.headings", "document.title", "document.counts"} and not i.rule_id
                    for i in issues)
                    and (revised
                         or body_text == draft_source_body(job, len(job.messages) - 1)))
                return self.reject(job, call.tool_ref, decision,
                    category="output_security" if any(issue.rule_id for issue in issues) else "answer_declaration",
                    issues=[asdict(issue) for issue in issues], replace_line=line if can_edit else None,
                    editable_document=can_edit and editable_document,
                    retry_preparation=(("task.prepare_document" if decision.document else "task.prepare_answer")
                                       if issues and all(i.code == "quote_not_in_answer" for i in issues) else None),
                    message=("可在原稿上修正所列问题。更换来源、引文或计算须重新声明。" if can_edit else
                             "请按字段修正。更换来源、引文或计算须重新声明。"))
            if branch and branch.required_missing:
                # 确认缩小范围只允许继续处理，不补足缺失的依据。沿用受限结果的下载和历史读取边界。
                if decision.follow_up:
                    return self.ask_user(job, call, TaskAskUser(question=decision.follow_up))
                if not answer.partial_reason:
                    answer = replace(answer, partial_reason="evidence_incomplete")
            if answer.partial_reason:
                return ToolResult("已保留可核部分，本轮仍有缺项。", outcome=JobStatus.BLOCKED,
                                  reason=answer.partial_reason, outcome_json=_ANSWER.dump_json(answer).decode())
            if decision.follow_up:
                return self.ask_user(job, call, TaskAskUser(question=decision.follow_up), report=answer)
            if publisher is not None:
                await publisher.finish(body_text)
            return ToolResult("答复已交付。", outcome=JobStatus.COMPLETED,
                              outcome_json=_ANSWER.dump_json(answer).decode())
        except PublicAssistantOutputError as error:
            return self.reject_unsafe_output(job, call, error)
        finally:
            if job.parent_ref is None and self.journal.answer_observation is not None:
                self.journal.answer_observation.duration("final_validation_ms", started, try_monotonic_start_ns())

    def ask_user(
        self, job: RuntimeJob, call: ToolCall, question: TaskAskUser, *, report: TaskAnswer | None = None,
    ) -> ToolResult:
        """核验模型直接提出的问题、采用的数字及原文出处。"""
        if any(opt.option_id.startswith(RESERVED_DECISIONS) for opt in question.options):
            return self.reject(job, call.tool_ref, {}, category="parameters",
                issues=[{"code": "reserved_option", "field": "options"}], message="请使用普通追问选项。")
        text = question.question
        root = job.parent_ref is None
        if root and ("[^" in text or may_contain_quantity(text)):
            @cache
            def read() -> AnswerReview:
                return self.evidence.answer_review(job, self.journal.observations(job))

            try:
                markers: tuple[AnswerCitation, ...] = ()
                if "[^" in text:
                    observed = read().observed
                    text, markers = parse_cited_body(text, observed.citations,
                                                     frozenset(observed.citations).union(observed.conflicts))
                    if any(m.reference not in observed.citations or observed.citations[m.reference].requires_context
                           for m in markers):
                        raise ValueError("问题须采用可唯一定位的已读来源")
            except (KeyError, ValueError):
                return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                    issues=[{"code": "question_source_invalid", "field": "question"}],
                    message="问题仅可引用已读来源，也可以直接说明其公开名称。")
            if may_contain_quantity(text):
                evidence = read().observed
                issue = quantity_issue(text, markers, evidence.observations, (), citations=evidence.citations,
                                       user_statements=self.evidence.answers.statements, clarification=True,
                                       display_units=self.evidence.answers.display_units)
                if issue:
                    return self.reject(job, call.tool_ref, {}, category="answer_declaration",
                                        issues=[asdict(replace(issue, field="question"))], message=issue.message)
            for marker in reversed(markers):
                source = observed.citations[marker.reference]
                label = source.source_label or source.locator
                text = text[:marker.start] + (f"（{label}）" if label else "") + text[marker.end:]
            question = replace(question, question=text)
        outcome = TaskQuestionOutcome(question=question.question, options=question.options, report=report)
        return self.wait_for_input(job, call, outcome)

    def wait_for_input(self, job: RuntimeJob, call: ToolCall, question: TaskQuestionOutcome) -> ToolResult:
        """保留原问题与同轮已核报告，供公开读取和补答恢复。"""
        report = question.report
        validate_task_question_content(question=question.question, options=question.options,
                                       report_body=report.text if report else None,
                                       limitations=report.limitations if report else ())
        if not any(o.option_id.startswith(ATTACHMENT_DECISION) for o in question.options):
            repeated = self._reject_clarification_replay(job, question.question, call, field="question")
            if repeated is not None:
                return repeated
        return ToolResult("等待用户补充。", outcome=JobStatus.WAITING_INPUT,
                          outcome_json=QUESTION_OUTCOME.dump_json(question).decode())

    def reject_unsafe_output(self, job: RuntimeJob, call: ToolCall, error: PublicAssistantOutputError) -> ToolResult:
        """只回传固定规则身份、字段位置与修正方向，不回显被拒绝的原文。"""
        issue: dict[str, JsonValue] = {"code": error.reason.value, "field": error.field_name}
        if error.rule_id is not None:
            issue["rule_id"] = error.rule_id
        if error.match_count is not None:
            issue["match_count"] = error.match_count
        if error.field_group is not None:
            issue["field_group"] = error.field_group
        if error.risk_counts is not None:
            issue["risk_counts"] = dict(error.risk_counts)
        return self.reject(job, call.tool_ref, read_json_object(call.arguments_json), category="output_security",
            issues=[issue], message=error.remediation)
