"""会话应用的任务执行适配器；模型轮次、工具批次、委派和恢复由中立 runtime 执行。"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from time import monotonic, monotonic_ns
from uuid import uuid4

from pydantic import TypeAdapter

from agent_contracts.observability.diagnostics import (
    DiagnosticEmitter,
    DiagnosticEvent,
    DiagnosticEventName,
    ModelGatewayPhase,
    project_diagnostic_metadata_v1,
)
from agent_contracts.observability.execution_context import bind_execution_correlation, current_execution_correlation
from agent_contracts.runtime.execution_budget import (
    ExecutionBudget,
    ExecutionBudgetExhausted,
    bind_execution_budget,
    remaining_execution_seconds,
)
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, bind_dispatch_recorder
from agent_contracts.runtime.model_output import ModelContentReceiverError
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from agent_contracts.tasks.models import TASK_DELIVERY_GAPS, TaskAnswer
from agent_runtime.engine import RuntimeEngine
from agent_runtime.errors import (
    ModelInputPrecheckFailed,
    ModelInputTooLarge,
    ModelNotDispatched,
    ModelResponseInvalid,
    ModelUnavailable,
    RuntimeBudgetExhausted,
    RuntimeExecutionInterrupted,
)
from agent_runtime.ports import ModelPort
from agent_runtime.state import JobStatus, RuntimeSnapshot
from app.application.model_configuration.service import ModelConfigurationUnavailable, TaskModelConfiguration
from app.application.storage_errors import StorageCommitOutcomeUnknown, StorageUnavailableError
from app.application.tasks.authorization_diagnostics import _record_authorization_unavailable
from app.application.tasks.errors import TaskAuthorizationDenied, TaskConflict, TaskDependencyUnavailable
from app.application.tasks.models import QUESTION_OUTCOME, TaskRun, TaskState
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.ports import TaskAnswerValidatorPort, TaskAuthorizationPort, TaskStorePort
from app.application.tasks.recovery import recover_task_dependency, storage_authorization_failure
from app.application.tasks.result_authorization import ResultReadAuthorizationPort
from app.application.tasks.runtime_journal import ApplicationRuntimeJournal
from app.application.tasks.runtime_snapshot import read_runtime_snapshot, write_runtime_snapshot
from app.application.tasks.runtime_tools import ApplicationRuntimeTools, task_access_scope
from app.application.tasks.runtime_web import WebGrantClosed, WebReviewRequired, block_for_review
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.web import WebPolicyReader
from app.application.tasks.web_delivery import verify_stored_web_outcome
from app.observability.diagnostics import emit_internal_failure
from app.observability.events import try_monotonic_start_ns
from app.observability.tracing import create_trace_id

# 固定结果类型的 Schema 只构建一次；每轮原始 JSON 仍独立验证，不保存结果或授权结论。
_ANSWER = TypeAdapter(TaskAnswer)


def utc_now() -> datetime:
    """生产调度使用有时区 UTC，展示时区由业务单独管理。"""
    return datetime.now(UTC)


class _JournaledModel:
    """原生端口的应用适配；任务许可覆盖资源排队、派发核权、耐久登记与提供方执行。"""

    def __init__(
        self,
        model: ModelPort,
        journal: ApplicationRuntimeJournal,
        semaphore: asyncio.Semaphore,
        timeout_seconds: float = 30.0,
        diagnostic_emitter: DiagnosticEmitter | None = None,
        *,
        record_dispatch: Callable[[str, ExternalCallDispatch], Awaitable[None]],
    ) -> None:
        self.model, self.journal, self.semaphore = model, journal, semaphore
        self.timeout_seconds, self.diagnostic_emitter = timeout_seconds, diagnostic_emitter
        self.record_dispatch = record_dispatch

    def _emit_wait(self, request: ModelRequest, reference: str, started: int, status: str) -> None:
        """记录外层任务排队，避免网关开始计时前的等待从诊断中消失。"""
        if self.diagnostic_emitter is None:
            return
        try:
            correlation = current_execution_correlation()
            self.diagnostic_emitter(DiagnosticEvent(
                event_name=DiagnosticEventName.MODEL_GATEWAY_PHASE,
                trace_id=request.trace_id if correlation is None else correlation.trace_id,
                operation_id=reference, status=status,
                context=project_diagnostic_metadata_v1({
                    "phase": ModelGatewayPhase.TASK_QUEUE_WAIT,
                    "duration_ms": (monotonic_ns() - started) // 1_000_000,
                    **(correlation.metadata() if correlation else {}),
                }),
            ))
        except BaseException:
            return

    def validate_request(self, request: ModelRequest) -> None:
        """由实际执行模型校验输入，不猜测提供方容量。"""
        self.model.validate_request(request)

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """容量排队结束后重核原任务授权，再登记实际派发；工具及子任务等待不占用许可。"""
        reference = self.journal.active_models[request.trace_id]

        with (
            bind_execution_correlation(self.journal.correlation(reference)),
            bind_dispatch_recorder(partial(self.record_dispatch, reference),
                                   model_usage_recorder=partial(self.journal.record_model_usage, reference)),
        ):
            started = monotonic_ns()
            try:
                deadline = monotonic() + remaining_execution_seconds(self.timeout_seconds)
                async with asyncio.timeout(max(0.0, deadline - monotonic())):
                    await self.semaphore.acquire()
            except asyncio.CancelledError:
                self._emit_wait(request, reference, started, "cancelled")
                raise
            except (TimeoutError, ExecutionBudgetExhausted):
                self._emit_wait(request, reference, started, "failed")
                raise ModelNotDispatched("model_queue_deadline_exhausted") from None
            self._emit_wait(request, reference, started, "succeeded")
            try:
                if deadline <= monotonic():
                    raise ModelNotDispatched("model_queue_deadline_exhausted")
                try:
                    with bind_execution_budget(ExecutionBudget(deadline)):
                        async with asyncio.timeout(max(0.0, deadline - monotonic())):
                            return await self.model.generate_turn(request)
                except (RuntimeExecutionInterrupted, ModelContentReceiverError):
                    raise
                except Exception as error:
                    step = next(item for item in self.journal.steps if item.step_ref == reference)
                    if isinstance(error, ModelInputPrecheckFailed | ModelInputTooLarge):
                        # 提供方明确证明生成尚未发送；普通异常不能撤销已登记派发。
                        raise
                    if step.dispatches:
                        if isinstance(error, ModelResponseInvalid):
                            raise
                        raise ModelUnavailable("model_result_unknown") from error
                    if isinstance(error, ModelNotDispatched):
                        raise
                    if isinstance(error, ModelUnavailable):
                        # 不遵守外呼登记的端口仍须保守对待，不允许把未知结果伪装成未执行。
                        raise ModelUnavailable("model_result_unknown") from error
                    raise ModelNotDispatched("model_not_dispatched") from error
            finally:
                self.semaphore.release()


def model_capacity(limit: int) -> asyncio.Semaphore:
    """在装配时校验资源额度，规划和任务执行共用这个信号量。"""
    if type(limit) is not int or not 1 <= limit <= 64:
        raise ValueError("模型资源并发容量必须为 1 到 64 的整数")
    return asyncio.Semaphore(limit)


class TaskRunner:
    """取得应用执行租约、注入端口并投影根结果；RuntimeEngine 推进模型轮次与子任务。"""

    def __init__(
        self,
        store: TaskStorePort,
        model: ModelPort,
        tools: TaskToolBindings,
        authorization: TaskAuthorizationPort,
        *,
        validator: TaskAnswerValidatorPort | None = None,
        result_authorization: ResultReadAuthorizationPort | None = None,
        clock: Callable[[], datetime] = utc_now,
        model_semaphore: asyncio.Semaphore | None = None,
        model_timeout_seconds: float = 30.0,
        diagnostic_emitter: DiagnosticEmitter | None = None,
        model_configuration: TaskModelConfiguration | None = None,
        web_policy: WebPolicyReader | None = None,
    ) -> None:
        """实际能力、授权和持久化由组合根注入，runtime 不依赖这些具体业务。"""
        self.store, self.model, self.tools, self.authorization = store, model, tools, authorization
        self.validator, self.clock = validator, clock
        self.web_policy = web_policy
        self.result_authorization = result_authorization
        if not 0 < model_timeout_seconds <= 600:
            raise ValueError("模型调用截止必须在 0 到 600 秒以内")
        self.model_semaphore = model_semaphore or asyncio.Semaphore(1)
        self.model_timeout_seconds, self.diagnostic_emitter = model_timeout_seconds, diagnostic_emitter
        self.model_configuration = model_configuration

    async def _heartbeat(self, journal: ApplicationRuntimeJournal, stop: asyncio.Event) -> None:
        """慢模型与工具共用原绝对截止，心跳仅续当前租约。"""
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=TASK_POLICY.heartbeat_seconds)
            except TimeoutError:
                try:
                    await journal.update()
                except TaskConflict:
                    return

    def _snapshot(self, journal: ApplicationRuntimeJournal, tools: ApplicationRuntimeTools) -> RuntimeSnapshot:
        """自动恢复复用原预算及完成调用；明确新轮才重新建立目标上下文。"""
        run = journal.run
        if run.runtime_state is not None:
            snapshot = read_runtime_snapshot(run.runtime_state)
            if (
                snapshot.root_ref != run.task_ref
                or snapshot.deadline_unix != run.round.deadline_at.timestamp()
                or snapshot.limits != run.round.limits
                or snapshot.model_calls != run.round.model_calls
                or snapshot.tool_calls != run.round.tool_calls
                or snapshot.delegations != run.round.delegation_tasks
            ):
                raise ValueError("runtime_snapshot_round_mismatch")
            recovered_jobs = []
            for job in snapshot.jobs:
                if job.model_inflight:
                    reference = journal.active_models.get(job.job_ref)
                    step = next((item for item in journal.steps if item.step_ref == reference), None)
                    if step is None:
                        raise ValueError("runtime_pending_model_step_missing")
                    if step.state == "completed" and step.error_code == "model_not_dispatched" and not step.dispatches:
                        job = replace(job, model_inflight=False)
                recovered_jobs.append(job)
            return replace(snapshot, jobs=tuple(recovered_jobs))
        root = tools.initial_job()
        return RuntimeSnapshot(
            run.task_ref,
            run.round.deadline_at.timestamp(),
            run.round.limits,
            (root,),
            run.round.model_calls,
            run.round.tool_calls,
            run.round.delegation_tasks,
        )

    async def run(self, scheduled: TaskRun) -> TaskRun:
        """只执行调度快照所属轮次，旧 worker 不把原预算用于另一服务受理的新轮。"""
        owner, task_ref = scheduled.owner, scheduled.task_ref
        run = await self.store.inspect(owner, task_ref)
        if run.round.number != scheduled.round.number:
            return run
        if run.state in {TaskState.QUEUED, TaskState.RUNNING}:
            run = await self.store.recover(owner, task_ref, now=self.clock())
        if run.round.number != scheduled.round.number or run.state is not TaskState.QUEUED:
            return run
        async def authorize_history() -> None:
            """历史读取和后续派发是两个授权边界；重试只重读安全元数据及来源绑定。"""
            started_at_ns = try_monotonic_start_ns()
            try:
                current = await self.store.inspect(owner, task_ref)
                bindings = await self.store.bindings(owner, task_ref)
                if current.revision != run.revision or current.state is not TaskState.QUEUED:
                    raise TaskConflict("task_authorization_state_changed")
                await self.authorization.authorize(current, source_bindings=bindings)
            except (StorageUnavailableError, StorageCommitOutcomeUnknown) as error:
                _record_authorization_unavailable(
                    error, metadata=run.metadata, task_ref=run.task_ref, round_number=run.round.number,
                    phase="execution_sources", started_at_ns=started_at_ns,
                )
                raise storage_authorization_failure(error) from error

        async def retry_history(error: TaskDependencyUnavailable, attempt: int) -> None:
            """尚未领取执行权时仍可记录恢复事实，原正文留在存储层内。"""
            nonlocal run
            started_at_ns = try_monotonic_start_ns()
            try:
                run, _ = await self.store.record_recovery(
                    owner, task_ref, expected_revision=run.revision, claim_ref=None,
                    now=self.clock(), reason=error.reason_code, attempt=attempt,
                )
            except (StorageUnavailableError, StorageCommitOutcomeUnknown) as storage_error:
                _record_authorization_unavailable(
                    storage_error, metadata=run.metadata, task_ref=run.task_ref, round_number=run.round.number,
                    phase="execution_sources", started_at_ns=started_at_ns,
                )
                raise

        try:
            await recover_task_dependency(
                authorize_history, deadline_at=run.round.deadline_at, clock=self.clock, on_retry=retry_history,
            )
        except TaskAuthorizationDenied:
            try:
                return await self.store.control(
                    owner, task_ref, expected_revision=run.revision, action="revoke",
                    now=self.clock(), reason="authorization_revoked",
                )
            except TaskConflict:
                # 迟到拒绝只属于原授权版本，取消或新轮已提交时不再改变任务。
                return await self.store.inspect(owner, task_ref)
        except TaskDependencyUnavailable as error:
            return await self.store.control(
                owner, task_ref, expected_revision=run.revision, action="wait",
                now=self.clock(), reason=error.reason_code,
            )
        run = await self.store.get(owner, task_ref, expected_revision=run.revision)
        now = self.clock()
        run = await self.store.claim(
            owner,
            task_ref,
            expected_revision=run.revision,
            claim_ref="claim_" + uuid4().hex,
            now=now,
            lease_expires_at=min(now + timedelta(seconds=TASK_POLICY.lease_seconds), run.round.deadline_at),
        )
        journal: ApplicationRuntimeJournal | None = None
        observation_end_reason = "interrupted"
        try:
            round_tools = self.tools.for_round(run.round.tool_catalog_json)
            journal = ApplicationRuntimeJournal(
                self.store, run, await self.store.steps(owner, task_ref, expected_revision=run.revision), self.clock,
                catalog=round_tools.catalog,
            )
            business = ApplicationRuntimeTools(journal, round_tools,
                                               self.authorization, self.validator,
                                               result_authorization=self.result_authorization,
                                               web_policy=self.web_policy)

            model, model_timeout = self.model, self.model_timeout_seconds
            if self.model_configuration is not None:
                if run.model_binding is None:
                    raise ModelConfigurationUnavailable("任务缺少受理时的模型快照")
                model = self.model_configuration.bind(run.model_binding)
                model_timeout = run.model_binding.timeout_seconds
            engine = RuntimeEngine(
                self._snapshot(journal, business),
                model=_JournaledModel(model, journal, self.model_semaphore,
                                      model_timeout, self.diagnostic_emitter,
                                      record_dispatch=business.record_dispatch),
                journal=journal,
                tools=business,
                tools_enabled=run.model_binding is None or run.model_binding.tools,
                authorization=business,
                prepared_without_text=business.answers.prepared_without_text,
                clock=lambda: self.clock().timestamp(),
            )
            budget = ExecutionBudget(monotonic() + max(0.0, (run.round.deadline_at - self.clock()).total_seconds()))
            stop = asyncio.Event()
            heartbeat = asyncio.create_task(self._heartbeat(journal, stop), name="task-lease-" + task_ref)
            primary_failure: BaseException | None = None
            review = False
            try:
                with bind_execution_budget(budget), task_access_scope():
                    snapshot = await engine.run()
            except WebReviewRequired:
                snapshot = block_for_review(engine.snapshot)
                review = True
            except BaseException as error:
                primary_failure = error
                raise
            finally:
                # 已开始的心跳采用完毕后才裁决结果或异常，避免自身续约使终态 CAS 过期。
                stop.set()
                try:
                    await heartbeat
                except Exception as cleanup_error:
                    if primary_failure is None:
                        raise
                    if not isinstance(cleanup_error, TaskConflict):
                        trace = journal.run.origin.trace_id
                        emit_internal_failure(cleanup_error,
                            trace_id=trace if isinstance(trace, str) else create_trace_id(),
                            operation_id=f"task.heartbeat.{task_ref}",
                            context={"failure_stage": "heartbeat_cleanup"})
            root = snapshot.job(snapshot.root_ref)
            await business.check(root)
            if review:
                await journal.update(
                    runtime_state=write_runtime_snapshot(snapshot), state=TaskState.WAITING_INPUT,
                    reason="web_review_required", claim_ref=None, lease_expires_at=None,
                )
                return journal.run
            await journal.ensure_tool_outcome(root)
            partial = root.status is JobStatus.BLOCKED and root.reason in TASK_DELIVERY_GAPS
            if root.status is JobStatus.COMPLETED or partial:
                result = _ANSWER.validate_json(root.outcome_json or "{}", strict=True)
                if "web_selection_v1" in journal.run.metadata:
                    await verify_stored_web_outcome(journal.store, journal.run, result, journal.observations())
                if result.partial_reason != root.reason or bool(result.partial_reason) != partial:
                    raise ValueError("task_delivery_receipt_mismatch")
                state = TaskState.COMPLETED
                if partial:
                    state = TaskState.FAILED if journal.run.receipt is not None else TaskState.WAITING_INPUT
                await journal.update(
                    state=state,
                    result=result,
                    reason=result.partial_reason,
                    question=None,
                    question_options=(),
                    question_step_ref=None,
                    claim_ref=None,
                    lease_expires_at=None,
                )
            elif root.status is JobStatus.WAITING_INPUT:
                step = journal.question_step
                if step is None or step.result_json is None or step.result_json != root.outcome_json:
                    raise ValueError("task_question_validation_mismatch")
                question = QUESTION_OUTCOME.validate_json(step.result_json, strict=True)
                if "web_selection_v1" in journal.run.metadata:
                    await verify_stored_web_outcome(journal.store, journal.run, question.report, (), question=True)
                await journal.update(
                    state=TaskState.WAITING_INPUT,
                    result=question.report,
                    question=question.question,
                    question_options=question.options,
                    reason="user_input",
                    question_step_ref=step.step_ref,
                    claim_ref=None,
                    lease_expires_at=None,
                )
            else:
                journal.run = await self.store.control(
                    owner,
                    task_ref,
                    expected_revision=journal.run.revision,
                    action="wait",
                    now=self.clock(),
                    reason=root.reason or "runtime_blocked",
                )
            run = journal.run
        except TaskAuthorizationDenied:
            observation_end_reason = "revoked"
            run = run if journal is None else journal.run
            with suppress(TaskConflict):
                run = await self.store.control(
                    owner,
                    task_ref,
                    expected_revision=run.revision,
                    action="revoke",
                    now=self.clock(),
                    reason="authorization_revoked",
                )
        except (
            TaskDependencyUnavailable, RuntimeBudgetExhausted, ModelInputTooLarge, ModelNotDispatched,
            ModelUnavailable, ModelConfigurationUnavailable, TimeoutError, WebGrantClosed,
        ) as error:
            if isinstance(error, TimeoutError):
                observation_end_reason = "timeout"
            run = run if journal is None else journal.run
            if self.clock() >= run.round.deadline_at:
                run = await self.store.recover(owner, task_ref, now=self.clock())
            else:
                if isinstance(error, TaskDependencyUnavailable):
                    reason = error.reason_code
                elif isinstance(error, WebGrantClosed):
                    # 结果采用事务已拒绝，仅有登记事实。沿用未知阻断，不重放。
                    reason = "tool_result_unknown"
                elif isinstance(error, ModelConfigurationUnavailable):
                    reason = "model_configuration_unavailable"
                elif isinstance(error, ModelInputTooLarge):
                    reason = "model_input_too_large"
                elif isinstance(error, ModelNotDispatched):
                    reason = "model_not_dispatched"
                elif isinstance(error, ModelUnavailable):
                    reason = "model_result_unknown"
                elif isinstance(error, TimeoutError):
                    reason = "runtime_blocked"
                    trace = run.origin.trace_id
                    emit_internal_failure(error,
                        trace_id=trace if isinstance(trace, str) else create_trace_id(),
                        operation_id="task.execution",
                        context={"failure_stage": "execution_timeout", "agent_task_ref": task_ref})
                else:
                    reason = str(error)
                with suppress(TaskConflict):
                    run = await self.store.control(
                        owner,
                        task_ref,
                        expected_revision=run.revision,
                        action="wait",
                        now=self.clock(),
                        reason=reason,
                    )
        except TaskConflict:
            observation_end_reason = "conflict"
            run = await self.store.inspect(owner, task_ref)
        except RuntimeExecutionInterrupted:
            # 保存结果未知时由下一次领取重读快照，不能用旧版本补写失败终态。
            raise
        except Exception:
            observation_end_reason = "failed"
            with suppress(TaskConflict):
                if journal is None:
                    await self.store.save(run.model_copy(update={
                        "state": TaskState.FAILED, "reason": "execution_failed", "updated_at": self.clock(),
                        "claim_ref": None, "lease_expires_at": None,
                    }), expected_revision=run.revision, claim_ref=run.claim_ref)
                else:
                    await journal.update(
                        state=TaskState.FAILED, reason="execution_failed", claim_ref=None, lease_expires_at=None
                    )
            raise
        except asyncio.CancelledError:
            observation_end_reason = "cancelled"
            raise
        finally:
            if journal is not None:
                reason = observation_end_reason
                if reason == "interrupted":
                    reason = {TaskState.COMPLETED: "completed", TaskState.CANCELLED: "cancelled",
                              TaskState.REVOKED: "revoked", TaskState.FAILED: "failed"}.get(run.state, reason)
                with suppress(BaseException):
                    journal.finish_answer_observation(reason)
        return run
