"""原生模型轮次、完整工具批次和独立子任务调度。所有持久改变经过注入 journal。"""

from __future__ import annotations

import asyncio
import json
from asyncio import wait_for
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, replace
from functools import partial
from time import monotonic, time
from uuid import uuid4

from agent_runtime.context import project_model_request, read_context_page
from agent_runtime.delegation import parse_delegation_arguments
from agent_runtime.errors import (
    ModelInputTooLarge,
    ModelNotDispatched,
    ModelRequestChanged,
    ModelResponseEmpty,
    ModelResponseInvalid,
    ModelUnavailable,
    RuntimeBudgetExhausted,
    RuntimeExecutionInterrupted,
    RuntimeJobClosed,
)
from agent_runtime.execution_budget import (
    ExecutionBudget,
    ExecutionBudgetExhausted,
    bind_execution_budget,
    remaining_execution_seconds,
)
from agent_runtime.execution_ports import RuntimeAuthorizationPort, RuntimeJournalPort, RuntimeToolsPort
from agent_runtime.model_output import bind_model_content
from agent_runtime.native_model import (
    MessageRole,
    ModelMessage,
    StructuredModelRequest,
    ToolCall,
    model_message_groups,
    native_request_fields,
    read_json_object,
)
from agent_runtime.ports import ModelPort
from agent_runtime.state import (
    CallRecord,
    JobStatus,
    RuntimeEvent,
    RuntimeJob,
    RuntimeSnapshot,
    ToolResult,
)
from agent_runtime.tool_catalog import ToolArgumentIssue, ToolBinding, ToolSpec
from agent_runtime.tool_dispatcher import ToolDispatcher, plan_calls
from agent_runtime.tool_specs import _CONTEXT, _DELEGATE, _READ, _WAIT
from agent_runtime.transitions import (
    CallCounter,
    add_child,
    adopt_turn,
    answer_candidate,
    apply_answer,
    record_truncation,
    replace_call,
    update_job,
)

_STRUCTURED_CORRECTION = ModelMessage(role=MessageRole.SYSTEM,
    content_text="上一份回复的可见内容为空。请依据已有材料，仅返回符合本轮要求的完整 JSON 对象。")
_RESPONSE_CORRECTION = ModelMessage(role=MessageRole.SYSTEM,
    content_text="上一份回复未形成有效输出。请沿用当前声明、依据和输出格式，完成本次正文或修订要求。")


def _json(value: object) -> str:
    """私有日志使用确定 JSON 编码，拒绝非有限数。"""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _failure_reason(error: Exception) -> str:
    """模型事件与子任务终态使用同一失败原因。"""
    if isinstance(error, ModelInputTooLarge):
        return "model_input_too_large"
    if isinstance(error, ModelNotDispatched):
        return "model_not_dispatched"
    if isinstance(error, ModelUnavailable):
        return "model_result_unknown"
    return "execution_failed"


class RuntimeEngine:
    """调度根任务及独立子任务并维护共享快照。应用租约由注入的 journal 所有者核验。"""

    def __init__(
        self,
        snapshot: RuntimeSnapshot,
        *,
        model: ModelPort,
        journal: RuntimeJournalPort,
        tools: RuntimeToolsPort,
        authorization: RuntimeAuthorizationPort,
        clock: Callable[[], float] = time,
        prepared_without_text: Callable[[RuntimeJob], bool] | None = None,
        tools_enabled: bool = True,
    ) -> None:
        """注入中立端口。恢复复用原快照和预算，截断工具批次不得重新派发。"""
        for job in snapshot.jobs:
            if job.status is JobStatus.RUNNING and job.calls:
                if job.incomplete_output:
                    raise ModelUnavailable("model_result_unknown")
                pending = frozenset(item.call.call_ref for item in job.calls if item.result is None)
                model_message_groups(job.messages, pending_refs=pending)
        self.snapshot = snapshot
        self._tools_enabled = tools_enabled
        self.model, self.journal, self.tools = model, journal, tools
        self.authorization, self.clock = authorization, clock
        self._prepared_without_text = prepared_without_text
        self._lock = asyncio.Lock()
        self._saving_root = False
        self._owner: asyncio.Task[object] | None = None
        self._initial_cancels = 0
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._interrupted: RuntimeExecutionInterrupted | asyncio.CancelledError | None = None
        catalog, bindings = tools.catalog, tools.bindings
        self._dispatcher = ToolDispatcher(catalog, (
            ToolBinding(_DELEGATE.tool_ref, self._delegate),
            ToolBinding(_READ.tool_ref, self._read_child),
            ToolBinding(_WAIT.tool_ref, self._read_child),
            ToolBinding(_CONTEXT.tool_ref, self._read_context),
            *bindings,
        ), select=self._select_tool, invalid_arguments=self._invalid_arguments,
           unavailable_call=tools.unavailable_call,
           catalog_unavailable=tools.catalog_unavailable)
        self._host_specs = {binding.tool_ref: catalog.get(binding.tool_ref) for binding in bindings}

    def _remaining(self) -> float:
        """队列、模型、工具和子任务共用原截止，并传播已触发的根级中断。"""
        if self._interrupted is not None:
            raise self._interrupted
        root = self._workers.get(self.snapshot.root_ref)
        if (root is not None and (root.cancelling() or root.done())) or self._cancelled():
            raise asyncio.CancelledError
        remaining = self.snapshot.deadline_unix - self.clock()
        if remaining <= 0:
            raise RuntimeBudgetExhausted("deadline_exhausted")
        try:
            return remaining_execution_seconds(remaining)
        except ExecutionBudgetExhausted:
            raise RuntimeBudgetExhausted("deadline_exhausted") from None

    def _cancelled(self) -> bool:
        """外层运行者收到的取消请求不受模型或工具内部 uncancel 的影响。"""
        return self._owner is not None and self._owner.cancelling() > self._initial_cancels

    async def _authorize(self, job: RuntimeJob) -> None:
        """在异步核权前后都拒绝已关闭的任务。"""
        self._check_dispatch(job)
        await self.authorization.check(job)
        self._check_dispatch(job)

    def _check_dispatch(self, job: RuntimeJob) -> None:
        """异步准入结束后，按最新任务状态决定是否可发出请求。"""
        self._remaining()
        if self.snapshot.job(job.job_ref).status is not JobStatus.RUNNING:
            raise RuntimeJobClosed("runtime_job_closed")

    async def _receive_content(self, job: RuntimeJob, publish: bool, text: str) -> None:
        """每次分片都检查中断，结构化响应只交给完整校验，禁止将内部字段发布为正文。"""
        self._check_dispatch(job)
        if publish:
            await self.tools.receive_content(job, text)

    def _interrupt(self, error: RuntimeExecutionInterrupted | asyncio.CancelledError) -> None:
        """只保留首次中断，并唤醒可能仍在等待外部响应的根任务。"""
        if self._interrupted is None:
            self._interrupted = error
            root = self._workers.get(self.snapshot.root_ref)
            if root is not None and root is not asyncio.current_task() and not self._saving_root:
                root.cancel()

    async def _change(self, operation: Callable[[RuntimeSnapshot], RuntimeSnapshot], event: RuntimeEvent) -> None:
        """并行子任务也按最新根快照合并，先持久采用再发布内存变化。"""
        async with self._lock:
            self._remaining()
            if self.snapshot.job(self.snapshot.root_ref).status is not JobStatus.RUNNING:
                raise RuntimeJobClosed("runtime_root_closed")
            proposed = operation(self.snapshot)
            # 子任务失权时，允许正在提交的根日志返回权威版本，随后立即抛出首次中断。
            self._saving_root = asyncio.current_task() is self._workers.get(self.snapshot.root_ref)
            try:
                await self.journal.save(proposed, event)
            except (RuntimeExecutionInterrupted, asyncio.CancelledError) as error:
                self._interrupt(error)
                raise
            except Exception as error:
                # 存储可能已经提交。确认前不能再从旧快照推导任何新写入。
                failure = RuntimeExecutionInterrupted("journal_commit_unknown")
                self._interrupt(failure)
                raise failure from error
            finally:
                self._saving_root = False
            self.snapshot = proposed
            if self._interrupted is not None:
                raise self._interrupted
        current_worker = asyncio.current_task()
        for reference, worker in tuple(self._workers.items()):
            if (
                self.snapshot.job(reference).status is not JobStatus.RUNNING
                and worker is not current_worker
                and not worker.done()
            ):
                worker.cancel()

    async def _job_change(
        self,
        reference: str,
        operation: Callable[[RuntimeJob], RuntimeJob],
        event: RuntimeEvent,
        *,
        counter: CallCounter | None = None,
    ) -> None:
        """根任务预算与当前任务状态一起保存，不允许子任务自己补发预算。"""

        operation_on_tree = partial(update_job, reference=reference, operation=operation, counter=counter)
        await self._change(operation_on_tree, event)

    async def run(self) -> RuntimeSnapshot:
        """单个实例同一时间只接受一次运行。清理完成前不交出执行权。"""
        if self._owner is not None:
            raise RuntimeError("runtime_already_running")
        root = self.snapshot.job(self.snapshot.root_ref)
        if root.status is not JobStatus.RUNNING:
            return self.snapshot
        owner = asyncio.current_task()
        if owner is None:
            raise RuntimeError("runtime_task_required")
        self._owner = owner
        self._initial_cancels = owner.cancelling()
        try:
            remaining = self._remaining()
            budget = ExecutionBudget(monotonic() + remaining)
            timeout = asyncio.timeout(remaining)
            try:
                async with timeout:
                    # 独立根任务可由子任务唤醒，取消不会泄漏到调用方的其他协程。
                    with bind_execution_budget(budget):
                        await self._start_worker(root.job_ref)
                    if self._cancelled():
                        raise asyncio.CancelledError
            except (Exception, asyncio.CancelledError) as error:
                # 适配器可能把取消转换为传输错误，首次中断仍是本轮停止的原因。
                if (isinstance(self._interrupted, RuntimeExecutionInterrupted)
                        and self._interrupted is not error):
                    raise self._interrupted from None
                if timeout.expired():
                    raise RuntimeBudgetExhausted("deadline_exhausted") from None
                if isinstance(self._interrupted, asyncio.CancelledError) and self._interrupted is not error:
                    raise self._interrupted from None
                if self._cancelled() and not isinstance(error, asyncio.CancelledError):
                    raise asyncio.CancelledError from error
                raise
            return self.snapshot
        finally:
            workers = tuple(self._workers.values())
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            try:
                await asyncio.gather(*workers, return_exceptions=True)
            finally:
                self._workers.clear()
                self._owner = None

    def _start_worker(self, reference: str) -> asyncio.Task[None]:
        """创建失败时关闭未交付的协程。全部成员由 run 负责回收。"""
        self._check_dispatch(self.snapshot.job(reference))
        operation = self._work(reference)
        try:
            worker = asyncio.create_task(operation, name="agent-" + reference)
        except BaseException:
            operation.close()
            raise
        self._workers[reference] = worker
        return worker

    async def _work(self, reference: str) -> None:
        """预算耗尽关闭当前任务，执行权或持久化异常中断整棵树。"""
        try:
            await self._loop(reference)
            return
        except RuntimeJobClosed:
            return
        except RuntimeExecutionInterrupted as error:
            if self.snapshot.job(self.snapshot.root_ref).status is JobStatus.RUNNING:
                self._interrupt(error)
            raise
        except RuntimeBudgetExhausted as error:
            status, reason = JobStatus.BLOCKED, str(error)
        except Exception as error:
            if reference == self.snapshot.root_ref:
                raise
            status, reason = JobStatus.FAILED, _failure_reason(error)
        await self._job_change(
            reference, partial(replace, status=status, reason=reason),
            RuntimeEvent("job_" + status.value, reference),
        )

    async def _loop(self, reference: str) -> None:
        """父任务通过恢复检查后才启动直属子任务。新委派由创建方直接调度。"""
        restoring = True
        while True:
            job = self.snapshot.job(reference)
            if job.status is not JobStatus.RUNNING:
                return
            await self._authorize(job)
            if job.model_inflight:
                if job.response_context_json is not None and not job.correcting_response:
                    # 未完成的无工具正文生成沿原预算重试。中断事件触发旧草稿撤回。
                    await self._job_change(
                        reference, lambda value: replace(value, model_inflight=False),
                        RuntimeEvent("model_interrupted", reference),
                    )
                    continue
                # 恢复端口只有确认未曾派发后才可清除此标记。结果未采用不等于未执行。
                await self._job_change(
                    reference,
                    lambda value: replace(value, status=JobStatus.BLOCKED, reason="model_result_unknown"),
                    RuntimeEvent("model_interrupted", reference),
                )
                return
            incomplete = next((record for record in job.calls if record.result is None), None)
            retry_safe = False
            if incomplete is not None and incomplete.retry_safe:
                spec = self._selected(job, incomplete)
                retry_safe = spec is not None and spec.retry_safe(
                    incomplete.call.arguments_json, operation_id=incomplete.operation_id,
                )
            if incomplete is not None and incomplete.attempts and not retry_safe:
                await self._job_change(
                    reference,
                    lambda value: replace(value, status=JobStatus.BLOCKED, reason="tool_result_unknown"),
                    RuntimeEvent("job_blocked", reference, incomplete.call.call_ref),
                )
                return
            if restoring:
                restoring = False
                for child in self.snapshot.jobs:
                    if child.parent_ref == reference and child.status is JobStatus.RUNNING:
                        self._start_worker(child.job_ref)
            if incomplete is not None:
                await self._call(reference, incomplete, retry_safe=retry_safe)
                continue
            if job.incomplete_output:
                await self._job_change(reference, record_truncation, RuntimeEvent("model_incomplete", reference))
                continue
            if (candidate := answer_candidate(job, self._prepared_without_text)) is not None:
                result = await self.tools.finalize(job, candidate)
                await self._authorize(job)
                event = "answer_feedback" if result.outcome is None else "job_finished"
                await self._job_change(
                    reference, partial(apply_answer, result=result),
                    RuntimeEvent(event, reference, payload_json=result.record_json),
                )
                continue
            await self._model_turn(job)

    async def _model_turn(self, job: RuntimeJob) -> None:
        """预检通过才登记额度。通过本轮协议检查后，完整响应才能成为下一批执行计划。"""
        reference = job.job_ref
        selected = self._definitions(job)
        context = self.tools.request_context(job, selected)
        correcting_object = job.correcting_response and job.response_context_json is None
        if job.correcting_response:
            correction = _STRUCTURED_CORRECTION if correcting_object else _RESPONSE_CORRECTION
            context = replace(context, messages=(*context.messages, correction))
        tools = tuple(spec.model_definition() for spec in selected)

        projection = project_model_request(job, tools, self.snapshot.limits.input_bytes, context=context)
        while True:
            request = projection.request
            if correcting_object and not isinstance(request, StructuredModelRequest):
                # 若完整依据和原对象约束无法同时保留，重试不能转为开放工具调用。
                raise ModelInputTooLarge("model_input_too_large")
            try:
                self.model.validate_request(request)
                break
            except ModelInputTooLarge as error:
                compacted = projection.compact(job, tools, context, error.capacity)
                if compacted is projection:
                    raise
                projection = compacted
        await self._job_change(
            reference,
            partial(replace, model_inflight=True, calls=(),
                folded_message_indices=projection.folded_message_indices,
                omitted_message_indices=projection.omitted_message_indices),
            RuntimeEvent("model_started", reference,
                         payload_json=_json(asdict(request, dict_factory=native_request_fields))),
            counter="model_calls",
        )
        await self._authorize(self.snapshot.job(reference))
        try:
            if selected != self._definitions(job):
                raise ModelRequestChanged("tool_selection_changed")
            publish = not isinstance(request, StructuredModelRequest)
            with bind_model_content(partial(self._receive_content, job, publish)):
                turn = await self.model.generate_turn(request)
            if turn.message.tool_calls and turn.finish_reason != "stop":
                raise ModelUnavailable("model_result_unknown")
            calls = plan_calls(job, request, turn.message.tool_calls, selected)
        except ModelResponseInvalid as error:
            empty_object = isinstance(request, StructuredModelRequest) and isinstance(error, ModelResponseEmpty)
            await self._reject_model_response(job, empty_object=empty_object)
            return
        except (ModelInputTooLarge, ModelNotDispatched, ModelUnavailable) as error:
            dispatched = isinstance(error, ModelUnavailable)
            capacity = error.capacity if isinstance(error, ModelInputTooLarge) else None
            recovery = projection.compact(job, tools, context, capacity)
            progressed = recovery is not projection
            await self._job_change(
                reference,
                partial(replace, model_inflight=dispatched,
                    folded_message_indices=recovery.folded_message_indices,
                    omitted_message_indices=recovery.omitted_message_indices),
                RuntimeEvent(
                    "model_failed",
                    reference,
                    payload_json=_json(
                        {
                            "dispatched": dispatched,
                            "reason": _failure_reason(error),
                            **({"input_capacity": asdict(capacity), "context_compacted": progressed}
                               if capacity is not None else {}),
                        }
                    ),
                ),
            )
            if progressed or isinstance(error, ModelRequestChanged):
                return
            raise
        await self._authorize(self.snapshot.job(reference))
        await self._job_change(
            reference,
            partial(adopt_turn, turn=turn, calls=calls),
            RuntimeEvent("model_completed", reference, payload_json=_json(asdict(turn))),
        )

    async def _reject_model_response(self, job: RuntimeJob, *, empty_object: bool) -> None:
        """无工具正文或已确认空白的结构化回复可在原轮重试一次，保留所有已执行回执。"""
        retry = (job.response_context_json is not None or empty_object) and not job.correcting_response
        closed_status = JobStatus.BLOCKED if job.parent_ref is None else JobStatus.FAILED
        await self._job_change(
            job.job_ref,
            partial(replace, model_inflight=False, correcting_response=retry,
                    status=JobStatus.RUNNING if retry else closed_status,
                    reason=None if retry else ModelResponseInvalid.reason),
            RuntimeEvent("model_failed", job.job_ref,
                         payload_json=_json({"dispatched": True, "reason": ModelResponseInvalid.reason})),
        )

    def _definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
        """选择可派发的工具规格，投影器按是否有折叠回执决定是否向模型列出历史回读工具。"""
        if not self._tools_enabled or job.response_context_json is not None:
            return ()
        selected: list[ToolSpec] = []
        for offered in self.tools.definitions(job):
            registered = self._host_specs.get(offered.tool_ref)
            if registered is None:
                continue
            scoped = registered.select(offered, child=job.parent_ref is not None)
            if scoped is not None:
                selected.append(scoped)
        if (
            job.depth < self.snapshot.limits.delegation_depth
            and self.snapshot.delegations < self.snapshot.limits.delegations
        ):
            selected.append(_DELEGATE)
        if any(child.parent_ref == job.job_ref for child in self.snapshot.jobs):
            selected.extend((_READ, _WAIT))
        return (*selected, _CONTEXT)

    async def _select_tool(self, job: RuntimeJob, record: CallRecord) -> ToolSpec | None:
        """异步核权返回后使用最新的工具范围。"""
        await self._authorize(job)
        return self._selected(job, record)

    def _selected(self, job: RuntimeJob, record: CallRecord) -> ToolSpec | None:
        """恢复已登记的委派不占用新名额。其他操作需要仍在可用范围内。"""
        tool = record.call.tool_ref
        if (tool == _DELEGATE.tool_ref and record.execution_ref is not None
                and self._delegated_child(job, record.reference) is not None):
            return _DELEGATE
        return next((spec for spec in self._definitions(job) if spec.tool_ref == tool), None)

    def _delegated_child(self, parent: RuntimeJob, execution_ref: str) -> RuntimeJob | None:
        """同一次委派的多次尝试共享一个执行标识和一个子任务。"""
        return next((job for job in self.snapshot.jobs
                     if job.parent_ref == parent.job_ref and job.created_by_call_ref == execution_ref), None)

    async def _call(self, reference: str, record: CallRecord, *, retry_safe: bool) -> None:
        """每次尝试分别登记，安全重试沿用原执行标识。"""
        call = record.call
        started = replace(record, attempts=record.attempts + 1,
                          execution_ref=record.execution_ref or "call_" + uuid4().hex,
                          retry_safe=retry_safe)
        await self._job_change(
            reference, partial(replace_call, previous=record, updated=started),
            RuntimeEvent("tool_started", reference, call.call_ref, _json(asdict(call))),
            counter="tool_calls",
        )
        job = self.snapshot.job(reference)
        result = await self._dispatcher.execute(job, started)
        await self._authorize(self.snapshot.job(reference))
        await self._job_change(
            reference, partial(replace_call, previous=started, updated=replace(started, result=result)),
            RuntimeEvent("tool_completed", reference, call.call_ref, result.record_json),
        )

    def _invalid_arguments(self, job: RuntimeJob, call: ToolCall,
                           issues: tuple[ToolArgumentIssue, ...]) -> ToolResult:
        """编排工具参数错误返回固定提示。业务与任务控制工具的拒绝交给应用解释并登记收据。"""
        messages = {
            _DELEGATE.tool_ref: "委派参数或深度不符合允许范围。",
            _READ.tool_ref: "该子任务引用不属于当前任务。",
            _WAIT.tool_ref: "该子任务引用不属于当前任务。",
            _CONTEXT.tool_ref: "上下文索引或分页参数不符合当前范围。",
        }
        if call.tool_ref in messages:
            return ToolResult(messages[call.tool_ref], rejected=True)
        return self.tools.invalid_arguments(job, call, issues)

    async def _read_context(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """只读取当前任务原上下文。身份由 _call 前后核对，分页不续长截止或发放额度。"""
        arguments = read_json_object(call.arguments_json)
        index, start = arguments.get("message_index"), arguments.get("start", 0)
        maximum = max(1, min(16000, self.snapshot.limits.input_bytes // 32))
        limit = arguments.get("limit", min(2000, maximum))
        if (
            set(arguments) - {"message_index", "start", "limit"}
            or type(index) is not int
            or not 0 <= index < len(job.messages)
            or type(start) is not int
            or start < 0
            or type(limit) is not int
            or not 0 < limit <= maximum
        ):
            return ToolResult("上下文索引或分页参数不符合当前范围。", rejected=True)
        try:
            return ToolResult(read_context_page(job, index, start, limit))
        except ValueError:
            return ToolResult("上下文页起点超出原消息范围。", rejected=True)

    async def _delegate(self, parent: RuntimeJob, call: ToolCall) -> ToolResult:
        """子任务先落库，再独立调度。新任务不能扩大授权范围或自带额度。"""
        execution_ref = parent.record_for(call).reference
        existing = self._delegated_child(parent, execution_ref)
        if existing is not None:
            return ToolResult(_json({"job_ref": existing.job_ref, "status": existing.status.value}))
        try:
            goal, role = parse_delegation_arguments(read_json_object(call.arguments_json))
        except ValueError:
            return ToolResult("委派参数或深度不符合允许范围。", rejected=True)
        reference = "child_" + uuid4().hex
        child = RuntimeJob(
            reference,
            goal,
            self.tools.child_messages(goal, role),
            parent_ref=parent.job_ref,
            created_by_call_ref=execution_ref,
            depth=parent.depth + 1,
            role=role,
        )

        try:
            await self._change(
                partial(add_child, child=child),
                RuntimeEvent(
                    "job_created", reference, call.call_ref, _json({"parent_ref": parent.job_ref, "role": role})
                ),
            )
        except RuntimeBudgetExhausted as error:
            return ToolResult(str(error), rejected=True)
        self._start_worker(reference)
        return ToolResult(_json({"job_ref": reference, "status": child.status.value}))

    async def _read_child(self, parent: RuntimeJob, call: ToolCall) -> ToolResult:
        """读取子任务当前状态或等到子任务结束。等待沿共享截止，不占模型许可。"""
        arguments = read_json_object(call.arguments_json)
        reference = arguments.get("job_ref")
        child = next(
            (job for job in self.snapshot.jobs if job.job_ref == reference and job.parent_ref == parent.job_ref), None
        )
        if set(arguments) != {"job_ref"} or child is None:
            return ToolResult("该子任务引用不属于当前任务。", rejected=True)
        if call.tool_ref == _WAIT.tool_ref and child.status is JobStatus.RUNNING:
            worker = self._workers.get(child.job_ref)
            if worker is not None:
                with suppress(TimeoutError):
                    await wait_for(asyncio.shield(worker), timeout=self._remaining())
            child = self.snapshot.job(child.job_ref)
        worker = self._workers.get(child.job_ref)
        if worker is not None and worker.done() and not worker.cancelled() and worker.exception() is not None:
            await worker
        await self.authorization.check(child)
        record = parent.record_for(call)
        return ToolResult(
            _json(
                {
                    "job_ref": child.job_ref,
                    "call_attempt_ref": record.attempt_ref,
                    "status": child.status.value,
                    "result": (read_json_object(child.outcome_json)
                               if child.outcome_json and child.status in {JobStatus.COMPLETED, JobStatus.WAITING_INPUT}
                               else None),
                    "reason": child.reason,
                }
            )
        )
