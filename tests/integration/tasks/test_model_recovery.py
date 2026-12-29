"""真实 PostgreSQL journal 验证原生模型派发与任务恢复边界。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import JsonValue, TypeAdapter

from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind, record_external_dispatch
from agent_contracts.runtime.model_output import emit_model_content
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.runtime.tool_catalog import ToolOperation, define_tool
from agent_contracts.tasks.models import TaskAnswer, TaskCallTool, TaskObservation
from agent_contracts.tasks.outputs import DocumentOutput
from agent_contracts.tasks.sources import TaskSourceBinding
from agent_runtime.errors import ModelResponseInvalid, RuntimeExecutionInterrupted
from agent_runtime.state import JobStatus, RuntimeEvent, RuntimeJob, RuntimeSnapshot
from app.application.tasks.errors import TaskAuthorizationDenied, TaskConflict, TaskStreamCursorExpired
from app.application.tasks.models import TaskRun, TaskState, TaskStep
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.runtime_journal import ApplicationRuntimeJournal
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.conversation_store.validation import validate_durable_records
from app.infrastructure.task_store.answer_stream import read_answer
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from tests.integration.tasks.row_support import require_row
from tests.integration.tasks.support import _NOW, _OWNER, AnswerModel, _run, collect_answer_stream
from tests.unit.tasks.support import ScriptModel, Tool, native_assistant_turn, native_tool_turn, tool_object

pytestmark = pytest.mark.anyio
_CALL = TypeAdapter(TaskCallTool)
_OBSERVATION = TypeAdapter(TaskObservation)
_SNAPSHOT = TypeAdapter(RuntimeSnapshot)
_GENERATION = "generation_native_runtime"


class _Clock:
    """以固定时刻推进租约，执行截止始终沿用原任务轮。"""

    def __init__(self) -> None:
        self.now = _NOW

    def __call__(self) -> datetime:
        return self.now

    def elapse_lease(self) -> None:
        self.now += timedelta(seconds=46)


class _Authorization:
    async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
        """集成夹具固定允许原 owner，数据库仍验证真实来源和租约。"""


def _turn(call_ref: str, tool_ref: str, arguments: dict[str, object]) -> ModelTurn:
    """构造包含单个工具调用的原生 assistant 轮次。"""
    return _turn_batch((call_ref, tool_ref, arguments))


def _turn_batch(*calls: tuple[str, str, dict[str, object]]) -> ModelTurn:
    """保留原生单轮多工具调用次序，供工具屏障制造可达的并发轨迹。"""
    return ModelTurn(
        message=ModelMessage(
            role=MessageRole.ASSISTANT,
            tool_calls=tuple(
                (
                    ToolCall(
                        call_ref=call_ref,
                        tool_ref=tool_ref,
                        arguments_json=json.dumps(arguments, ensure_ascii=False, allow_nan=False),
                    )
                    for call_ref, tool_ref, arguments in calls
                )
            ),
        )
    )


def _tool_reply(request: ModelRequest, call_ref: str) -> str | None:
    return next(
        (
            message.content_text
            for message in request.messages
            if message.role is MessageRole.TOOL and message.tool_call_ref == call_ref
        ),
        None,
    )


async def _record_dispatch(request: ModelRequest) -> None:
    """脚本端口按 NativeModelGateway 的外呼前顺序登记完整请求摘要。"""
    payload = json.dumps(asdict(request), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    await record_external_dispatch(
        ExternalCallDispatch(
            kind=ExternalCallKind.MODEL,
            invocation_ref="model_" + uuid4().hex,
            request_digest=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        )
    )


def _store(
    database: PostgresConversationStore, clock: _Clock
) -> tuple[PostgresTaskStore, PostgresTaskStore]:
    backend = PostgresTaskStore(database.database, clock=clock)
    return (backend, backend)


async def _reopen(
    database: PostgresConversationStore, clock: _Clock
) -> tuple[PostgresConversationStore, PostgresTaskStore, PostgresTaskStore]:
    """新仓储核对安装身份，并以离线合同显式校验全部持久记录。"""
    reopened = PostgresConversationStore(
        database.database, storage_generation=database.database.profile.storage_generation
    )
    await reopened.astart()
    async with reopened.database.transaction(read_only=True) as connection:
        await validate_durable_records(connection)
    backend, store = _store(reopened, clock)
    return (reopened, backend, store)


class _SignalingSaveStore(PostgresTaskStore):
    """只在真实工具步 durable 后发出通知，不读取或改写任务数据。"""

    def __init__(self, inner: PostgresTaskStore, matches: Callable[[TaskRun, TaskStep | None], bool]) -> None:
        super().__init__(inner._database, clock=inner._clock, message_writer=inner._message_writer)
        self._inner = inner
        self._matches = matches
        self.entered = asyncio.Event()

    async def save(
        self, run: TaskRun, *, expected_revision: int, claim_ref: str | None, step: TaskStep | None = None
    ) -> TaskRun:
        saved = await self._inner.save(run, expected_revision=expected_revision, claim_ref=claim_ref, step=step)
        if self._matches(saved, step):
            self.entered.set()
        return saved


async def _cancel(worker: asyncio.Task[TaskRun]) -> None:
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker


def _model_step(steps: tuple[TaskStep, ...], trace_id: str) -> TaskStep:
    return next(
        step for step in steps if step.kind == "model" and json.loads(step.input_json).get("trace_id") == trace_id
    )


def _child(snapshot: RuntimeSnapshot) -> RuntimeJob:
    return next(job for job in snapshot.jobs if job.parent_ref is not None)


class _InterruptibleFinishModel(AnswerModel):
    """首轮可在外呼登记前或登记后被取消；后续原生调用交付一个简单结果。"""

    def __init__(self, phase: str) -> None:
        super().__init__()
        self.phase = phase
        self.requests: list[ModelRequest] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    def validate_request(self, request: ModelRequest) -> None:
        """由 ModelRequest 本身及产品 projection 保证原生输入闭合。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        if not request.tools:
            await _record_dispatch(request)
            return await self.generate_answer(request)
        first = len(self.requests) == 1
        if first:
            if self.phase == "before_dispatch":
                self.entered.set()
                await self.release.wait()
            await _record_dispatch(request)
            if self.phase == "after_dispatch":
                self.entered.set()
                await self.release.wait()
        else:
            await _record_dispatch(request)
        return await self.answer_turn(request, "原生恢复完成。", call_ref="root_finish")


class _StreamingBodyModel:
    """真实发布正文后保持上游未结束，允许取消进程并换用全新模型实例恢复。"""

    def __init__(self, body: str) -> None:
        self.body = body
        self.requests: list[ModelRequest] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    def validate_request(self, request: ModelRequest) -> None:
        """产品请求值已约束模型输入，夹具只控制上游完成时点。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        await _record_dispatch(request)
        if any(tool.tool_ref == "knowledge.search" for tool in request.tools) and not any(
            message.role is MessageRole.TOOL for message in request.messages
        ):
            return _turn("read", "knowledge.search", {})
        if any(tool.tool_ref == "task.prepare_answer" for tool in request.tools):
            return _turn(
                "prepare", "task.prepare_answer", {"citation_ids": [], "direct_quotes": [], "calculations": []}
            )
        await emit_model_content(self.body)
        self.entered.set()
        await self.release.wait()
        return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=self.body))


@pytest.mark.parametrize("protected", [False, True])
async def test_mid_body_restart_discards_committed_draft_and_keeps_original_budget(
    conversation_database: PostgresConversationStore, protected: bool,
) -> None:
    """普通聊天可读增量，有依据的正文不发布草稿。换进程不复用旧正文或重置原预算。"""
    clock = _Clock()
    _backend, store = _store(conversation_database, clock)
    admitted = await store.admit(_run())
    first = _StreamingBodyModel("中断前的草稿内容。" * 30)

    async def evidence(_context: TaskToolContext) -> TaskObservation:
        """真实采用观察后开放依据准备，保留已冻结声明的中断恢复覆盖。"""
        return TaskObservation(tool_ref="knowledge.search", status="success", text="已读取资料。", data={"value": 1})

    tools = TaskToolBindings((Tool(evidence),) if protected else ())
    worker = asyncio.create_task(
        TaskRunner(store, first, tools, _Authorization(), clock=clock).run(admitted)
    )
    await asyncio.wait_for(first.entered.wait(), timeout=3)
    async with conversation_database.database.transaction() as connection:
        original_page = await collect_answer_stream(connection, admitted.task_ref, 1, None)
    assert not worker.done() and (not original_page.terminal)
    old_cursor = None
    if protected:
        assert not original_page.events
    else:
        assert [event.event_type for event in original_page.events] == ["answer.started", "answer.delta"]
        assert original_page.events[-1].delta_text is not None
        assert original_page.events[-1].delta_text in first.body
        old_cursor = original_page.events[-1].event_id
    await _cancel(worker)
    interrupted = await store.get(_OWNER, admitted.task_ref)
    assert interrupted.round.model_calls == (3 if protected else 1)
    clock.elapse_lease()
    reopened, _restored_backend, restored_store = await _reopen(conversation_database, clock)
    second = _StreamingBodyModel("重启后独立生成的正式正文。" * 30)
    restored = asyncio.create_task(
        TaskRunner(restored_store, second, tools, _Authorization(), clock=clock).run(
            admitted
        )
    )
    try:
        if protected:
            await asyncio.wait_for(second.entered.wait(), timeout=3)
            async with reopened.database.transaction() as connection:
                fresh = await collect_answer_stream(connection, admitted.task_ref, 1, None)
            assert not fresh.events
    finally:
        second.release.set()
    result = await restored
    assert len(first.requests) == interrupted.round.model_calls
    if protected:
        # 依据已冻结，只续写无工具的正文；恢复前后都不泄漏未经校验的草稿。
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == second.body
        assert len(second.requests) == 1 and not second.requests[0].tools
        assert result.round.model_calls == 4 and result.round.tool_calls == 2
    else:
        # 普通模型轮仍有动作选择权，已外呼但结果未知时不得猜测并重放。
        assert result.state is TaskState.WAITING_INPUT and result.reason == "model_result_unknown"
        assert result.result is None and not second.requests and result.round.model_calls == 1
        async with reopened.database.transaction() as connection:
            with pytest.raises(TaskStreamCursorExpired):
                await read_answer(connection, admitted.task_ref, 1, old_cursor)
    assert result.round.deadline_at == interrupted.round.deadline_at
    assert result.round.limits == interrupted.round.limits
    async with reopened.database.transaction() as connection:
        settled = await read_answer(connection, admitted.task_ref, 1, None)
        assert settled.terminal and [event.event_type for event in settled.events] == ["round.finished"]
        assert not await connection.fetch_all("SELECT text_chars FROM agent_task_answer_streams WHERE text_chars <> 0")
        await validate_task_records(connection)


async def test_root_model_interrupted_before_dispatch_resumes_with_original_budget_and_deadline(
    conversation_database: PostgresConversationStore
) -> None:
    """模型开始后取消且未外呼；恢复沿用原预算与绝对截止，重新读取本次生成的时间。"""
    clock = _Clock()
    backend, store = _store(conversation_database, clock)
    admitted = await store.admit(_run())
    model = _InterruptibleFinishModel("before_dispatch")
    worker = asyncio.create_task(
        TaskRunner(store, model, TaskToolBindings(()), _Authorization(), clock=clock).run(admitted)
    )
    await asyncio.wait_for(model.entered.wait(), timeout=2)
    await _cancel(worker)
    interrupted = await store.get(_OWNER, admitted.task_ref)
    before_steps = await store.steps(_OWNER, admitted.task_ref)
    before_model = _model_step(before_steps, admitted.task_ref)
    assert interrupted.state is TaskState.RUNNING
    assert interrupted.round.model_calls == 1
    assert before_model.state == "dispatched" and (not before_model.dispatches)
    original_deadline, original_limits = (interrupted.round.deadline_at, interrupted.round.limits)
    clock.elapse_lease()
    reopened, restored_backend, restored_store = await _reopen(conversation_database, clock)
    assert await restored_backend.get(_OWNER, admitted.task_ref) == interrupted
    result = await TaskRunner(restored_store, model, TaskToolBindings(()), _Authorization(), clock=clock).run(
        admitted
    )
    assert result.state is TaskState.COMPLETED
    assert len(model.requests) == 2
    for request, expected_time in zip(model.requests, (_NOW, clock()), strict=True):
        observation = request.host_observation
        assert observation is not None and observation.tool_ref == "time_calibration"
        context = json.loads(observation.content_text.splitlines()[0])
        assert datetime.fromisoformat(context["current_time"]["at"]) == expected_time
        assert context["current_time"]["zone"] == interrupted.round.time_calibration.configuration.timezone
        assert context["configuration_revision"] == interrupted.round.time_calibration.revision
    original, resumed = model.requests
    assert original.host_observation != resumed.host_observation
    assert resumed == replace(original, host_observation=resumed.host_observation)
    assert not any(tool.tool_ref == "task.prepare_answer" for tool in model.requests[-1].tools)
    assert result.round.model_calls == 2 and result.round.tool_calls == 0
    assert result.round.deadline_at == original_deadline and result.round.limits == original_limits
    after_steps = await restored_store.steps(_OWNER, admitted.task_ref)
    closed = _model_step(after_steps, admitted.task_ref)
    assert closed.state == "completed" and closed.error_code == "model_not_dispatched"
    assert not closed.dispatches
    assert len([step for step in after_steps if step.kind == "model"]) == 2
    async with reopened.database.transaction() as connection:
        await validate_task_records(connection)


async def test_root_model_interrupted_after_real_dispatch_waits_without_recalling_model(
    conversation_database: PostgresConversationStore
) -> None:
    """外呼前登记已真实写库；租约回收后保留 unknown 并停止，不能重复调用模型。"""
    clock = _Clock()
    _backend, store = _store(conversation_database, clock)
    admitted = await store.admit(_run())
    model = _InterruptibleFinishModel("after_dispatch")
    worker = asyncio.create_task(
        TaskRunner(store, model, TaskToolBindings(()), _Authorization(), clock=clock).run(admitted)
    )
    await asyncio.wait_for(model.entered.wait(), timeout=2)
    await _cancel(worker)
    interrupted = await store.get(_OWNER, admitted.task_ref)
    before_model = _model_step(await store.steps(_OWNER, admitted.task_ref), admitted.task_ref)
    assert interrupted.round.model_calls == 1
    assert before_model.state == "dispatched" and len(before_model.dispatches) == 1
    original_deadline = interrupted.round.deadline_at
    clock.elapse_lease()
    reopened, restored_backend, restored_store = await _reopen(conversation_database, clock)
    assert await restored_backend.get(_OWNER, admitted.task_ref) == interrupted
    result = await TaskRunner(restored_store, model, TaskToolBindings(()), _Authorization(), clock=clock).run(
        admitted
    )
    assert result.state is TaskState.WAITING_INPUT and result.reason == "model_result_unknown"
    assert result.round.model_calls == 1 and result.round.deadline_at == original_deadline
    assert len(model.requests) == 1
    closed = _model_step(await restored_store.steps(_OWNER, admitted.task_ref), admitted.task_ref)
    assert closed.state == "unknown" and closed.error_code == "model_result_unknown"
    assert len(closed.dispatches) == 1
    async with reopened.database.transaction() as connection:
        await validate_task_records(connection)


class _DelegationModel(AnswerModel):
    """原生父模型等待一个可恢复或结果未知的真实子任务。"""

    def __init__(self, root_ref: str, child_phase: str, *, finish_before_wait: bool = False) -> None:
        super().__init__()
        self.root_ref, self.child_phase = (root_ref, child_phase)
        self.finish_before_wait = finish_before_wait
        self.requests: list[ModelRequest] = []
        self.root_requests: list[ModelRequest] = []
        self.child_requests: list[ModelRequest] = []
        self.child_entered = asyncio.Event()
        self.child_dispatched = asyncio.Event()
        self.child_release = asyncio.Event()
        self.wait_statuses: list[str] = []

    def validate_request(self, request: ModelRequest) -> None:
        """验证由原生 ModelRequest 与执行器的工具批次约束负责。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        if not request.tools:
            await _record_dispatch(request)
            return await self.generate_answer(request)
        if request.trace_id == self.root_ref:
            self.root_requests.append(request)
            delegated = _tool_reply(request, "root_delegate")
            if delegated is None:
                await _record_dispatch(request)
                return _turn("root_delegate", "agent.delegate", {"role": "reader", "goal": "完成子任务"})
            if self.finish_before_wait:
                await _record_dispatch(request)
                if _tool_reply(request, "root_child_barrier") is None:
                    return _turn("root_child_barrier", "test.child_dispatch_barrier", {})
                return await self.answer_turn(request, "已完成父级交付。", call_ref="root_prepare")
            waited = _tool_reply(request, "root_wait")
            child_ref = json.loads(delegated)["job_ref"]
            if waited is None:
                await _record_dispatch(request)
                return _turn("root_wait", "agent.wait", {"job_ref": child_ref})
            self.wait_statuses.append(str(json.loads(waited)["status"]))
            await _record_dispatch(request)
            return await self.answer_turn(request, "已处理子任务状态。", call_ref="root_finish")
        self.child_requests.append(request)
        if self.child_phase in {"before_dispatch", "after_dispatch"}:
            first = len(self.child_requests) == 1
            if first:
                if self.child_phase == "before_dispatch":
                    self.child_entered.set()
                    await self.child_release.wait()
                await _record_dispatch(request)
                if self.child_phase == "after_dispatch":
                    self.child_entered.set()
                    self.child_dispatched.set()
                    await self.child_release.wait()
            else:
                await _record_dispatch(request)
            return await self.answer_turn(request, "子任务已结束。", call_ref="child_finish")
        self.child_entered.set()
        await _record_dispatch(request)
        return _turn("child_fail", "test.failure", {})


class _ChildDispatchBarrier:
    """等待 child 外呼登记完成；工具等待不占有模型许可。"""

    definition = define_tool(
        tool_ref="test.child_dispatch_barrier",
        description="等待子模型的派发事实写入 PostgreSQL。",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        owner=__name__,
        category="local",
        operations=(
            ToolOperation(
                "execute", effect="external_read", authorization="task", recovery="block_unknown", delegatable=False
            ),
        ),
    )

    def __init__(self, dispatched: asyncio.Event) -> None:
        self._dispatched = dispatched

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        await self._dispatched.wait()
        return TaskObservation(tool_ref=self.definition.tool_ref, status="success", text="子模型派发已登记。",
                               data={"dispatched": True})


@pytest.mark.parametrize("child_phase", ("before_dispatch", "after_dispatch"))
async def test_child_model_restart_distinguishes_zero_dispatch_from_unknown_dispatch(
    conversation_database: PostgresConversationStore, child_phase: str
) -> None:
    """子模型取消前是否登记外呼决定安全续跑或阻断；父级可观察终态且不重复未知调用。"""
    clock = _Clock()
    _backend, store = _store(conversation_database, clock)
    admitted = await store.admit(_run())
    model = _DelegationModel(admitted.task_ref, child_phase)
    signal = _SignalingSaveStore(
        store,
        lambda _run, step: step is not None
        and step.kind == "tool"
        and (_CALL.validate_json(step.input_json).tool_ref == "agent.wait"),
    )
    worker = asyncio.create_task(
        TaskRunner(
            signal, model, TaskToolBindings(()), _Authorization(), clock=clock, model_semaphore=asyncio.Semaphore(2)
        ).run(admitted)
    )
    await asyncio.wait_for(asyncio.gather(model.child_entered.wait(), signal.entered.wait()), timeout=3)
    await _cancel(worker)
    interrupted = await store.get(_OWNER, admitted.task_ref)
    snapshot = _SNAPSHOT.validate_json(interrupted.runtime_state or "{}")
    child_before = _child(snapshot)
    assert interrupted.state is TaskState.RUNNING and child_before.status is JobStatus.RUNNING
    assert child_before.model_inflight
    child_step_before = _model_step(await store.steps(_OWNER, admitted.task_ref), child_before.job_ref)
    assert child_step_before.state == "dispatched"
    assert len(child_step_before.dispatches) == (0 if child_phase == "before_dispatch" else 1)
    original_deadline, original_limits = (interrupted.round.deadline_at, interrupted.round.limits)
    original_counts = interrupted.round.model_calls
    clock.elapse_lease()
    reopened, _restored_backend, restored_store = await _reopen(conversation_database, clock)
    result = await TaskRunner(restored_store, model, TaskToolBindings(()), _Authorization(), clock=clock).run(
        admitted
    )
    final_snapshot = _SNAPSHOT.validate_json(result.runtime_state or "{}")
    final_child = final_snapshot.job(child_before.job_ref)
    if child_phase == "before_dispatch":
        assert result.state is TaskState.COMPLETED
    else:
        assert result.state is TaskState.WAITING_INPUT and result.reason == "evidence_incomplete"
    assert result.round.deadline_at == original_deadline and result.round.limits == original_limits
    assert model.wait_statuses == ["completed" if child_phase == "before_dispatch" else "blocked"]
    if child_phase == "before_dispatch":
        assert len(model.child_requests) == 2
        assert final_child.status is JobStatus.COMPLETED
        steps = await restored_store.steps(_OWNER, admitted.task_ref)
        child_model_steps = [
            step
            for step in steps
            if step.kind == "model" and json.loads(step.input_json).get("trace_id") == child_before.job_ref
        ]
        assert len(child_model_steps) == 2
        assert child_model_steps[0].state == "completed" and child_model_steps[0].error_code == "model_not_dispatched"
        assert not child_model_steps[0].dispatches
        assert child_model_steps[-1].state == "completed" and child_model_steps[-1].dispatches
        assert result.round.model_calls == original_counts + 2
    else:
        assert len(model.child_requests) == 1
        assert final_child.status is JobStatus.BLOCKED and final_child.reason == "model_result_unknown"
        assert result.round.model_calls == original_counts + 1
        closed = _model_step(await restored_store.steps(_OWNER, admitted.task_ref), child_before.job_ref)
        assert closed.state == "unknown" and closed.error_code == "model_result_unknown"
        assert len(closed.dispatches) == 1
    async with reopened.database.transaction() as connection:
        await validate_task_records(connection)


class _PausedSaveStore(PostgresTaskStore):
    """在指定 PostgreSQL save 已提交后暂停调用者，模拟提交后进程立即消失。"""

    def __init__(self, inner: PostgresTaskStore, matches: Callable[[TaskRun, TaskStep | None], bool]) -> None:
        super().__init__(inner._database, clock=inner._clock, message_writer=inner._message_writer)
        self._inner = inner
        self._matches = matches
        self.entered, self.release = (asyncio.Event(), asyncio.Event())
        self._paused = False

    async def save(
        self, run: TaskRun, *, expected_revision: int, claim_ref: str | None, step: TaskStep | None = None
    ) -> TaskRun:
        saved = await self._inner.save(run, expected_revision=expected_revision, claim_ref=claim_ref, step=step)
        if not self._paused and self._matches(saved, step):
            self._paused = True
            self.entered.set()
            await self.release.wait()
        return saved


async def test_invalid_final_response_retries_once_across_restarts(
    conversation_database: PostgresConversationStore,
) -> None:
    """失败回执落库后可恢复一次正文生成。纠正调用派发后中断时保留未知结果。"""
    class RejectBody(ScriptModel):
        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            await _record_dispatch(request)
            if request.tools:
                return await super().generate_turn(request)
            raise ModelResponseInvalid(ModelResponseInvalid.reason)

    clock = _Clock()
    _, store = _store(conversation_database, clock)
    admitted = await store.admit(_run().model_copy(update={"goal": "请写测试文档。"}))
    tools = TaskToolBindings(())
    first = RejectBody(native_tool_turn(("task.prepare_document", {
        "document": {"title": "草稿", "counts": [], "headings": []},
        "citation_ids": [], "direct_quotes": [], "calculations": [],
    })))
    pause = _PausedSaveStore(store, lambda _, step: step is not None and step.error_code == ModelResponseInvalid.reason)
    worker = asyncio.create_task(TaskRunner(pause, first, tools, _Authorization(), clock=clock).run(admitted))
    try:
        await asyncio.wait_for(pause.entered.wait(), timeout=3)
    finally:
        await _cancel(worker)
    clock.elapse_lease()
    _, _, restored = await _reopen(conversation_database, clock)
    second = _StreamingBodyModel("# 草稿\n\n尚未生成完整正文。")
    worker = asyncio.create_task(TaskRunner(restored, second, tools, _Authorization(), clock=clock).run(admitted))
    try:
        await asyncio.wait_for(second.entered.wait(), timeout=3)
        request, = second.requests
        assert not request.tools and any(m.role is MessageRole.SYSTEM and "上一份回复" in m.content_text
                                         for m in request.messages)
    finally:
        await _cancel(worker)
    clock.elapse_lease()
    _, _, restored = await _reopen(conversation_database, clock)
    last = ScriptModel()
    result = await TaskRunner(restored, last, tools, _Authorization(), clock=clock).run(admitted)
    assert result.state is TaskState.WAITING_INPUT and result.reason == "model_result_unknown" and not last.requests
    assert result.round.model_calls == 3 and result.round.tool_calls == 1
    assert result.round.deadline_at == admitted.round.deadline_at
    steps = await restored.steps(_OWNER, admitted.task_ref)
    assert [(s.state, s.error_code) for s in steps if s.kind == "model" and s.error_code] == [
        ("completed", ModelResponseInvalid.reason), ("unknown", "model_result_unknown"),
    ]


async def test_committed_document_line_edits_resume_on_the_original_draft(
    conversation_database: PostgresConversationStore,
) -> None:
    """两处数量依次纠错；第二次回复入库后重开仓储，复原文档且不再调用模型。"""
    clock = _Clock()
    _, store = _store(conversation_database, clock)
    admitted = await store.admit(_run().model_copy(update={"goal": "请写试算草稿，正文共两段。"}))
    lines = ["# 草稿", "", "原文载明面值为100元。", "原文载明费率为5%。", "", "其他说明。  ", ""]
    final = ["面值待业务确认。", "费率待业务确认。"]
    attempts: list[str] = []

    def revise(request: ModelRequest) -> ModelTurn:
        feedback = tool_object(request, "answer_feedback")
        line, ref = feedback["replace_line"], feedback["draft_ref"]
        assert line == 3 + len(attempts) and isinstance(line, int) and isinstance(ref, str) and ref not in attempts
        attempts.append(ref)
        edit = json.dumps({"draft_ref": ref, "replacement": final[line - 3]}, ensure_ascii=False)
        return native_assistant_turn(edit if line == 3 else f"```json\n{edit}\n```")

    model = ScriptModel(native_tool_turn(("task.prepare_document",
        {"document": {"title": "草稿", "headings": ["草稿"],
                      "counts": [{"kind": "paragraphs", "value": 2, "source": "正文共两段"}]},
         "citation_ids": [], "direct_quotes": [], "calculations": []})),
                        native_assistant_turn("\r\n".join(lines)), revise, revise)

    def second_edit_saved(current: TaskRun, step: TaskStep | None) -> bool:
        return (step is not None and step.kind == "model" and step.state == "completed"
                and current.round.model_calls == 4)

    pause = _PausedSaveStore(store, second_edit_saved)
    worker = asyncio.create_task(TaskRunner(pause, model, TaskToolBindings(()), _Authorization(), clock=clock)
                                 .run(admitted))
    try:
        await asyncio.wait_for(pause.entered.wait(), timeout=3)
    finally:
        await _cancel(worker)
    async with conversation_database.database.transaction(read_only=True) as connection:
        stream = await collect_answer_stream(connection, admitted.task_ref, 1, None)
        assert not any("draft_ref" in (event.delta_text or "") for event in stream.events)
    clock.elapse_lease()
    reopened, _, restored = await _reopen(conversation_database, clock)
    resumed_model = ScriptModel()
    runner = TaskRunner(restored, resumed_model, TaskToolBindings(()), _Authorization(), clock=clock)
    result = await runner.run(admitted)
    assert result.result and isinstance(output := result.result.outputs[0], DocumentOutput)
    # 交付沿用正式 Markdown 的 LF 规范，原有空行、行末空格和末尾换行均保留。
    assert output.markdown == "\n".join([*lines[:2], *final, *lines[4:]])
    assert result.round.model_calls == 4 and result.round.tool_calls == 1 and not resumed_model.requests
    async with reopened.database.transaction(read_only=True) as connection:
        await validate_task_records(connection)


@pytest.mark.parametrize("case", ("valid", "invalid-citation", "revoked-before-validation", "revoked-after-validation"))
async def test_committed_body_restart_reuses_original_text_and_validates_before_delivery(
    conversation_database: PostgresConversationStore, case: str
) -> None:
    """重开数据库采用已提交正文；错误引用或校验前后撤权均不能交付，也不能重发模型。"""
    clock = _Clock()
    _backend, inner_store = _store(conversation_database, clock)
    run = _run()
    run = run.model_copy(
        update={"round": run.round.model_copy(update={"limits": replace(run.round.limits, model_calls=1)})}
    )
    admitted = await inner_store.admit(run)
    body = "含有未声明来源的正文。[^unknown]" if case == "invalid-citation" else "已经生成且持久化的完整正文。"
    first = _StreamingBodyModel(body)
    first.release.set()

    def body_saved(current: TaskRun, step: TaskStep | None) -> bool:
        if step is None or step.kind != "model" or step.state != "completed" or (current.runtime_state is None):
            return False
        root = _SNAPSHOT.validate_json(current.runtime_state).job(current.task_ref)
        return root.messages[-1].content_text == body and (not root.model_inflight) and (not root.calls)

    pause = _PausedSaveStore(inner_store, body_saved)
    worker = asyncio.create_task(
        TaskRunner(pause, first, TaskToolBindings(()), _Authorization(), clock=clock).run(admitted)
    )
    try:
        await asyncio.wait_for(pause.entered.wait(), timeout=3)
    finally:
        await _cancel(worker)
    durable = await inner_store.get(_OWNER, admitted.task_ref)
    assert durable.round.model_calls == len(first.requests) == 1
    clock.elapse_lease()
    reopened, _restored_backend, restored_store = await _reopen(conversation_database, clock)
    second = _StreamingBodyModel("不应重新生成的正文。")
    second.release.set()

    class CurrentAuthorization(_Authorization):
        """仅在恢复取得执行权后撤权，覆盖校验开始前和校验返回后的两个采用边界。"""

        revoked = False

        async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
            if self.revoked or (case == "revoked-before-validation" and run.state is TaskState.RUNNING):
                raise TaskAuthorizationDenied("source_revoked")

    authorization = CurrentAuthorization()
    validated: list[str] = []

    class Validator:
        """记录实际校验的耐久正文，并模拟慢校验期间来源授权失效。"""

        async def validate(self, answer: TaskAnswer, observations: tuple[TaskObservation, ...]) -> tuple[str, ...]:
            validated.append(answer.text)
            authorization.revoked = case == "revoked-after-validation"
            return ()

    result = await TaskRunner(
        restored_store, second, TaskToolBindings(()), authorization, validator=Validator(), clock=clock
    ).run(admitted)
    assert not second.requests
    assert result.round.model_calls == 1 and result.round.tool_calls == 0
    assert result.round.deadline_at == durable.round.deadline_at and result.round.limits == durable.round.limits
    assert validated == ([body] if case in {"valid", "revoked-after-validation"} else [])
    if case == "valid":
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == body
    elif case == "invalid-citation":
        assert result.state is TaskState.WAITING_INPUT and result.result is None
        steps = await restored_store.steps(_OWNER, admitted.task_ref)
        assert any(step.kind == "validation" and "citation_unknown" in (step.result_json or "") for step in steps)
    else:
        assert result.state is TaskState.REVOKED and result.result is None
        assert result.reason == "authorization_revoked"
    async with reopened.database.transaction() as connection:
        page = await collect_answer_stream(connection, admitted.task_ref, 1, None)
        if result.state is TaskState.REVOKED:
            assert result.runtime_state is None and (not page.events)
            head = await connection.fetch_one(
                "SELECT closed,text_chars FROM agent_task_answer_streams WHERE task_ref=%s AND round_number=1",
                (admitted.task_ref,),
            )
            assert require_row(head)["closed"] == 1 and require_row(head)["text_chars"] == 0
        else:
            assert page.terminal
        await validate_task_records(connection)


@pytest.mark.parametrize("committed", (False, True), ids=("before-commit", "after-commit"))
async def test_finalization_interruption_does_not_duplicate_delivery(
    conversation_database: PostgresConversationStore, monkeypatch: pytest.MonkeyPatch, committed: bool,
) -> None:
    """模拟终态写入前或提交后回执丢失，重开数据库且只交付一次。"""
    clock = _Clock()
    _, store = _store(conversation_database, clock)
    admitted = await store.admit(_run())
    body = "首段为合成联调数据。\n唯一尾段 3188。"
    model = _StreamingBodyModel(body)
    model.release.set()
    saved = ApplicationRuntimeJournal.save
    validations: list[str] = []

    class Validator:
        """记录每次校验，允许尚未落库的核验被重放。"""

        async def validate(self, answer: TaskAnswer, observations: tuple[TaskObservation, ...]) -> tuple[str, ...]:
            validations.append(answer.text)
            return ()

    async def interrupt(journal: ApplicationRuntimeJournal, snapshot: RuntimeSnapshot, event: RuntimeEvent) -> None:
        if event.kind != "job_finished":
            return await saved(journal, snapshot, event)
        if committed:
            await saved(journal, snapshot, event)
        raise OSError("synthetic_receipt_lost")

    with monkeypatch.context() as patch:
        patch.setattr(ApplicationRuntimeJournal, "save", interrupt)
        with pytest.raises(RuntimeExecutionInterrupted, match="journal_commit_unknown"):
            await TaskRunner(store, model, TaskToolBindings(()), _Authorization(), validator=Validator(),
                             clock=clock).run(admitted)
    current = await store.get(_OWNER, admitted.task_ref)
    assert current.state is TaskState.RUNNING and current.runtime_state is not None
    assert len(model.requests) == current.round.model_calls == 1
    root = _SNAPSHOT.validate_json(current.runtime_state).job(admitted.task_ref)
    assert root.status is (JobStatus.COMPLETED if committed else JobStatus.RUNNING)
    clock.elapse_lease()
    reopened, _, restored = await _reopen(conversation_database, clock)
    second = _StreamingBodyModel("禁止重发")
    second.release.set()
    result = await TaskRunner(restored, second, TaskToolBindings(()), _Authorization(), validator=Validator(),
                              clock=clock).run(admitted)
    assert not second.requests and result.round.model_calls == 1
    assert validations == [body] * (1 if committed else 2)
    assert result.state is TaskState.COMPLETED and result.result is not None and result.result.text == body
    steps = await restored.steps(_OWNER, result.task_ref)
    assert len([s for s in steps if s.kind == "validation" and s.state == "completed"]) == 1
    async with reopened.database.transaction() as connection:
        page = await collect_answer_stream(connection, result.task_ref, 1, None)
        assert page.terminal and [event.event_type for event in page.events] == ["round.finished"]
        await validate_task_records(connection)


async def test_question_tool_receipt_reopens_without_repeating_action(
    conversation_database: PostgresConversationStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """追问工具已持久结束而公开核验尚未写入时，原轮恢复只补记一次核验。"""
    clock = _Clock()
    _, store = _store(conversation_database, clock)
    admitted = await store.admit(_run())
    question = "请补充资料范围。"
    first = ScriptModel(native_tool_turn(("task.ask_user", {"question": question})))
    saved = ApplicationRuntimeJournal.save

    async def interrupt(journal: ApplicationRuntimeJournal, snapshot: RuntimeSnapshot, event: RuntimeEvent) -> None:
        await saved(journal, snapshot, event)
        if event.kind == "tool_completed" and snapshot.job(snapshot.root_ref).status is JobStatus.WAITING_INPUT:
            raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(ApplicationRuntimeJournal, "save", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await TaskRunner(store, first, TaskToolBindings(()), _Authorization(), clock=clock).run(admitted)
    clock.elapse_lease()
    reopened, _, restored = await _reopen(conversation_database, clock)
    second = ScriptModel()
    result = await TaskRunner(restored, second, TaskToolBindings(()), _Authorization(), clock=clock).run(admitted)
    assert result.state is TaskState.WAITING_INPUT and result.question == question
    assert not second.requests and len(first.requests) == result.round.model_calls == result.round.tool_calls == 1
    steps = await restored.steps(_OWNER, result.task_ref)
    validation, = (step for step in steps if step.kind == "validation")
    assert validation.step_ref == result.question_step_ref and validation.state == "completed"
    async with reopened.database.transaction(read_only=True) as connection:
        await validate_task_records(connection)


async def test_prepared_answer_restart_never_restarts_closed_child(
    conversation_database: PostgresConversationStore
) -> None:
    """准备回答与关闭子任务原子落库；重开只生成原根正文，不能重启已关闭的子模型。"""
    clock = _Clock()
    _backend, inner_store = _store(conversation_database, clock)
    admitted = await inner_store.admit(_run())
    model = _DelegationModel(admitted.task_ref, "after_dispatch", finish_before_wait=True)
    tools = TaskToolBindings((_ChildDispatchBarrier(model.child_dispatched),))

    def finish_outcome_saved(run: TaskRun, step: TaskStep | None) -> bool:
        if step is None or step.kind != "tool" or step.state != "completed":
            return False
        if _CALL.validate_json(step.input_json).tool_ref != "task.prepare_answer" or run.runtime_state is None:
            return False
        snapshot = _SNAPSHOT.validate_json(run.runtime_state)
        root = snapshot.job(snapshot.root_ref)
        return any(
            call.result is not None and call.result.response_context_json is not None for call in root.calls
        ) and any(job.parent_ref is not None and job.status is JobStatus.CANCELLED for job in snapshot.jobs)

    pause = _PausedSaveStore(inner_store, finish_outcome_saved)
    worker = asyncio.create_task(
        TaskRunner(pause, model, tools, _Authorization(), clock=clock, model_semaphore=asyncio.Semaphore(2)).run(
            admitted
        )
    )
    await asyncio.wait_for(pause.entered.wait(), timeout=3)
    durable = await inner_store.get(_OWNER, admitted.task_ref)
    durable_snapshot = _SNAPSHOT.validate_json(durable.runtime_state or "{}")
    durable_root = durable_snapshot.job(durable_snapshot.root_ref)
    durable_child = _child(durable_snapshot)
    assert durable.state is TaskState.RUNNING
    assert durable_root.status is JobStatus.RUNNING
    assert durable_child.status is JobStatus.CANCELLED and durable_child.model_inflight
    assert any(call.result is not None and call.result.response_context_json is not None for call in durable_root.calls)
    assert all(record.state == "completed" for record in durable_root.calls)
    await _cancel(worker)
    clock.elapse_lease()
    reopened, _restored_backend, restored_store = await _reopen(conversation_database, clock)
    result = await TaskRunner(restored_store, model, tools, _Authorization(), clock=clock).run(
        admitted
    )
    final_snapshot = _SNAPSHOT.validate_json(result.runtime_state or "{}")
    assert result.state is TaskState.COMPLETED
    assert final_snapshot.job(durable_root.job_ref).status is JobStatus.COMPLETED
    assert final_snapshot.job(durable_child.job_ref).status is JobStatus.CANCELLED
    assert len(model.child_requests) == 1
    assert len(model.root_requests) == 3
    assert result.round.model_calls == 5
    steps = await restored_store.steps(_OWNER, admitted.task_ref)
    child_step = _model_step(steps, durable_child.job_ref)
    assert child_step.state == "unknown" and child_step.error_code == "model_result_unknown"
    assert len(child_step.dispatches) == 1
    finish_steps = [
        step
        for step in steps
        if step.kind == "tool" and _CALL.validate_json(step.input_json).tool_ref == "task.prepare_answer"
    ]
    assert len(finish_steps) == 1
    async with reopened.database.transaction() as connection:
        await validate_task_records(connection)


class _FailingTool:
    definition = define_tool(
        tool_ref="test.failure",
        description="用于恢复边界测试的失败工具。",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        owner=__name__,
        category="local",
        operations=(
            ToolOperation(
                "execute", effect="external_read", authorization="task", recovery="block_unknown", delegatable=True
            ),
        ),
    )

    def __init__(self) -> None:
        self.entered, self.release = (asyncio.Event(), asyncio.Event())

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        self.entered.set()
        await self.release.wait()
        raise RuntimeError("脚本工具在返回前异常")


async def test_child_tool_exception_closes_step_atomically_and_rejects_late_result(
    conversation_database: PostgresConversationStore
) -> None:
    """child 失败提交同时闭合原工具步；父仍运行，数据库拒绝该步的迟到成功结果。"""
    clock = _Clock()
    _backend, inner_store = _store(conversation_database, clock)
    admitted = await inner_store.admit(_run())
    failing_tool = _FailingTool()
    wait_signal = _SignalingSaveStore(
        inner_store,
        lambda _run, step: step is not None
        and step.kind == "tool"
        and (_CALL.validate_json(step.input_json).tool_ref == "agent.wait"),
    )

    def child_failure_saved(run: TaskRun, step: TaskStep | None) -> bool:
        if step is None or step.kind != "tool" or step.state != "unknown" or (run.runtime_state is None):
            return False
        if _CALL.validate_json(step.input_json).tool_ref != "test.failure":
            return False
        snapshot = _SNAPSHOT.validate_json(run.runtime_state)
        return any(job.parent_ref is not None and job.status is JobStatus.FAILED for job in snapshot.jobs)

    pause = _PausedSaveStore(wait_signal, child_failure_saved)
    model = _DelegationModel(admitted.task_ref, "tool_failure")
    worker = asyncio.create_task(
        TaskRunner(pause, model, TaskToolBindings((failing_tool,)), _Authorization(), clock=clock).run(
            admitted
        )
    )
    await asyncio.wait_for(asyncio.gather(failing_tool.entered.wait(), wait_signal.entered.wait()), timeout=3)
    failing_tool.release.set()
    await asyncio.wait_for(pause.entered.wait(), timeout=3)
    reopened, reopened_backend, reopened_store = await _reopen(conversation_database, clock)
    durable = await reopened_store.get(_OWNER, admitted.task_ref)
    snapshot = _SNAPSHOT.validate_json(durable.runtime_state or "{}")
    child = _child(snapshot)
    steps = await reopened_store.steps(_OWNER, admitted.task_ref)
    failed_step = next(
        step
        for step in steps
        if step.kind == "tool" and _CALL.validate_json(step.input_json).tool_ref == "test.failure"
    )
    assert durable.state is TaskState.RUNNING and snapshot.job(snapshot.root_ref).status is JobStatus.RUNNING
    assert child.status is JobStatus.FAILED and child.reason == "execution_failed"
    assert failed_step.state == "unknown" and failed_step.error_code == "result_unknown"
    assert failed_step.result_json is None
    late_observation = TaskObservation(
        tool_ref="test.failure", status="success", text="迟到的外部结果不可采用。", observation_ref=failed_step.step_ref
    )
    late_step = failed_step.model_copy(
        update={
            "state": "completed",
            "result_json": _OBSERVATION.dump_json(late_observation).decode("utf-8"),
            "error_code": None,
            "updated_at": clock() + timedelta(seconds=1),
        }
    )
    stale_run = durable.model_copy(update={"updated_at": clock() + timedelta(seconds=1)})
    with pytest.raises(TaskConflict, match="task_step_result_immutable"):
        await reopened_backend.save(
            stale_run, expected_revision=durable.revision, claim_ref=durable.claim_ref, step=late_step
        )
    after_rejected_result = await reopened_store.get(_OWNER, admitted.task_ref)
    after_rejected_steps = await reopened_store.steps(_OWNER, admitted.task_ref)
    assert after_rejected_result.revision == durable.revision
    assert next(step for step in after_rejected_steps if step.step_ref == failed_step.step_ref).state == "unknown"
    pause.release.set()
    result = await worker
    assert result.state is TaskState.WAITING_INPUT and result.reason == "evidence_incomplete"
    final_snapshot = _SNAPSHOT.validate_json(result.runtime_state or "{}")
    assert final_snapshot.job(child.job_ref).status is JobStatus.FAILED
    final_step = next(
        step for step in await reopened_store.steps(_OWNER, admitted.task_ref) if step.step_ref == failed_step.step_ref
    )
    assert final_step.state == "unknown" and final_step.result_json is None
    async with reopened.database.transaction() as connection:
        await validate_task_records(connection)
