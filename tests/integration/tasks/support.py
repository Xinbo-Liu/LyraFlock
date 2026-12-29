"""任务 PostgreSQL 测试共用真实连接、受理值和可控日志构造器；不聚合导出测试模块。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from pydantic import TypeAdapter

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.runtime.model_output import emit_model_content
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.tasks.models import (
    TaskAnswerEvidence,
    TaskCalculation,
    TaskCallTool,
    TaskDirectQuote,
    TaskObservation,
)
from agent_contracts.tasks.sources import CatalogSourceBinding
from app.application.tasks.answer_stream import AnswerStreamPage
from app.application.tasks.models import ExecutionRound, TaskOwner, TaskRun, TaskState, TaskStep
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction
from app.infrastructure.task_store.answer_stream import read_answer
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.task_stream import TaskAnswerStreamEvent
from app.schemas.time_calibration import TimeCalibrationSnapshot


async def collect_answer_stream(
    connection: PostgresTransaction, task_ref: str, round_number: int, cursor: str | None
) -> AnswerStreamPage:
    """沿真实单帧游标收集已提交事件，保留逐次读取和终态断言。"""
    events: list[TaskAnswerStreamEvent] = []
    while True:
        page = await read_answer(connection, task_ref, round_number, cursor)
        assert len(page.events) <= 1
        events.extend(page.events)
        if page.terminal or not page.events:
            return AnswerStreamPage(tuple(events), page.terminal)
        assert page.events[0].event_id != cursor
        cursor = page.events[0].event_id

_NOW = datetime(2026, 10, 8, tzinfo=UTC)
_EVIDENCE = TypeAdapter(TaskAnswerEvidence)
_TASK_CALL = TypeAdapter(TaskCallTool)
_OBSERVATION = TypeAdapter(TaskObservation)
_OWNER = TaskOwner(source="workbench", namespace="namespace_test", principal_id="user_test")
_SOURCE_BINDING = CatalogSourceBinding(
    scope_json=KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    .canonical_bytes()
    .decode("utf-8"),
    space_ref="01991e44-1122-7111-8111-000000000001",
    source_versions=(("source_test", "version_test"),),
    material_refs=None,
    access_revision=None,
)


def source_binding(
    source_ref: str = "source_test",
    *,
    version_ref: str = "version_test",
    space_ref: str = "01991e44-1122-7111-8111-000000000001",
    material_refs: tuple[str, ...] | None = None,
    access_revision: int | None = None,
    knowledge_version_ref: str | None = None,
) -> CatalogSourceBinding:
    """返回适合 PostgreSQL 序列化测试的闭集目录身份；默认表示尚未知材料清单。"""
    return CatalogSourceBinding(
        scope_json=_SOURCE_BINDING.scope_json,
        space_ref=space_ref,
        source_versions=((source_ref, version_ref),),
        material_refs=material_refs,
        access_revision=access_revision,
        knowledge_version_ref=knowledge_version_ref,
    )


def _run(*, owner: TaskOwner = _OWNER, ref: str = "task_test", key: str = "request_test") -> TaskRun:
    """构造一次已经授权的纯任务受理值，不携带登录上下文或模型 prompt。"""
    return TaskRun(
        task_ref=ref,
        owner=owner,
        request_key=key,
        input_digest="a" * 64,
        goal="比较已选资料并说明依据",
        created_at=_NOW,
        updated_at=_NOW,
        state=TaskState.QUEUED,
        round=ExecutionRound(
            time_calibration=TimeCalibrationSnapshot(),
            number=1, started_at=_NOW, deadline_at=_NOW + timedelta(seconds=600)),
        metadata={},
        source_scope=("source_test",),
        user_inputs=(),
    )


def _store(factory: PostgresDatabase) -> PostgresTaskStore:
    """事务测试使用固定实际时钟；各调用的 now 仍明确推进业务时点。"""
    return PostgresTaskStore(factory, clock=lambda: _NOW)


async def _claim(store: PostgresTaskStore) -> TaskRun:
    """受理后领取短租约，为恢复测试保留尚未耗尽的原轮预算。"""
    run = await store.admit(_run())
    return await store.claim(
        _OWNER,
        run.task_ref,
        expected_revision=run.revision,
        claim_ref="claim_test",
        now=_NOW + timedelta(seconds=1),
        lease_expires_at=_NOW + timedelta(seconds=60),
    )


async def _dispatch(
    store: PostgresTaskStore, run: TaskRun, *, tool_ref: str = "knowledge.search", sequence: int = 1
) -> tuple[TaskRun, TaskStep]:
    """在当前执行轮预约一次工具调用，并写入对应序号的派发步骤。"""
    moment = run.updated_at + timedelta(seconds=1)
    step = TaskStep(
        task_ref=run.task_ref,
        round_number=run.round.number,
        sequence=sequence,
        step_ref=f"step_test_{sequence}",
        kind="tool",
        state="dispatched",
        created_at=moment,
        updated_at=moment,
        input_json=_TASK_CALL.dump_json(TaskCallTool(tool_ref=tool_ref)).decode(),
    )
    changed = run.model_copy(
        update={"updated_at": moment, "round": run.round.model_copy(update={"tool_calls": run.round.tool_calls + 1})}
    )
    return (await store.save(changed, expected_revision=run.revision, claim_ref=run.claim_ref, step=step), step)


async def _finish_step(
    store: PostgresTaskStore, run: TaskRun, step: TaskStep, observation: TaskObservation | None = None
) -> tuple[TaskRun, TaskStep]:
    """用固定合同逐次编码新观察并持久化，供重开、授权元数据与撤权测试使用。"""
    moment = run.updated_at + timedelta(seconds=1)
    result = _OBSERVATION.dump_json(
        observation or TaskObservation(
            tool_ref="knowledge.search", status="success", text="合成资料原文", source_bindings=(source_binding(),)
        )
    ).decode("utf-8")
    step = step.model_copy(update={"state": "completed", "result_json": result, "updated_at": moment})
    changed = run.model_copy(update={"updated_at": moment})
    return (await store.save(changed, expected_revision=run.revision, claim_ref=run.claim_ref, step=step), step)


class AnswerModel:
    """脚本模型按实际工具可见性选择直接正文或依据声明。"""

    def __init__(self) -> None:
        self._answer_texts: dict[str, str] = {}

    async def answer_turn(self, request: ModelRequest, answer: str, *, call_ref: str) -> ModelTurn:
        """普通回答不虚构准备调用；有实际依据时沿用声明与正文两个模型轮次。"""
        if any(tool.tool_ref == "task.prepare_answer" for tool in request.tools):
            arguments = self.declare_answer(request, answer)
            return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(ToolCall(
                call_ref=call_ref, tool_ref="task.prepare_answer", arguments_json=json.dumps(arguments)),)))
        await emit_model_content(answer)
        return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=answer))

    def declare_answer(
        self,
        request: ModelRequest,
        answer: str,
        *,
        citation_ids: tuple[str, ...] = (),
        direct_quotes: tuple[TaskDirectQuote, ...] = (),
        calculations: tuple[TaskCalculation, ...] = (),
    ) -> dict[str, object]:
        """工具参数只声明依据；预定正文留在测试模型内，不能提前交给任务。"""
        self._answer_texts[request.trace_id] = answer
        evidence = TaskAnswerEvidence(
            citation_ids=citation_ids, direct_quotes=direct_quotes, calculations=calculations
        )
        return dict(_EVIDENCE.dump_python(evidence, mode="json"))

    async def generate_answer(self, request: ModelRequest) -> ModelTurn:
        """执行器关闭工具后才发布普通正文，根任务与子任务共享相同两阶段约束。"""
        assert not request.tools
        body = self._answer_texts[request.trace_id]
        await emit_model_content(body)
        return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=body))


NOW = datetime(2026, 10, 8, 1, 2, 3, 456789, tzinfo=UTC)


@asynccontextmanager
async def _stores(database: PostgresDatabase) -> AsyncIterator[tuple[PostgresConversationStore, PostgresTaskStore]]:
    await database.astart()
    try:
        conversations = PostgresConversationStore(database, storage_generation=database.profile.storage_generation)
        tasks = PostgresTaskStore(database, clock=lambda: NOW, message_writer=conversations.commit_task_message)
        await conversations.astart()
        yield conversations, tasks
    finally:
        await database.aclose()
