"""本地 task.observe 走同一原生 PostgreSQL journal，恢复复用已采用结果且不重派发。"""

import asyncio
import json
from datetime import timedelta

import pytest
from jsonschema import Draft202012Validator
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
from agent_contracts.tasks.models import SourceCitation, TaskCallTool, TaskObservation
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.tasks.models import TaskRun, TaskState, TaskStep
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from tests.integration.tasks.support import _NOW, _OWNER, AnswerModel, _run, source_binding

_OBSERVATION = TypeAdapter(TaskObservation)
_MODEL_OBSERVATION = TypeAdapter(ModelObservation)
_CALL = TypeAdapter(TaskCallTool)
_TEXT = "选中资料已经取得。发布还需核对当前权限。"


def _call(call_ref: str, tool_ref: str, arguments: dict[str, object]) -> ModelTurn:
    """构造符合 native ModelPort 的单调用轮次。"""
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
    """按 native tool_call_ref 定位同一任务收到的工具结果。"""
    return next(
        (
            message.content_text
            for message in request.messages
            if message.role is MessageRole.TOOL and message.tool_call_ref == call_ref
        ),
        None,
    )


class _Source:
    """仅返回测试持有的合成原文和固定来源身份。"""

    definition = define_tool(
        tool_ref="knowledge.search",
        description="查询合成资料。",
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
    """固定授权的原生测试端口；具体撤权行为由其他集成测试验证。"""

    async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
        assert run.owner == _OWNER


class _StopAfterLocalPersistence(PostgresTaskStore):
    """在 task.observe 已写入真实 PostgreSQL 后中断，验证重开不重复该本地回读。"""

    def __init__(self, backend: PostgresTaskStore) -> None:
        super().__init__(backend._database, clock=backend._clock, message_writer=backend._message_writer)
        self.interrupted = False

    async def save(
        self, run: TaskRun, *, expected_revision: int, claim_ref: str | None, step: TaskStep | None = None
    ) -> TaskRun:
        saved = await super().save(run, expected_revision=expected_revision, claim_ref=claim_ref, step=step)
        if step is not None and step.kind == "tool" and (step.state == "completed") and (not self.interrupted):
            call = _CALL.validate_json(step.input_json)
            if call.tool_ref == "task.observe":
                self.interrupted = True
                raise asyncio.CancelledError
        return saved


class _RereadModel(AnswerModel):
    """先读取原资料，再请求原 observation 的明确分页，最后引用原资料交付。"""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[ModelRequest] = []

    def validate_request(self, request: ModelRequest) -> None:
        """请求 DTO 已验证原生调用和工具返回的批次闭合。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.requests.append(request)
        if not request.tools:
            return await self.generate_answer(request)
        original = _reply(request, "search")
        if original is None:
            return _call("search", "knowledge.search", {})
        observation = _MODEL_OBSERVATION.validate_json(original)
        page = _reply(request, "page")
        if page is None:
            return _call(
                "page",
                "task.observe",
                {"observation_ref": observation.observation_ref, "component": "text", "start": 3, "limit": 8},
            )
        observed_page = _MODEL_OBSERVATION.validate_json(page)
        assert observed_page.view is not None
        assert observed_page.view.start == 3 and observed_page.view.end_exclusive == 11
        assert observed_page.text == _TEXT[3:11]
        return _call(
            "finish",
            "task.prepare_answer",
            self.declare_answer(request, "已恢复并核对指定资料窗口。[^C1]", citation_ids=("C1",)),
        )


async def test_reread_result_survives_restart_without_repeating_original_or_local_call(
    factory: PostgresDatabase
) -> None:
    """本地回读提交后崩溃，恢复沿原引用继续，不重复外部检索、回读或预算。"""

    async def scenario() -> None:
        now = [_NOW]
        database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        backend = PostgresTaskStore(database.database, clock=lambda: now[0])
        run = await backend.admit(_run())
        model, source = (_RereadModel(), _Source())
        first_store = _StopAfterLocalPersistence(backend)
        first_runner = TaskRunner(
            first_store, model, TaskToolBindings((source,)), _Authorization(), clock=lambda: now[0]
        )
        with pytest.raises(asyncio.CancelledError):
            await first_runner.run(run)
        assert first_store.interrupted and source.calls == 1 and (len(model.requests) == 2)
        interrupted = await backend.get(_OWNER, run.task_ref)
        assert interrupted.state is TaskState.RUNNING and interrupted.round.tool_calls == 2
        (local,) = tuple(
            step
            for step in await backend.steps(_OWNER, run.task_ref)
            if step.kind == "tool" and _CALL.validate_json(step.input_json).tool_ref == "task.observe"
        )
        assert local.state == "completed" and local.result_json is not None and (not local.dispatches)
        receipt = _OBSERVATION.validate_json(local.result_json)
        assert receipt.reread_of is not None and receipt.text == ""
        now[0] += timedelta(seconds=46)
        reopened = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        restored_backend = PostgresTaskStore(reopened.database, clock=lambda: now[0])
        result = await TaskRunner(
            restored_backend, model, TaskToolBindings((source,)), _Authorization(), clock=lambda: now[0]
        ).run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == "已恢复并核对指定资料窗口。[^1]"
        assert result.round.deadline_at == run.round.deadline_at
        assert (result.round.model_calls, result.round.tool_calls) == (4, 3)
        assert source.calls == 1 and len(model.requests) == 4
        steps = await restored_backend.steps(_OWNER, run.task_ref)
        rereads = tuple(
            step
            for step in steps
            if step.kind == "tool" and _CALL.validate_json(step.input_json).tool_ref == "task.observe"
        )
        assert len(rereads) == 1 and rereads[0].step_ref == local.step_ref
        async with reopened.database.transaction() as connection:
            await validate_task_records(connection)

    await scenario()


@pytest.mark.parametrize("field,value", (("start", 0.0), ("limit", 1.0)))
async def test_invalid_native_reread_arguments_are_rejected_and_persisted(
    field: str, value: float, factory: PostgresDatabase
) -> None:
    """整数值浮点游标不能被静默转换；真实 journal 保存拒绝观察并允许继续。"""

    async def scenario() -> None:
        database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        backend = PostgresTaskStore(database.database, clock=lambda: _NOW)
        run = await backend.admit(_run())
        source = _Source()

        class Model(AnswerModel):
            def __init__(self) -> None:
                super().__init__()
                self.requests: list[ModelRequest] = []

            def validate_request(self, request: ModelRequest) -> None:
                """ModelRequest 检查已采用调用批次。"""

            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                self.requests.append(request)
                if not request.tools:
                    return await self.generate_answer(request)
                original = _reply(request, "search")
                if original is None:
                    return _call("search", "knowledge.search", {})
                observation = _MODEL_OBSERVATION.validate_json(original)
                rejected = _reply(request, "bad_page")
                if rejected is None:
                    arguments: dict[str, object] = {
                        "observation_ref": observation.observation_ref,
                        "component": "text",
                        "start": 0,
                        "limit": 8,
                        field: value,
                    }
                    definition = next(item for item in request.tools if item.tool_ref == "task.observe")
                    assert Draft202012Validator(read_json_object(definition.parameters_json)).is_valid(arguments)
                    return _call("bad_page", "task.observe", arguments)
                result = _MODEL_OBSERVATION.validate_json(rejected)
                assert result.status == "rejected" and "reread_of" not in json.loads(rejected)
                bad_call = next(
                    call for message in request.messages for call in message.tool_calls if call.call_ref == "bad_page"
                )
                assert type(read_json_object(bad_call.arguments_json)[field]) is float
                return _call(
                    "finish",
                    "task.prepare_answer",
                    self.declare_answer(request, "拒绝无效页码后继续使用原资料。[^C1]", citation_ids=("C1",)),
                )

        model = Model()
        result = await TaskRunner(
            backend, model, TaskToolBindings((source,)), _Authorization(), clock=lambda: _NOW
        ).run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.round.model_calls == 4 and result.round.tool_calls == 3
        assert source.calls == 1 and len(model.requests) == 4
        (reread,) = tuple(
            step
            for step in await backend.steps(_OWNER, run.task_ref)
            if step.kind == "tool" and _CALL.validate_json(step.input_json).tool_ref == "task.observe"
        )
        rejected = _OBSERVATION.validate_json(reread.result_json or "{}")
        assert reread.state == "completed" and rejected.status == "rejected" and (rejected.reread_of is None)
        assert not rejected.source_bindings and (not rejected.citations)
        async with database.database.transaction() as connection:
            await validate_task_records(connection)

    await scenario()


pytestmark = pytest.mark.anyio
