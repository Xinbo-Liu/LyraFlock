"""从原轮问答、工具回执和实际派发合同确定可用依据。"""

import json
from dataclasses import dataclass, replace
from functools import cached_property
from itertools import dropwhile

from pydantic import TypeAdapter

from agent_contracts.runtime.native_model import (
    MessageRole,
    ModelMessage,
    ToolCall,
    read_json_object,
)
from agent_contracts.tasks.models import (
    TaskAnswerDeclaration,
    TaskCallTool,
    TaskObservation,
    TaskUserInput,
    TaskValidationIssue,
)
from agent_contracts.tasks.outputs import DocumentPlan, DocumentReference, OutputAddress
from agent_runtime.state import RuntimeJob
from app.application.answers.attachment_claims import unread_attachment_names
from app.application.answers.evidence import (
    AnswerEvidence,
    ReceiptAnswer,
    requires_answer_declaration,
)
from app.application.answers.policy import AnswerPolicy, AnswerReview
from app.application.answers.table_evidence import ReadRow, TableSelection
from app.application.answers.visual_evidence import visual_readings
from app.application.auth.task_identity_models import TaskWorkbenchUploadGrant
from app.application.collaboration.execution import BranchExecution
from app.application.tasks.attachment_access import ATTACHMENT_DECISION
from app.application.tasks.control_tool_specs import (
    DOCUMENT_PREPARATION,
    EXPAND_TOOLS,
    PREPARATIONS,
    TaskAnswerPreparation,
    read_task_answer_declaration,
)
from app.application.tasks.delegation import delegation_anchor_ref
from app.application.tasks.models import QUESTION_OUTCOME, TaskQuestionOutcome, TaskStep
from app.application.tasks.observation_progress import observation_digest
from app.application.tasks.observation_references import read_task_observation
from app.application.tasks.runtime_journal import RuntimeRecord
from app.application.tasks.upload_questions import (
    SelectedKnowledgeSources,
    UploadQuestionSources,
    empty_rejection,
    lookup_preamble,
    only_unmatched_names,
)

NAME_FILTER_GUIDANCE = (
    "按文件名筛选没有匹配，尚未检索正文。查内容时，请用已获准的 knowledge.search 检索原问题，"
    "按原文核对每个来源。只有用户仅询问目录名称匹配情况时，才单独调用 task.prepare_answer，"
    "参数留空且不附正文，系统将直接报告本次名称筛选的范围。"
)

DOCUMENT_DECISION = "document_change_"
COUNT_SCOPE = DOCUMENT_DECISION + "scope_"
CHECK_DECISION = "check_change_"
RESERVED_DECISIONS = (ATTACHMENT_DECISION, DOCUMENT_DECISION, CHECK_DECISION)

TASK_CALL = TypeAdapter(TaskCallTool)


def withdrawal_option(step_ref: str) -> str:
    """将撤回选项绑定到本次工具调用，不暴露内部步骤号。"""
    return CHECK_DECISION + observation_digest(step_ref)[:40]


def catalog_opening(job: RuntimeJob, observations: tuple[TaskObservation, ...]) -> int | None:
    """按已完成的目录回执定位原生调用。参数拒绝与混合批次都保留自己的结果。"""
    confirmations = {o.text for o in observations if o.tool_ref == EXPAND_TOOLS.tool_ref and o.status == "success"}
    if confirmations:
        # 原生消息与持久观察保存同一份成功回执，通过回执关联调用，无需匹配固定文案。
        reference = next((m.tool_call_ref for m in job.messages[job.initial_message_count:]
                          if m.tool_ref == EXPAND_TOOLS.tool_ref and m.content_text in confirmations), None)
        if reference is not None:
            return next(i for i in range(job.initial_message_count, len(job.messages))
                        if any(c.call_ref == reference for c in job.messages[i].tool_calls))
    return None


STATEMENT_FORMS = ("paraphrase", "quote")
PARAPHRASE_ONLY = ("paraphrase",)


def has_answer_text(messages: tuple[ModelMessage, ...]) -> bool:
    return any(msg.role is MessageRole.ASSISTANT and not msg.tool_calls and msg.content_text for msg in messages)


def has_document_supplement(
    messages: tuple[ModelMessage, ...], target: UploadQuestionSources | SelectedKnowledgeSources | None,
    observations: tuple[TaskObservation, ...],
) -> bool:
    """指定单份资料的补读随回执保留，正文被退回不使原文失效。上传仍只认名称无匹配后的即时检索。"""
    if len(observations) < 2 or observations[-1].status != "success":
        return False
    if isinstance(target, SelectedKnowledgeSources) and len(target.source_refs) == 1:
        return observations[-1].tool_ref in {"knowledge.read", "knowledge.search"}
    return (bool(messages) and messages[-1].role is MessageRole.TOOL
            and messages[-1].tool_ref == observations[-1].tool_ref == "knowledge.search"
            and bool(observations[-1].citations)
            and only_unmatched_names(observations[:-1]))


def _declaration_feedback(item: TaskObservation) -> bool:
    """只识别准备环节的核查或计算字段反馈，保留工具失败、授权限制及未知来源。"""
    if (item.tool_ref != "task.prepare_answer" or not empty_rejection(item)
            or item.data.keys() != {"output_rejection"}):
        return False
    rejection = item.data["output_rejection"]
    if not isinstance(rejection, dict):
        return False
    issues = rejection.get("issues")
    if not isinstance(issues, list) or not issues:
        return False
    if rejection.get("category") == "parameters":
        # 形状错误的声明从未采用。修订时只允许选择真实的计算记录或时钟引用。
        return all(
            isinstance(issue, dict) and issue.get("code") == "parameter_invalid"
            and isinstance(field := issue.get("field"), str) and field.partition(".")[0] == "calculations"
            for issue in issues
        )
    return rejection.get("category") == "answer_declaration" and all(
        isinstance(issue, dict) and issue.get("field") == "checks"
        and issue.get("code") in ("check_source_missing", "check_outside_request")
        for issue in issues
    )


def _answer_feedback(messages: tuple[ModelMessage, ...]) -> dict[str, object]:
    """只读取宿主刚发出的正文反馈。模型正文和更早的工具交换不能切换修订协议。"""
    if not messages or messages[-1].role is not MessageRole.TOOL or messages[-1].tool_ref != "answer_feedback":
        return {}
    try:
        return read_json_object(messages[-1].content_text)
    except ValueError:
        return {}


def missing_declaration(messages: tuple[ModelMessage, ...]) -> bool:
    """只在未声明依据的正文被退回时切换到原文陈述。逐项核查的修订仍可声明缺证。"""
    feedback = _answer_feedback(messages)
    return (feedback.get("category") == "completion_protocol" and feedback.get("status") == "rejected"
            and feedback.get("issues") == [{"code": "prepare_required", "field": "answer"}])


def receipt_revision(
    messages: tuple[ModelMessage, ...], observations: tuple[TaskObservation, ...], journal: RuntimeRecord,
) -> ReceiptAnswer | None:
    """声明退回后只从当前允许采用的回执构造修订请求，不能把被拒绝的字段直接作为答案。"""
    if not missing_declaration(messages) and not (
        messages and messages[-1].role is MessageRole.TOOL and messages[-1].tool_ref == "task.prepare_answer"
        and observations and _declaration_feedback(observations[-1])
    ):
        return None
    facts = tuple(item for item in observations if not _declaration_feedback(item))
    receipts = AnswerEvidence.read(facts).receipt_answer()
    if receipts is None:
        return None
    if receipts.clock_refs and journal.run.round.number > 1:
        current = {step.step_ref for step in journal.steps if step.round_number == journal.run.round.number}
        # 保留历史读数供回看，跨轮修订时间答复时只能采用本轮重新取得的来源。
        clocks = {c.citation_id for item in facts if item.observation_ref in current for c in item.citations}
        receipts = replace(receipts, clock_refs=tuple(ref for ref in receipts.clock_refs if ref in clocks))
        if not receipts.clock_refs:
            return None
    return receipts


def uses_check_layout(declaration: TaskAnswerDeclaration | None) -> bool:
    """普通消息可按核查项排版；文档的核查项随实际源稿进入全文核验。"""
    return bool(declaration and declaration.checks and declaration.document is None)


def prior_preparation(step: TaskStep, receipt: TaskObservation) -> TaskAnswerPreparation:
    """回读与本次回执对应的声明。无原句的逐项稿退回后，普通转述仍可沿用已选来源。"""
    call = TASK_CALL.validate_json(step.input_json)
    if call.tool_ref != receipt.tool_ref:
        raise ValueError("task_answer_preparation_invalid")
    preparation = PREPARATIONS[call.tool_ref].validate_json(json.dumps(call.arguments), strict=True)
    if (receipt.status == "success" and call.tool_ref == "task.prepare_answer" and preparation.checks
            and preparation.citation_ids and not preparation.direct_quotes):
        # 自动稿仅能由原句和缺项生成。所选来源没有一句能进入正文时，整份逐项稿必然因未使用来源退回。
        return replace(preparation, checks=(), scope_revision="")
    return preparation


def selectable_rows(evidence: AnswerEvidence, rows: dict[str, ReadRow | None]) -> dict[str, ReadRow]:
    """工具选项和纠错提示只使用本轮同一批可用原行。"""
    return {key: row for key, row in rows.items() if row is not None and key in evidence.citations
            and key not in evidence.conflicts and not row.source.requires_context}


def visual_selection(call: ToolCall, item: TaskObservation) -> TaskAnswerDeclaration | None:
    """只允许采用本次明确选择的整张原图回执，不用普通文本、缩略图或其他读取补足。"""
    args = read_json_object(call.arguments_json)
    if (item.status != "success" or item.tool_ref != "attachment.read" or not item.citations
            or call.tool_ref != item.tool_ref or not args.get("question")
            or args.get("return_visual") not in ("observations", "comparison")
            or item.data.get("return_visual") != args.get("return_visual")
            or item.data.get("attachment_ref") != args.get("attachment_ref")
            or item.data.get("page") != args.get("page", 1) or item.data.get("visual_attempt") != args.get("image", 1)
            or args.get("page", 1) != 1 or args.get("image", 1) != 1 or args.get("offset", 0) != 0
            or item.data.get("images") not in ({"total": 1, "read": 1}, {"total": 1, "read": None})
            or item.reading_coverage or item.reread_of or item.data.get("next_read")):
        return None
    readings = visual_readings((item,))
    if (len(readings) != len(item.citations) or not all(readings.values())
            or any(c.content_digest != item.data.get("visual_frame_digest") for c in item.citations)):
        return None
    if (args.get("return_visual") == "comparison" and item.data["images"] == {"total": 1, "read": 1}
            and not any(json.loads(c.locator).get("position", {}).get("reference") for c in item.citations)):
        return None
    return TaskAnswerDeclaration(citation_ids=tuple(readings))


@dataclass(frozen=True, slots=True)
class PreparedAnswer:
    """已核对调用与回执的同轮答复信息。"""

    receipt_index: int
    prefix: str
    complete: bool
    rows: tuple[TableSelection, ...] = ()


def answer_preparation(job: RuntimeJob, observations: tuple[TaskObservation, ...]) -> PreparedAnswer | None:
    """从同一条成功调用恢复正文、完整标志和选列声明，校验退回后不沿用旧稿。"""
    if job.response_context_json is None:
        return None
    declaration = read_task_answer_declaration(job.response_context_json)
    if len(job.calls) == 1 and job.calls[0].call.tool_ref == "attachment.read":
        record, = job.calls
        result = record.result
        if result is None or result.response_context_json != job.response_context_json:
            raise RuntimeError("task_answer_preparation_invalid")
        item = read_task_observation(result.record_json)
        if (item.observation_ref != record.attempt_ref or item not in observations
                or visual_selection(record.call, item) != declaration):
            raise RuntimeError("task_answer_preparation_invalid")
        return PreparedAnswer(len(job.messages) - 1, "", False)
    for index in range(len(job.messages) - 2, job.initial_message_count - 1, -1):
        message = job.messages[index]
        if not any(call.tool_ref in PREPARATIONS for call in message.tool_calls):
            continue
        if len(message.tool_calls) != 1:
            raise RuntimeError("task_answer_preparation_invalid")
        call, receipt = message.tool_calls[0], job.messages[index + 1]
        preparation = PREPARATIONS[call.tool_ref].validate_json(call.arguments_json, strict=True)
        if (receipt.role is not MessageRole.TOOL or receipt.tool_call_ref != call.call_ref
                or receipt.tool_ref != call.tool_ref or preparation.declaration(observations) != declaration):
            raise RuntimeError("task_answer_preparation_invalid")
        has_body = bool(message.content_text.strip())
        prefix = message.content_text if has_body and not preparation.body_complete else ""
        return PreparedAnswer(index + 1, prefix, has_body and preparation.body_complete, preparation.rows)
    return None


class RuntimeEvidence:
    """按当前任务日志重建本轮材料，不持有执行器或写入工具。"""

    def __init__(self, journal: RuntimeRecord) -> None:
        self.record = journal
        self.branch = BranchExecution.from_receipt(journal.run.receipt)

    def knowledge_evidence(self, job: RuntimeJob) -> tuple[bool, frozenset[str]]:
        """从本任务观察及已读取的终态子任务结果核对知识缺口和引用归属，跨轮沿用原持久步骤。"""
        def collect(parent: str | None) -> tuple[bool, frozenset[str]]:
            unavailable = False
            citations: set[str] = set()
            delegated: dict[tuple[int, str], TaskStep] = {}
            for step, observation in self.record.member_observations(parent):
                if observation.reread_of is not None:
                    continue
                if step.knowledge_operation is True:
                    unavailable |= observation.status == "unavailable"
                    if observation.status == "success":
                        citations.update(value.citation_id for value in observation.citations)
                    continue
                if (observation.status != "success"
                        or observation.tool_ref not in {"agent.delegate", "agent.read", "agent.wait"}):
                    continue
                call = json.loads(step.input_json)
                if call.get("tool_ref") != observation.tool_ref:
                    continue
                if observation.tool_ref == "agent.delegate":
                    try:
                        receipt = json.loads(observation.text)
                    except json.JSONDecodeError:
                        continue
                    child_ref = receipt.get("job_ref") if isinstance(receipt, dict) else None
                    if step.kind == "delegation" and isinstance(child_ref, str):
                        delegated[step.round_number, child_ref] = step
                    continue
                arguments = call.get("arguments")
                if step.kind != "tool" or not isinstance(arguments, dict) or set(arguments) != {"job_ref"}:
                    continue
                child_ref = arguments["job_ref"]
                if not isinstance(child_ref, str):
                    continue
                origin = delegated.get((step.round_number, child_ref))
                if origin is None or origin.sequence >= step.sequence:
                    continue
                child_anchor = origin.step_ref.rsplit("_", 1)[0] + "_1"
                if observation.data.get("adopted_child_step_ref") != child_anchor:
                    continue
                child_unavailable, child_citations = collect(child_anchor)
                unavailable |= child_unavailable
                citations.update(child_citations.intersection(value.citation_id for value in observation.citations))
            return unavailable, frozenset(citations)

        return collect(delegation_anchor_ref(job))

    @cached_property
    def answered(self) -> tuple[tuple[TaskUserInput, TaskQuestionOutcome, str], ...]:
        """根任务按原轮和问题步骤配对已受理的补答及其阶段报告。"""
        if not self.record.run.user_inputs:
            return ()
        steps = {step.step_ref: step for step in self.record.steps}
        records = []
        earliest = self.record.run.attachments.reset_round
        for reply in self.record.run.user_inputs:
            if reply.round_number < earliest:
                continue
            if reply.question_step_ref is None:
                continue
            step = steps.get(reply.question_step_ref)
            if step is None or step.result_json is None:
                raise ValueError("补答缺少原问题步骤")
            question = QUESTION_OUTCOME.validate_json(step.result_json)
            if step.round_number != reply.round_number or question.question != reply.question:
                raise ValueError("补答与原问题步骤不一致")
            records.append((reply, question, step.input_json))
        return tuple(records)

    @cached_property
    def _user_replies(self) -> tuple[TaskUserInput, ...]:
        """系统选项及其补充说明均不授权再次撤回或恢复核查项。"""
        return tuple(reply for reply in self.record.run.user_inputs
                     if not (reply.selected_option_id or "").startswith(RESERVED_DECISIONS))

    @cached_property
    def answers(self) -> AnswerPolicy:
        """按原问、业务补答和最近的阶段报告构造核验依据。"""
        run = self.record.run
        statements = [run.goal]
        for reply in run.user_inputs:
            choice = reply.selected_option_id or ""
            if choice.startswith(CHECK_DECISION):
                if note := reply.confirmation_note():
                    statements.append(note)
            elif not choice.startswith(RESERVED_DECISIONS):
                statements.append(reply.answer)
        previous = next((q.report for _, q, _ in reversed(self.answered) if q.report is not None), None)
        return AnswerPolicy.from_statements(tuple(statements), history=run.metadata.get("history"),
                                            previous_report=previous)

    def check_scope(self, job: RuntimeJob, *, withdrawn: bool = False) -> tuple[str, ...]:
        """按受理顺序恢复本成员的核查范围。withdrawn 仅取上次业务补答后明确撤回的事项。"""
        names: dict[str, None] = {}
        removed: dict[str, None] = {}
        latest = self._user_replies[-1].round_number if self._user_replies else 0
        parent = delegation_anchor_ref(job)
        choices = {(reply.round_number, reply.selected_option_id) for reply in self.record.run.user_inputs
                   if reply.selected_option_id and reply.selected_option_id.startswith(CHECK_DECISION)}
        if withdrawn and not choices:
            return ()
        # 附件范围重置后，只从准备步骤恢复事项名，不复用前一轮的原文。
        for step in self.record.steps:
            if (step.parent_step_ref != parent or step.kind != "tool"
                    or step.state != "completed" or step.result_json is None):
                continue
            receipt = self.record.step_observation(step)
            if receipt.reread_of or receipt.tool_ref not in PREPARATIONS:
                continue
            if receipt.status == "success":
                names.update((item.name, None) for item in prior_preparation(step, receipt).checks)
            elif (receipt.status == "rejected" and choices
                  and (step.round_number, withdrawal_option(step.step_ref)) in choices):
                # 受理补答时已核对选项属于原问题。提议本身不登记引文，也不增加事项。
                retained = {item.name for item in prior_preparation(step, receipt).checks}
                if withdrawn and step.round_number > latest:
                    removed.update((name, None) for name in names if name not in retained)
                names = {name: None for name in names if name in retained}
        return tuple(removed if withdrawn else names)

    def scope_revision(self, job: RuntimeJob) -> str | None:
        """根任务仅可在补答后的首次声明提议调整范围，补答本身不代表用户同意撤回。"""
        if job.parent_ref is not None or not self._user_replies:
            return None
        number = self.record.run.round.number
        reply = self._user_replies[-1]
        if reply.round_number != number - 1 or any(
            step.round_number == number and receipt.status == "success" and receipt.tool_ref in PREPARATIONS
            for step, receipt in self.record.member_observations(None)
        ):
            return None
        return reply.answer if self.check_scope(job) else None

    def answer_requirements(self, job: RuntimeJob) -> AnswerPolicy:
        """成员仅按自身目标选取核查事项，根任务沿用已受理的补答和更正。"""
        return self.answers if job.parent_ref is None else AnswerPolicy.from_statements((job.goal,))

    def _active_uploads(self) -> UploadQuestionSources | None:
        """只采用任务已获准的原上传绑定与本轮固定的来源范围。"""
        run = self.record.run
        grant = run.round.execution_identity
        if not isinstance(grant, TaskWorkbenchUploadGrant) or grant.kind != "active_uploads":
            return None
        target = UploadQuestionSources.model_validate(run.metadata["upload_question"])
        return target if target.digest == grant.selection_digest and target.source_refs == run.source_scope else None

    def selected_documents(self) -> UploadQuestionSources | SelectedKnowledgeSources | None:
        """按本轮明确的文件选择读取。上传委托只能经原回执核验，混合任务由模型选择工具。"""
        uploads = self._active_uploads()
        if uploads is not None:
            return uploads
        run = self.record.run
        space = run.knowledge.space_ref
        if (isinstance(run.round.execution_identity, TaskWorkbenchUploadGrant) or run.knowledge.upload
                or run.knowledge.explicit is not True
                or not run.source_scope or not isinstance(space, str) or not space
                or run.knowledge.mode == "disabled" or run.plugin_ids
                or run.attachments.approved):
            return None
        return SelectedKnowledgeSources(space, run.source_scope)

    def statement_originals(
        self, job: RuntimeJob, observations: tuple[TaskObservation, ...],
    ) -> dict[str, tuple[str, str]]:
        """限定整批附件或查询快照的原文，禁止混入其他依据。"""
        run = self.record.run
        refs = run.attachments.approved
        services = run.plugin_ids
        if not refs and not services:
            return {}
        if (job.parent_ref is not None or run.source_scope or (refs and services)
                or run.knowledge.mode == "required" or run.knowledge.upload
                or isinstance(run.round.execution_identity, TaskWorkbenchUploadGrant)):
            return {}
        evidence = AnswerEvidence.read(observations)
        return evidence.complete_mcp_originals() if services else evidence.complete_text_originals(list(refs))

    def retry_statement(self, schema: str, *, selected_knowledge: bool = False) -> TaskStep | None:
        """仅在首次声明收到相应校验回执时，返回允许修订一次的模型步骤。"""
        steps = [step for step in self.record.steps
                 if step.round_number == self.record.run.round.number and step.parent_step_ref is None]
        if len(steps) < 2:
            return None
        model, check = steps[-2:]
        if (check.kind != "validation" or check.state != "completed" or not check.result_json
                or model.kind != "model" or model.state != "completed"
                or not self.sent_schema(model.step_ref, schema)):
            return None
        # 读取该次校验回执，绝不将反馈混入来源或撤销既有的限制。
        result = read_json_object(check.result_json)
        if result.get("tool_ref") != "assistant.text" or result.get("status") != "rejected":
            return None
        data = result.get("data")
        rejection = data.get("output_rejection") if isinstance(data, dict) else None
        if not isinstance(rejection, dict):
            return None
        issues = rejection.get("issues")
        if selected_knowledge:
            # 缺声明的普通正文也有校验回执。只计实际发送过的同一份陈述合同。
            if any(step.kind == "model" and read_json_object(step.input_json).get("response_schema_json") == schema
                   for step in steps[:-2]):
                return None
            if (rejection.get("category") == "completion_protocol"
                    and issues == [{"code": "source_statement_invalid", "field": "result"}]):
                return model
            return None
        if sum(step.kind == "validation" for step in steps) != 1:
            return None
        if rejection.get("category") == "answer_declaration" and isinstance(issues, list) and issues and all(
            isinstance(item, dict) and item.get("field") == "answer"
            and item.get("code") in ("quantity_scope_mismatch", "quantity_value_mismatch", "quantity_heading_mismatch")
            for item in issues
        ):
            return model
        return None

    def unselected_knowledge_sources(
        self, job: RuntimeJob, observations: tuple[TaskObservation, ...],
    ) -> dict[str, tuple[str, str]]:
        """普通检索修订时，只从原始读取回执提供候选。新陈述仍须完整过审，表格走原格协议。"""
        run = self.record.run
        space = run.knowledge.space_ref
        if (job.parent_ref is not None or run.round.number != 1 or not isinstance(space, str) or not space
                or run.knowledge.mode == "disabled" or run.source_scope
                or run.knowledge.explicit or self.selected_documents() is not None
                or run.attachments.approved or run.plugin_ids
                or run.metadata.get("history") or run.knowledge.upload
                or isinstance(run.round.execution_identity, TaskWorkbenchUploadGrant)
                or any(c.sheet for item in observations for c in item.citations)):
            return {}
        observations = tuple(dropwhile(lookup_preamble, observations))
        refs = tuple(dict.fromkeys(c.source_ref for o in observations for c in o.citations))
        sources = SelectedKnowledgeSources(space, refs).original_citations(observations)
        return sources if len(sources) <= 32 else {}

    def optional_knowledge(self, job: RuntimeJob) -> bool:
        run = self.record.run
        return job.parent_ref is None and run.knowledge.mode == "auto" and not run.source_scope

    def requires_selection(self, job: RuntimeJob, observations: tuple[TaskObservation, ...]) -> bool:
        """采纳过材料或仍在用户补答流程中时须明确选择交付或追问。阅读许可本身不新增步骤。"""
        return requires_answer_declaration(observations) or (job.parent_ref is None and any(
            not (reply.selected_option_id or "").startswith(ATTACHMENT_DECISION)
            for reply in self.record.run.user_inputs))

    @cached_property
    def confirmed_count_scope(self) -> str | None:
        """只采用真实答复与原问题选项匹配的结构确认。范围未登记前也不能退回旧稿。"""
        return next((r.selected_option_id for r, q, _ in reversed(self.answered)
                     if r.selected_option_id and r.selected_option_id.startswith(COUNT_SCOPE)
                     and any(o.option_id == r.selected_option_id for o in q.options)), None)

    @cached_property
    def documents(self) -> dict[OutputAddress, DocumentReference]:
        """仅索引受理时已按会话、选件和权限核验且留在短窗内的文档。"""
        if self.confirmed_count_scope:
            return {}
        history = self.record.run.metadata.get("history")
        documents: dict[OutputAddress, DocumentReference] = {}
        if isinstance(history, list):
            for entry in history:
                if isinstance(entry, dict) and entry.get("role") == "assistant" and "documents" in entry:
                    for item in TypeAdapter(tuple[DocumentReference, ...]).validate_python(entry["documents"]):
                        documents[item.source] = item
        return documents

    def answer_review(
        self, job: RuntimeJob, observations: tuple[TaskObservation, ...], *, document: bool = False,
    ) -> AnswerReview:
        metadata = self.record.run.metadata
        requirements = self.answer_requirements(job)
        names = (unread_attachment_names(metadata, observations)
                 if document and job.parent_ref is None else {})
        return requirements.review(AnswerEvidence.read(observations), unread_attachments=names)

    def accepted_document(self, job: RuntimeJob) -> tuple[TaskStep, DocumentPlan] | None:
        """跨重试及恢复按原任务步骤找上次生效的文档要求，不读取历史正文。"""
        if job.parent_ref is not None:
            return None
        for step in reversed(self.record.steps):
            if (step.kind != "tool" or step.parent_step_ref is not None
                    or step.state != "completed" or step.result_json is None):
                continue
            receipt = self.record.step_observation(step)
            if receipt.status != "success" or receipt.tool_ref not in PREPARATIONS:
                continue
            if receipt.tool_ref != "task.prepare_document":
                return None
            call = TASK_CALL.validate_json(step.input_json)
            if call.tool_ref != receipt.tool_ref:
                raise ValueError("task_document_preparation_invalid")
            plan = DOCUMENT_PREPARATION.validate_json(json.dumps(call.arguments), strict=True).document
            return (step, plan) if plan else None
        return None

    def unresolved_document(self) -> bool:
        """本轮退回的结构漏项不能由普通消息或旧报告冲销。无需用户答复即可重新提交完整提纲。"""
        return any(
            step.round_number == self.record.run.round.number and item.tool_ref == "task.prepare_document"
            and item.status == "rejected" and isinstance(r := item.data.get("output_rejection"), dict)
            and r.get("issues") == [{"code": "document_count_unaddressed", "field": "document.counts"}]
            for step, item in self.record.member_observations(None)
        )

    def document_pending(self, job: RuntimeJob) -> bool:
        """新稿已受理或正在复核时，旧稿复用与直接展示单图均不可替代交稿。"""
        return job.parent_ref is None and (self.accepted_document(job) is not None or self.unresolved_document())

    def offers_document_reuse(self, job: RuntimeJob) -> bool:
        """工具目录、上下文和参数纠错只向有合格候选的根任务提供原件复用。"""
        return job.parent_ref is None and bool(self.documents) and self.document_reuse_issue(job) is None

    def document_reuse_issue(self, job: RuntimeJob) -> TaskValidationIssue | None:
        """原件不带本步新增的说明。候选展示与提交时按同一组交付约束判断。"""
        if self.record.run.knowledge.mode == "required":
            return TaskValidationIssue(code="knowledge_evidence_required", field="reuse_document",
                message="本次要求采用知识库依据。原件导出不能附上本次核验的引用。")
        if self.document_pending(job) or self.check_scope(job):
            return TaskValidationIssue(code="document_required", field="reuse_document",
                message="本次文档或核查事项仍需核对，不能直接以历史原件替代。")
        if self.branch and (self.branch.missing or self.branch.required_missing):
            return TaskValidationIssue(code="partial_document_required", field="reuse_document",
                message="本步有缺失输入，请按现有材料重新生成部分报告，不能直接把历史原件作为本次交付。")
        return None

    def sent_schema(self, reference: str, expected: str) -> bool:
        """按本次实际发出的请求判断结构，容量不足退回工具协议时不解析普通 JSON 正文。"""
        step = next((item for item in reversed(self.record.steps) if item.step_ref == reference), None)
        return bool(step and read_json_object(step.input_json).get("response_schema_json") == expected)
