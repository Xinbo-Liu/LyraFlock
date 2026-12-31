"""执行本轮工具调用，按原轮合同核验派发与结果采用权限。"""

import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from functools import cached_property, partial
from typing import TypeVar

from pydantic import JsonValue, TypeAdapter, ValidationError

from agent_contracts.observability.execution_context import bind_execution_correlation
from agent_contracts.observability.knowledge_read import TASK_RECOVERY_ATTEMPT, collect_knowledge_read_metrics
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, bind_dispatch_recorder
from agent_contracts.runtime.native_model import (
    ModelMessage,
    ModelRequest,
    StructuredModelRequest,
    ToolCall,
    read_json_object,
)
from agent_contracts.runtime.schema_fields import SchemaFields
from agent_contracts.runtime.tool_catalog import ToolArgumentIssue as StoredArgumentIssue
from agent_contracts.tasks.models import (
    TaskAskUser,
    TaskCallTool,
    TaskObservation,
)
from agent_contracts.tasks.sources import PluginResultSourceBinding
from agent_runtime.context import ModelRequestContext
from agent_runtime.errors import ModelRequestChanged, RuntimeExecutionInterrupted
from agent_runtime.state import JobStatus, RuntimeJob, ToolResult
from agent_runtime.tool_catalog import ToolArgumentIssue, ToolBinding, ToolCatalogError
from agent_runtime.tool_catalog import ToolSpec as RuntimeToolSpec
from app.application.collaboration.execution import permits_document
from app.application.storage_errors import StorageCommitOutcomeUnknown, StorageUnavailableError
from app.application.tasks.attachment_access import reading_question
from app.application.tasks.authorization_diagnostics import (
    _record_authorization_unavailable,
    record_authorization_measurement,
)
from app.application.tasks.control_tool_specs import (
    ANSWER_DECLARATION,
    DOCUMENT_FIELD_LAYOUT,
    EXPAND_TOOLS,
    PREPARATIONS,
)
from app.application.tasks.delegation import delegation_anchor_ref
from app.application.tasks.errors import TaskAuthorizationDenied, TaskDependencyUnavailable
from app.application.tasks.observation_paging import (
    InvalidObservationPage,
    ReadObservationArguments,
    page_observation,
    reread_receipt,
)
from app.application.tasks.observation_projection import (
    serialize_model_observation,
)
from app.application.tasks.observation_references import read_task_observation
from app.application.tasks.output_rejection import (
    parameter_issue,
    reject_unlisted_call,
    rejection_context,
)
from app.application.tasks.ports import (
    TaskAnswerValidatorPort,
    TaskAuthorizationPort,
    TaskReadGuard,
    TaskToolAccess,
    TaskToolContext,
)
from app.application.tasks.recovery import recover_task_dependency, storage_authorization_failure
from app.application.tasks.result_authorization import ResultReadAuthorizationPort, original_result_contribution
from app.application.tasks.result_evidence import (
    result_evidence_page,
    result_page_receipt,
    result_source_binding,
    web_body_path,
)
from app.application.tasks.runtime_answers import RuntimeAnswers
from app.application.tasks.runtime_catalog import RuntimeCatalog
from app.application.tasks.runtime_context import RuntimeContext
from app.application.tasks.runtime_evidence import (
    TASK_CALL,
    RuntimeEvidence,
    catalog_opening,
    visual_selection,
)
from app.application.tasks.runtime_journal import ApplicationRuntimeJournal
from app.application.tasks.runtime_web import WebExecution, WebGrantClosed
from app.application.tasks.tool_results import RESULT_PAGE_TOO_LARGE_GUIDANCE, InvalidResultPage, ResultPageTooLarge
from app.application.tasks.tool_unavailability import ToolFailures, completed_tool_result
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.web import WebPolicyReader
from app.observability.diagnostics import emit_internal_failure
from app.observability.events import try_monotonic_start_ns
from app.observability.tracing import create_trace_id
from app.policies.assistant_output import PublicAssistantOutputError

_QUESTION = TypeAdapter(TaskAskUser)

_OBSERVATION = TypeAdapter(TaskObservation)
_REQUEST = TypeAdapter(StructuredModelRequest | ModelRequest)

_Result = TypeVar("_Result")
_NO_TOOL_ACCESS = TaskToolAccess()
_CURRENT_ACCESS: ContextVar[TaskToolAccess] = ContextVar("task_current_access", default=_NO_TOOL_ACCESS)


@contextmanager
def task_access_scope() -> Iterator[None]:
    """每个执行 claim 独立承接最近一次核权；并行任务不互写，退出后不遗留授权。"""
    token = _CURRENT_ACCESS.set(_NO_TOOL_ACCESS)
    try:
        yield
    finally:
        _CURRENT_ACCESS.reset(token)


class ApplicationRuntimeTools:
    """装配本轮可见的工具与依据，执行工具调用并核验最终交付。"""

    def __init__(self, journal: ApplicationRuntimeJournal, tools: TaskToolBindings,
                 authorization: TaskAuthorizationPort, validator: TaskAnswerValidatorPort | None, *,
                 result_authorization: ResultReadAuthorizationPort | None = None,
                 web_policy: WebPolicyReader | None = None) -> None:
        self.journal, self.tools, self.authorization = journal, tools, authorization
        self._result_authorization = result_authorization
        self._web = WebExecution(journal.store, web_policy)
        self._inherited_results = {
            item.step_ref: item for item in journal.run.inherited_bindings
            if isinstance(item, PluginResultSourceBinding)
        } if result_authorization is not None and journal.run.conversation_id is not None else {}

        self.evidence = RuntimeEvidence(journal)
        self.context = RuntimeContext(journal, self.evidence, tools, self._inherited_results)
        self.answers = RuntimeAnswers(journal, self.evidence, validator)

    def initial_job(self) -> RuntimeJob:
        """首批动作由智能体选择，宿主只准备当前允许的上下文。"""
        run = self.journal.run
        messages, required = self.context.initial_context(run.goal)
        return RuntimeJob(run.task_ref, run.goal, messages, required_message_indices=required)

    def request_context(self, job: RuntimeJob, selected: tuple[RuntimeToolSpec, ...]) -> ModelRequestContext:
        """按当前工具权限和输出方式投影反馈，保留审计与验证所需的原始交换。"""
        context = self.context.response(job, selected, self.catalog, _CURRENT_ACCESS.get())
        return rejection_context(job, selected, context)

    @cached_property
    def catalog(self) -> RuntimeCatalog:
        """返回注入的任务工具目录；运行恢复由调用方固定原轮合同。"""
        return RuntimeCatalog(self.tools.catalog)

    @property
    def bindings(self) -> tuple[ToolBinding[RuntimeJob, ToolCall, ToolResult], ...]:
        """为本轮领域工具和任务控制工具注册执行入口。"""
        return tuple(ToolBinding(spec.tool_ref, self.execute)
                     for spec in (*self.tools.definitions, *self.tools.task_controls))

    def catalog_unavailable(self, job: RuntimeJob, call: ToolCall, error: ToolCatalogError) -> ToolResult:
        """Schema 执行失败不属于可修正的参数错误，也不触发业务外呼。"""
        observation = TaskObservation(tool_ref=call.tool_ref, status="unavailable",
            text="当前能力的合同无法完成校验，请检查能力状态。", data={"reason_code": error.code},
            observation_ref=self.journal.tool_step_ref(job, call.call_ref))
        return self._tool_result(job, call, observation)

    def _tool_failures(self, job: RuntimeJob) -> ToolFailures:
        entries = ((step, observed) for step, observed in self.journal.member_observations(delegation_anchor_ref(job))
                   if step.round_number == self.journal.run.round.number)
        return ToolFailures.read(entries, self.tools.catalog, optional_knowledge=self.evidence.optional_knowledge(job))

    def _tool_result(self, job: RuntimeJob, call: ToolCall, observation: TaskObservation) -> ToolResult:
        arguments = read_json_object(call.arguments_json)
        selected = self.tools.catalog.get(call.tool_ref).selected_operation(arguments)
        return completed_tool_result(observation, arguments=arguments,
            failures=self._tool_failures(job) if observation.status == "unavailable" else ToolFailures(),
            knowledge_operation=selected.operation_id if selected and selected.authorization == "knowledge" else None,
            optional_knowledge=self.evidence.optional_knowledge(job))

    def unavailable_call(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """对不可用的工具或操作返回拒绝，交付和追问使用带字段定位的任务反馈。"""
        message = "所选工具或操作当前不可调用，请使用本轮提供的能力。"
        catalog_refs = frozenset(spec.tool_ref for spec in self.catalog.specs)
        if call.tool_ref not in catalog_refs:
            return reject_unlisted_call(job, self.journal.run.round.number, self.journal.steps, catalog_refs)
        if call.tool_ref == EXPAND_TOOLS.tool_ref:
            return self.answers.reject(job, call.tool_ref, {}, category="completion_protocol",
                issues=[{"code": "catalog_already_expanded", "field": "tool_calls"}],
                message="本轮能力已经展开。选择当前提供的具体工具，或根据现有材料给出答复。")
        if (call.tool_ref in PREPARATIONS or call.tool_ref == "task.ask_user"):
            return self.answers.reject(job, call.tool_ref, read_json_object(call.arguments_json),
                    category="parameters",
                issues=[{"code": "tool_not_available", "field": "tool_ref"}], message=message)
        return ToolResult(message, rejected=True)

    def _parameter_fields(self, job: RuntimeJob, tool_ref: str) -> SchemaFields:
        """原轮只回显当前工具向模型提供的字段路径。"""
        return SchemaFields(next((spec.parameters for spec in self.definitions(job) if spec.tool_ref == tool_ref), {}))

    def invalid_arguments(self, job: RuntimeJob, call: ToolCall,
                          issues: tuple[ToolArgumentIssue, ...]) -> ToolResult:
        """将目录参数错误转换为任务控制反馈或拒绝观察，不回显非法参数。"""
        if (call.tool_ref in PREPARATIONS or call.tool_ref == "task.ask_user"):
            control_issues = []
            fields = self._parameter_fields(job, call.tool_ref)
            for issue in issues:
                detail = parameter_issue(issue.path, fields)
                if issue.rule == "required":
                    accepts_empty = issue.expected_types == ("array",) and not dict(issue.bounds).get("minItems")
                    detail["message"] = ("缺少必填数组。请显式提交实际条目，没有相应条目时填 []。"
                                         if accepts_empty else "缺少必填字段，请按工具 Schema 补全。")
                elif issue.rule == "type" and issue.expected_types:
                    expected = " 或 ".join(issue.expected_types)
                    detail["message"] = f"字段需要 JSON 类型 {expected}，实际为 {issue.actual_type}。"
                elif (issue.rule == "additionalProperties" and call.tool_ref == "task.prepare_document"
                      and issue.path in ((), ("document",)) and fields.at(("document",))):
                    detail["message"] = ("请移除多余字段或修正层级。" + DOCUMENT_FIELD_LAYOUT
                                         + "citation_ids、direct_quotes、calculations 和 body_complete "
                                           "仅在顶层提供时使用。")
                elif issue.rule == "oneOf" and call.tool_ref == "task.prepare_document":
                    detail["message"] = ("提交 document。另存历史原件才单独提交 reuse_document。"
                                         if self.evidence.documents and not self.evidence.document_pending(job)
                                         else "请提交 document 对象。")
                control_issues.append(detail)
            return self.answers.reject(job, call.tool_ref, read_json_object(call.arguments_json),
                    category="parameters",
                issues=control_issues, message="参数不符合字段合同，请按提供的工具 Schema 修正。")
        return self._argument_rejection(job, call, issues=issues)

    def _argument_rejection(self, job: RuntimeJob, call: ToolCall, message: str = "", *,
                            issues: tuple[ToolArgumentIssue, ...] = ()) -> ToolResult:
        """字段错误按合同位置计数。回读定位被拒时不附数据，只比较本轮同一委派内的原参数。"""
        details: list[JsonValue] = [issue.document() for issue in issues]
        signature = {(issue.path, issue.rule) for issue in issues}
        arguments = None if issues else read_json_object(call.arguments_json)
        parent = delegation_anchor_ref(job)
        repeats = 0
        for step in reversed(self.journal.steps):
            if (step.round_number != self.journal.run.round.number or step.parent_step_ref != parent
                    or step.kind != "tool" or step.state != "completed" or step.result_json is None):
                continue
            prior_call = read_json_object(step.input_json)
            if prior_call.get("tool_ref") != call.tool_ref:
                continue
            saved = read_json_object(step.result_json)
            if saved.get("status") != "rejected":
                break
            data = saved.get("data")
            if arguments is not None:
                if data != {} or prior_call.get("arguments") != arguments:
                    break
            else:
                previous = data.get("argument_issues") if isinstance(data, dict) else None
                if not isinstance(previous, list):
                    break
                try:
                    prior = map(StoredArgumentIssue.from_document, previous)
                    if {(issue.path, issue.rule) for issue in prior} != signature:
                        break
                except ValueError:
                    break
            repeats += 1
            if repeats >= 2:
                break
        if not message:
            message = ("参数不符合能力合同。请按 argument_issues 的路径、类型和范围修正后调用。"
                       if not repeats else "同一字段错误已重复。请修正标出的字段、选择其他工具或用已有结果完成回答。")
        observation = TaskObservation(tool_ref=call.tool_ref, status="rejected", text=message,
            data={"reason_code": "invalid_tool_arguments", "argument_issues": details} if details else {},
            observation_ref=self.journal.tool_step_ref(job, call.call_ref))
        payload = _OBSERVATION.dump_json(observation).decode()
        return ToolResult(serialize_model_observation(observation), record_json=payload,
            outcome=JobStatus.BLOCKED if repeats >= 2 else None, outcome_json="{}" if repeats >= 2 else None,
            reason="repeated_invalid_tool_arguments" if repeats >= 2 else None)

    def child_messages(self, goal: str, role: str) -> tuple[ModelMessage, ...]:
        """子任务只收到独立目标和角色，不继承父任务的隐私续接或其他子任务内容。"""
        return self.context.initial_context("角色：" + role + "\n目标：" + goal, root=False)[0]

    def definitions(self, job: RuntimeJob) -> tuple[RuntimeToolSpec, ...]:
        """先选当前授权业务规格，再按可读对象、补答与证据开放任务控制工具。"""
        observations = self.journal.observations(job)
        excluded = (self._tool_failures(job).unavailable_operations() if self.evidence.optional_knowledge(job)
                    and any(o.status == "unavailable" for o in observations) else frozenset())
        business = self.tools.definitions_for(self.journal.run.metadata, current=_CURRENT_ACCESS.get(),
                                              delegated=job.parent_ref is not None, excluded_operations=excluded)
        if not self._web.available and not any(r.call.tool_ref == "web.search" and r.result is None for r in job.calls):
            business = tuple(spec for spec in business if spec.tool_ref != "web.search")
        readable = any(item.observation_ref is not None and item.tool_ref != EXPAND_TOOLS.tool_ref
                       for item in observations) or (
            job.parent_ref is None and bool(self._inherited_results))
        prepare = self.evidence.requires_selection(job, observations)
        expanded = catalog_opening(job, observations) is not None
        controls = tuple(spec for spec in self.tools.task_controls
                         if (spec.tool_ref != EXPAND_TOOLS.tool_ref or not expanded)
                         and (spec.tool_ref != "task.observe" or readable)
                         and (spec.tool_ref != "task.prepare_answer" or prepare)
                         and (spec.tool_ref != "task.prepare_document" or permits_document(
                             self.evidence.branch, root=job.parent_ref is None)))
        return tuple(self.catalog.project(spec) for spec in (*business, *controls))

    async def check(self, job: RuntimeJob) -> None:
        """每次读取、派发和交付重新核根任务身份及所有已采用来源。"""
        access = await self._authorize(job)
        _CURRENT_ACCESS.set(access)
        run = self.journal.run
        if "web_selection_v1" in run.metadata:
            permitted = self.tools.definitions_for(run.metadata, current=access, delegated=job.parent_ref is not None,
                                                   tool_ref="web.search")
            await self._web.check(run, job, bool(permitted))

    async def record_dispatch(self, step_ref: str, dispatch: ExternalCallDispatch, *,
                              retry_authorization: bool = True) -> None:
        """登记外呼前重核来源及已提供的操作，授权恢复记录关联持久步骤的父引用。"""
        step = next(item for item in reversed(self.journal.steps) if item.step_ref == step_ref)
        previous = _CURRENT_ACCESS.get()
        current = (await self._recover(step.parent_step_ref, self._authorize_once) if retry_authorization
                   else await self._authorize_once())
        if step.kind == "tool" and TASK_CALL.validate_json(step.input_json).tool_ref == "web.search":
            self._require_operation(TASK_CALL.validate_json(step.input_json), current, delegated=False)
        if not current.covers(previous):
            delegated = step.parent_step_ref is not None
            if step.kind == "model":
                offered = _REQUEST.validate_json(step.input_json).tools
                retained = TaskToolAccess(previous.tool_refs & current.tool_refs,
                                          previous.scope_refs & current.scope_refs, current.permission_epoch)
                visible = {spec.model_definition() for spec in self.tools.definitions_for(
                    self.journal.run.metadata, current=retained, delegated=delegated)}
                business = {spec.tool_ref for spec in self.tools.definitions}
                selection_changed = not delegated and self.tools.selectable_services(
                    self.journal.run.metadata, current=previous) != self.tools.selectable_services(
                    self.journal.run.metadata, current=retained)
                if selection_changed or any(tool.tool_ref in business and tool not in visible for tool in offered):
                    raise ModelRequestChanged("model_tool_access_changed")
            else:
                self._require_operation(TASK_CALL.validate_json(step.input_json), current, delegated=delegated)
        await self.journal.record_dispatch(step_ref, dispatch)

    def _require_operation(self, call: TaskCallTool, current: TaskToolAccess, *, delegated: bool) -> None:
        """在等待或执行期间发生撤权时，只复验本次具体操作，不因无关权限变化中断任务。"""
        selected = self.tools.definitions_for(self.journal.run.metadata, current=current,
                                              delegated=delegated, tool_ref=call.tool_ref)
        if not any(spec.selected_operation(call.arguments) is not None for spec in selected):
            raise TaskAuthorizationDenied("tool_operation_revoked")

    async def _recover(self, parent_step_ref: str | None, operation: Callable[[], Awaitable[_Result]]) -> _Result:
        """安全重试沿用原租约、预算和日志，结束只结算同根任务的恢复计数。"""
        started = False

        async def retry(error: TaskDependencyUnavailable, attempt: int) -> None:
            """记录真实重试次数，累计同一根任务下仍在恢复的任务。"""
            nonlocal started
            started_at_ns = try_monotonic_start_ns()
            try:
                await self.journal.update(recovery=(parent_step_ref, error.reason_code, attempt))
            except (StorageUnavailableError, StorageCommitOutcomeUnknown) as storage_error:
                run = self.journal.run
                _record_authorization_unavailable(
                    storage_error, metadata=run.metadata, task_ref=run.task_ref, round_number=run.round.number,
                    phase="execution_sources", started_at_ns=started_at_ns,
                )
                raise
            started = True

        try:
            return await recover_task_dependency(
                operation, deadline_at=self.journal.run.round.deadline_at,
                clock=self.journal.clock, on_retry=retry,
            )
        finally:
            if started:
                await self.journal.update(recovery_finished=True)

    async def _authorize_once(self, observation: TaskObservation | None = None) -> TaskToolAccess:
        """每次重试重新回读已采用来源；尚未采用的观察只参与本次交付核验。"""
        run = self.journal.run
        started_at_ns = try_monotonic_start_ns()
        try:
            bindings = await self.journal.store.bindings(run.owner, run.task_ref)
            if observation is not None:
                # 新插件结果在派发器内已核原轮及当前操作权限；存储采用时核原身份和摘要。
                # 它尚未持久化，不能把查询不到该结果误判为历史越权。后续读取走完整来源重核。
                pending = observation.result_payload
                bindings = (*bindings, *(item for item in observation.source_bindings
                    if not (pending is not None and isinstance(item, PluginResultSourceBinding)
                            and item.result_ref == pending.result_ref and item.task_ref == run.task_ref)))
            # 只投影此次核验返回的范围；不存储身份，也不把模型可见性当作下一次执行授权。
            return await self.authorization.authorize(run, source_bindings=bindings) or _NO_TOOL_ACCESS
        except (StorageUnavailableError, StorageCommitOutcomeUnknown) as error:
            _record_authorization_unavailable(
                error, metadata=run.metadata, task_ref=run.task_ref, round_number=run.round.number,
                phase="execution_sources", started_at_ns=started_at_ns,
            )
            raise storage_authorization_failure(error) from error

    async def _authorize(self, job: RuntimeJob, observation: TaskObservation | None = None) -> TaskToolAccess:
        """授权重试和工具重试各自有界，工具重试内不再嵌套第二组重试预算。"""
        return await self._recover(delegation_anchor_ref(job), partial(self._authorize_once, observation))

    async def receive_content(self, job: RuntimeJob, text: str) -> None:
        await self.answers.receive_content(job, text, partial(self.check, job))

    async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
        def can_read_attachments() -> bool:
            return bool(self.tools.definitions_for(
                self.journal.run.metadata, current=_CURRENT_ACCESS.get(), tool_ref="attachment.read",
            ))

        return await self.answers.finalize(job, message, can_read_attachments)

    async def _inherited_result(self, job: RuntimeJob, requested: ReadObservationArguments) -> TaskObservation | None:
        """只读取本任务受理时继承的同会话结果；引用不能自行扩大历史范围。"""
        run = self.journal.run
        if job.parent_ref is not None or requested.component != "result" or self._result_authorization is None:
            return None
        binding = self._inherited_results.get(requested.observation_ref)
        conversation_id = run.conversation_id
        if binding is None or not isinstance(conversation_id, str):
            return None
        location = await self.journal.store.find_tool_result(run.owner, conversation_id, binding.result_ref)
        original_result_contribution(location, binding=binding)
        await self._result_authorization.authorize(run, location)
        inspected, bindings = await self.journal.store.inspect_sources(run.owner, location.task_ref,
                                                                      through_round=location.round.number)
        guard = TaskReadGuard.capture(inspected, bindings, through_round=location.round.number)
        step = await self.journal.store.tool_result_authorized(guard, location.step_ref)
        if step.result_json is None:
            return None
        original = read_task_observation(step.result_json)
        if result_source_binding(original) != binding:
            raise ValueError("plugin_history_result_identity_mismatch")
        return original

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """输入无效返回反馈；授权中断原样传播，子任务意外失败记录安全定位。"""
        try:
            if (call.tool_ref in PREPARATIONS or call.tool_ref == "task.ask_user") and len(job.calls) != 1:
                return self.answers.reject(job, call.tool_ref, read_json_object(call.arguments_json),
                    category="parameters",
                    issues=[{"code": "control_must_be_single", "field": "tool_calls"}],
                    message=f"{call.tool_ref} 必须单独调用，先完成其他工具操作。")
            if call.tool_ref == EXPAND_TOOLS.tool_ref:
                return ToolResult("下一次请求列出当前仍可调用的工具。请根据用户要求选择，也可直接写正文。")
            if call.tool_ref in PREPARATIONS:
                preparation = PREPARATIONS[call.tool_ref].validate_json(call.arguments_json, extra="forbid")
                return await self.answers.prepare_answer(
                    job, preparation, call, partial(self._parameter_fields, job, call.tool_ref),
                )
            if call.tool_ref == "task.ask_user":
                return self.answers.ask_user(job, call, _QUESTION.validate_json(call.arguments_json, extra="forbid"))
            reference = self.journal.tool_step_ref(job, call.call_ref)
            if call.tool_ref == "task.observe":
                requested = ReadObservationArguments.model_validate_json(call.arguments_json)
                original = next((item for item in self.journal.observations(job)
                                 if item.observation_ref == requested.observation_ref), None)
                if original is None:
                    original = await self._inherited_result(job, requested)
                if original is None:
                    return self._argument_rejection(job, call, "观察引用不属于当前子任务。")
                if original.tool_ref == "web.search" and (
                    requested.component != "result" or web_body_path(requested.data_path) is None
                ):
                    return self._argument_rejection(job, call, "网页正文请使用 result_reads 中对应路径逐页读取。")
                if requested.component == "result":
                    run = self.journal.run
                    conversation_id = run.conversation_id
                    if (self._result_authorization is None or original.result_payload is None
                            or not isinstance(conversation_id, str)):
                        return self._argument_rejection(job, call, "原结果不具备可核验的读取身份。")
                    location = await self.journal.store.find_tool_result(
                        run.owner, conversation_id, original.result_payload.result_ref)
                    contract_ref = await self._result_authorization.authorize(run, location)
                    if (location.step_ref != original.observation_ref
                            or contract_ref != original.result_payload.contract_ref):
                        return self._argument_rejection(job, call, "原结果引用与已采用步骤不一致。")
                    evidence = result_evidence_page(original, data_path=tuple(requested.data_path),
                        start=requested.start, limit=requested.limit, observation_ref=reference)
                    if evidence is not None:
                        await self._authorize(job, evidence)
                        return ToolResult(serialize_model_observation(evidence),
                            record_json=_OBSERVATION.dump_json(result_page_receipt(evidence)).decode())
                if requested.component == "complete":
                    if requested.data_path or requested.start:
                        return self._argument_rejection(job, call, "完整回读不能带分页路径或偏移。")
                    page = original
                else:
                    page = page_observation(original, original_ref=requested.observation_ref,
                        component=requested.component, data_path=tuple(requested.data_path),
                        start=requested.start, limit=requested.limit)
                receipt = reread_receipt(original, observation_ref=reference)
                return ToolResult(serialize_model_observation(page, include_numeric_facts=True),
                                  record_json=_OBSERVATION.dump_json(receipt).decode())
            run = self.journal.run
            if call.tool_ref == "attachment.read":
                requested_ref = read_json_object(call.arguments_json).get("attachment_ref")
                permitted = run.attachments.approved
                if not isinstance(requested_ref, str) or requested_ref not in permitted:
                    if (job.parent_ref is None and not permitted and isinstance(requested_ref, str)
                            and (prompt := reading_question(run, requested_ref))):
                        waiting = self.answers.wait_for_input(job, call, prompt)
                        receipt = TaskObservation(tool_ref=call.tool_ref, status="rejected",
                            text="等待用户选择，尚未读取。", data={"reason_code": "attachment_confirmation_required"})
                        return replace(waiting, rejected=True, record_json=_OBSERVATION.dump_json(receipt).decode())
                    return ToolResult("附件未获本轮授权或原件不可用。", rejected=True)
            context = TaskToolContext(task_ref=run.task_ref, step_ref=reference, owner=run.owner,
                source_scope=run.source_scope, deadline_at=run.round.deadline_at,
                observations=self.journal.observations(job),
                execution_identity=run.round.execution_identity)
            retry_safe = self.tools.catalog.get(call.tool_ref).retry_safe(call.arguments_json)
            action = TaskCallTool(tool_ref=call.tool_ref, arguments=json.loads(call.arguments_json))
            access = _CURRENT_ACCESS.get()
            if call.tool_ref == "web.search":
                prepared = await self._web.prepare(run, job, context, self.record_dispatch)
                if prepared is None:
                    observation = TaskObservation(
                        tool_ref=call.tool_ref, status="rejected", observation_ref=reference,
                        text="本次未发送。检索须单独调用，且词单、授权和剩余额度均须有效。请按已有材料答复并说明缺项。",
                        data={"reason_code": "web_not_sent"},
                    )
                    return self._tool_result(job, call, observation)
                action, context = prepared
            with (
                bind_execution_correlation(self.journal.correlation(reference)),
                bind_dispatch_recorder(partial(self.record_dispatch, reference,
                                               retry_authorization=not retry_safe),
                                       model_usage_recorder=partial(self.journal.record_model_usage, reference)),
            ):
                async def operation() -> TaskObservation:
                    """每次安全重试独立记录工具资源计量，不将观察或参数写入日志。"""
                    nonlocal access
                    started = try_monotonic_start_ns()
                    completed: bool | None = None
                    reason_code = None
                    with collect_knowledge_read_metrics() as metrics:
                        try:
                            if TASK_RECOVERY_ATTEMPT.get():
                                access = await self._authorize_once()
                            value = await self.tools.execute(action, context, metadata=run.metadata, current=access,
                                                             delegated=job.parent_ref is not None)
                            completed = True
                            return value
                        except Exception as error:
                            completed = False
                            if isinstance(error, TaskDependencyUnavailable):
                                reason_code = error.reason_code
                            raise
                        finally:
                            if completed is not None:
                                record_authorization_measurement(
                                    metadata=run.metadata, task_ref=run.task_ref, round_number=run.round.number,
                                    phase="execution_tool", started_at_ns=started, metrics=metrics, completed=completed,
                                    reason_code=reason_code,
                                )
                try:
                    observation = (await self._recover(delegation_anchor_ref(job), operation) if retry_safe
                                   else await operation())
                    if call.tool_ref == "web.search" and observation.status == "success":
                        await self._web.require_adoption(run)
                except WebGrantClosed:
                    # 词间停止时前词可能已经发出，整批只交未采用回执，仍按原流程核权。
                    observation = TaskObservation(tool_ref=call.tool_ref, status="rejected",
                        text="本次检索已停止或授权已失效，未采用返回材料。", data={"reason_code": "web_not_adopted"})
            current = await self._authorize(job, observation)
            if call.tool_ref == "web.search" and observation.status == "success":
                self._require_operation(action, current, delegated=False)
            if not current.covers(access):
                self._require_operation(action, current, delegated=job.parent_ref is not None)
            observation = replace(observation, observation_ref=reference)
            result = self._tool_result(job, call, observation)
            if (call.tool_ref == "attachment.read" and job.parent_ref is None and len(job.calls) == 1
                    and not job.messages[-1].content_text.strip() and not job.response_context_json
                    and run.attachments.approved == (observation.data.get("attachment_ref"),)
                    and not run.source_scope and not run.knowledge.explicit and "web_selection_v1" not in run.metadata
                    and run.knowledge.mode != "required"
                    and self.evidence.branch is None and not run.knowledge.upload
                    and not run.inherited_bindings
                    and not self.evidence.document_pending(job)
                    and not any(o.tool_ref != EXPAND_TOOLS.tool_ref for o in self.journal.observations(job))
                    and (selection := visual_selection(call, observation))):
                return replace(result, response_context_json=ANSWER_DECLARATION.dump_json(selection).decode())
            return result
        except PublicAssistantOutputError as error:
            return self.answers.reject_unsafe_output(job, call, error)
        except (ValidationError, InvalidObservationPage, InvalidResultPage) as error:
            if call.tool_ref == "task.observe":
                if isinstance(error, ResultPageTooLarge) or isinstance(error.__cause__, ResultPageTooLarge):
                    return self._argument_rejection(job, call, RESULT_PAGE_TOO_LARGE_GUIDANCE)
                return self._argument_rejection(job, call, "回读路径或游标无效。请核对原观察的读取参数，"
                                                         "data_path 只能指定一条逐层路径。")
            fields = self._parameter_fields(job, call.tool_ref)
            locations = (item["loc"] for item in error.errors(include_input=False)[:32]) if isinstance(
                error, ValidationError) else ((),)
            issues = [parameter_issue(location, fields) for location in locations]
            return self.answers.reject(job, call.tool_ref, read_json_object(call.arguments_json),
                    category="parameters",
                                issues=issues, message="参数不符合字段合同，请修正指定字段。")
        except RuntimeExecutionInterrupted:
            raise
        except Exception as error:
            run = self.journal.run
            if job.parent_ref is not None and not (
                isinstance(error, TimeoutError) and self.journal.clock() >= run.round.deadline_at
            ):
                trace = run.origin.trace_id
                emit_internal_failure(error,
                    trace_id=trace if isinstance(trace, str) else create_trace_id(),
                    operation_id=f"task.child.{job.job_ref}", context={"failure_stage": "unhandled"})
            raise
