"""任务受理、查询与明确控制；HTTP 等待结束不会撤销已受理的后台目标。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from contextvars import Context
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256
from time import monotonic
from uuid import uuid4

from pydantic import JsonValue

from agent_contracts.foundation.references import is_structured_log_reference
from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.observability.trace_context import current_http_request, current_operation_span
from agent_contracts.runtime.execution_budget import ExecutionBudget, bind_execution_budget
from agent_contracts.tasks.models import TaskObservation, TaskQuestionResponse, question_answer_text
from agent_contracts.tasks.outputs import DocumentOutput, DocumentReference, MessageOutput, OutputAddress, TaskOutput
from agent_contracts.tasks.sources import PluginResultSourceBinding, TaskSourceBinding
from agent_runtime.configuration import RuntimeConfiguration
from app.application.agents.policy import AgentPolicy, agent_policy
from app.application.auth.task_identity_models import TaskWorkbenchUploadGrant
from app.application.collaboration.execution import BranchExecution, branch_receipt
from app.application.model_configuration.service import ModelConfigurationUnavailable, TaskModelConfiguration
from app.application.tasks.answer_stream import AnswerStreamHead, AnswerStreamPage
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskBudgetExhausted,
    TaskConflict,
    TaskNotFound,
)
from app.application.tasks.foreground import TaskForeground
from app.application.tasks.history import TaskHistoryEntry, task_history_within_selection
from app.application.tasks.history_views import TaskHistoryEvents, TaskHistoryPage
from app.application.tasks.inputs import input_materials, require_input_target
from app.application.tasks.models import (
    ExecutionRound,
    TaskAttachmentInput,
    TaskContinuationReceipt,
    TaskInputReceipt,
    TaskMessageCommit,
    TaskOwner,
    TaskProgressEvent,
    TaskProgressSnapshot,
    TaskRoundSnapshot,
    TaskRun,
    TaskState,
    TaskStep,
)
from app.application.tasks.observation_references import read_task_observation
from app.application.tasks.policy import DEFAULT_RUNTIME_CONFIGURATION, TASK_POLICY
from app.application.tasks.ports import (
    TaskAuthorizationPort,
    TaskReadGuard,
    TaskRoundAdmissionPort,
    TaskStorePort,
    TaskUploadObservationPort,
)
from app.application.tasks.reasons import public_task_reason
from app.application.tasks.result_authorization import original_result_contribution
from app.application.tasks.runner import TaskRunner, utc_now
from app.application.tasks.tool_results import ToolResultLocation
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.upload_questions import UPLOAD_WAIT_REASONS
from app.application.tasks.web import WebControl, WebPolicyReader
from app.application.tasks.web_delivery import verify_stored_web_outcome
from app.observability.diagnostics import emit_internal_failure
from app.observability.tracing import create_trace_id
from app.policies.task_output import stage_report_text
from app.schemas.model_configuration import ModelProfileSelection
from app.schemas.time_calibration import TimeCalibrationSnapshot

type DocumentOrigins = dict[str, tuple[TaskRoundSnapshot, DocumentOutput]]


def _published_output(snapshot: TaskRoundSnapshot, output_ref: str) -> TaskOutput:
    """从已发布的终稿或阶段稿按轮内身份选取输出。"""
    if snapshot.result is None or snapshot.result.partial_reason or not (snapshot.state is TaskState.COMPLETED or (
        snapshot.question is not None and snapshot.state in {TaskState.WAITING_INPUT, TaskState.CANCELLED}
    )):
        raise TaskConflict("output_unpublished")
    for item in snapshot.result.outputs:
        if item.output_ref == output_ref:
            return item
    raise TaskNotFound("output_missing")


@dataclass(frozen=True, slots=True)
class PublishedRound:
    """已授权的指定轮次及其中引用的原文档。"""

    current: TaskRun
    snapshot: TaskRoundSnapshot
    response: TaskQuestionResponse | None
    documents: DocumentOrigins


class TaskService:
    """同一任务应用入口；仅显式补答或继续新增轮次，自动恢复使用原截止。"""

    def __init__(
        self, store: TaskStorePort, runner: TaskRunner, authorization: TaskAuthorizationPort,
        *, clock: Callable[[], datetime] = utc_now, round_admission: TaskRoundAdmissionPort | None = None,
        upload_observation: TaskUploadObservationPort | None = None,
        maximum_deadline: datetime | None = None, recovery_wake: asyncio.Event | None = None,
        runtime_configuration: RuntimeConfiguration = DEFAULT_RUNTIME_CONFIGURATION,
        model_configuration: TaskModelConfiguration | None = None,
        time_configuration: Callable[[], Awaitable[TimeCalibrationSnapshot]] | None = None,
        source_titles: dict[str, str] | None = None,
        web_policy: WebPolicyReader | None = None,
    ) -> None:
        """注入持久存储和唯一执行器；本机 worker 只负责唤醒，不保存权威执行状态。"""
        self._store, self._runner, self._authorization, self._clock = store, runner, authorization, clock
        self._round_admission = round_admission
        self.web = WebControl(store, web_policy, self.get, self._schedule)
        self._upload_observation = upload_observation
        self._runtime_configuration = runtime_configuration
        self.model_configuration = model_configuration
        self._time_configuration = time_configuration
        self._source_titles = source_titles or {}
        if maximum_deadline is not None and maximum_deadline.tzinfo is None:
            raise ValueError("任务外层截止必须含时区")
        self._maximum_deadline = maximum_deadline
        self._workers: dict[tuple[str, int], asyncio.Task[TaskRun]] = {}
        self._recovery: asyncio.Task[None] | None = None
        self._recovery_wake = recovery_wake if recovery_wake is not None else asyncio.Event()
        self._recovery_after: str | None = None
        self._closed = False

    @property
    def tool_bindings(self) -> TaskToolBindings:
        """向组合根提供实际装配信息；不开放任务正文、身份或执行入口。"""
        return self._runner.tools

    async def astart(self) -> None:
        """启动时恢复可调度任务，再周期唤醒过期 lease；不重置历史执行轮。"""
        if self._closed:
            raise RuntimeError("任务服务已经关闭")
        if self._recovery is None:
            await self._recover_pending()
            self._recovery = asyncio.create_task(self._recovery_loop(), name="task-recovery", context=Context())

    async def _recover_pending(self) -> None:
        """仅调度存储枚举的安全元数据；权限与是否可恢复仍由执行器重新判断。"""
        candidates = await self._store.recovery_candidates(now=self._clock(), limit=100, after_ref=self._recovery_after)
        self._recovery_after = candidates[-1].task_ref if len(candidates) == 100 else None
        for run in candidates:
            self._schedule(run)

    async def _recovery_loop(self) -> None:
        """周期调度有界批次的排队或租约过期任务；授权、执行权领取与恢复决策由执行器负责。"""
        while not self._closed:
            try:
                async with asyncio.timeout(5):
                    await self._recovery_wake.wait()
            except TimeoutError:
                pass
            # 发布交接只提示重读。领取与来源授权仍取自持久记录；通知丢失由周期恢复。
            self._recovery_wake.clear()
            if not self._closed:
                try:
                    await self._recover_pending()
                except Exception as error:
                    emit_internal_failure(error, trace_id=create_trace_id(), operation_id="task.recovery",
                                          context={"failure_stage": "periodic_maintenance"})

    async def replay_submission(self, owner: TaskOwner, request_key: str, digest: str) -> TaskRun | None:
        """先核原请求再复用受理事实，不重新解析默认资料范围或模型策略。"""
        original = await self._store.find_request(owner, request_key)
        if original is None:
            return None
        if original.input_digest != digest:
            raise TaskConflict("task_request_conflict")
        await self._authorized_read_guard(owner, original.task_ref)
        self._schedule(original)
        return original

    async def submit(
        self, owner: TaskOwner, *, request_key: str, goal: str, metadata: dict[str, JsonValue],
        source_scope: tuple[str, ...] = (), request_digest: str | None = None,
        message: TaskMessageCommit | None = None,
        model_profile: ModelProfileSelection | None = None,
        expected_control_version: str | None = None,
        selected_task_ref: str | None = None,
    ) -> TaskRun:
        """按请求键原子受理再唤醒；重试返回同一任务，不因新 trace 改变目标身份。"""
        if self._closed:
            raise RuntimeError("任务服务已经关闭")
        now = self._clock()
        if metadata.get("attachment_refs"):
            # 原件许可只能由同一任务的服务端选项和一次真实补答产生。
            raise TaskConflict("attachment_selection_invalid")
        derived_keys = {"trace_id", "request_span_id", "identity_ref", "history", "inherited_bindings"}
        identity = json.dumps({"goal": goal, "source_scope": source_scope,
                               "model_profile": (None if model_profile is None
                                                 else model_profile.model_dump(mode="json")),
                               "metadata": {key: value for key, value in metadata.items()
                                            if key not in derived_keys}},
                              ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = request_digest or sha256(identity.encode()).hexdigest()
        original = await self.replay_submission(owner, request_key, digest)
        if original is not None:
            return original
        metadata = metadata.copy()
        await self.web.freeze(metadata, goal=goal)
        metadata = self._runner.tools.admit_mcp_selection(metadata).copy()
        metadata.pop("request_span_id", None)
        trace, span = current_http_request.get()
        if trace is not None and trace == metadata.get("trace_id") and span is not None:
            metadata["request_span_id"] = span
        if self.model_configuration is None and model_profile is not None:
            raise ModelConfigurationUnavailable("当前模型服务未开放档位选择")
        model_binding = (None if self.model_configuration is None or self._store.binds_model_on_admission
                         else await self.model_configuration.resolve(model_profile))
        proposed = TaskRun(task_ref="task_" + uuid4().hex, owner=owner, request_key=request_key,
                           input_digest=digest, goal=goal,
                           created_at=now, updated_at=now,
                           round=await self._new_round(1, now, metadata),
                           metadata=metadata, source_scope=source_scope, model_binding=model_binding)
        access = await self._authorization.authorize(proposed)
        if "web_selection_v1" in metadata and (access is None or not self._runner.tools.definitions_for(
            metadata, current=access, tool_ref="web.search"
        )):
            raise TaskConflict("web_selection_unavailable")
        proposed.require_model_capabilities()
        if self._round_admission is not None:
            proposed = proposed.model_copy(update={"round": await self._round_admission.prepare_round(proposed)})
        if proposed.knowledge.upload:
            grant = proposed.round.execution_identity
            if (self._upload_observation is None or self._maximum_deadline is not None
                    or not isinstance(grant, TaskWorkbenchUploadGrant)
                    or grant.kind != "waiting_for_uploads"):
                raise TaskConflict("upload_question_admission_unavailable")
            proposed = proposed.model_copy(update={"reason": "waiting_for_uploads"})
        run = await self._store.admit(proposed, message=message, model_profile=model_profile,
                                      expected_control_version=expected_control_version,
                                      selected_task_ref=selected_task_ref)
        previous = run.metadata.get("previous_task_ref")
        if isinstance(previous, str):
            self._cancel_workers(previous)
        self._schedule(run)
        return run

    async def foreground(self, owner: TaskOwner, conversation_id: str) -> TaskForeground:
        """取得前台并收束已证明被取代的旧待答；目标和问题仍须经当前来源授权读取。"""
        return await self._store.foreground(owner, conversation_id)

    async def _new_round(self, number: int, now: datetime, metadata: dict[str, JsonValue], *,
                         original_catalog: str | None = None, added_attachments: bool = False) -> ExecutionRound:
        """组合根注入的运行截止约束每一轮；补答和重启不能延长评测或宿主作业预算。"""
        config = self._runtime_configuration
        policy = agent_policy(metadata)
        if policy is not None:
            config = policy.limit(config)
        if "web_selection_v1" in metadata:
            config = replace(config, limits=replace(config.limits, delegations=0))
        if (branch := BranchExecution.from_receipt(branch_receipt(metadata))) is not None:
            config = branch.limited(config)
        deadline = now + timedelta(seconds=config.timeout_seconds)
        if self._maximum_deadline is not None:
            deadline = min(deadline, self._maximum_deadline)
        if deadline <= now:
            raise TaskBudgetExhausted("caller_deadline_exhausted")
        return ExecutionRound(number=number, started_at=now, deadline_at=deadline,
                              timeout_seconds=config.timeout_seconds, limits=config.limits,
                              time_calibration=(TimeCalibrationSnapshot() if self._time_configuration is None
                                                else await self._time_configuration()),
                              tool_catalog_json=self._runner.tools.capture(metadata, original_catalog=original_catalog,
                                                                         added_attachments=added_attachments))

    def _cancel_workers(self, task_ref: str) -> None:
        """终止同一任务尚未退出的本机轮次，完成回调负责释放各自登记。"""
        for (reference, _), worker in self._workers.items():
            if reference == task_ref and not worker.done():
                worker.cancel()

    def _schedule(self, run: TaskRun) -> None:
        """同机防重复唤醒；真正互斥由数据库 claim/CAS 实施。"""
        if self._closed or run.state not in {TaskState.QUEUED, TaskState.RUNNING}:
            return
        key = (run.task_ref, run.round.number)
        for (task_ref, number), worker in self._workers.items():
            if task_ref == run.task_ref and not worker.done():
                if number == run.round.number and run.state == TaskState.QUEUED and "web_selection_v1" in run.metadata:
                    worker.add_done_callback(lambda _: self._recovery_wake.set())
                if number >= run.round.number:
                    return
                worker.cancel()
        worker_context = Context()
        parent = run.origin.parent_span
        if isinstance(parent, str) and is_structured_log_reference("span_id", parent):
            worker_context.run(current_operation_span.set, parent)
        worker = asyncio.create_task(self._execute(run), name="task-" + run.task_ref, context=worker_context)
        self._workers[key] = worker
        trace = run.origin.trace_id
        worker.add_done_callback(partial(self._observe_worker, key, trace if isinstance(trace, str) else None))

    async def _execute(self, run: TaskRun) -> TaskRun:
        """等待资料只作一次短观察；实际执行从一次性启动的原轮预算开始。"""
        grant = run.round.execution_identity
        if isinstance(grant, TaskWorkbenchUploadGrant) and grant.kind == "waiting_for_uploads":
            current = await self._store.recover(run.owner, run.task_ref, now=self._clock())
            grant = current.round.execution_identity
            if (current.round.number != run.round.number or current.state is not TaskState.QUEUED
                    or not isinstance(grant, TaskWorkbenchUploadGrant) or grant.kind != "waiting_for_uploads"):
                return current
            run = current
            if self._upload_observation is None:
                raise TaskConflict("upload_question_admission_unavailable")
            try:
                outcome = await self._upload_observation.observe_uploads(run)
            except TaskAuthorizationDenied:
                outcome = "access_revoked"
            if outcome in UPLOAD_WAIT_REASONS and outcome == run.reason:
                return run
            run = await self._store.advance_upload_question(
                run.owner, run.task_ref, expected_revision=run.revision, now=self._clock(), outcome=outcome,
            )
            if outcome != "ready":
                return run
        seconds = max(0.0, (run.round.deadline_at - self._clock()).total_seconds())
        with bind_execution_budget(ExecutionBudget(monotonic() + seconds)):
            return await self._runner.run(run)

    def _observe_worker(self, key: tuple[str, int], trace_id: str | None, worker: asyncio.Task[TaskRun]) -> None:
        """取走后台异常并沿用原请求 Trace；诊断不含输入、资料正文或原始模型响应。"""
        if self._workers.get(key) is worker:
            del self._workers[key]
        if worker.cancelled():
            return
        error = worker.exception()
        if error is not None and not isinstance(error, TaskConflict):
            emit_internal_failure(error, trace_id=trace_id if trace_id is not None else create_trace_id(),
                                  operation_id="task.execution",
                                  context={"failure_stage": "unhandled", "agent_task_ref": key[0]})

    async def wait(
        self, owner: TaskOwner, task_ref: str, *, timeout_seconds: float = TASK_POLICY.foreground_wait_seconds,
    ) -> TaskRun:
        """供进程内调用方有界等待并核权回读；HTTP 受理不调用此方法。

        核权耗时计入窗口，到期可能返回仍在运行的任务。取消等待不取消后台执行；
        后台取消或等待结束后均回读持久状态，不能把本方法返回视为任务完成。
        """
        if not 0 < timeout_seconds <= TASK_POLICY.foreground_limit_seconds:
            raise ValueError(f"前台任务等待必须在 {TASK_POLICY.foreground_limit_seconds} 秒以内")
        wait_deadline = monotonic() + timeout_seconds
        run = await self.get(owner, task_ref)
        self._schedule(run)
        worker = self._workers.get((task_ref, run.round.number))
        if worker is not None:
            remaining = max(0.0, wait_deadline - monotonic())
            done, _ = await asyncio.wait((worker,), timeout=remaining)
            if worker in done and not worker.cancelled():
                with suppress(TaskConflict):
                    worker.result()
        return await self.get(owner, task_ref)

    async def _inspect_read_guard(
        self, owner: TaskOwner, task_ref: str, *, through_round: int | None = None,
    ) -> TaskReadGuard:
        """在一个短事务内取得后续授权所需的元数据与来源快照。"""
        run, bindings = await self._store.inspect_sources(owner, task_ref, through_round=through_round)
        return TaskReadGuard.capture(run, bindings, through_round=through_round)

    async def _authorized_read_guard(
        self, owner: TaskOwner, task_ref: str, *, through_round: int | None = None,
    ) -> TaskReadGuard:
        """在事务外实时授权同一原子取得的元数据和来源快照。"""
        guard = await self._inspect_read_guard(owner, task_ref, through_round=through_round)
        run, bindings = guard.inspected, guard.source_bindings
        if run.state is TaskState.REVOKED:
            raise TaskAuthorizationDenied("task_revoked")
        await self._authorization.authorize(run, source_bindings=bindings)
        return guard

    async def _read_authorized[ResultT](
        self, owner: TaskOwner, task_ref: str, read: Callable[[TaskReadGuard], Awaitable[ResultT]],
        *, through_round: int | None = None,
    ) -> ResultT:
        """每次重取快照并核权，最多三次；仅授权后读取的版本冲突触发重试。"""
        for attempt in range(3):
            guard = await self._authorized_read_guard(owner, task_ref, through_round=through_round)
            try:
                return await read(guard)
            except TaskConflict:
                if attempt == 2:
                    raise
        raise AssertionError("任务读取重试边界不可达")

    async def get(self, owner: TaskOwner, task_ref: str) -> TaskRun:
        """每次重新授权；只在来源和轮次边界变化时重核，普通进度不阻塞读取。"""
        return await self._read_authorized(owner, task_ref, self._store.read_authorized)

    async def history_rounds(self, owner: TaskOwner, task_ref: str, *,
                             before_round: int | None = None) -> TaskHistoryPage:
        """账户元数据读取不授予正文权限；游标始终限制在同一任务目录。"""
        if before_round is not None and before_round < 1:
            raise ValueError("task_round_cursor_invalid")
        return await self._store.history_rounds(owner, task_ref, before_round=before_round)

    async def history_events(
        self, owner: TaskOwner, task_ref: str, round_number: int, *,
        before_sequence: int | None = None, after_sequence: int | None = None,
    ) -> TaskHistoryEvents:
        """安全过程独立于授权正文，分页参数不能扩大任务或轮次范围。"""
        if (round_number < 1 or (before_sequence is not None and before_sequence < 1)
                or (after_sequence is not None and (after_sequence < 0 or before_sequence is not None))):
            raise ValueError("task_event_cursor_invalid")
        return await self._store.history_events(owner, task_ref, round_number,
                                                before_sequence=before_sequence, after_sequence=after_sequence)

    async def progress(
        self, owner: TaskOwner, task_ref: str, *, include_events: bool = True,
    ) -> tuple[TaskProgressSnapshot, tuple[TaskProgressEvent, ...]]:
        """只读本人安全状态；进展不消费知识正文，也不授予后续正文读取权。

        参数:
            owner（TaskOwner）表示当前认证入口确认的稳定归属。
            task_ref（str）表示需要读取的唯一任务。
            include_events（bool）表示是否读取当前轮事件列表；为 False 时只附带最新安全事件。
        返回:
            tuple[TaskProgressSnapshot, tuple[TaskProgressEvent, ...]]: 同一存储快照的窄元数据与按需读取的事件。
        """
        return await self._store.inspect_progress(owner, task_ref, include_events=include_events)

    async def read_result_sources(
        self, owner: TaskOwner, task_ref: str, round_number: int | None = None,
    ) -> tuple[PublishedRound, dict[str, tuple[TaskSourceBinding, ...]]]:
        """答案、补答记录和来源共用一次授权读取；原轮或来源变化时整体重读。"""
        for attempt in range(3):
            guard = await self._authorized_read_guard(owner, task_ref, through_round=round_number)
            try:
                if round_number is None:
                    current, snapshot, response = await self._store.read_authorized(guard), None, None
                else:
                    current, snapshot, response = await self._store.read_round_authorized(guard, round_number)
                answer = (snapshot or current).result
                refs = tuple(ref for card in answer.cards if card.get("source_tool") is None
                             and isinstance((ref := card.get("result_ref")), str)) if answer else ()
                if refs and answer is not None:
                    metadata = await self._store.result_card_metadata_authorized(guard, refs)
                    cards = []
                    for card in answer.cards:
                        ref = card.get("result_ref")
                        facts = metadata.get(ref) if isinstance(ref, str) else None
                        if facts:
                            tool = str(facts["source_tool"])
                            title = facts["title"] or self._source_titles.get(tool) or tool.rsplit(".", 1)[-1]
                            card = {**card, **facts, "title": title}
                        cards.append(card)
                    answer = replace(answer, cards=tuple(cards))
                    if snapshot is None:
                        current = current.model_copy(update={"result": answer})
                    else:
                        snapshot = snapshot.model_copy(update={"result": answer})
                steps = tuple(dict.fromkeys(
                    item.citation_id.rsplit(":", 1)[0] for item in answer.citations
                    if ":" in item.citation_id
                )) if answer else ()
                bindings = await self._store.citation_bindings_authorized(guard, steps)
                read = await self._published_round(guard, current, snapshot, response)
            except TaskConflict:
                if attempt == 2:
                    raise
                continue
            return read, bindings
        raise AssertionError("任务来源读取重试边界不可达")

    async def list(self, owner: TaskOwner, limit: int = 50, *,
                   conversation_id: str | None = None, before_task_ref: str | None = None,
                   active_only: bool = False) -> tuple[TaskRun, ...]:
        """任务目录按创建时刻稳定分页；模型历史与后台取消各自读取语义专用候选。"""
        if not 1 <= limit <= 101:
            raise ValueError("任务列表内部页大小必须在 1 到 101")
        return await self._store.list(owner, limit, conversation_id=conversation_id,
                                      before_task_ref=before_task_ref, active_only=active_only)

    async def recent_standalone_inputs(self, owner: TaskOwner, conversation_id: str) -> tuple[TaskAttachmentInput, ...]:
        """未完成的独立提交也占用短窗，其附件可由同会话的新任务按需回看。"""
        return await self._store.recent_standalone_inputs(owner, conversation_id, limit=TASK_POLICY.history_messages)

    async def history_candidates(
        self, owner: TaskOwner, conversation_id: str, *, excluded_rounds: tuple[tuple[str, int], ...] = (),
    ) -> tuple[TaskRun, ...]:
        """按当前轮内容更新时间选择有限历史候选，仅返回元数据。

        消息已代表的轮次不消耗候选名额；暂停和结束记录也可进入历史，当前范围与权限仍逐项复核。
        候选上限与上下文容量一致，权限拒绝后保守缩短历史，不通过无界追溯填满窗口。
        """
        return await self._store.history_candidates(
            owner, conversation_id, limit=TASK_POLICY.history_messages, excluded_rounds=excluded_rounds,
        )

    async def history_entry(
        self, owner: TaskOwner, task_ref: str, *, scope: KnowledgeScopeV1 | None,
        space_ref: str | None, source_refs: tuple[str, ...], round_number: int,
        attachment_refs: frozenset[str] | None = None, receiver: AgentPolicy | None = None,
    ) -> TaskHistoryEntry | None:
        """先核选件与当前权限，再在边界稳定的短读事务中读取指定历史轮。"""
        for attempt in range(3):
            guard = await self._inspect_read_guard(owner, task_ref, through_round=round_number)
            run, observed = guard.inspected, guard.source_bindings
            if run.state is TaskState.REVOKED:
                return None
            inherited = run.inherited_bindings
            bindings = (*observed, *inherited)
            if not task_history_within_selection(bindings, scope=scope, space_ref=space_ref,
                                                 source_refs=source_refs, attachment_refs=attachment_refs):
                return None
            # 外部权限查询不能占用 PostgreSQL 事务或复用历史允许结论。
            await self._authorization.authorize(run, source_bindings=bindings)
            if receiver is not None:
                for binding in bindings:
                    if not isinstance(binding, PluginResultSourceBinding):
                        continue
                    conversation_id = run.conversation_id
                    if not isinstance(conversation_id, str):
                        return None
                    location = await self._store.find_tool_result(owner, conversation_id, binding.result_ref)
                    contribution = original_result_contribution(location, binding=binding)
                    service_id = contribution.plugin_id if contribution.selection_required else None
                    if not receiver.allows_tool(contribution.spec.tool_ref, service_id):
                        return None
            try:
                current = await self._store.round_snapshot_authorized(guard, round_number)
                await self._document_origins(guard, current.result.outputs if current.result else ())
            except TaskConflict:
                if attempt == 2:
                    raise
                continue
            text = current.question
            if current.question is not None and current.question_options:
                text = json.dumps({"question": current.question,
                    "options": [{"option_id": option.option_id, "label": option.label,
                                 "description": option.description} for option in current.question_options]},
                    ensure_ascii=False)
            # 只保留受阻状态。不可用不完整结果为新轮提供事实或历史文档身份。
            published = current.result if current.result and not current.result.partial_reason else None
            if published is not None:
                if current.question is None:
                    text = published.text
                else:
                    try:
                        report = stage_report_text(published, current.question, current.question_options)
                        text = f"{report}\n\n{text}"
                    except ValueError:
                        return None
            if current.state is TaskState.CANCELLED and text is not None:
                ended = "先前任务已被后续问题取代。" if current.reason == "task_superseded" else "先前任务已结束。"
                text = f"{ended}以下保留原阶段报告和未回答的追问，不再等待补答。\n\n{text}"
            documents = tuple(
                DocumentReference(kind="document_reference", output_ref=item.output_ref, title=item.title,
                                  source=OutputAddress(task_ref=task_ref, round_number=round_number,
                                                       output_ref=item.output_ref))
                if isinstance(item, DocumentOutput) else item
                for item in (published.outputs if published else ())
                if isinstance(item, (DocumentOutput, DocumentReference)))
            state_only = text is None
            if text is None:
                text = "先前任务的宿主状态记录：" + json.dumps({
                    "task_ref": task_ref, "round_number": round_number, "state": current.state.value,
                    "reason": public_task_reason(current.reason),
                }, ensure_ascii=False)
            return TaskHistoryEntry(
                text=text, source_bindings=bindings, updated_at=current.updated_at, documents=documents,
                state_only=state_only,
            )
        raise AssertionError("任务历史读取重试边界不可达")

    async def probe_answer_stream(self, owner: TaskOwner, task_ref: str, round_number: int,
                                  cursor: str | None) -> AnswerStreamHead:
        """核对归属、会话可见性、轮次及游标；返回流头，不读取正文或来源绑定。"""
        return await self._store.probe_answer_stream(owner, task_ref, round_number, cursor)

    async def read_answer_stream(self, owner: TaskOwner, task_ref: str, round_number: int,
                                 cursor: str | None) -> AnswerStreamPage:
        """每次读取重新核权；来源或轮次发生竞争时重读，授权等待位于数据库事务之外。"""
        return await self._read_authorized(
            owner, task_ref, lambda guard: self._store.read_answer_stream(guard, round_number, cursor),
            through_round=round_number,
        )

    async def _document_origins(self, requester: TaskReadGuard, outputs: tuple[TaskOutput, ...]) -> DocumentOrigins:
        """原件先去重核权，再短读正文并复核请求任务；外部等待不保留已通过的存储边界。"""
        references = tuple(item for item in outputs if isinstance(item, DocumentReference))
        guards: dict[tuple[str, int], TaskReadGuard] = {}
        conversation = requester.inspected.conversation_id
        for item in references:
            source = item.source
            key = source.task_ref, source.round_number
            if key not in guards:
                guard = await self._authorized_read_guard(
                    requester.inspected.owner, source.task_ref, through_round=source.round_number)
                if not isinstance(conversation, str) or guard.inspected.conversation_id != conversation:
                    raise TaskNotFound("document_source_missing")
                guards[key] = guard
        rounds = {key: await self._store.round_snapshot_authorized(guard, key[1]) for key, guard in guards.items()}
        origins: DocumentOrigins = {}
        for item in references:
            source = item.source
            snapshot = rounds[source.task_ref, source.round_number]
            document = _published_output(snapshot, source.output_ref)
            if not isinstance(document, DocumentOutput) or document.title != item.title:
                raise TaskNotFound("document_source_missing")
            origins[item.output_ref] = (snapshot, document)
        if guards:
            await self._store.round_metadata_authorized(
                requester, requester.through_round or requester.inspected.round.number)
        return origins

    async def _published_round(
        self, guard: TaskReadGuard, current: TaskRun, snapshot: TaskRoundSnapshot | None,
        response: TaskQuestionResponse | None,
    ) -> PublishedRound:
        snapshot = snapshot or TaskRoundSnapshot.from_run(current)
        documents = await self._document_origins(guard, snapshot.result.outputs if snapshot.result else ())
        return PublishedRound(current, snapshot, response, documents)

    async def read_round(
        self, owner: TaskOwner, task_ref: str, round_number: int | None = None,
    ) -> PublishedRound:
        """读取当前或指定轮的公开结果，并核验其中每个引用的原始文档。"""
        async def read(guard: TaskReadGuard) -> PublishedRound:
            if round_number is None:
                return await self._published_round(guard, await self._store.read_authorized(guard), None, None)
            return await self._published_round(guard, *await self._store.read_round_authorized(guard, round_number))

        return await self._read_authorized(owner, task_ref, read, through_round=round_number)

    async def read_output(
        self, owner: TaskOwner, address: OutputAddress,
    ) -> tuple[TaskRoundSnapshot, TaskRoundSnapshot, MessageOutput | DocumentOutput]:
        """文件只要求所选输出及其原文档可读，其他输出不作为文件的授权依赖。"""
        async def read(
            guard: TaskReadGuard,
        ) -> tuple[TaskRoundSnapshot, TaskRoundSnapshot, MessageOutput | DocumentOutput]:
            _, snapshot, _ = await self._store.read_round_authorized(guard, address.round_number)
            output = _published_output(snapshot, address.output_ref)
            if "web_selection_v1" in guard.inspected.metadata:
                # 读取历史轮的下载也只认可该轮及此前、同一任务的已授权根步骤。
                steps = await self._store.steps_authorized(guard)
                observations = tuple(read_task_observation(step.result_json) for step in steps
                    if step.task_ref == address.task_ref and step.parent_step_ref is None and step.kind == "tool"
                    and step.state == "completed" and step.result_json is not None
                    and guard.inspected.attachments.reset_round <= step.round_number <= address.round_number)
                try:
                    await verify_stored_web_outcome(self._store, guard.inspected, snapshot.result, observations,
                                                    question=snapshot.question is not None)
                except ValueError as error:
                    raise TaskConflict("output_unpublished") from error
            if isinstance(output, DocumentReference):
                origins = await self._document_origins(guard, (output,))
                origin, document = origins[output.output_ref]
                return snapshot, origin, document
            return snapshot, snapshot, output

        return await self._read_authorized(owner, address.task_ref, read, through_round=address.round_number)

    async def authorize_round(self, owner: TaskOwner, task_ref: str, round_number: int) -> TaskRun:
        """实时核权并验证原轮次；消息投影只取得安全元数据，不加载其未使用的任务正文。"""
        return await self._read_authorized(
            owner, task_ref, lambda guard: self._store.round_metadata_authorized(guard, round_number),
            through_round=round_number,
        )

    async def message_round(
        self, owner: TaskOwner, conversation_id: str, user_message_id: str, request_digest: str,
        idempotency_key_ref: str,
    ) -> tuple[str, int] | None:
        """核验原受理绑定的身份与会话；恢复回执只需要任务和轮次。"""
        binding = await self._store.message_binding(
            owner, conversation_id, user_message_id, request_digest, idempotency_key_ref)
        if binding is None:
            return None
        current = await self.authorize_round(owner, *binding)
        if current.conversation_id != conversation_id:
            raise TaskConflict("task_origin_conversation_mismatch")
        return binding

    async def events(self, owner: TaskOwner, task_ref: str) -> tuple[TaskStep, ...]:
        """返回已授权窗口中的步骤；外层协议负责只投影公开进展字段。"""
        return await self._read_authorized(owner, task_ref, self._store.steps_authorized)

    async def read_tool_result(
        self, owner: TaskOwner, conversation_id: str, result_ref: str,
        authorize_operation: Callable[[TaskRun, ToolResultLocation], str],
    ) -> tuple[ToolResultLocation, TaskObservation]:
        """先核原会话、当前身份和原轮操作范围，再读取唯一已采用步骤的完整结果。"""
        location = await self._store.find_tool_result(owner, conversation_id, result_ref)

        async def read(guard: TaskReadGuard) -> tuple[ToolResultLocation, TaskObservation]:
            """权限回调只接收安全元数据；正文读取仍受同一 guard 的事务复核保护。"""
            if guard.inspected.conversation_id != conversation_id:
                raise TaskNotFound("tool_result_not_found")
            contract_ref = authorize_operation(guard.inspected, location)
            step = await self._store.tool_result_authorized(guard, location.step_ref)
            if step.result_json is None:
                raise TaskNotFound("tool_result_not_found")
            observation = read_task_observation(step.result_json)
            payload = observation.result_payload
            if (payload is None or payload.result_ref != result_ref or payload.contract_ref != contract_ref
                    or payload.operation_id != location.operation_id or observation.tool_ref != location.tool_ref):
                raise TaskNotFound("tool_result_not_found")
            return location, observation

        return await self._read_authorized(owner, location.task_ref, read, through_round=location.round.number)

    async def cancel(self, owner: TaskOwner, task_ref: str, *, expected_revision: int) -> TaskRun:
        """先提交取消再中断本机 worker，防止迟到结果覆盖用户动作。"""
        run = await self._store.control(owner, task_ref, expected_revision=expected_revision,
                                        action="cancel", now=self._clock())
        self._cancel_workers(task_ref)
        return run

    async def conversation_deleted(self, owner: TaskOwner, conversation_id: str) -> None:
        """会话仓储已在删除事务取消未完任务；此处只终止本机 worker，不补偿数据库原子性。"""
        for run in await self._store.conversation_candidates(owner, conversation_id):
            if run.state is TaskState.CANCELLED and run.reason == "conversation_deleted":
                self._cancel_workers(run.task_ref)

    async def revoke(self, owner: TaskOwner, task_ref: str, *, expected_revision: int) -> TaskRun:
        """撤权允许抹除已完成结果；实际来源范围由调用方授权入口确定。"""
        run = await self._store.control(owner, task_ref, expected_revision=expected_revision,
                                        action="revoke", now=self._clock())
        self._cancel_workers(task_ref)
        return run

    async def continue_task(self, owner: TaskOwner, task_ref: str, *, expected_revision: int,
                            round_number: int, request_key: str,
                            confirm_checked: bool = False,
                            web_local_only: tuple[str, int] | None = None) -> TaskContinuationReceipt:
        """重试按原任务、轮次与请求键受理，回放先于版本判断并返回固定新轮。"""
        current = await self.get(owner, task_ref)
        identity = {"task_ref": task_ref, "round_number": round_number, "expected_revision": expected_revision,
                    "action": "continue_task"}
        # 既有普通重试回执保留原摘要。核实后的决定不能与未核实的请求共享同一键。
        if confirm_checked:
            identity["confirm_checked"] = True
        if web_local_only is not None:
            if confirm_checked:
                raise TaskConflict("web_local_only_invalid")
            identity["grant_ref"], identity["expected_web_revision"] = web_local_only
        digest = sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        original = await self._store.input_receipt(owner, task_ref, request_key)
        if original is not None:
            if not isinstance(original, TaskContinuationReceipt) or original.input_digest != digest:
                raise TaskConflict("task_request_conflict")
            self._schedule(current)
            return original
        if current.metadata.get("collaboration") is not None:
            # 协作重算必须同时检查下游、外呼状态、缺项和尝试上限，不能以独立任务入口绕过。
            raise TaskConflict("collaboration_action_invalid")
        now = self._clock()
        new_round = None
        if (current.revision == expected_revision and current.round.number == round_number
                and current.state is TaskState.WAITING_INPUT
                and current.reason != "user_input" and current.question is None):
            if current.reason == "tool_result_unknown" and not confirm_checked:
                raise TaskConflict("task_external_check_required")
            new_round = await self._new_round(round_number + 1, now, current.metadata,
                                              original_catalog=current.round.tool_catalog_json)
            if self._round_admission is not None:
                new_round = await self._round_admission.prepare_round(current.model_copy(update={"round": new_round}))
        # 原键回执与过期判断由同一任务锁裁决；未持锁的快照不能证明请求从未受理。
        receipt = TaskContinuationReceipt(task_ref=task_ref, request_key=request_key, input_digest=digest,
            previous_round_number=round_number, accepted_round_number=round_number + 1,
            accepted_revision=expected_revision + 1)
        run = await self._store.control(owner, task_ref, expected_revision=expected_revision, action="continue",
                                        now=now, new_round=new_round, continuation_receipt=receipt,
                                        web_local_only=web_local_only)
        self._schedule(run)
        return receipt

    async def answer_input(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int | None, answer: str,
        request_key: str, round_number: int, question_step_ref: str | None, request_digest: str | None = None,
        attachment_refs: tuple[str, ...] = (),
        message: TaskMessageCommit | None = None, selected_option_id: str | None = None,
    ) -> TaskInputReceipt:
        """重放优先于版本检查和身份受理；首次补答与原问题、消息及新轮一起提交。"""
        if (selected_option_id is None and not answer.strip()) or len(answer) > 16000:
            raise ValueError("任务补答必须为非空有界文本")
        current = await self.get(owner, task_ref)
        if message is not None and message.conversation_id != current.conversation_id:
            raise TaskConflict("task_origin_conversation_mismatch")
        payload: dict[str, JsonValue] = {
                   "kind": "answer_task" if question_step_ref else "amend_task", "task_ref": task_ref,
                   "answer": answer, "round_number": round_number,
                   "question_step_ref": question_step_ref, "expected_revision": expected_revision,
                   "conversation_id": current.conversation_id, "request_digest": request_digest}
        if attachment_refs:
            payload["attachment_refs"] = list(attachment_refs)
        if selected_option_id is not None:
            payload["selected_option_id"] = selected_option_id
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = sha256(serialized.encode()).hexdigest()
        original = await self._store.input_receipt(owner, task_ref, request_key)
        if original is not None:
            if not isinstance(original, TaskInputReceipt) or original.input_digest != digest:
                raise TaskConflict("task_request_conflict")
            self._schedule(current)
            return original
        require_input_target(current, round_number=round_number, revision=expected_revision,
                             question_step_ref=question_step_ref)
        try:
            rendered_answer = question_answer_text(current.question_options, selected_option_id, answer)
        except ValueError as error:
            raise TaskConflict("task_answer_option_invalid") from error
        now = self._clock()
        metadata = input_materials(current.metadata, attachment_refs, run=current,
                                   selected=selected_option_id, answer=rendered_answer, now=now)
        current.model_copy(update={"metadata": metadata}).require_model_capabilities()
        new_round = await self._new_round(round_number + 1, now, metadata,
                                          original_catalog=current.round.tool_catalog_json,
                                          added_attachments=bool(attachment_refs))
        if self._round_admission is not None:
            new_round = await self._round_admission.prepare_round(
                current.model_copy(update={"round": new_round, "metadata": metadata}))
        receipt = await self._store.answer_input(
            owner, task_ref, request_key=request_key, input_digest=digest, expected_revision=expected_revision,
            round_number=round_number, question_step_ref=question_step_ref, answer=rendered_answer, now=now,
            new_round=new_round, attachment_refs=attachment_refs,
            message=None if message is None else message.model_copy(update={"text": rendered_answer}),
            selected_option_id=selected_option_id)
        self._schedule(await self._store.inspect(owner, task_ref))
        return receipt

    async def aclose(self) -> None:
        """停止本机资源；不把服务关闭解释为用户取消，不续期任何持久预算。"""
        self._closed = True
        if self._recovery is not None:
            self._recovery.cancel()
        workers = tuple(self._workers.values())
        for worker in workers:
            if not worker.done():
                worker.cancel()
        pending = (*workers, *((self._recovery,) if self._recovery is not None else ()))
        await asyncio.gather(*pending, return_exceptions=True)
