"""真实 PostgreSQL 上核对原生执行、完整批次恢复和取消后的迟到结果拒绝。"""

import asyncio
import json
from datetime import timedelta

import pytest
from pydantic import JsonValue, TypeAdapter

from agent_contracts.runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    ToolCall,
    read_json_object,
)
from agent_contracts.runtime.tool_catalog import ToolOperation, define_tool
from agent_contracts.tasks.models import SourceCitation, TaskAnswer, TaskCallTool, TaskObservation
from agent_contracts.tasks.sources import CatalogSourceBinding, TaskSourceBinding
from agent_runtime.state import JobStatus, RuntimeEvent, RuntimeLimits, RuntimeSnapshot
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskConflict
from app.application.tasks.models import TaskRun, TaskState
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.runtime_journal import ApplicationRuntimeJournal
from app.application.tasks.runtime_snapshot import read_runtime_snapshot
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from tests.integration.tasks.support import _NOW, _OWNER, AnswerModel, _run, source_binding

pytestmark = pytest.mark.anyio
_OBSERVATION = TypeAdapter(TaskObservation)
_MODEL_OBSERVATION = TypeAdapter(ModelObservation)
_ANSWER = TypeAdapter(TaskAnswer)
_CALL = TypeAdapter(TaskCallTool)
_SNAPSHOT = TypeAdapter(RuntimeSnapshot)


def native_turn(*calls: ToolCall, text: str = "") -> ModelTurn:
    """构造包含正文或工具调用的原生 assistant 轮次。"""
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=text, tool_calls=calls))


class Model(AnswerModel):
    """两个文件一次批量读取，再通过交付工具选择真实引用。"""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[ModelRequest] = []

    def validate_request(self, request: ModelRequest) -> None:
        """输入 DTO 构造时已检查全部工具结果续接。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        if not request.tools:
            return await self.generate_answer(request)
        if not any(message.role is MessageRole.TOOL for message in request.messages):
            return native_turn(
                *(
                    ToolCall(
                        call_ref="call_" + file, tool_ref="document.read", arguments_json=json.dumps({"file": file})
                    )
                    for file in ("A", "B")
                )
            )
        return native_turn(
            ToolCall(
                call_ref="call_finish",
                tool_ref="task.prepare_answer",
                arguments_json=json.dumps(
                    self.declare_answer(
                        request, "两份资料分别记录预算5000万元和6200万元。[^C_A][^C_B]", citation_ids=("C_A", "C_B")
                    ),
                    ensure_ascii=False,
                ),
            )
        )


class Authorization:
    """认证端口不缓存授权，具体来源撤回用例由独立测试覆盖。"""

    async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
        """本测试授权固定，任务取消依然必须由数据库拒绝迟到结果。"""


class Documents:
    """局部知识事实 fixture，结果保存真实版本身份及引用。"""

    definition = define_tool(
        tool_ref="document.read",
        description="读取两份资料之一。",
        parameters={
            "type": "object",
            "properties": {"file": {"type": "string", "enum": ["A", "B"]}},
            "required": ["file"],
            "additionalProperties": False,
        },
        owner=__name__,
        category="local",
        operations=(
            ToolOperation(
                "execute", effect="external_read", authorization="task", recovery="safe_retry", delegatable=True
            ),
        ),
    )

    def __init__(self, *, interrupt: str | None = None, block: bool = False) -> None:
        self.interrupt, self.block = (interrupt, block)
        self.calls: list[str] = []
        self.entered, self.release = (asyncio.Event(), asyncio.Event())

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        file = str(arguments["file"])
        self.calls.append(file)
        self.entered.set()
        if file == self.interrupt:
            raise asyncio.CancelledError
        if self.block:
            await self.release.wait()
        text = "预算5000万元" if file == "A" else "预算6200万元"
        return TaskObservation(
            tool_ref="document.read",
            status="success",
            text=text,
            citations=(
                SourceCitation(
                    citation_id="C_" + file,
                    source_ref="source_" + file,
                    source_version_ref="version_" + file,
                    locator="第1页",
                    quote=text,
                ),
            ),
            source_bindings=(source_binding("source_" + file, version_ref="version_" + file),),
        )


def _reply(request: ModelRequest, call_ref: str) -> str | None:
    """按原生 tool_call_ref 取当前任务已收到的调用结果。"""
    return next(
        (
            message.content_text
            for message in request.messages
            if message.role is MessageRole.TOOL and message.tool_call_ref == call_ref
        ),
        None,
    )


def _scripted_call(call_ref: str, tool_ref: str, arguments: dict[str, object]) -> ModelTurn:
    """构造身份固定的原生单工具轮次，便于结果回读引用闭合检查。"""
    return native_turn(
        ToolCall(
            call_ref=call_ref,
            tool_ref=tool_ref,
            arguments_json=json.dumps(arguments, ensure_ascii=False, allow_nan=False),
        )
    )


@pytest.mark.parametrize(
    ("phase", "failure"),
    (
        ("authorization", TaskAuthorizationUnavailable),
        ("authorization", TaskAuthorizationDenied),
        ("tool", TaskAuthorizationUnavailable),
        ("tool", TaskAuthorizationDenied),
        ("failure_save", TaskConflict),
    ),
)
@pytest.mark.parametrize("collect_child", (False, True))
async def test_child_root_interruption_stops_root_even_after_other_checks_recover(
    factory: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    failure: type[Exception],
    phase: str,
    collect_child: bool,
) -> None:
    """子任务的根级中断包括故障收尾失权；后续检查恢复也不能允许发布答案。"""
    failed = asyncio.Event()
    root_intents: list[str] = []
    original_save = ApplicationRuntimeJournal.save

    async def interrupted_save(
        journal: ApplicationRuntimeJournal, snapshot: RuntimeSnapshot, event: RuntimeEvent
    ) -> None:
        """仅在普通子失败的收尾保存模拟一次端口失权，其他写入仍使用真实 PostgreSQL。"""
        if phase == "failure_save" and event.kind == "job_failed" and (not failed.is_set()):
            failed.set()
            raise failure("child_claim_conflict")
        await original_save(journal, snapshot, event)

    monkeypatch.setattr(ApplicationRuntimeJournal, "save", interrupted_save)

    class CurrentAuthorization(Authorization):
        """仅对一次实际 child 授权注入故障，其后所有检查都恢复。"""

        async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
            """保持根任务允许，仅在指定 child 检查触发原异常。"""
            worker = asyncio.current_task()
            if (
                phase == "authorization"
                and (not failed.is_set())
                and (worker is not None)
                and worker.get_name().startswith("agent-child_")
            ):
                failed.set()
                raise failure("child_authority_unavailable")

    class ProtectedRead:
        """模拟已登记知识工具在取得当前授权时抛出的业务异常。"""

        definition = define_tool(
            tool_ref="test.protected_read",
            description="读取授权资料。",
            parameters={"type": "object", "additionalProperties": False},
            owner=__name__,
            category="local",
            operations=(
                ToolOperation(
                    "execute", effect="external_read", authorization="task", recovery="safe_retry", delegatable=True
                ),
            ),
        )

        async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
            """授权故障不能转成成功或普通工具观察。"""
            if phase == "failure_save":
                raise RuntimeError("local_read_failed")
            failed.set()
            raise failure("child_authority_unavailable")

    class ParentBarrier:
        """父级等待作为工具执行，释放模型许可后才让 child 推进。"""

        definition = define_tool(
            tool_ref="test.await_child_failure",
            description="等待受控故障发生。",
            parameters={"type": "object", "additionalProperties": False},
            owner=__name__,
            category="local",
            operations=(
                ToolOperation(
                    "execute", effect="external_read", authorization="task", recovery="safe_retry", delegatable=False
                ),
            ),
        )

        async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
            """不用改变模型并发，通过有界事件闸门排列故障与父交付。"""
            await asyncio.wait_for(failed.wait(), timeout=2)
            return TaskObservation(tool_ref=self.definition.tool_ref, status="success", text="故障已发生。")

    class DelegatingModel(AnswerModel):
        """父模型在故障发生后仍提出交付意图，用来核对 runtime 的采用边界。"""

        def validate_request(self, request: ModelRequest) -> None:
            """ModelRequest 构造负责原生请求结构。"""

        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            """子模型调用授权读取；父模型可等待结果，也可直接交付。"""
            if not request.tools:
                return await self.generate_answer(request)
            if request.trace_id != "task_test":
                return _scripted_call("child_read", "test.protected_read", {})
            delegated = _reply(request, "root_delegate")
            if delegated is None:
                return _scripted_call("root_delegate", "agent.delegate", {"role": "reader", "goal": "核对资料"})
            if collect_child and _reply(request, "root_wait") is None:
                root_intents.append("agent.wait")
                return _scripted_call("root_wait", "agent.wait", {"job_ref": read_json_object(delegated)["job_ref"]})
            if not collect_child:
                root_intents.append("task.prepare_answer")
                return native_turn(
                    ToolCall(call_ref="root_barrier", tool_ref="test.await_child_failure", arguments_json="{}"),
                    ToolCall(
                        call_ref="root_finish",
                        tool_ref="task.prepare_answer",
                        arguments_json=json.dumps(
                            self.declare_answer(request, "不应发布的根答案。"), ensure_ascii=False
                        ),
                    ),
                )
            return await self.answer_turn(request, "不应发布的根答案。", call_ref="root_finish")

    store = PostgresTaskStore(factory, clock=lambda: _NOW)
    admitted = await store.admit(_run())
    runner = TaskRunner(
        store,
        DelegatingModel(),
        TaskToolBindings((ProtectedRead(), ParentBarrier())),
        CurrentAuthorization(),
        clock=lambda: _NOW,
    )
    result = await asyncio.wait_for(runner.run(admitted), timeout=3)
    assert failed.is_set()
    if phase in {"tool", "failure_save"}:
        assert root_intents == ["agent.wait" if collect_child else "task.prepare_answer"]
    expected = (
        TaskState.RUNNING
        if failure is TaskConflict
        else TaskState.REVOKED
        if failure is TaskAuthorizationDenied
        else TaskState.WAITING_INPUT
    )
    assert result.state is expected and result.result is None
    assert result.reason == (
        None
        if failure is TaskConflict
        else "authorization_revoked"
        if failure is TaskAuthorizationDenied
        else "reauthorization_unavailable"
    )
    persisted = await store.get(_OWNER, admitted.task_ref)
    assert persisted.result is None and persisted.state is expected


@pytest.mark.parametrize("failure", (TaskAuthorizationUnavailable, TaskAuthorizationDenied))
async def test_child_authorization_interrupt_during_root_finish_save_blocks_public_result(
    factory: PostgresDatabase, monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    """根终结意图已落库、调用尚未返回时子授权失败，仍不能发布公开完成结果。"""
    finish_saved, failed = (asyncio.Event(), asyncio.Event())
    original_save = ApplicationRuntimeJournal.save

    async def paused_save(journal: ApplicationRuntimeJournal, snapshot: RuntimeSnapshot, event: RuntimeEvent) -> None:
        """先完成真实 PostgreSQL 保存，再让子任务于保存返回前报告故障。"""
        await original_save(journal, snapshot, event)
        if event.kind == "tool_completed" and event.job_ref == snapshot.root_ref:
            finish_saved.set()
            await asyncio.wait_for(failed.wait(), timeout=2)

    monkeypatch.setattr(ApplicationRuntimeJournal, "save", paused_save)

    class SaveWindowAuthorization(Authorization):
        """子任务停在授权 I/O，故障恰好发生于根的持久保存窗口。"""

        async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
            """等待不持有模型许可，其他检查均保持允许。"""
            worker = asyncio.current_task()
            if worker is not None and worker.get_name().startswith("agent-child_"):
                await asyncio.wait_for(finish_saved.wait(), timeout=2)
                failed.set()
                raise failure("child_authority_unavailable")

    class FinishingModel(AnswerModel):
        """创建独立子任务后直接提出根答案；子任务仍在授权检查中。"""

        def validate_request(self, request: ModelRequest) -> None:
            """原生 DTO 核验请求形状。"""

        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            """父模型不等待或读取子结果，停止由 runtime 负责。"""
            if not request.tools:
                return await self.generate_answer(request)
            assert request.trace_id == "task_test"
            if _reply(request, "root_delegate") is None:
                return _scripted_call("root_delegate", "agent.delegate", {"role": "reader", "goal": "核对资料"})
            return await self.answer_turn(request, "不应发布的根答案。", call_ref="root_finish")

    store = PostgresTaskStore(factory, clock=lambda: _NOW)
    admitted = await store.admit(_run())
    runner = TaskRunner(store, FinishingModel(), TaskToolBindings(()), SaveWindowAuthorization(), clock=lambda: _NOW)
    result = await asyncio.wait_for(runner.run(admitted), timeout=3)
    assert finish_saved.is_set() and failed.is_set()
    expected = TaskState.REVOKED if failure is TaskAuthorizationDenied else TaskState.WAITING_INPUT
    assert result.state is expected and result.result is None
    assert result.reason == (
        "authorization_revoked" if failure is TaskAuthorizationDenied else "reauthorization_unavailable"
    )
    persisted = await store.get(_OWNER, admitted.task_ref)
    assert persisted.state is expected and persisted.result is None
    async with factory.transaction() as connection:
        await validate_task_records(connection)


class NestedObservationModel(AnswerModel):
    """按每个任务的真实原生历史推进委派、任务内回读、交付和父级采用。"""

    def __init__(self, depth: int, *, reread_parent_results: bool = True) -> None:
        super().__init__()
        self.depth = depth
        self.reread_parent_results = reread_parent_results
        self.requests: list[ModelRequest] = []

    def validate_request(self, request: ModelRequest) -> None:
        """ModelRequest 自身已闭合原生调用与工具返回批次。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        if not request.tools:
            return await self.generate_answer(request)
        if request.trace_id == "task_test":
            return self._root(request)
        user_goal = next(message.content_text for message in request.messages if message.role is MessageRole.USER)
        if "目标：delegate-intermediate-depth-2" in user_goal:
            return self._intermediate(request)
        if "目标：read-only-grandchild-depth-2" in user_goal:
            return self._leaf(request, prefix="grand")
        if "目标：read-only-child-depth-1" in user_goal:
            return self._leaf(request, prefix="leaf")
        raise AssertionError(f"未识别原生任务目标: {user_goal}")

    def _root(self, request: ModelRequest) -> ModelTurn:
        delegated = _reply(request, "root_delegate")
        if delegated is None:
            goal = "read-only-child-depth-1" if self.depth == 1 else "delegate-intermediate-depth-2"
            return _scripted_call("root_delegate", "agent.delegate", {"role": "reader", "goal": goal})
        child_ref = read_json_object(delegated)["job_ref"]
        waited = _reply(request, "root_wait")
        if waited is None:
            return _scripted_call("root_wait", "agent.wait", {"job_ref": child_ref})
        wait_result = read_json_object(waited)
        assert wait_result.get("status") == "completed", f"根子任务未完成，不能继续采用：{wait_result!r}"
        if self.reread_parent_results and _reply(request, "root_observe") is None:
            return _scripted_call(
                "root_observe",
                "task.observe",
                {"observation_ref": wait_result["call_attempt_ref"], "component": "text", "start": 0, "limit": 512},
            )
        return _scripted_call(
            "root_finish",
            "task.prepare_answer",
            self.declare_answer(request, "父任务已通过等待结果和任务内回读采用来源 C_A。[^C_A]", citation_ids=("C_A",)),
        )

    def _intermediate(self, request: ModelRequest) -> ModelTurn:
        delegated = _reply(request, "child_delegate")
        if delegated is None:
            return _scripted_call(
                "child_delegate", "agent.delegate", {"role": "reader", "goal": "read-only-grandchild-depth-2"}
            )
        grandchild_ref = read_json_object(delegated)["job_ref"]
        waited = _reply(request, "child_wait_grandchild")
        if waited is None:
            return _scripted_call("child_wait_grandchild", "agent.wait", {"job_ref": grandchild_ref})
        wait_result = read_json_object(waited)
        assert wait_result.get("status") == "completed", f"孙子任务未完成，不能继续采用：{wait_result!r}"
        if self.reread_parent_results and _reply(request, "child_observe_grandchild") is None:
            return _scripted_call(
                "child_observe_grandchild",
                "task.observe",
                {"observation_ref": wait_result["call_attempt_ref"], "component": "text", "start": 0, "limit": 512},
            )
        return _scripted_call(
            "child_finish",
            "task.prepare_answer",
            self.declare_answer(request, "中间任务已采用孙任务来源 C_A。[^C_A]", citation_ids=("C_A",)),
        )

    def _leaf(self, request: ModelRequest, *, prefix: str) -> ModelTurn:
        read_ref, observe_ref, finish_ref = (prefix + "_read", prefix + "_observe", prefix + "_finish")
        read_result = _reply(request, read_ref)
        if read_result is None:
            return _scripted_call(read_ref, "document.read", {"file": "A"})
        if _reply(request, observe_ref) is None:
            original = _MODEL_OBSERVATION.validate_json(read_result)
            return _scripted_call(
                observe_ref,
                "task.observe",
                {"observation_ref": original.observation_ref, "component": "text", "start": 0, "limit": 512},
            )
        return _scripted_call(
            finish_ref,
            "task.prepare_answer",
            self.declare_answer(request, "本任务已读取并回读来源 C_A。[^C_A]", citation_ids=("C_A",)),
        )


class InvalidDelegationModel(AnswerModel):
    """把错误 role 原生参数交给 runtime 后，读取有限拒绝并完成根任务。"""

    def __init__(self, role: object) -> None:
        super().__init__()
        self.role = role
        self.requests: list[ModelRequest] = []

    def validate_request(self, request: ModelRequest) -> None:
        """ModelRequest 自身校验原生工具返回批次。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        if not request.tools:
            return await self.generate_answer(request)
        rejected = _reply(request, "invalid_delegate")
        if rejected is None:
            return _scripted_call(
                "invalid_delegate", "agent.delegate", {"role": self.role, "goal": "不会创建子任务的请求"}
            )
        return await self.answer_turn(request, "非法委派被有限拒绝后，根任务正常完成。", call_ref="invalid_finish")


async def test_native_batch_completes_in_real_task_journal(factory: PostgresDatabase) -> None:
    """整个原生调用链与应用结果同库保存，离线复核接受完整模型轮次。"""
    backend = PostgresTaskStore(factory, clock=lambda: _NOW)
    store = backend
    admitted = await store.admit(_run())
    documents, model = (Documents(), Model())
    result = await TaskRunner(store, model, TaskToolBindings((documents,)), Authorization(), clock=lambda: _NOW).run(
        admitted
    )
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert {item.citation_id for item in result.result.citations} == {"C_A", "C_B"}
    assert documents.calls == ["A", "B"] and len(model.requests) == 3
    assert (await store.inspect(_OWNER, "task_test")).runtime_state is None
    async with factory.transaction() as connection:
        await validate_task_records(connection)


async def test_unknown_tool_outcome_survives_pause_and_restore_validation(factory: PostgresDatabase) -> None:
    """真实派发后仅结果未知，暂停任务不能破坏已结算的私有回执或执行同批次的后续请求。"""

    class LostReply(Documents):
        async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
            self.calls.append(str(arguments["file"]))
            return TaskObservation(
                tool_ref="document.read", status="rejected", text="服务端已接收，结果未知。",
                data={"code": "mcp_outcome_unknown"}, limitations=("mcp_outcome_unknown",),
            )

    store = PostgresTaskStore(factory, clock=lambda: _NOW)
    admitted = await store.admit(_run())
    tool = LostReply()
    paused = await TaskRunner(store, Model(), TaskToolBindings((tool,)), Authorization(), clock=lambda: _NOW).run(
        admitted
    )
    assert paused.state is TaskState.WAITING_INPUT and paused.reason == "tool_result_unknown"
    assert tool.calls == ["A"]
    reopened = await PostgresTaskStore(factory, clock=lambda: _NOW).get(_OWNER, admitted.task_ref)
    assert reopened.runtime_state
    job = read_runtime_snapshot(reopened.runtime_state).job(admitted.task_ref)
    first, pending = job.calls
    assert job.status is JobStatus.BLOCKED and job.reason == paused.reason
    assert first.result is not None and first.result.outcome_json is not None
    assert job.outcome_json == first.result.outcome_json and pending.state == "pending"
    async with factory.transaction(read_only=True) as connection:
        await validate_task_records(connection)


async def test_partial_batch_restart_reuses_completed_file(factory: PostgresDatabase) -> None:
    """过期租约恢复原批次，只重试允许重试的第二个调用，原截止及消耗继续沿用。"""
    moment = _NOW
    backend = PostgresTaskStore(factory, clock=lambda: moment)
    store = backend
    admitted = await store.admit(_run())
    first, model = (Documents(interrupt="B"), Model())
    with pytest.raises(asyncio.CancelledError):
        await TaskRunner(store, model, TaskToolBindings((first,)), Authorization(), clock=lambda: moment).run(
            admitted
        )
    moment += timedelta(seconds=46)
    resumed = Documents()
    result = await TaskRunner(store, model, TaskToolBindings((resumed,)), Authorization(), clock=lambda: moment).run(
        admitted
    )
    assert result.state is TaskState.COMPLETED
    assert resumed.calls == ["B"] and len(model.requests) == 3
    assert result.round.tool_calls == 4 and result.round.deadline_at == _NOW + timedelta(seconds=600)
    async with factory.transaction() as connection:
        await validate_task_records(connection)


async def test_cancel_wins_over_late_tool_result(factory: PostgresDatabase) -> None:
    """外部取消先提交时，迟到工具事实和回答均不能重新采用。"""
    backend = PostgresTaskStore(factory, clock=lambda: _NOW)
    store = backend
    admitted = await store.admit(_run())
    documents = Documents(block=True)
    worker = asyncio.create_task(
        TaskRunner(store, Model(), TaskToolBindings((documents,)), Authorization(), clock=lambda: _NOW).run(
            admitted
        )
    )
    await documents.entered.wait()
    current = await store.inspect(_OWNER, "task_test")
    await store.control(_OWNER, "task_test", expected_revision=current.revision, action="cancel", now=_NOW)
    documents.release.set()
    result = await worker
    assert result.state is TaskState.CANCELLED and result.result is None
    current = await store.get(_OWNER, "task_test")
    assert current.state is TaskState.CANCELLED and current.result is None
    async with factory.transaction() as connection:
        await validate_task_records(connection)


async def test_configured_single_model_call_has_no_reserved_answer_quota(factory: PostgresDatabase) -> None:
    """一个模型调用也是有效配置；额度用尽后暂停原轮，不能预留第二次综合或重置预算。"""
    backend = PostgresTaskStore(factory, clock=lambda: _NOW)
    store = backend
    run = _run()
    admitted = await store.admit(
        run.model_copy(update={"round": run.round.model_copy(update={"limits": RuntimeLimits(model_calls=1)})})
    )
    model, documents = (Model(), Documents())
    result = await TaskRunner(store, model, TaskToolBindings((documents,)), Authorization(), clock=lambda: _NOW).run(
        admitted
    )
    assert result.state is TaskState.WAITING_INPUT and result.reason == "model_calls_exhausted"
    current = await store.get(_OWNER, "task_test")
    assert current.round.model_calls == 1 and current.round.limits.model_calls == 1
    assert len(model.requests) == 1 and documents.calls == ["A", "B"]
    private = _SNAPSHOT.validate_json(current.runtime_state or "{}")
    assert private.job(private.root_ref).status is JobStatus.BLOCKED
    assert not any(job.status is JobStatus.RUNNING for job in private.jobs)
    async with factory.transaction() as connection:
        await validate_task_records(connection)


@pytest.mark.parametrize(("depth", "expected_jobs", "expected_calls"), ((1, 2, 9), (2, 3, 14)))
async def test_native_child_rereads_are_member_local_and_restart_safe(
    conversation_database: PostgresConversationStore, depth: int, expected_jobs: int, expected_calls: int
) -> None:
    """一层和两层子任务只回读自身观察，父 wait 后形成自己的观察并通过持久记录复核。"""
    backend = PostgresTaskStore(conversation_database.database, clock=lambda: _NOW)
    store = backend
    run = _run().model_copy(update={"source_scope": ("source_A",)})
    await store.admit(run)
    model, documents = (NestedObservationModel(depth), Documents())
    result = await TaskRunner(store, model, TaskToolBindings((documents,)), Authorization(), clock=lambda: _NOW).run(
        run
    )
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert {item.citation_id for item in result.result.citations} == {"C_A"}
    assert documents.calls == ["A"]
    assert result.round.model_calls == expected_calls and len(model.requests) == expected_calls
    assert result.round.tool_calls == expected_calls - expected_jobs and result.round.delegation_tasks == depth
    current = await store.get(_OWNER, run.task_ref)
    private = _SNAPSHOT.validate_json(current.runtime_state or "{}")
    assert len(private.jobs) == expected_jobs
    assert {job.depth for job in private.jobs} == set(range(depth + 1))
    assert all(job.status is JobStatus.COMPLETED for job in private.jobs)
    assert all(_ANSWER.validate_json(job.outcome_json or "{}").citations for job in private.jobs)
    steps = await store.steps(_OWNER, run.task_ref)
    by_ref = {step.step_ref: step for step in steps}
    calls = {
        step.step_ref: _CALL.validate_json(step.input_json) for step in steps if step.kind in {"tool", "delegation"}
    }
    rereads = [
        step
        for step in steps
        if calls.get(step.step_ref) is not None and calls[step.step_ref].tool_ref == "task.observe"
    ]
    waits = [
        step for step in steps if calls.get(step.step_ref) is not None and calls[step.step_ref].tool_ref == "agent.wait"
    ]
    assert len(rereads) == depth + 1 and len(waits) == depth
    for step in rereads:
        call = calls[step.step_ref]
        observation_ref = call.arguments.get("observation_ref")
        assert isinstance(observation_ref, str)
        target = by_ref[observation_ref]
        receipt = _OBSERVATION.validate_json(step.result_json or "{}")
        assert receipt.reread_of == target.step_ref
        assert step.parent_step_ref == target.parent_step_ref
        assert receipt.status == "success" and receipt.view is None and (receipt.text == "")
        pages = (_MODEL_OBSERVATION.validate_json(message.content_text)
                 for request in model.requests for message in request.messages
                 if message.role is MessageRole.TOOL and message.tool_ref == "task.observe")
        page = next(value for value in pages if value.view is not None
                    and value.view.original_observation_ref == target.step_ref)
        assert page.view is not None and page.view.original_observation_ref == target.step_ref
    for step in waits:
        observation = _OBSERVATION.validate_json(step.result_json or "{}")
        assert observation.tool_ref == "agent.wait" and observation.observation_ref == step.step_ref
        assert {item.citation_id for item in observation.citations} == {"C_A"}
        assert any(
            isinstance(binding, CatalogSourceBinding) and ("source_A", "version_A") in binding.source_versions
            for binding in observation.source_bindings
        )
        assert read_json_object(observation.text)["status"] == "completed"
    for job in private.jobs:
        if job.parent_ref is not None:
            answer = _ANSWER.validate_json(job.outcome_json or "{}")
            assert {item.citation_id for item in answer.citations} == {"C_A"}
    async with conversation_database.database.transaction() as connection:
        await validate_task_records(connection)
    reopened = PostgresConversationStore(
        conversation_database.database, storage_generation=conversation_database.database.profile.storage_generation
    )
    reopened_backend = PostgresTaskStore(reopened.database, clock=lambda: _NOW)
    restored = await reopened_backend.get(_OWNER, run.task_ref)
    assert restored == current and await reopened_backend.steps(_OWNER, run.task_ref) == steps
    async with reopened.database.transaction() as connection:
        await validate_task_records(connection)


@pytest.mark.parametrize("bad_role", (["reader"], {"role": "reader"}))
async def test_native_invalid_delegation_role_returns_finite_feedback_and_completes(
    conversation_database: PostgresConversationStore, bad_role: object
) -> None:
    """原生 role 列表或对象只得到有限拒绝反馈，不得让运行时 TypeError 关闭根任务。"""
    backend = PostgresTaskStore(conversation_database.database, clock=lambda: _NOW)
    store = backend
    admitted = await store.admit(_run())
    model = InvalidDelegationModel(bad_role)
    result = await TaskRunner(store, model, TaskToolBindings(()), Authorization(), clock=lambda: _NOW).run(
        admitted
    )
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert len(model.requests) == 2
    feedback = _reply(model.requests[-1], "invalid_delegate")
    assert feedback == "委派参数或深度不符合允许范围。"
    assert result.round.model_calls == 2 and result.round.tool_calls == 1
    assert result.round.delegation_tasks == 0
    snapshot = _SNAPSHOT.validate_json(result.runtime_state or "{}")
    assert len(snapshot.jobs) == 1 and snapshot.jobs[0].status is JobStatus.COMPLETED
    async with conversation_database.database.transaction() as connection:
        await validate_task_records(connection)


async def test_nested_child_tool_restart_retains_members_budget_and_completed_turns(
    conversation_database: PostgresConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """孙任务只读工具派发后停机，真实重开沿原任务及预算恢复，不重放已完成模型轮次。"""
    moment = _NOW
    backend = PostgresTaskStore(conversation_database.database, clock=lambda: moment)
    store = backend
    run = _run().model_copy(update={"source_scope": ("source_A",)})
    await store.admit(run)
    all_dispatched = asyncio.Event()
    dispatched: set[str] = set()
    original_save = ApplicationRuntimeJournal.save

    async def record_dispatch(
        journal: ApplicationRuntimeJournal, snapshot: RuntimeSnapshot, event: RuntimeEvent
    ) -> None:
        """等两个父等待和孙读取均持久化后再停机，避免依赖数据库调度速度。"""
        await original_save(journal, snapshot, event)
        if event.kind == "tool_started" and event.call_ref is not None:
            dispatched.add(event.call_ref)
            if {"root_wait", "child_wait_grandchild", "grand_read"} <= dispatched:
                all_dispatched.set()

    monkeypatch.setattr(ApplicationRuntimeJournal, "save", record_dispatch)
    first_model, first_documents = (NestedObservationModel(2), Documents(block=True))
    worker = asyncio.create_task(
        TaskRunner(store, first_model, TaskToolBindings((first_documents,)), Authorization(), clock=lambda: moment).run(
            run
        )
    )
    await first_documents.entered.wait()
    await asyncio.wait_for(all_dispatched.wait(), timeout=3)
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    interrupted = await store.get(_OWNER, run.task_ref)
    before = _SNAPSHOT.validate_json(interrupted.runtime_state or "{}")
    assert interrupted.state is TaskState.RUNNING and len(before.jobs) == 3
    assert all(job.status is JobStatus.RUNNING for job in before.jobs)
    assert before.delegations == 2 and first_documents.calls == ["A"]
    assert any(
        record.call.tool_ref == "document.read" and record.state == "running"
        for job in before.jobs
        for record in job.calls
    )
    completed_turns = interrupted.round.model_calls
    assert completed_turns == len(first_model.requests)
    reopened = PostgresConversationStore(
        conversation_database.database, storage_generation=conversation_database.database.profile.storage_generation
    )
    restored_backend = PostgresTaskStore(reopened.database, clock=lambda: moment)
    restored_store = restored_backend
    assert await restored_backend.get(_OWNER, run.task_ref) == interrupted
    moment += timedelta(seconds=46)
    resumed_model, resumed_documents = (NestedObservationModel(2, reread_parent_results=False), Documents())
    result = await TaskRunner(
        restored_store, resumed_model, TaskToolBindings((resumed_documents,)), Authorization(), clock=lambda: moment
    ).run(run)
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert resumed_documents.calls == ["A"]
    assert result.round.model_calls == 12 == completed_turns + len(resumed_model.requests)
    assert result.round.tool_calls == 12 and result.round.delegation_tasks == 2
    assert result.round.deadline_at == interrupted.round.deadline_at
    assert result.round.limits == interrupted.round.limits
    after = _SNAPSHOT.validate_json(result.runtime_state or "{}")
    assert {job.job_ref for job in after.jobs} == {job.job_ref for job in before.jobs}
    assert all(job.status is JobStatus.COMPLETED for job in after.jobs)
    assert {citation.citation_id for citation in result.result.citations} == {"C_A"}
    steps = await restored_store.steps(_OWNER, run.task_ref)
    reads = [
        step
        for step in steps
        if step.kind == "tool" and _CALL.validate_json(step.input_json).tool_ref == "document.read"
    ]
    assert len(reads) == 2 and reads[0].state == "unknown" and (reads[1].state == "completed")
    async with reopened.database.transaction() as connection:
        await validate_task_records(connection)


@pytest.mark.parametrize(
    "invalid",
    (
        {"observation_ref": "unrelated_member_observation"},
        {"component": "complete", "start": 1},
        {"component": "data", "data_path": ["missing_field"]},
        {"start": 1.5},
    ),
)
async def test_invalid_native_reread_is_persisted_as_rejection_and_model_can_continue(
    conversation_database: PostgresConversationStore, invalid: dict[str, object]
) -> None:
    """无效引用、页位置和参数给模型有限拒绝，真实保存与重开不误判为成功收据。"""

    class RereadModel(Model):
        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            self.requests.append(request)
            if not request.tools:
                return await self.generate_answer(request)
            read = _reply(request, "read_a")
            if read is None:
                return _scripted_call("read_a", "document.read", {"file": "A"})
            rejected = _reply(request, "bad_reread")
            if rejected is None:
                return _scripted_call(
                    "bad_reread",
                    "task.observe",
                    {"observation_ref": _MODEL_OBSERVATION.validate_json(read).observation_ref, **invalid},
                )
            assert _MODEL_OBSERVATION.validate_json(rejected).status == "rejected"
            return _scripted_call(
                "finish_after_rejection",
                "task.prepare_answer",
                self.declare_answer(
                    request, "无效回读被拒绝；原有效资料记录预算5000万元。[^C_A]", citation_ids=("C_A",)
                ),
            )

    backend = PostgresTaskStore(conversation_database.database, clock=lambda: _NOW)
    store = backend
    admitted = await store.admit(_run())
    model = RereadModel()
    result = await TaskRunner(store, model, TaskToolBindings((Documents(),)), Authorization(), clock=lambda: _NOW).run(
        admitted
    )
    assert result.state is TaskState.COMPLETED and len(model.requests) == 4
    steps = await store.steps(_OWNER, "task_test")
    bad = next(step for step in steps if step.kind == "tool"
               and _CALL.validate_json(step.input_json).tool_ref == "task.observe")
    observation = _OBSERVATION.validate_json(bad.result_json or "{}")
    assert bad.state == "completed" and observation.status == "rejected" and (observation.reread_of is None)
    assert not observation.source_bindings and (not observation.citations)
    reopened = PostgresConversationStore(
        conversation_database.database, storage_generation=conversation_database.database.profile.storage_generation
    )
    async with reopened.database.transaction() as connection:
        await validate_task_records(connection)
