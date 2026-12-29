"""原生运行时将工具拒绝作为有限反馈，并严格共享受理时冻结的资源预算。"""

import asyncio
import json
from datetime import timedelta

import pytest
from pydantic import JsonValue, TypeAdapter

from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.runtime.tool_catalog import ToolOperation, define_tool
from agent_contracts.tasks.models import SourceCitation, TaskCallTool, TaskObservation
from agent_contracts.tasks.sources import TaskSourceBinding
from agent_runtime.state import JobStatus, RuntimeLimits, RuntimeSnapshot
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskConflict
from app.application.tasks.models import TaskOwner, TaskRun, TaskState, TaskStep
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, PostgresRow, PostgresTransaction
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from tests.integration.tasks.support import _NOW, _OWNER, AnswerModel, _run, source_binding

pytestmark = pytest.mark.anyio
_OBSERVATION = TypeAdapter(TaskObservation)
_MODEL_OBSERVATION = TypeAdapter(ModelObservation)
_CALL = TypeAdapter(TaskCallTool)
_TEXT = "设备验收通过。发布还需完成权限复核。"


def _call(call_ref: str, tool_ref: str, arguments: dict[str, object]) -> ModelTurn:
    """构造携带 JSON 参数的原生助手工具调用。"""
    return ModelTurn(
        message=ModelMessage(
            role=MessageRole.ASSISTANT,
            tool_calls=(
                ToolCall(
                    call_ref=call_ref,
                    tool_ref=tool_ref,
                    arguments_json=json.dumps(arguments, ensure_ascii=False, allow_nan=False),
                ),
            ),
        )
    )


def _reply(request: ModelRequest, call_ref: str) -> str | None:
    """以稳定 call_ref 读取同一 native 消息批次中的工具返回。"""
    return next(
        (
            message.content_text
            for message in request.messages
            if message.role is MessageRole.TOOL and message.tool_call_ref == call_ref
        ),
        None,
    )


class _Source:
    """用于授权边界测试的合成只读资料，不访问外部系统。"""

    definition = define_tool(
        tool_ref="knowledge.search",
        description="查询合成原资料。",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        owner=__name__,
        category="local",
        operations=(
            ToolOperation(
                "execute", effect="external_read", authorization="task", recovery="safe_retry", delegatable=True
            ),
        ),
    )

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        self.calls += 1
        return TaskObservation(
            tool_ref="knowledge.search",
            status="success",
            text=_TEXT,
            citations=(
                SourceCitation(
                    citation_id="C1",
                    source_ref="source_test",
                    source_version_ref="version_test",
                    locator="第 1 章",
                    quote=_TEXT,
                ),
            ),
            source_bindings=(source_binding(),),
        )


class _Authorization:
    """记录任务访问前拿到的当前来源集合。"""

    def __init__(self, *, allowed: bool = True) -> None:
        self.allowed = allowed
        self.checked = False
        self.bindings: tuple[TaskSourceBinding, ...] = ()

    async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
        self.checked = True
        self.bindings = source_bindings
        if not self.allowed:
            raise TaskAuthorizationDenied("source_revoked")


async def _invalid_tool_arguments_are_persisted_as_rejection_and_can_continue(factory: PostgresDatabase) -> None:
    """能力参数校验提供可见拒绝观察；后续调用仍由同一模型轮次和工具预算决定。"""
    database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    await database.astart()
    backend = PostgresTaskStore(database.database, clock=lambda: _NOW)
    original = await backend.admit(_run())
    source = _Source()

    class Model(AnswerModel):
        def __init__(self) -> None:
            super().__init__()
            self.requests: list[ModelRequest] = []

        def validate_request(self, request: ModelRequest) -> None:
            """ModelRequest 已核 native 调用与结果关联。"""

        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            self.requests.append(request)
            if not request.tools:
                return await self.generate_answer(request)
            rejected = _reply(request, "invalid_search")
            if rejected is None:
                return _call("invalid_search", "knowledge.search", {"not_allowed": "fixture-value"})
            rejection = _MODEL_OBSERVATION.validate_json(rejected)
            assert rejection.status == "rejected" and rejection.tool_ref == "knowledge.search"
            found = _reply(request, "valid_search")
            if found is None:
                return _call("valid_search", "knowledge.search", {})
            observation = _MODEL_OBSERVATION.validate_json(found)
            assert observation.status == "success" and observation.citations[0].citation_id == "C1"
            return _call(
                "finish",
                "task.prepare_answer",
                self.declare_answer(request, "验收完成，发布仍需权限复核。[^C1]", citation_ids=("C1",)),
            )

    model = Model()
    result = await TaskRunner(
        backend, model, TaskToolBindings((source,)), _Authorization(), clock=lambda: _NOW
    ).run(original)
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert result.result.text == "验收完成，发布仍需权限复核。[^1]"
    assert (result.round.model_calls, result.round.tool_calls) == (4, 3)
    assert source.calls == 1 and len(model.requests) == 4
    steps = await backend.steps(_OWNER, original.task_ref)
    (invalid,) = tuple(
        step
        for step in steps
        if step.kind == "tool"
        and _CALL.validate_json(step.input_json).tool_ref == "knowledge.search"
        and _CALL.validate_json(step.input_json).arguments
    )
    assert invalid.state == "completed" and invalid.result_json is not None
    rejected = _OBSERVATION.validate_json(invalid.result_json)
    assert rejected.status == "rejected" and (not rejected.source_bindings) and (not rejected.citations)
    async with database.database.transaction() as connection:
        await validate_task_records(connection)


async def _total_tool_budget_stops_without_a_fixed_repair_quota(factory: PostgresDatabase) -> None:
    """运行时只受共享 tool_calls 总额限制，预算耗尽后保留原截止与待处理调用。"""
    database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    await database.astart()
    backend = PostgresTaskStore(database.database, clock=lambda: _NOW)
    base = _run()
    limits = RuntimeLimits(model_calls=2, tool_calls=1, delegations=0)
    original = await backend.admit(base.model_copy(update={"round": base.round.model_copy(update={"limits": limits})}))
    source = _Source()

    class Model(AnswerModel):
        def __init__(self) -> None:
            super().__init__()
            self.requests: list[ModelRequest] = []

        def validate_request(self, request: ModelRequest) -> None:
            """请求原生结构已在构造时闭合。"""

        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            self.requests.append(request)
            if not request.tools:
                return await self.generate_answer(request)
            if _reply(request, "read") is None:
                return _call("read", "knowledge.search", {})
            return _call(
                "finish",
                "task.prepare_answer",
                self.declare_answer(request, "验收完成，发布仍需权限复核。[^C1]", citation_ids=("C1",)),
            )

    model = Model()
    result = await TaskRunner(
        backend, model, TaskToolBindings((source,)), _Authorization(), clock=lambda: _NOW
    ).run(original)
    assert result.state is TaskState.WAITING_INPUT and result.reason == "tool_calls_exhausted"
    assert result.result is None and result.round.deadline_at == original.round.deadline_at
    assert (result.round.model_calls, result.round.tool_calls) == (2, 1)
    assert source.calls == 1 and len(model.requests) == 2
    snapshot = TypeAdapter(RuntimeSnapshot).validate_json(
        (await backend.get(_OWNER, original.task_ref)).runtime_state or "{}"
    )
    assert snapshot.job(snapshot.root_ref).status is JobStatus.BLOCKED
    pending = snapshot.job(snapshot.root_ref).calls
    assert len(pending) == 1 and pending[0].call.tool_ref == "task.prepare_answer" and (pending[0].state == "pending")
    tool_steps = tuple(step for step in await backend.steps(_OWNER, original.task_ref) if step.kind == "tool")
    assert len(tool_steps) == 1 and _CALL.validate_json(tool_steps[0].input_json).tool_ref == "knowledge.search"
    async with database.database.transaction() as connection:
        await validate_task_records(connection)


class _StopAfterSourceResult(PostgresTaskStore):
    """在首个资料结果已进入 journal 后中断，构造实际重开授权边界。"""

    async def save(
        self, run: TaskRun, *, expected_revision: int, claim_ref: str | None, step: TaskStep | None = None
    ) -> TaskRun:
        saved = await super().save(run, expected_revision=expected_revision, claim_ref=claim_ref, step=step)
        if (
            step is not None
            and step.kind == "tool"
            and (step.state == "completed")
            and (_CALL.validate_json(step.input_json).tool_ref == "knowledge.search")
        ):
            raise asyncio.CancelledError
        return saved


class _GuardedBodyReads(PostgresTaskStore):
    """完整任务和原步骤只有当前来源授权成功后才能读取。"""

    def __init__(
        self, backend: PostgresTaskStore, authorization: _Authorization
    ) -> None:
        super().__init__(backend._database, clock=backend._clock, message_writer=backend._message_writer)
        self.authorization = authorization
        self.body_reads = 0

    async def get(self, owner: TaskOwner, task_ref: str, *, expected_revision: int | None = None) -> TaskRun:
        assert self.authorization.checked and self.authorization.allowed
        self.body_reads += 1
        return await super().get(owner, task_ref, expected_revision=expected_revision)

    async def steps(
        self, owner: TaskOwner, task_ref: str, *, expected_revision: int | None = None
    ) -> tuple[TaskStep, ...]:
        assert self.authorization.checked and self.authorization.allowed
        self.body_reads += 1
        return await super().steps(owner, task_ref, expected_revision=expected_revision)

    async def save(
        self, run: TaskRun, *, expected_revision: int, claim_ref: str | None, step: TaskStep | None = None,
    ) -> TaskRun:
        """授权失败后的恢复结算不能借普通进展保存读取和回写私有正文。"""
        assert self.authorization.checked and self.authorization.allowed
        return await super().save(run, expected_revision=expected_revision, claim_ref=claim_ref, step=step)


async def _restart_rechecks_current_authorization_before_reading_native_journal(factory: PostgresDatabase) -> None:
    """原工具结果已保存后权限撤回；重启只能取安全元数据和授权依赖，不能读答案 journal。"""
    now = [_NOW]
    database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    await database.astart()
    backend = PostgresTaskStore(database.database, clock=lambda: now[0])
    original = await backend.admit(_run())
    source = _Source()

    class ReadModel:
        def __init__(self) -> None:
            self.requests: list[ModelRequest] = []

        def validate_request(self, request: ModelRequest) -> None:
            """请求对象负责核验批次完整性。"""

        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            self.requests.append(request)
            return _call("read", "knowledge.search", {})

    model = ReadModel()
    with pytest.raises(asyncio.CancelledError):
        await TaskRunner(
            _StopAfterSourceResult(backend._database, clock=backend._clock),
            model,
            TaskToolBindings((source,)),
            _Authorization(),
            clock=lambda: now[0],
        ).run(original)
    assert source.calls == 1 and len(model.requests) == 1
    assert (await backend.get(_OWNER, original.task_ref)).state is TaskState.RUNNING
    now[0] += timedelta(seconds=46)
    reopened = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    await reopened.astart()
    restored_backend = PostgresTaskStore(reopened.database, clock=lambda: now[0])
    authorization = _Authorization(allowed=False)
    guarded = _GuardedBodyReads(restored_backend, authorization)

    class MustNotRun:
        def validate_request(self, request: ModelRequest) -> None:
            raise AssertionError("撤权后不能发送模型请求")

        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            raise AssertionError("撤权后不能调用模型")

    result = await TaskRunner(
        guarded, MustNotRun(), TaskToolBindings((source,)), authorization, clock=lambda: now[0]
    ).run(original)
    assert result.state is TaskState.REVOKED and result.reason == "authorization_revoked"
    assert result.result is None
    assert authorization.checked and authorization.bindings == (source_binding(),)
    assert guarded.body_reads == 0 and source.calls == 1
    async with reopened.database.transaction() as connection:
        await validate_task_records(connection)


async def test_invalid_tool_arguments_are_persisted_as_rejection_and_can_continue(factory: PostgresDatabase) -> None:
    await _invalid_tool_arguments_are_persisted_as_rejection_and_can_continue(factory)


async def test_total_tool_budget_stops_without_a_fixed_repair_quota(factory: PostgresDatabase) -> None:
    await _total_tool_budget_stops_without_a_fixed_repair_quota(factory)


async def test_restart_rechecks_current_authorization_before_reading_native_journal(factory: PostgresDatabase) -> None:
    await _restart_rechecks_current_authorization_before_reading_native_journal(factory)


@pytest.mark.parametrize("phase", ("history", "execution"))
@pytest.mark.parametrize("failures", (1, 3))
async def test_authorization_recovery_preserves_postgres_history_and_atomic_events(
    factory: PostgresDatabase, monkeypatch: pytest.MonkeyPatch, phase: str, failures: int
) -> None:
    """真实 PostgreSQL 覆盖读历史前及领取后恢复、重试耗尽、正文保留与取消后的拒绝。"""

    async def scenario() -> None:
        now = [_NOW]
        database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        await database.astart()
        backend = PostgresTaskStore(database.database, clock=lambda: now[0])
        original = await backend.admit(
            _run().model_copy(update={"metadata": {
                "history": [{"role": "assistant", "text": "private_recovery_history"}],
            }})
        )

        class TemporaryAuthorization(_Authorization):
            """在指定授权边界失败，恢复前不提供旧允许事实。"""

            calls = 0

            async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
                self.calls += 1
                start = 1 if phase == "history" else 2
                if start <= self.calls < start + failures:
                    self.checked = self.allowed = False
                    raise TaskAuthorizationUnavailable("temporary", retryable=True, reason_code="authorization_timeout")
                self.allowed = True
                await super().authorize(run, source_bindings=source_bindings)

        class Model(AnswerModel):
            """只允许完成一次模型派发，耗尽授权恢复时不得进入。"""

            calls = 0

            def validate_request(self, request: ModelRequest) -> None:
                """沿原请求对象的模型输入校验。"""

            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                self.calls += 1
                if not request.tools:
                    return await self.generate_answer(request)
                return await self.answer_turn(request, "已完成。", call_ref="finish")

        async def sleep(delay: float) -> None:
            """只推进原轮时钟，保持实际恢复路径而不等待墙钟。"""
            now[0] += timedelta(seconds=delay)

        monkeypatch.setattr("app.application.tasks.recovery.asyncio.sleep", sleep)
        authorization, model = (TemporaryAuthorization(), Model())
        guarded = _GuardedBodyReads(backend, authorization)
        original_one, original_all = PostgresTransaction.fetch_one, PostgresTransaction.fetch_all
        denied_reads: list[object] = []

        async def fetch_one(
            connection: PostgresTransaction, sql: str, params: tuple[object, ...] = (),
        ) -> PostgresRow | None:
            result = await original_one(connection, sql, params)
            if not authorization.allowed:
                denied_reads.append(result)
            return result

        async def fetch_all(
            connection: PostgresTransaction, sql: str, params: tuple[object, ...] = (),
        ) -> list[PostgresRow]:
            result = await original_all(connection, sql, params)
            if not authorization.allowed:
                denied_reads.append(result)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(PostgresTransaction, "fetch_one", fetch_one)
            patch.setattr(PostgresTransaction, "fetch_all", fetch_all)
            result = await TaskRunner(guarded, model, TaskToolBindings(()), authorization, clock=lambda: now[0]).run(
                original
            )
        assert denied_reads and "private_recovery_history" not in repr(denied_reads)
        assert result.state is (TaskState.COMPLETED if failures == 1 else TaskState.WAITING_INPUT)
        assert model.calls == (1 if failures == 1 else 0)
        assert result.round.deadline_at == original.round.deadline_at
        assert (await backend.get(_OWNER, original.task_ref)).metadata == original.metadata
        if phase == "history" and failures == 3:
            assert guarded.body_reads == 0
        events = [
            step
            for step in await backend.steps(_OWNER, original.task_ref)
            if step.kind == "validation" and "dependency_recovery" in step.input_json
        ]
        assert [json.loads(step.input_json)["attempt"] for step in events] == list(range(1, min(failures, 2) + 1))
        assert all(step.state == "completed" and step.error_code == "authorization_timeout" for step in events)
        if failures == 3:
            cancelled = await backend.control(
                _OWNER, original.task_ref, expected_revision=result.revision, action="cancel", now=now[0]
            )
            with pytest.raises(TaskConflict):
                await backend.record_recovery(
                    _OWNER,
                    original.task_ref,
                    expected_revision=cancelled.revision,
                    claim_ref=None,
                    now=now[0],
                    reason="authorization_timeout",
                    attempt=1,
                )
        async with database.database.transaction() as connection:
            await validate_task_records(connection)

    await scenario()


async def test_knowledge_recovery_reasons_round_trip_without_changing_original_round(factory: PostgresDatabase) -> None:
    """真实恢复事务保存容量与局部截止原因，公开暂停不重建任务或轮次。"""
    database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    await database.astart()
    backend = PostgresTaskStore(database.database, clock=lambda: _NOW)
    for index, reason in enumerate((
        "knowledge_resource_saturated", "knowledge_query_timeout", "knowledge_read_unavailable",
    )):
        original = await backend.admit(_run(ref=f"task_recovery_{index}", key=f"recovery_{index}"))
        recovered, step = await backend.record_recovery(
            _OWNER, original.task_ref, expected_revision=original.revision, claim_ref=None,
            now=_NOW, reason=reason, attempt=1,
        )
        assert recovered.round == original.round
        assert step.error_code == reason and json.loads(step.input_json) == {
            "action": "dependency_recovery", "attempt": 1, "reason_code": reason,
        }
        paused = await backend.control(
            _OWNER, original.task_ref, expected_revision=recovered.revision,
            action="wait", now=_NOW, reason=reason,
        )
        loaded = await backend.get(_OWNER, original.task_ref)
        assert loaded.reason == paused.reason == reason and loaded.state is TaskState.WAITING_INPUT
        assert loaded.round == original.round
        (persisted_step,) = await backend.steps(_OWNER, original.task_ref)
        assert persisted_step == step
        history = await backend.history_events(_OWNER, original.task_ref, original.round.number)
        (event,) = history.items
        assert history.revision == paused.revision
        assert (event.sequence, event.kind, event.state, event.reason_code) == (
            step.sequence, "validation", "completed", reason,
        )
        rounds = await backend.history_rounds(_OWNER, original.task_ref)
        (public_round,) = rounds.items
        assert public_round.reason_code == reason
        assert public_round.deadline_at == original.round.deadline_at
    async with database.database.transaction() as connection:
        await validate_task_records(connection)
