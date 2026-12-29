"""后台任务独立于前台连接预算和派发上下文，明确继续才增加执行轮。"""

import asyncio
import json
import logging
from contextlib import suppress
from datetime import datetime, timedelta
from time import monotonic
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import TypeAdapter

from agent_contracts.runtime.execution_budget import (
    ExecutionBudget,
    bind_execution_budget,
    remaining_execution_seconds,
)
from agent_contracts.runtime.execution_dispatch import (
    ExternalCallDispatch,
    ExternalCallKind,
    bind_dispatch_recorder,
    record_external_dispatch,
)
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.tasks.models import TaskCallTool, TaskFinish
from agent_contracts.tasks.sources import TaskSourceBinding
from agent_runtime.state import CallRecord, RuntimeJob, RuntimeSnapshot
from app.application.auth.task_identity_models import TaskWorkbenchIdentityReference, TaskWorkbenchUploadGrant
from app.application.conversation.knowledge_log_inventory import validate_application_retained_logs_v1
from app.application.tasks.errors import TaskAuthorizationDenied, TaskConflict
from app.application.tasks.models import (
    ExecutionRound,
    TaskInputReceipt,
    TaskMessageCommit,
    TaskOwner,
    TaskRun,
    TaskState,
    TaskStep,
)
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.upload_questions import UploadQuestionState
from app.observability.logger import JsonRedactingFormatter
from tests.unit.tasks.support import (
    OWNER,
    Authorization,
    Clock,
    MemoryStore,
    ScriptModel,
    setup_run,
    task_answer_turn,
    task_answer_turns,
)


def test_active_amendment_replays_once_and_delivers_new_instruction_to_model() -> None:
    """在模型尚未返回时提交补充，保留原目标、固定回执，并收束原轮。"""
    async def scenario() -> None:
        clock, store, authorization = Clock(), MemoryStore(), Authorization()
        started = asyncio.Event()
        interrupted = asyncio.Event()

        class Model(ScriptModel):
            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                if not started.is_set():
                    started.set()
                    try:
                        await asyncio.Future[None]()
                    finally:
                        interrupted.set()
                return await super().generate_turn(request)

        model = Model(task_answer_turns(TaskFinish(answer="后续金额统一以亿元列示。")))
        service = TaskService(store, TaskRunner(store, model, TaskToolBindings(()), authorization, clock=clock),
                              authorization, clock=clock)
        goal, supplement = "核对本期简报", "金额统一用亿元表示"
        message = TaskMessageCommit(conversation_id="conversation", message_id="start", text=goal,
                                    created_at=clock(), execution_ref="initial_execution")
        try:
            run = await service.submit(OWNER, request_key="conversation:start", goal=goal,
                metadata={"conversation_id": "conversation", "user_message_id": "start"},
                message=message, expected_control_version="empty")
            await asyncio.wait_for(started.wait(), 2)

            async def amend(key: str, text: str) -> TaskInputReceipt:
                return await service.answer_input(OWNER, run.task_ref, round_number=1, expected_revision=None,
                    question_step_ref=None, answer=text, request_key=key, message=message.model_copy(update={
                        "message_id": "supplement", "text": text, "execution_ref": "supplement_execution"}))

            receipt = await amend("same_request", supplement)
            assert await amend("same_request", supplement) == receipt
            with pytest.raises(TaskConflict, match="task_request_conflict"):
                await amend("same_request", "改用万元")
            with pytest.raises(TaskConflict, match="task_foreground_changed"):
                await amend("new_request", supplement)
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=2)
            await asyncio.wait_for(interrupted.wait(), 2)
            assert result.state is TaskState.COMPLETED and result.task_ref == receipt.task_ref == run.task_ref
            assert result.goal == goal and result.round.number == receipt.accepted_round_number == 2
            assert store.rounds[run.task_ref, 1].reason == "round_amended"
            assert [entry.answer for entry in result.user_inputs] == [supplement]
            assert result.user_inputs[0].question_step_ref is None
            user_messages = [m.content_text for m in model.requests[0].messages if m.role is MessageRole.USER]
            assert any(goal in text for text in user_messages) and user_messages[-1] == supplement
        finally:
            await service.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("with_observer", (False, True))
def test_upload_wait_requires_its_own_observation_capability(with_observer: bool) -> None:
    """普通轮次受理不承诺上传观察；缺失能力不持久受理，具备能力才更新等待状态。"""
    async def scenario() -> None:
        clock, store, authorization = Clock(), MemoryStore(), Authorization()
        owner = TaskOwner(source="workbench", namespace="namespace_upload_observation", principal_id=OWNER.principal_id)
        model = ScriptModel()
        observed: list[str] = []

        class Admission:
            """受理器只签发原轮委托，不持有资料观察能力。"""

            async def prepare_round(self, run: TaskRun) -> ExecutionRound:
                """冻结上传等待身份，保留任务归属和原轮参数。"""
                grant = TaskWorkbenchUploadGrant(
                    delegation_ref="delegation_upload", task_ref=run.task_ref, round_number=run.round.number,
                    authorization_space_ref=run.owner.namespace, principal_id=run.owner.principal_id,
                    admitted_at=run.round.started_at, deadline_at=run.round.deadline_at, kind="waiting_for_uploads",
                    selection_digest="sha256:" + "a" * 64, identity_reference=TaskWorkbenchIdentityReference(
                        partition=run.owner.namespace, organization_ref="org", department_ref="team", position_ref=None,
                        scope_refs=[], tool_refs=[], catalog_version="v1", catalog_hash="h" * 43,
                    ),
                )
                return run.round.model_copy(update={"execution_identity": grant})

        class Observation:
            """观察器只返回资料等待事实，不领取任务执行权。"""

            async def observe_uploads(self, run: TaskRun) -> UploadQuestionState:
                """记录本轮观察，并要求人工发布。"""
                observed.append(run.task_ref)
                return "waiting_for_manual_publication"

        service = TaskService(
            store, TaskRunner(store, model, TaskToolBindings(()), authorization, clock=clock), authorization,
            clock=clock, round_admission=Admission(), upload_observation=Observation() if with_observer else None,
        )
        try:
            if not with_observer:
                with pytest.raises(TaskConflict, match="upload_question_admission_unavailable"):
                    await service.submit(owner, request_key="upload", goal="等待资料", metadata={"upload_question": {}})
                assert not store.runs and not observed
            else:
                run = await service.submit(
                    owner, request_key="upload", goal="等待资料", metadata={"upload_question": {}},
                )
                waiting = await service.wait(owner, run.task_ref, timeout_seconds=1)
                assert waiting.state is TaskState.QUEUED and waiting.reason == "waiting_for_manual_publication"
                assert waiting.round == run.round and waiting.claim_ref is None
                assert observed == [run.task_ref]
                ambiguous = await service.submit(owner, request_key="conversation_upload:message_unlinked",
                    goal="核对指定资料", metadata={"conversation_id": "conversation_upload",
                                                "user_message_id": "message_unlinked", "upload_question": {}})
                paused = await service.wait(owner, ambiguous.task_ref, timeout_seconds=1)
                assert paused.state is TaskState.WAITING_INPUT and paused.reason == "task_foreground_unresolved"
                assert paused.round == ambiguous.round and observed == [run.task_ref]
            assert not model.requests
        finally:
            await service.aclose()
    asyncio.run(scenario())


def test_background_does_not_inherit_frontend_deadline_or_dispatch_recorder() -> None:
    """前台上下文到期和旧派发 owner 都不能影响已受理的独立后台轮。"""
    async def scenario() -> None:
        clock, store, authorization = Clock(), MemoryStore(), Authorization()
        stale_calls: list[ExternalCallDispatch] = []

        async def stale_recorder(dispatch: ExternalCallDispatch) -> None:
            stale_calls.append(dispatch)
            raise AssertionError("后台任务不能沿用已提交前台消息的派发 owner")

        class Model:
            """在模型边界读取继承上下文，确认任务已建立独立根轮。"""

            def validate_request(self, request: ModelRequest) -> None:
                """原生请求通过独立任务 deadline 校验，不继承前台预算。"""
                assert remaining_execution_seconds(30) > 29

            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                """真实模型外呼仍使用后台任务自己的派发记录器。"""
                await record_external_dispatch(ExternalCallDispatch(ExternalCallKind.MODEL, "invoke", "a" * 64))
                return await task_answer_turn(request, TaskFinish(answer="已在独立任务执行轮完成。"))

        runner = TaskRunner(store, Model(), TaskToolBindings(()), authorization, clock=clock)
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            with bind_execution_budget(ExecutionBudget(monotonic() - 1)), bind_dispatch_recorder(stale_recorder):
                task = await service.submit(OWNER, request_key="key", goal="后台运行", metadata={})
                result = await service.wait(OWNER, task.task_ref, timeout_seconds=1)
            assert result.state is TaskState.COMPLETED and not stale_calls
        finally:
            await service.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("advance_at", ("before_inspect", "during_recovery"))
def test_delayed_worker_cannot_apply_previous_round_budget_to_continuation(
    monkeypatch: pytest.MonkeyPatch, advance_at: str,
) -> None:
    """另一服务受理新轮后，旧调度只回读状态；其到期预算不能暂停或执行新轮。"""
    async def scenario() -> None:
        old_model = ScriptModel()
        runner, store, authorization, clock, scheduled = await setup_run(old_model)
        if advance_at == "during_recovery":
            scheduled = await store.claim(
                OWNER, scheduled.task_ref, expected_revision=scheduled.revision, claim_ref="original-worker",
                now=clock(), lease_expires_at=clock() + timedelta(seconds=45),
            )
        old_service = TaskService(store, runner, authorization, clock=clock)
        current_authorization = Authorization()
        current_model = ScriptModel(task_answer_turns(TaskFinish(answer="新轮完成。")))
        current_runner = TaskRunner(
            store, current_model, TaskToolBindings(()), current_authorization, clock=clock,
        )
        current_service = TaskService(store, current_runner, current_authorization, clock=clock)
        recover = store.recover
        continued: TaskRun | None = None
        current_worker: asyncio.Task[TaskRun] | None = None

        async def continue_from_other_service() -> None:
            """通过原存储回收旧轮，再由独立 Service 显式受理和调度新轮。"""
            nonlocal continued, current_worker
            paused = await recover(OWNER, scheduled.task_ref, now=clock())
            await current_service.continue_task(
                OWNER, scheduled.task_ref, expected_revision=paused.revision,
                round_number=paused.round.number, request_key="continue_test",
            )
            continued = await current_service.get(OWNER, scheduled.task_ref)
            current_worker = current_service._workers[continued.task_ref, continued.round.number]

        async def recover_after_continuation(owner: TaskOwner, task_ref: str, *, now: datetime) -> TaskRun:
            """另一服务在旧 worker 的首次读取与恢复事务之间完成新轮受理。"""
            monkeypatch.setattr(store, "recover", recover)
            await continue_from_other_service()
            return await recover(owner, task_ref, now=now)

        try:
            old_service._schedule(scheduled)
            old_worker = old_service._workers[scheduled.task_ref, scheduled.round.number]
            clock.now = scheduled.round.deadline_at + timedelta(seconds=1)
            if advance_at == "before_inspect":
                await continue_from_other_service()
            else:
                monkeypatch.setattr(store, "recover", recover_after_continuation)
            unchanged = await old_worker
            assert continued is not None and current_worker is not None
            assert continued.round.number == scheduled.round.number + 1
            assert clock() < continued.round.deadline_at
            assert unchanged.state is TaskState.QUEUED and unchanged.revision == continued.revision
            assert unchanged.round == continued.round
            assert not authorization.calls and not old_model.requests
            completed = await current_worker
            assert completed.state is TaskState.COMPLETED and completed.reason is None
            assert completed.round.number == continued.round.number
            assert completed.round.deadline_at == continued.round.deadline_at
            assert completed.result is not None and completed.result.text == "新轮完成。"
            assert len(current_model.requests) == 1
        finally:
            await old_service.aclose()
            await current_service.aclose()

    asyncio.run(scenario())


def test_idempotent_submission_with_refreshed_identity_keeps_original_task() -> None:
    """重登或 trace 更新不改变同一请求键下已受理目标的身份。"""
    async def scenario() -> None:
        clock, store, authorization = Clock(), MemoryStore(), Authorization()
        model = ScriptModel(task_answer_turns(TaskFinish(answer="完成。")))
        service = TaskService(store, TaskRunner(store, model, TaskToolBindings(()), authorization, clock=clock),
                               authorization, clock=clock)
        try:
            from app.observability.tracing import bind_current_http_span_id, reset_current_http_span_id

            parent = bind_current_http_span_id("spn_original", trace_id="t1")
            try:
                first = await service.submit(OWNER, request_key="same", goal="同一目标", metadata={
                    "trace_id": "t1", "request_span_id": "forged", "identity_ref": {"session": "s1"},
                })
            finally:
                reset_current_http_span_id(parent)
            second = await service.submit(OWNER, request_key="same", goal="同一目标",
                                          metadata={"trace_id": "t2", "identity_ref": {"session": "s2"}})
            assert first.metadata["request_span_id"] == second.metadata["request_span_id"] == "spn_original"
            result = await service.wait(OWNER, first.task_ref, timeout_seconds=1)
            assert first.task_ref == second.task_ref == result.task_ref
            assert result.round.number == 1 and result.round.model_calls == 1
        finally:
            await service.aclose()
    asyncio.run(scenario())


def test_recovery_never_replays_unknown_dispatch_or_renews_round() -> None:
    """未声明可安全重试的未知工具调用等待明确继续，自动恢复保留原轮和原截止。"""
    async def scenario() -> None:
        model = ScriptModel(task_answer_turns(TaskFinish(answer="不应自动重调")))
        runner, store, _, clock, run = await setup_run(model)
        claimed = await store.claim(OWNER, run.task_ref, expected_revision=run.revision, claim_ref="old",
                                     now=clock(), lease_expires_at=clock() + timedelta(seconds=45))
        call = ToolCall(call_ref="call_unknown", tool_ref="knowledge.search", arguments_json="{}")
        snapshot = RuntimeSnapshot(
            root_ref=run.task_ref,
            deadline_unix=run.round.deadline_at.timestamp(),
            limits=run.round.limits,
            jobs=(RuntimeJob(
                job_ref=run.task_ref,
                goal=run.goal,
                messages=(
                    ModelMessage(role=MessageRole.SYSTEM, content_text="完成用户任务。"),
                    ModelMessage(role=MessageRole.USER, content_text=run.goal),
                    ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
                ),
                initial_message_count=2,
                calls=(CallRecord(call=call, attempts=1, execution_ref="execution_unknown"),),
            ),),
            model_calls=1,
            tool_calls=1,
        )
        call_input = TypeAdapter(TaskCallTool).dump_json(TaskCallTool(
            tool_ref=call.tool_ref, arguments={},
        )).decode()
        step = TaskStep(task_ref=run.task_ref, round_number=1, sequence=1, step_ref="execution_unknown_1", kind="tool",
                        state="dispatched", created_at=clock(), updated_at=clock(), input_json=call_input)
        running = claimed.model_copy(update={
            "round": claimed.round.model_copy(update={"model_calls": 1, "tool_calls": 1}),
            "runtime_state": TypeAdapter(RuntimeSnapshot).dump_json(snapshot).decode(),
        })
        await store.save(running, expected_revision=claimed.revision, claim_ref="old", step=step)
        clock.now += timedelta(seconds=46)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "tool_result_unknown"
        assert result.round.deadline_at == run.round.deadline_at
        assert result.round.model_calls == result.round.tool_calls == 1 and not model.requests
        recovered_step = next(step for step in store.journal[run.task_ref] if step.step_ref == "execution_unknown_1")
        assert recovered_step.state == "unknown" and recovered_step.input_json == call_input
    asyncio.run(scenario())


def test_lifecycle_start_schedules_durable_queued_task() -> None:
    """正式 astart 生命周期必须唤醒重启前已受理的 queued 任务。"""
    async def scenario() -> None:
        """不调用 submit，直接验证恢复枚举能启动已有目标。"""
        model = ScriptModel(task_answer_turns(TaskFinish(answer="恢复后完成。")))
        runner, store, authorization, clock, run = await setup_run(model)
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            await service.astart()
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert result.state is TaskState.COMPLETED and result.round.number == 1
            assert result.round.deadline_at == run.round.deadline_at
        finally:
            await service.aclose()
    asyncio.run(scenario())


class _BlockedModel:
    """让任务模型调用停在可控的异步点，供服务层等待/取消竞态测试使用。"""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    def validate_request(self, _request: ModelRequest) -> None:
        """测试只控制运行时等待，不放宽原生模型请求类型校验。"""

    async def generate_turn(self, _request: ModelRequest) -> ModelTurn:
        """等待测试显式放行，然后返回正常的原生助手结果。"""
        self.entered.set()
        await self.release.wait()
        return await task_answer_turn(_request, TaskFinish(answer="正常完成。"))


def test_foreground_authorization_consumes_wait_window() -> None:
    """核权不能在等待窗口之外另计；用受控时间和阻塞模型验证后台不被取消。"""
    async def scenario() -> None:
        model = _BlockedModel()
        runner, store, authorization, clock, run = await setup_run(model)
        service = TaskService(store, runner, authorization, clock=clock)
        ticks = iter((100, 106))
        try:
            with (patch("app.application.tasks.service.monotonic", side_effect=lambda: next(ticks, 106)),
                  patch("app.application.tasks.service.asyncio.wait", new_callable=AsyncMock,
                        return_value=(set(), set())) as waiting):
                await service.wait(OWNER, run.task_ref, timeout_seconds=10)
                assert waiting.await_args is not None
                assert waiting.await_args.kwargs["timeout"] == 4
                assert not service._workers[run.task_ref, run.round.number].cancelled()
        finally:
            model.release.set()
            await service.aclose()
    asyncio.run(scenario())


def test_explicit_task_cancel_returns_durable_cancelled_state_to_foreground_wait() -> None:
    """显式取消先持久化并取消 worker 后，服务层等待应读回取消态而非把 worker cancel 当作请求 cancel。"""
    async def scenario() -> None:
        model = _BlockedModel()
        runner, store, authorization, clock, run = await setup_run(model)
        service = TaskService(store, runner, authorization, clock=clock)
        waiter: asyncio.Task[TaskRun] | None = None
        try:
            waiter = asyncio.create_task(service.wait(OWNER, run.task_ref, timeout_seconds=10))
            await asyncio.wait_for(model.entered.wait(), timeout=2)
            current = await service.get(OWNER, run.task_ref)
            assert current.state is TaskState.RUNNING

            cancelled = await service.cancel(OWNER, run.task_ref, expected_revision=current.revision)
            assert cancelled.state is TaskState.CANCELLED
            observed = await asyncio.wait_for(waiter, timeout=2)
            assert observed.state is TaskState.CANCELLED
        finally:
            model.release.set()
            if waiter is not None and not waiter.done():
                waiter.cancel()
            if waiter is not None:
                with suppress(asyncio.CancelledError):
                    await waiter
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("interleaving", ("current", "cancel", "continue"))
def test_initial_authorization_denial_only_revokes_its_original_revision(interleaving: str) -> None:
    """旧轮拒绝只撤销原版本；另一实例的取消或明确继续不能被迟到裁决覆盖。"""
    async def scenario() -> None:
        model = ScriptModel()
        runner, store, authorization, clock, run = await setup_run(model)
        entered, release = asyncio.Event(), asyncio.Event()

        class DelayedDenial(Authorization):
            """让原排队轮的授权响应晚于另一实例已经提交的控制动作。"""

            async def authorize(self, current: TaskRun, *,
                                source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
                """只控制实际执行器的第一次授权读取，不替换存储或任务状态转换。"""
                assert current.state is TaskState.QUEUED and current.round.number == run.round.number
                entered.set()
                await release.wait()
                raise TaskAuthorizationDenied("authorization_revoked")

        runner.authorization = DelayedDenial()
        service = TaskService(store, runner, authorization, clock=clock)
        next_model = _BlockedModel()
        other = TaskService(
            store, TaskRunner(store, next_model, TaskToolBindings(()), authorization, clock=clock),
            authorization, clock=clock,
        )
        try:
            service._schedule(run)
            worker = service._workers[run.task_ref, run.round.number]
            await asyncio.wait_for(entered.wait(), timeout=2)
            if interleaving == "cancel":
                await other.cancel(OWNER, run.task_ref, expected_revision=run.revision)
            elif interleaving == "continue":
                paused = await store.control(
                    OWNER, run.task_ref, expected_revision=run.revision,
                    action="wait", now=clock(), reason="reauthorization_unavailable",
                )
                await other.continue_task(OWNER, run.task_ref, expected_revision=paused.revision,
                    round_number=paused.round.number, request_key="continue_test")
                await asyncio.wait_for(next_model.entered.wait(), timeout=2)
            before_reply = await store.get(OWNER, run.task_ref)
            release.set()
            observed = await asyncio.wait_for(worker, timeout=2)
            current = await store.get(OWNER, run.task_ref)
            if interleaving == "current":
                assert current.state is TaskState.REVOKED and current.reason == "authorization_revoked"
                assert current.revision == before_reply.revision + 1
            else:
                assert current == before_reply
                assert current.state is (TaskState.CANCELLED if interleaving == "cancel" else TaskState.RUNNING)
                assert current.round.number == (1 if interleaving == "cancel" else 2)
            assert observed.state is current.state and observed.round == current.round
            assert not model.requests
        finally:
            release.set()
            next_model.release.set()
            await other.aclose()
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_background", [False, True], ids=("foreground-only", "both-cancelled"))
def test_cancelling_foreground_wait_does_not_cancel_background_worker(cancel_background: bool) -> None:
    """前台取消必须传播；后台只接受显式取消，二者竞争也不能吞掉前台取消。"""
    async def scenario() -> None:
        model = _BlockedModel()
        runner, store, authorization, clock, run = await setup_run(model)
        service = TaskService(store, runner, authorization, clock=clock)
        waiter: asyncio.Task[TaskRun] | None = None
        try:
            waiter = asyncio.create_task(service.wait(OWNER, run.task_ref, timeout_seconds=10))
            await asyncio.wait_for(model.entered.wait(), timeout=2)
            worker = service._workers[run.task_ref, run.round.number]

            if cancel_background:
                current = await service.get(OWNER, run.task_ref)
                await service.cancel(OWNER, run.task_ref, expected_revision=current.revision)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            if cancel_background:
                assert (await service.get(OWNER, run.task_ref)).state is TaskState.CANCELLED
            else:
                assert not worker.done()
                model.release.set()
                completed = await asyncio.wait_for(
                    service.wait(OWNER, run.task_ref, timeout_seconds=2), timeout=3,
                )
                assert completed.state is TaskState.COMPLETED
        finally:
            model.release.set()
            if waiter is not None and not waiter.done():
                waiter.cancel()
            if waiter is not None:
                with suppress(asyncio.CancelledError):
                    await waiter
            await service.aclose()

    asyncio.run(scenario())


def test_foreground_wait_timeout_leaves_background_worker_running() -> None:
    """服务层等待到期只返回当前快照，不取消独立的后台 worker。"""
    async def scenario() -> None:
        model = _BlockedModel()
        runner, store, authorization, clock, run = await setup_run(model)
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            waiter = asyncio.create_task(service.wait(OWNER, run.task_ref, timeout_seconds=0.2))
            await asyncio.wait_for(model.entered.wait(), timeout=2)
            waiting = await asyncio.wait_for(waiter, timeout=2)
            worker = service._workers[run.task_ref, run.round.number]
            assert waiting.state is TaskState.RUNNING and not worker.done()

            model.release.set()
            completed = await asyncio.wait_for(
                service.wait(OWNER, run.task_ref, timeout_seconds=2), timeout=3,
            )
            assert completed.state is TaskState.COMPLETED
        finally:
            model.release.set()
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("error_type", "error_message"),
    [(RuntimeError, "unexpected_worker_failure"), (TimeoutError, "worker_timeout_failure")],
    ids=("runtime-error", "worker-timeout"),
)
def test_unexpected_worker_exception_propagates_from_foreground_wait(
    error_type: type[Exception], error_message: str,
) -> None:
    """worker 自身的未知异常仍传播，不能随任务取消分支一起吞掉。"""
    async def scenario() -> None:
        runner, store, authorization, clock, run = await setup_run(
            ScriptModel(task_answer_turns(TaskFinish(answer="该脚本不应执行。"))),
        )
        service = TaskService(store, runner, authorization, clock=clock)
        entered, release = asyncio.Event(), asyncio.Event()

        async def fail_worker() -> TaskRun:
            entered.set()
            await release.wait()
            raise error_type(error_message)

        service._workers[run.task_ref, run.round.number] = asyncio.create_task(fail_worker())
        try:
            waiter = asyncio.create_task(service.wait(OWNER, run.task_ref, timeout_seconds=2))
            await asyncio.wait_for(entered.wait(), timeout=2)
            release.set()
            with pytest.raises(error_type, match=error_message):
                await asyncio.wait_for(waiter, timeout=2)
        finally:
            release.set()
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ("recovery", "worker", "conflict", "cancelled"))
def test_background_failures_keep_safe_log_evidence(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, outcome: str,
) -> None:
    """真实调度回调沿用原请求 Trace 并保留安全位置；预期冲突和取消不产生失败日志。"""
    caplog.set_level(logging.ERROR)
    private_body = "synthetic private task failure body"

    async def scenario() -> TaskRun:
        runner, store, authorization, clock, run = await setup_run(ScriptModel())
        wake = asyncio.Event()
        service = TaskService(store, runner, authorization, clock=clock, recovery_wake=wake)
        if outcome == "recovery":
            async def fail_scan() -> None:
                assert not wake.is_set()
                service._closed = True
                raise RuntimeError(private_body)

            monkeypatch.setattr(service, "_recover_pending", fail_scan)
            wake.set()
            await service._recovery_loop()
        else:
            async def fail_worker(scheduled: TaskRun) -> TaskRun:
                assert scheduled == run
                raise TaskConflict(private_body) if outcome == "conflict" else RuntimeError(private_body)

            monkeypatch.setattr(runner, "run", fail_worker)
            service._schedule(run)
            worker = service._workers[run.task_ref, run.round.number]
            if outcome == "cancelled":
                worker.cancel()
            with suppress(Exception, asyncio.CancelledError):
                await worker
            assert (run.task_ref, run.round.number) not in service._workers
        return run

    run = asyncio.run(scenario())
    records = [record for record in caplog.records if record.name in {
        "app.application.tasks.service", "app.observability.diagnostic"}]
    if outcome in {"conflict", "cancelled"}:
        assert not records
        return
    assert len(records) == 1
    line = JsonRedactingFormatter().format(records[0])
    record = json.loads(line)
    assert record["event_name"] == "internal.failure" and record["status"] == "failed"
    assert record["operation_id"] == ("task.recovery" if outcome == "recovery" else "task.execution")
    assert private_body not in line and record["exception"]["message"] == "exception_details_withheld"
    locations = json.loads(record["exception"]["traceback"])["causes"]
    assert locations[-1]["function"] == ("fail_scan" if outcome == "recovery" else "fail_worker")
    if outcome == "worker":
        assert record["context"]["agent_task_ref"] == run.task_ref
        assert record["trace_id"] == run.metadata["trace_id"]
    assert validate_application_retained_logs_v1(
        service_code="backend", stdout=line + "\n", stderr="").record_count == 1
