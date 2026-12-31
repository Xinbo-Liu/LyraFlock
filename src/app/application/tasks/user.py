"""工作台的任务用例；身份、资料范围和恢复动作由服务端决定。"""

import json
from hashlib import sha256
from typing import Protocol

from pydantic import JsonValue, TypeAdapter

from agent_contracts.runtime.model_configuration import TaskModelBinding
from agent_contracts.tasks.models import TaskQuestionResponse
from agent_contracts.tasks.outputs import DocumentReference, OutputAddress
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.agents.policy import agent_policy
from app.application.conversation.attachments import ConversationAttachments
from app.application.tasks.answer_stream import AnswerStreamHead, AnswerStreamPage
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_owner
from app.application.tasks.errors import TaskConflict, TaskDependencyUnavailable, TaskNotFound
from app.application.tasks.exports import OutputFile, available_formats, export_output
from app.application.tasks.foreground import control_decision, is_parallel_root
from app.application.tasks.history_views import TaskHistoryEvents, TaskHistoryPage
from app.application.tasks.models import (
    TaskControlDecision,
    TaskProgressEvent,
    TaskProgressSnapshot,
    TaskRoundSnapshot,
    TaskRun,
)
from app.application.tasks.observation_references import read_task_observation
from app.application.tasks.reasons import public_task_reason, public_task_trace
from app.application.tasks.result_authorization import authorize_result_operation
from app.application.tasks.result_evidence import result_evidence_page
from app.application.tasks.service import DocumentOrigins, TaskService
from app.application.tasks.tool_results import ToolResultLocation, page_result_value
from app.schemas.attachments import AttachmentRefs, MessageAttachment
from app.schemas.context import TrustedContext
from app.schemas.feedback import FeedbackReference
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.message_mcp import ConversationMessageMcp
from app.schemas.tasks import (
    TaskContinuationData,
    TaskContinue,
    TaskControl,
    TaskControlDecisionData,
    TaskCreate,
    TaskEventData,
    TaskEventsData,
    TaskLinkedProgressData,
    TaskModelConfigurationData,
    TaskPageData,
    TaskProgressData,
    TaskProgressEventData,
    TaskRerunMaterialsData,
    TaskResultData,
    TaskRoundData,
    TaskSummaryData,
    ToolResultPage,
    ToolResultRead,
    WorkbenchTaskSummaryData,
)
from app.schemas.web import TaskWeb, WebDecision, WebStop

_ATTACHMENT_REFS = TypeAdapter(AttachmentRefs)


class TaskConversationAccessPort(Protocol):
    """任务受理只取得已验证归属的会话上下文，不接收完整运行容器。"""

    async def message_feedback(self, conversation_id: str, message_id: str, *,
                                trusted_context: TrustedContext) -> FeedbackReference:
        """精确消息安全引用；不受正文来源授权结果影响。"""

    async def latest_task_message(self, conversation_id: str, task_ref: str, *,
                                  trusted_context: TrustedContext) -> str | None:
        """当前账户完整会话中的最新任务卡片引用。"""

    async def prepare_message_execution(
        self, conversation_id: str, *, trusted_context: TrustedContext
    ) -> TrustedContext:
        """核归属并应用会话范围上限。"""

    async def prepare_task_metadata(
        self,
        request: TaskCreate,
        *,
        trusted_context: TrustedContext,
    ) -> tuple[dict[str, JsonValue], tuple[str, ...]]:
        """由同一会话短窗派生选件、已核历史和显式来源范围。"""


def _model_profile(binding: TaskModelBinding | None) -> TaskModelConfigurationData | None:
    """只公开原任务的实际生成参数与修订，不交付内部服务标识。"""
    return None if binding is None else TaskModelConfigurationData(
        revision=binding.revision, generation=binding.generation,
        timeout_seconds=binding.timeout_seconds, temperature=binding.temperature,
    )


def _control_decision(value: TaskControlDecision | None) -> TaskControlDecisionData | None:
    """公开决定的有限身份和登记原因；内部错误文字不进入投影。"""
    return None if value is None else TaskControlDecisionData(
        kind=value.kind, at=value.at, round_number=value.round_number,
        previous_reason_code=public_task_reason(value.previous_reason), successor_task_ref=value.successor_task_ref,
    )


def task_summary(run: TaskRun, *, include_question: bool = True) -> WorkbenchTaskSummaryData:
    """公开状态和实际计量；元数据回执排除问题正文及其定位。"""
    policy = agent_policy(run.metadata)
    receipt = run.receipt
    return WorkbenchTaskSummaryData(
        web_enabled="web_selection_v1" in run.metadata,
        branch=receipt.summary() if receipt is not None else None,
        agent=None if policy is None else policy.identity, parallel=is_parallel_root(run),
        task_ref=run.task_ref,
        conversation_id=run.require_conversation_id(),
        goal=run.goal,
        state=run.state.value,
        revision=run.revision,
        created_at=run.created_at,
        updated_at=run.updated_at,
        control_decision=_control_decision(control_decision(run)),
        round_number=run.round.number,
        model_calls=run.round.model_calls,
        tool_calls=run.round.tool_calls,
        question=run.question if include_question else None,
        question_options=list(run.question_options) if include_question else [],
        question_step_ref=run.question_step_ref if include_question else None,
        reason_code=public_task_reason(run.reason),
        trace_id=public_task_trace(run.origin.trace_id),
        model_profile=_model_profile(run.model_binding),
        mcp=ConversationMessageMcp.model_validate({"plugin_ids": list(run.plugin_ids)}),
    )


def task_result(run: TaskRun | TaskRoundSnapshot,
                documents: DocumentOrigins | None = None) -> TaskResultData:
    """当前任务与历史轮次使用相同公开结果投影，不复制运行身份或内部日志。"""
    answer = run.result
    if answer is None:
        return TaskResultData(task_ref=run.task_ref, state=run.state.value, outputs=())
    references = {key: available_formats(origin) for key, (_, origin) in (documents or {}).items()}
    return TaskResultData.model_validate({
        "task_ref": run.task_ref, "state": run.state.value, "outputs": answer.outputs,
        "available_formats": {} if answer.partial_reason else {
            item.output_ref: available_formats(item) for item in answer.outputs
            if not isinstance(item, DocumentReference)
        } | references,
        "citations": list(answer.citations), "direct_quotes": list(answer.direct_quotes),
        "calculations": list(answer.calculations), "cards": list(answer.cards), "limitations": list(answer.limitations),
    })


def task_round(current: TaskRun, snapshot: TaskRoundSnapshot,
               response: TaskQuestionResponse | None = None, *,
               documents: DocumentOrigins | None = None) -> TaskRoundData:
    """按已授权的原轮快照投影结果，并以当前任务标识轮次关系与公开链路。"""
    return TaskRoundData(
        task_ref=snapshot.task_ref,
        round_number=snapshot.round_number,
        revision=snapshot.revision,
        state=snapshot.state.value,
        is_current=current.round.number == snapshot.round_number,
        control_decision=(_control_decision(control_decision(current))
                          if current.round.number == snapshot.round_number else None),
        question_answer=response,
        question=snapshot.question,
        question_options=list(snapshot.question_options),
        question_step_ref=snapshot.question_step_ref,
        reason_code=public_task_reason(snapshot.reason),
        trace_id=public_task_trace(current.origin.trace_id),
        result=task_result(snapshot, documents),
        mcp=ConversationMessageMcp.model_validate({"plugin_ids": list(current.plugin_ids)}),
    )


def _task_progress(snapshot: TaskProgressSnapshot, events: tuple[TaskProgressEvent, ...]) -> TaskProgressData:
    """正式与工作台入口共用安全进度投影，问题和结果保持独立授权读取。"""
    return TaskProgressData(
        task_ref=snapshot.task_ref, conversation_id=snapshot.conversation_id, goal=snapshot.goal,
        state=snapshot.state.value, revision=snapshot.revision,
        created_at=snapshot.created_at, updated_at=snapshot.updated_at,
        round_number=snapshot.round_number, model_calls=snapshot.model_calls, tool_calls=snapshot.tool_calls,
        requires_input=snapshot.requires_input, events_truncated=snapshot.events_truncated,
        mcp=ConversationMessageMcp(plugin_ids=list(snapshot.mcp_plugin_ids)),
        control_decision=_control_decision(snapshot.control_decision),
        reason_code=public_task_reason(snapshot.reason), trace_id=public_task_trace(snapshot.trace_id),
        events=[TaskProgressEventData(
            sequence=event.sequence, round_number=event.round_number, kind=event.kind, state=event.state,
            created_at=event.created_at, completed_at=event.completed_at,
        ) for event in events],
        latest_event=(None if snapshot.latest_event is None
                      else TaskProgressEventData.model_validate(snapshot.latest_event.model_dump())),
    )


class TaskUserUseCases:
    """公开任务动作共用同一执行核心，不维护第二套工作台调度或恢复逻辑。"""

    def __init__(
        self, service: TaskService, authorization: TaskKnowledgeAuthorization,
        conversations: TaskConversationAccessPort, *, attachments: ConversationAttachments | None = None,
    ) -> None:
        """保存应用端口，HTTP 只获得本用例接口。"""
        self.service, self.authorization, self.conversations = service, authorization, conversations
        self._attachments = attachments

    async def create(self, context: TrustedContext, request: TaskCreate) -> TaskSummaryData:
        """会话可见性和资料选择先校验，再持久化并启动独立任务。"""
        context = await self.conversations.prepare_message_execution(request.conversation_id, trusted_context=context)
        self.authorization.bind(context)
        payload = request.model_dump(mode="json")
        if not request.attachment_refs:
            payload.pop("attachment_refs")
        if request.mcp is None or not request.mcp.plugin_ids:
            payload.pop("mcp")
        digest = sha256(
            json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        original = await self.service.replay_submission(task_owner(context), request.request_key, digest)
        if original is not None:
            return task_summary(original)
        metadata, source_scope = await self.conversations.prepare_task_metadata(request, trusted_context=context)
        run = await self.service.submit(
            task_owner(context),
            request_key=request.request_key,
            goal=request.task_goal,
            metadata=metadata,
            source_scope=source_scope,
            request_digest=digest,
            model_profile=request.model_profile,
        )
        return task_summary(run)

    async def list(
        self, context: TrustedContext, limit: int = 50, *,
        conversation_id: str | None = None, before_task_ref: str | None = None,
        active_only: bool = False,
    ) -> TaskPageData:
        """正文不进入列表；多读一项判断后续页是否存在，避免假加载按钮。"""
        if not 1 <= limit <= 100:
            raise ValueError("任务列表公开页大小必须在 1 到 100")
        if conversation_id is not None:
            context = await self.conversations.prepare_message_execution(conversation_id, trusted_context=context)
        self.authorization.bind(context)
        runs = await self.service.list(task_owner(context), limit + 1, conversation_id=conversation_id,
                                       before_task_ref=before_task_ref, active_only=active_only)
        page = runs[:limit]
        has_more = len(runs) > limit
        return TaskPageData(items=[task_summary(run, include_question=False) for run in page], has_more=has_more,
        next_before_task_ref=page[-1].task_ref if has_more else None)

    async def detail(self, context: TrustedContext, task_ref: str) -> WorkbenchTaskSummaryData:
        """补答问题也属于模型产生正文，按当前完整来源权限读取。"""
        self.authorization.bind(context)
        return task_summary(await self.service.get(task_owner(context), task_ref))

    async def rerun_materials(
        self, context: TrustedContext, conversation_id: str, task_ref: str,
    ) -> TaskRerunMaterialsData:
        """按原任务的选件及来源预填草稿，每个附件都用当前会话权限读取。"""
        self.authorization.bind(context)
        original = await self.service.get(task_owner(context), task_ref)
        if original.conversation_id != conversation_id:
            raise TaskNotFound("task_origin_conversation_mismatch")
        refs = _ATTACHMENT_REFS.validate_python(
            list(original.attachments.selected),
        )
        attachments = []
        for ref in refs:
            if self._attachments is None:
                raise TaskDependencyUnavailable("conversation_attachments_unavailable")
            file = await self._attachments.get(context, conversation_id, ref)
            if file.state == "pending":
                raise TaskConflict("attachment_unavailable")
            attachments.append(MessageAttachment(attachment_ref=file.attachment_ref, filename=file.filename))
        knowledge = ConversationMessageKnowledge.model_validate({
            "mode": original.knowledge.mode,
            "space_ref": original.knowledge.space_ref,
            "source_refs": list(original.source_scope),
        })
        return TaskRerunMaterialsData(task_ref=original.task_ref, conversation_id=conversation_id,
                                     attachments=tuple(attachments), knowledge=knowledge)

    async def read_tool_result(self, context: TrustedContext, conversation_id: str,
                               result_ref: str, request: ToolResultRead) -> ToolResultPage:
        """只服务原对话的结果回读；已停用插件的历史仍依当前权限和原轮上限读取。"""
        self.authorization.bind(context)

        def authorize_operation(run: TaskRun, location: ToolResultLocation) -> str:
            """用原轮冻结目录和委托上限裁决，拒绝借当前插件目录升级旧结果权限。"""
            current = self.authorization.context(run.owner, run.metadata)
            return authorize_result_operation(run, location,
                current_tool_refs=tuple(current.visible_tool_refs),
                current_scope_refs=tuple(current.effective_scope.scope_refs))

        location, original = await self.service.read_tool_result(task_owner(context), conversation_id,
                                                                 result_ref, authorize_operation)
        payload = original.result_payload
        assert payload is not None
        evidence = result_evidence_page(original, data_path=tuple(request.data_path), start=request.start,
                                        limit=request.limit)
        if evidence is None:
            value, end, total = page_result_value(payload.value, tuple(request.data_path), request.start, request.limit)
        else:
            value = evidence.data["value"]
            page = evidence.data["result_page"]
            assert isinstance(page, dict)
            last, count = page["end_exclusive"], page["total"]
            assert type(last) is int and type(count) is int
            end, total = last, count
        facts = [] if evidence is None else evidence.data["numeric_facts"]
        assert isinstance(facts, list)
        return ToolResultPage.model_validate({
            "result_ref": result_ref, "contract_ref": payload.contract_ref, "tool_ref": location.tool_ref,
            "data_path": request.data_path, "start": request.start, "end_exclusive": end, "total": total,
            "citations": [] if evidence is None else list(evidence.citations), "numeric_facts": facts,
            "has_more": end < total, "value_json": json.dumps(value, ensure_ascii=False, allow_nan=False,
                                                              separators=(",", ":")),
        })

    async def history_rounds(self, context: TrustedContext, task_ref: str, *,
                             before_round: int | None = None) -> TaskHistoryPage:
        """使用当前认证主体分页读取轮次目录，不返回原始执行身份。"""
        return await self.service.history_rounds(task_owner(context), task_ref, before_round=before_round)

    async def history_events(
        self, context: TrustedContext, task_ref: str, round_number: int, *,
        before_sequence: int | None = None, after_sequence: int | None = None,
    ) -> TaskHistoryEvents:
        """所有角色均可查看本人安全过程；该引用不能读取模型私有内容。"""
        return await self.service.history_events(task_owner(context), task_ref, round_number,
                                                 before_sequence=before_sequence, after_sequence=after_sequence)

    async def progress(
        self, context: TrustedContext, task_ref: str, *, include_events: bool = True,
    ) -> TaskProgressData:
        """安全状态独立于可选步骤事件；正文仍走另一路实时授权。"""
        snapshot, events = await self.service.progress(task_owner(context), task_ref, include_events=include_events)
        return _task_progress(snapshot, events)

    async def linked_progress(self, context: TrustedContext, task_ref: str, *,
                              include_events: bool = False) -> TaskLinkedProgressData:
        """工作台在安全进度上附加会话关联和原模型参数，不读取任务正文。"""
        snapshot, events = await self.service.progress(task_owner(context), task_ref, include_events=include_events)
        progress = _task_progress(snapshot, events)
        latest = await self.conversations.latest_task_message(progress.conversation_id, task_ref,
                                                               trusted_context=context)
        return TaskLinkedProgressData(**progress.model_dump(), latest_message_id=latest, agent=snapshot.agent,
                                      parallel=snapshot.parallel, branch=snapshot.branch,
                                      web_enabled=snapshot.web_enabled,
                                      model_profile=_model_profile(snapshot.model_binding))

    async def feedback(self, context: TrustedContext, task_ref: str, *, viewed_round: int | None = None,
                        message_id: str | None = None) -> FeedbackReference:
        """从安全进度及原消息关联构造引用；不得用任意消息冒充目标任务的原提交。"""
        progress = await self.linked_progress(context, task_ref)
        if viewed_round is not None and not 1 <= viewed_round <= progress.round_number:
            raise TaskNotFound("task_round_not_found")
        message_id = message_id or progress.latest_message_id
        if message_id is not None:
            reference = await self.conversations.message_feedback(progress.conversation_id, message_id,
                                                                    trusted_context=context)
            if reference.task_ref != task_ref:
                raise TaskNotFound("task_message_not_found")
        else:
            reference = FeedbackReference(conversation_id=progress.conversation_id, task_ref=task_ref,
                                            trace_id=progress.trace_id, created_at=progress.created_at)
        return reference.model_copy(update={"viewed_round_number": viewed_round or progress.round_number,
            "current_round_number": progress.round_number, "task_revision": progress.revision,
            "task_trace_id": progress.trace_id})

    async def probe_answer_stream(self, context: TrustedContext, task_ref: str, round_number: int,
                                  cursor: str | None) -> AnswerStreamHead:
        """以认证主体探测可见轮次的流头；结果不授予正文读取权限。"""
        return await self.service.probe_answer_stream(task_owner(context), task_ref, round_number, cursor)

    async def answer_stream(self, context: TrustedContext, task_ref: str, round_number: int,
                            cursor: str | None) -> AnswerStreamPage:
        """当前认证主体读取固定轮次草稿；正文权限与任务安全进度分离。"""
        self.authorization.bind(context)
        return await self.service.read_answer_stream(task_owner(context), task_ref, round_number, cursor)

    async def result(self, context: TrustedContext, task_ref: str) -> TaskResultData:
        """按当前资料权限读取本轮已保存的正文和原资料引用。"""
        self.authorization.bind(context)
        read = await self.service.read_round(task_owner(context), task_ref)
        return task_result(read.snapshot, read.documents)

    async def round(self, context: TrustedContext, task_ref: str, round_number: int) -> TaskRoundData:
        """授权读取指定轮的状态与正文，并标明该轮是否仍为当前轮。"""
        self.authorization.bind(context)
        read = await self.service.read_round(task_owner(context), task_ref, round_number)
        return task_round(read.current, read.snapshot, read.response, documents=read.documents)

    async def result_sources(
        self, context: TrustedContext, task_ref: str,
    ) -> tuple[TaskResultData, dict[str, tuple[TaskSourceBinding, ...]]]:
        """返回同次授权的当前答案及引用原观察身份，供调用方投影阅读入口。"""
        self.authorization.bind(context)
        read, bindings = await self.service.read_result_sources(task_owner(context), task_ref)
        return task_result(read.snapshot, read.documents), bindings

    async def round_sources(
        self, context: TrustedContext, task_ref: str, round_number: int,
    ) -> tuple[TaskRoundData, dict[str, tuple[TaskSourceBinding, ...]]]:
        """历史结果与原来源绑定一起读取；展示适配不改写持久答案。"""
        self.authorization.bind(context)
        read, bindings = await self.service.read_result_sources(task_owner(context), task_ref, round_number)
        return task_round(read.current, read.snapshot, read.response, documents=read.documents), bindings

    async def download_output(self, context: TrustedContext, address: OutputAddress, extension: str) -> OutputFile:
        """按请求和原文档各自的轮次核权，引用只允许落到同一会话的已发布文档。"""
        self.authorization.bind(context)

        requested, origin, output = await self.service.read_output(task_owner(context), address)
        task_result(requested)
        if origin is not requested:
            task_result(origin)
        assert origin.result is not None
        return export_output(output, origin.result, extension)

    async def events(self, context: TrustedContext, task_ref: str) -> TaskEventsData:
        """进度只投影公开事实，不输出内部 prompt、观察正文或推理。"""
        self.authorization.bind(context)
        steps = await self.service.events(task_owner(context), task_ref)
        return TaskEventsData(
            task_ref=task_ref,
            items=[
                TaskEventData(
                    sequence=step.sequence,
                    round_number=step.round_number,
                    kind=step.kind,
                    state=step.state,
                    created_at=step.created_at,
                    completed_at=step.updated_at if step.state == "completed" else None,
                    tool_ref=(input_object.get("tool_ref") if isinstance(input_object.get("tool_ref"), str) else None),
                    reason_code=public_task_reason(step.error_code),
                    reading_coverage=[] if observation is None else list(observation.reading_coverage),
                )
                for step in steps
                for input_object in (json.loads(step.input_json),)
                for observation in (
                    read_task_observation(step.result_json)
                    if step.state == "completed" and step.kind == "tool" and step.result_json is not None else None,
                )
            ],
        )

    async def cancel_task(
        self, context: TrustedContext, task_ref: str, request: TaskControl,
    ) -> WorkbenchTaskSummaryData:
        """按当前任务版本结束并返回安全状态；原追问仍由独立授权读取。"""
        self.authorization.bind(context)
        owner = task_owner(context)
        run = await self.service.cancel(owner, task_ref, expected_revision=request.expected_revision)
        return task_summary(run, include_question=False)

    async def web(self, context: TrustedContext, task_ref: str,
                  request: WebDecision | WebStop | None = None) -> TaskWeb:
        """只允许当前工作台主体读取或缩小原任务授权。"""
        self.authorization.bind(context)
        return await self.service.web.command(task_owner(context), task_ref, context, request)

    async def continue_task(self, context: TrustedContext, task_ref: str,
                            request: TaskContinue) -> TaskContinuationData:
        """按原轮和确认状态接收重试，保留同一决定的幂等回执。"""
        self.authorization.bind(context)
        receipt = await self.service.continue_task(task_owner(context), task_ref,
            expected_revision=request.expected_revision, round_number=request.round_number,
            request_key=request.idempotency_key_ref, confirm_checked=request.confirm_checked,
            web_local_only=None if request.web_local_only is None else (
                request.web_local_only.grant_ref, request.web_local_only.expected_web_revision))
        return TaskContinuationData(task_ref=receipt.task_ref, previous_round_number=receipt.previous_round_number,
                                    accepted_round_number=receipt.accepted_round_number,
                                    accepted_revision=receipt.accepted_revision)
