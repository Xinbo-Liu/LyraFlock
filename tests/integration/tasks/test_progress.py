"""通过 PostgreSQL 核对任务进度、轮次分页、授权与过程计量。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from pydantic import JsonValue, TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.runtime.model_configuration import TaskModelBinding, initial_model_generations
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ToolCall
from agent_contracts.tasks.models import (
    ReadingCoverage,
    TaskAnswer,
    TaskAskUser,
    TaskCallTool,
    TaskFinish,
    TaskObservation,
    TaskQuestionOption,
)
from agent_contracts.tasks.outputs import markdown_output
from agent_contracts.tasks.sources import AttachmentSourceBinding
from agent_runtime.ports import ModelPort
from agent_runtime.state import CallRecord, RuntimeJob, RuntimeSnapshot
from app.application.tasks.authorization import (
    TaskKnowledgeAuthorization,
    task_identity_reference,
    task_owner,
)
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskNotFound
from app.application.tasks.models import (
    ExecutionRound,
    TaskMessageCommit,
    TaskOwner,
    TaskProgressSnapshot,
    TaskRun,
    TaskState,
    TaskStep,
)
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.ports import TaskToolContext, TaskToolPort
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.user import TaskUserUseCases
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, utc_microseconds
from app.infrastructure.task_store.history_reads import read_event_history
from app.infrastructure.task_store.rows import outcome_payload, step_payload, task_payload
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.context import TrustedContext
from app.schemas.tasks import TaskControl, TaskProgressData
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.identity_access_test_support import build_test_trusted_context
from tests.unit.tasks.support import (
    CITATION,
    ScriptModel,
    Tool,
    _UnusedTaskConversationAccess,
    native_assistant_turn,
    native_tool_turn,
    source_binding,
    task_answer_turns,
    task_ask_user_turn,
)

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 10, 8, tzinfo=UTC)
_PRIVATE_QUESTION = "private-progress-question-4e15c7"
_PRIVATE_RESULT = "private-progress-result-48c6d2"
_PRIVATE_HISTORY = "private-progress-history-f3b719"
_PRIVATE_RUNTIME = "private-progress-runtime-8ad2ce"
_PRIVATE_TOOL_INPUT_OLD = "private-old-tool-input-2831a5"
_PRIVATE_TOOL_RESULT_OLD = "private-old-tool-result-14980d"
_PRIVATE_TOOL_INPUT_CURRENT = "private-current-tool-input-8c04e1"
_PRIVATE_ERROR = "private-current-tool-error-5f3a62"
_PRIVATE_LATE_RESULT = "private-late-tool-result-ec49c7"
_PRIVATE_REASON = "private-progress-reason-5d94b1"


def _context(
    *,
    authorization_space_ref: str = "A" * 22,
    principal_id: str = "principal_progress",
) -> TrustedContext:
    """创建可恢复任务身份所需的合成认证上下文。"""

    return build_test_trusted_context(
        scope_refs=("business.read",),
        authorization_space_ref=authorization_space_ref,
        principal_id=principal_id,
    )


async def _seed_database(pool: PostgresDatabase, owner: TaskOwner, conversation_id: str) -> PostgresConversationStore:
    """用已安装的真实 PostgreSQL Schema 建立任务受理所需的归属行。"""
    database = PostgresConversationStore(pool, storage_generation=pool.profile.storage_generation)
    await database.astart()
    async with pool.transaction() as connection:
        await connection.execute(
            "INSERT INTO conversations (authorization_space_ref,conversation_id,context_snapshot_ref,"
            "context_snapshot_hash,audit_ref,created_at,updated_at,deleted_at,next_sequence) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,NULL,0)",
            (
                owner.namespace,
                conversation_id,
                "context_progress_test",
                "hash_progress_test",
                "audit_progress_test",
                utc_microseconds(_NOW),
                utc_microseconds(_NOW),
            ),
        )
    return database


def _run(context: TrustedContext, *, task_ref: str, conversation_id: str) -> TaskRun:
    """构造数据库允许受理的首轮任务，历史文本作为待隐藏的私有元数据。"""

    return TaskRun(
        task_ref=task_ref,
        owner=task_owner(context),
        request_key=f"request_{task_ref}",
        input_digest="a" * 64,
        goal="比较已选资料中的实施条件。",
        created_at=_NOW,
        updated_at=_NOW,
        round=ExecutionRound(
            time_calibration=TimeCalibrationSnapshot(),
            number=1,
            started_at=_NOW,
            deadline_at=_NOW + timedelta(seconds=600),
        ),
        metadata={
            "conversation_id": conversation_id,
            "identity_ref": task_identity_reference(context),
            "trace_id": context.trace_id,
            "history": [{"text": _PRIVATE_HISTORY}],
        },
    )


class _ProgressStack:
    """把原生异步 PostgreSQL 仓储和任务应用用例收在单测试资源内。"""

    def __init__(
        self,
        database: PostgresConversationStore,
        context: TrustedContext,
        *,
        model: ModelPort | None = None,
        tools: Iterable[TaskToolPort] = (),
    ) -> None:
        self.context = context
        self.owner = task_owner(context)
        self.conversation_id = "conversation_task_progress"
        self.database = database
        self.backend = PostgresTaskStore(database.database, clock=lambda: _NOW,
                                         message_writer=database.commit_task_message)
        self.store = self.backend
        self.authorization = TaskKnowledgeAuthorization(None)
        self.authorization.bind(context)
        self.model = model or ScriptModel(task_answer_turns(TaskFinish(answer="测试结果")))
        self.runner = TaskRunner(
            self.store,
            self.model,
            TaskToolBindings(tools),
            self.authorization,
            clock=lambda: _NOW,
        )
        self.service = TaskService(
            self.store,
            self.runner,
            self.authorization,
            clock=lambda: _NOW,
        )
        self.use_cases = TaskUserUseCases(self.service, self.authorization, _UnusedTaskConversationAccess())

    @classmethod
    async def create(
        cls,
        pool: PostgresDatabase,
        context: TrustedContext,
        *,
        model: ModelPort | None = None,
        tools: Iterable[TaskToolPort] = (),
    ) -> _ProgressStack:
        """在当前测试事件循环启动连接池；初始化失败也关闭池。"""
        await pool.astart()
        try:
            database = await _seed_database(pool, task_owner(context), "conversation_task_progress")
            return cls(database, context, model=model, tools=tools)
        except BaseException:
            await pool.aclose()
            raise

    async def close(self) -> None:
        """先停止服务的后台任务，再关闭同一事件循环的 PostgreSQL 池。"""
        try:
            await self.service.aclose()
        finally:
            await self.database.database.aclose()


def _call_json(tool_ref: str, arguments: dict[str, JsonValue]) -> str:
    """按持久工具输入合同生成 JSON。"""

    return TypeAdapter(TaskCallTool).dump_json(TaskCallTool(tool_ref=tool_ref, arguments=arguments)).decode()


async def _seed_two_round_private_task(
    stack: _ProgressStack, *, model_binding: TaskModelBinding | None = None,
) -> TaskRun:
    """经 PostgreSQL CAS 写入旧轮来源观察与当前轮私有运行状态。"""

    task_ref = "task_safe_progress_rounds"
    queued = await stack.backend.admit(
        _run(stack.context, task_ref=task_ref, conversation_id=stack.conversation_id).model_copy(
            update={"model_binding": model_binding},
        )
    )
    claim1 = await stack.backend.claim(
        stack.owner,
        task_ref,
        expected_revision=queued.revision,
        claim_ref="claim_progress_round1",
        now=_NOW,
        lease_expires_at=_NOW + timedelta(seconds=45),
    )
    old_observation = TaskObservation(
        tool_ref="knowledge.search",
        status="success",
        text=_PRIVATE_TOOL_RESULT_OLD,
        source_bindings=(source_binding("private_progress_source"),),
    )
    old_step = TaskStep(
        task_ref=task_ref,
        round_number=1,
        sequence=1,
        step_ref="step_progress_old_tool",
        kind="tool",
        state="completed",
        created_at=_NOW,
        updated_at=_NOW,
        input_json=_call_json("knowledge.search", {"query": _PRIVATE_TOOL_INPUT_OLD}),
        result_json=TypeAdapter(TaskObservation).dump_json(old_observation).decode(),
    )
    running1 = claim1.model_copy(update={"round": claim1.round.model_copy(update={"tool_calls": 1})})
    dispatched1 = await stack.backend.save(
        running1,
        expected_revision=claim1.revision,
        claim_ref=claim1.claim_ref,
        step=old_step.model_copy(update={"state": "dispatched", "result_json": None}),
    )
    saved1 = await stack.backend.save(
        dispatched1,
        expected_revision=dispatched1.revision,
        claim_ref=claim1.claim_ref,
        step=old_step,
    )
    waiting = await stack.backend.control(
        stack.owner,
        task_ref,
        expected_revision=saved1.revision,
        action="wait",
        now=_NOW,
        reason="runtime_blocked",
    )
    next_started = _NOW + timedelta(seconds=1)
    round2 = ExecutionRound(
        time_calibration=TimeCalibrationSnapshot(),
        number=2,
        started_at=next_started,
        deadline_at=next_started + timedelta(seconds=600),
    )
    queued2 = await stack.backend.control(
        stack.owner,
        task_ref,
        expected_revision=waiting.revision,
        action="continue",
        now=next_started,
        new_round=round2,
    )
    claim2 = await stack.backend.claim(
        stack.owner,
        task_ref,
        expected_revision=queued2.revision,
        claim_ref="claim_progress_round2",
        now=next_started,
        lease_expires_at=next_started + timedelta(seconds=45),
    )
    current_call = ToolCall(
        call_ref="call_progress_current",
        tool_ref="knowledge.search",
        arguments_json=json.dumps({"query": _PRIVATE_TOOL_INPUT_CURRENT}),
    )
    runtime_state = RuntimeSnapshot(
        root_ref=task_ref,
        deadline_unix=round2.deadline_at.timestamp(),
        limits=round2.limits,
        jobs=(
            RuntimeJob(
                job_ref=task_ref,
                goal=claim2.goal,
                messages=(
                    # 隐藏运行消息与工具参数都只能留在 durable runtime state。
                    ModelMessage(role=MessageRole.SYSTEM, content_text=_PRIVATE_RUNTIME),
                    ModelMessage(role=MessageRole.USER, content_text=claim2.goal),
                    ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(current_call,)),
                ),
                initial_message_count=2,
                calls=(CallRecord(call=current_call, attempts=1,
                                  execution_ref="execution_progress_current"),),
            ),
        ),
        tool_calls=1,
    )
    current_step = TaskStep(
        task_ref=task_ref,
        round_number=2,
        sequence=2,
        step_ref="execution_progress_current_1",
        kind="tool",
        state="unknown",
        created_at=next_started,
        updated_at=next_started,
        input_json=_call_json("knowledge.search", {"query": _PRIVATE_TOOL_INPUT_CURRENT}),
        error_code=_PRIVATE_ERROR,
    )
    dispatched2 = await stack.backend.save(
        claim2,
        expected_revision=claim2.revision,
        claim_ref=claim2.claim_ref,
        step=current_step.model_copy(update={"state": "dispatched", "error_code": None}),
    )
    completed = dispatched2.model_copy(
        update={
            "state": TaskState.COMPLETED,
            "result": TaskAnswer(outputs=(markdown_output(_PRIVATE_RESULT),)),
            "reason": _PRIVATE_REASON,
            "claim_ref": None,
            "lease_expires_at": None,
            "round": claim2.round.model_copy(update={"tool_calls": 1}),
            "runtime_state": TypeAdapter(RuntimeSnapshot).dump_json(runtime_state).decode(),
        }
    )
    return await stack.backend.save(
        completed,
        expected_revision=dispatched2.revision,
        claim_ref=claim2.claim_ref,
        step=current_step,
    )


def test_round_directory_pages_frozen_budgets_without_private_records(postgres_core_database: PostgresDatabase) -> None:
    """跨页目录保留各轮的原预算和截止，并核对任务归属及会话可见性。"""

    async def scenario() -> None:
        stack = await _ProgressStack.create(postgres_core_database, _context())
        try:
            current = await stack.backend.admit(
                _run(stack.context, task_ref="task_many_rounds", conversation_id=stack.conversation_id)
            )
            initial_round = current.round
            later_limits = replace(initial_round.limits, model_calls=17)
            last_round = TASK_POLICY.history_rounds + 2
            for number in range(2, last_round + 1):
                current = await stack.backend.control(
                    stack.owner,
                    current.task_ref,
                    expected_revision=current.revision,
                    action="wait",
                    now=_NOW,
                    reason="repeated_invalid_output",
                )
                current = await stack.backend.control(
                    stack.owner,
                    current.task_ref,
                    expected_revision=current.revision,
                    action="continue",
                    now=_NOW,
                    new_round=ExecutionRound(
                        time_calibration=TimeCalibrationSnapshot(),
                        number=number, started_at=_NOW, deadline_at=_NOW + timedelta(hours=1), timeout_seconds=3600,
                        limits=later_limits,
                    ),
                )
            first = await stack.backend.history_rounds(stack.owner, current.task_ref)
            second = await stack.backend.history_rounds(
                stack.owner, current.task_ref, before_round=first.next_before_round
            )
            assert [item.round_number for item in first.items] == list(range(last_round, 2, -1))
            assert [item.round_number for item in second.items] == [2, 1]
            assert second.next_before_round is None
            assert first.items[0].limits == later_limits and first.items[0].timeout_seconds == 3600
            assert [item.limits for item in second.items] == [later_limits, initial_round.limits]
            assert second.items[-1].deadline_at == initial_round.deadline_at
            assert _PRIVATE_HISTORY not in first.model_dump_json()
            with pytest.raises(TaskNotFound):
                await stack.backend.history_rounds(
                    stack.owner.model_copy(update={"namespace": "another"}), current.task_ref
                )
            async with stack.database.database.transaction() as connection:
                await connection.execute(
                    "UPDATE conversations SET deleted_at=%s WHERE conversation_id=%s",
                    (utc_microseconds(_NOW), stack.conversation_id),
                )
            with pytest.raises(TaskNotFound):
                await stack.backend.history_events(stack.owner, current.task_ref, 1)
        finally:
            await stack.close()

    asyncio.run(scenario())


async def _seed_delegated_round(stack: _ProgressStack, *, task_ref: str, count: int) -> tuple[TaskRun, TaskStep]:
    """在后续步骤执行期间保留一个未闭合的委派，供双向翻页与迟到结果共用。"""
    backend = stack.backend
    queued = await backend.admit(_run(stack.context, task_ref=task_ref, conversation_id=stack.conversation_id))
    run = await backend.claim(
        stack.owner,
        task_ref,
        expected_revision=queued.revision,
        claim_ref="claim_progress_many_events",
        now=_NOW,
        lease_expires_at=_NOW + timedelta(seconds=45),
    )
    parent = TaskStep(task_ref=task_ref, round_number=run.round.number, sequence=1, step_ref="step_parent",
                      kind="delegation", state="dispatched", created_at=_NOW, updated_at=_NOW, input_json="{}")
    run = await backend.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=parent)
    private_input = json.dumps({"private_value": _PRIVATE_TOOL_INPUT_CURRENT})
    records = [step_payload(TaskStep(
        task_ref=task_ref, round_number=run.round.number, sequence=sequence,
        step_ref=f"step_progress_validation_{sequence}", parent_step_ref=parent.step_ref if sequence == 2 else None,
        kind="validation", state="completed", created_at=_NOW, updated_at=_NOW,
        input_json=private_input, error_code="validation_recorded",
    )) for sequence in range(2, count + 1)]
    # 分页使用已持久化的历史；任务和轮次修订与逐项保存后的快照一致。
    run = run.model_copy(update={"revision": run.revision + len(records)})
    async with stack.database.database.transaction() as connection:
        await connection.execute(
            "INSERT INTO agent_task_steps(task_ref,round_number,sequence,step_ref,step_json) "
            "SELECT %s,%s,(raw::json->>'sequence')::int,raw::json->>'step_ref',raw FROM unnest(%s::text[]) AS r(raw)",
            (task_ref, run.round.number, records),
        )
        await connection.execute("UPDATE agent_tasks SET revision=%s,payload_json=%s WHERE task_ref=%s",
                                 (run.revision, task_payload(run), task_ref))
        await connection.execute("UPDATE agent_task_rounds SET outcome_json=%s WHERE task_ref=%s AND round_number=%s",
                                 (outcome_payload(run), task_ref, run.round.number))
    return run, parent


def test_progress_is_safe_current_round_metadata_without_source_permission(
    postgres_core_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证来源权限不可用时仍可读本人当前轮进度，结果与历史正文继续阻断。"""

    async def scenario() -> None:
        context = _context()
        stack = await _ProgressStack.create(postgres_core_database, context)
        try:
            binding = TaskModelBinding(
                "test-model", "private_provider_progress", "private_config_progress", "private_resource_progress",
                300.0, 1.0, revision=7, generation=initial_model_generations()[2])
            current = await _seed_two_round_private_task(stack, model_binding=binding)
            progress = await stack.use_cases.progress(context, current.task_ref)
            latest = AsyncMock(return_value="message_progress")
            monkeypatch.setattr(stack.use_cases.conversations, "latest_task_message", latest)
            linked = await stack.use_cases.linked_progress(context, current.task_ref)
            latest.assert_awaited_once_with(stack.conversation_id, current.task_ref, trusted_context=context)
            assert linked.latest_message_id == "message_progress"
            assert linked.model_profile is not None
            assert linked.model_profile.generation == binding.generation
            assert linked.model_profile.revision == 7
            assert set(linked.model_profile.model_dump()) == {
                "revision", "generation", "timeout_seconds", "temperature",
            }

            assert isinstance(progress, TaskProgressData)
            public_fields = progress.model_dump(mode="python")
            assert public_fields["control_decision"] is None
            assert set(public_fields) == {
                "control_decision",
                "mcp",
                "task_ref",
                "conversation_id",
                "goal",
                "state",
                "revision",
                "created_at",
                "updated_at",
                "round_number",
                "model_calls",
                "tool_calls",
                "requires_input",
                "reason_code",
                "trace_id",
                "events_truncated",
                "latest_event",
                "events",
            }
            assert progress.task_ref == current.task_ref
            assert progress.conversation_id == stack.conversation_id
            assert progress.goal == current.goal
            assert progress.revision == current.revision
            assert progress.round_number == 2
            assert progress.state == TaskState.COMPLETED.value
            assert progress.model_calls == 0
            assert progress.tool_calls == 1
            assert progress.requires_input is False
            assert progress.events_truncated is False
            assert len(progress.events) == 1
            event = progress.events[0]
            assert progress.latest_event == event
            assert event.model_dump(mode="python") == {
                "sequence": 2,
                "round_number": 2,
                "kind": "tool",
                "state": "unknown",
                "created_at": _NOW.replace(second=1),
                "completed_at": None,
            }

            # Service 的内部边界同样是窄元数据，不把完整 TaskRun/轮次身份交给展示层。
            snapshot, service_events = await stack.service.progress(stack.owner, current.task_ref)
            assert isinstance(snapshot, TaskProgressSnapshot)
            assert not isinstance(snapshot, TaskRun)
            snapshot_fields = snapshot.model_dump(mode="python")
            assert snapshot_fields["control_decision"] is None
            assert snapshot_fields["agent"] is snapshot_fields["branch"] is None
            assert snapshot_fields["parallel"] is False
            assert linked.agent is None and linked.branch is None and linked.parallel is False
            assert not {"agent", "branch", "parallel"}.intersection(public_fields)
            assert snapshot_fields["web_enabled"] is False
            assert set(snapshot_fields) == {
                "web_enabled",
                "agent",
                "branch",
                "parallel",
                "control_decision",
                "task_ref",
                "conversation_id",
                "goal",
                "state",
                "revision",
                "created_at",
                "updated_at",
                "round_number",
                "model_calls",
                "tool_calls",
                "requires_input",
                "reason",
                "trace_id",
                "events_truncated",
                "latest_event",
                "model_binding",
                "mcp_plugin_ids",
            }
            assert snapshot_fields["task_ref"] == current.task_ref
            assert snapshot_fields["conversation_id"] == stack.conversation_id
            assert snapshot_fields["round_number"] == 2
            assert snapshot.requires_input is False
            assert snapshot.events_truncated is False
            assert snapshot.model_binding == binding
            assert progress.mcp is not None and progress.mcp.plugin_ids == [] and snapshot.mcp_plugin_ids == ()
            assert not {
                "round",
                "metadata",
                "runtime_state",
                "result",
                "question",
                "execution_identity",
                "source_scope",
                "reason_code",
            }.intersection(snapshot_fields)
            assert len(service_events) == 1
            assert service_events[0].sequence == 2

            public_json = progress.model_dump_json() + linked.model_dump_json()
            for private_value in (
                _PRIVATE_RESULT,
                _PRIVATE_HISTORY,
                _PRIVATE_RUNTIME,
                _PRIVATE_TOOL_INPUT_OLD,
                _PRIVATE_TOOL_RESULT_OLD,
                _PRIVATE_TOOL_INPUT_CURRENT,
                _PRIVATE_ERROR,
                _PRIVATE_REASON,
                binding.provider_ref,
                binding.model_config_ref,
                binding.resource_ref,
            ):
                assert private_value not in public_json
            assert '"tool_ref"' not in public_json
            assert '"question"' not in public_json

            # 进度没有建立来源许可；两个正文入口仍执行同一个真实授权端口。
            with pytest.raises(TaskAuthorizationUnavailable):
                await stack.use_cases.result(context, current.task_ref)
            with pytest.raises(TaskAuthorizationUnavailable):
                await stack.use_cases.round(context, current.task_ref, 1)
        finally:
            await stack.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("wrong_identity", ("source", "namespace", "principal"))
def test_progress_treats_other_namespace_or_owner_as_not_found(
    wrong_identity: str,
    postgres_core_database: PostgresDatabase,
) -> None:
    """归属检查继续使用当前认证给出的完整 owner 三元组。"""

    async def scenario() -> None:
        context = _context()
        stack = await _ProgressStack.create(postgres_core_database, context)
        try:
            queued = await stack.backend.admit(
                _run(stack.context, task_ref="task_progress_owner", conversation_id=stack.conversation_id)
            )
            if wrong_identity == "source":
                with pytest.raises(TaskNotFound):
                    await stack.service.progress(
                        stack.owner.model_copy(update={"source": "business"}),
                        queued.task_ref,
                    )
                return
            if wrong_identity == "namespace":
                wrong_context = _context(authorization_space_ref="B" * 22)
            else:
                wrong_context = _context(principal_id="another_progress_owner")
            with pytest.raises(TaskNotFound):
                await stack.use_cases.progress(wrong_context, queued.task_ref)
        finally:
            await stack.close()

    asyncio.run(scenario())


def test_progress_refuses_a_payload_owner_inconsistent_with_its_index(postgres_core_database: PostgresDatabase) -> None:
    """损坏的归属快照不能让 SQL 索引授权交付另一主体的用户目标。"""

    async def scenario() -> None:
        context = _context()
        stack = await _ProgressStack.create(postgres_core_database, context)
        try:
            queued = await stack.backend.admit(
                _run(context, task_ref="task_progress_corrupt_owner", conversation_id=stack.conversation_id)
            )
            corrupted = queued.model_copy(
                update={
                    "owner": queued.owner.model_copy(update={"principal_id": "another_progress_owner"}),
                    "goal": _PRIVATE_RESULT,
                }
            )
            async with stack.database.database.transaction() as connection:
                await connection.execute(
                    "UPDATE agent_tasks SET payload_json=%s WHERE task_ref=%s",
                    (task_payload(corrupted), queued.task_ref),
                )
            with pytest.raises(TaskNotFound):
                await stack.use_cases.progress(context, queued.task_ref)
        finally:
            await stack.close()

    asyncio.run(scenario())


def test_quantity_pause_history_preserves_diagnosis_and_original_repetition_count(
    postgres_core_database: PostgresDatabase,
) -> None:
    """真实拒稿回执投影固定诊断和计数；已暂停的原轮不公开草稿、来源或比较签名。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="已读取合成记录。",
                citations=(replace(CITATION, quote="传动效率为76%。"),))

        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            native_tool_turn(("task.prepare_answer", {"citation_ids": ["C1"], "direct_quotes": [],
                                                    "calculations": [], "body_complete": False})),
            *(native_assistant_turn(f"传动效率为{value}%。[^C1]") for value in (67, 68, 69)))
        context = _context()
        stack = await _ProgressStack.create(postgres_core_database, context, model=model, tools=(Tool(observed),))
        try:
            queued = await stack.backend.admit(
                _run(stack.context, task_ref="task_quantity_history", conversation_id=stack.conversation_id))
            paused = await stack.runner.run(queued)
            assert paused.state is TaskState.WAITING_INPUT and paused.reason == "repeated_invalid_output"
            assert paused.result is None and paused.question is None
            assert paused.round.model_calls == len(model.requests) == 5
            page = await stack.use_cases.history_events(context, paused.task_ref, 1)
            rejected = [event for event in page.items if event.rejection_category]
            assert [event.rejection_count for event in rejected] == [1, 2, 3]
            assert all(event.rejection_category == "answer_declaration" for event in rejected)
            assert all([(issue.code, issue.field, issue.index, issue.rule_id) for issue in event.issues]
                       == [("quantity_value_mismatch", "answer", 0, None)] for event in rejected)
            assert all(event.rejection_count is None for event in page.items if not event.rejection_category)
            public = page.model_dump_json()
            assert all(value not in public for value in ("signature", "source_identity", "76%", "67%", "C1"))
            text_receipt = TaskObservation(tool_ref="assistant.text", status="rejected", text="需核对",
                data={"output_rejection": '{"category":"answer_declaration","consecutive_count":3,"issues":[]}'})
            encoded = TypeAdapter(TaskObservation).dump_json(text_receipt).decode()
            with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
                async with postgres_core_database.transaction() as connection:
                    await connection.execute(
                        "UPDATE agent_task_steps SET step_json=app_core.patch_json_fields(step_json,"
                        "ARRAY['result_json'],ARRAY[%s]::text[]) WHERE task_ref=%s AND sequence=%s",
                        (dumps_canonical_json(encoded), paused.task_ref, rejected[-1].sequence),
                    )
                    await read_event_history(connection, paused, 1, None)
        finally:
            await stack.close()

    asyncio.run(scenario())


def test_progress_marks_waiting_input_without_returning_question(
    postgres_core_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """进度与取消只交付状态；原问题及选项仍按当前资料权限读取。"""

    async def scenario() -> None:
        context = _context()
        options = (TaskQuestionOption(option_id="option_private", label="原资料中的待核方案"),)
        model = ScriptModel(task_ask_user_turn(TaskAskUser(question=_PRIVATE_QUESTION, options=options)))
        stack = await _ProgressStack.create(postgres_core_database, context, model=model)
        try:
            run = _run(stack.context, task_ref="task_progress_question", conversation_id=stack.conversation_id)
            message = TaskMessageCommit(conversation_id=stack.conversation_id, message_id="message_question",
                                        text=run.goal, created_at=_NOW, execution_ref="execution_question")
            queued = await stack.backend.admit(run.model_copy(update={
                "request_key": f"{message.conversation_id}:{message.message_id}",
                "metadata": {**run.metadata, "user_message_id": message.message_id},
            }), message=message, expected_control_version="empty")
            waiting = await stack.runner.run(queued)
            assert waiting.state is TaskState.WAITING_INPUT
            assert waiting.question == _PRIVATE_QUESTION

            progress = await stack.use_cases.progress(context, queued.task_ref)
            assert progress.requires_input is True
            assert progress.state == TaskState.WAITING_INPUT.value
            assert _PRIVATE_QUESTION not in progress.model_dump_json()
            assert "question" not in progress.model_dump(mode="python")
            assert all(
                set(event.model_dump(mode="python"))
                == {"sequence", "round_number", "kind", "state", "created_at", "completed_at"}
                for event in progress.events
            )
            with monkeypatch.context() as patch:
                denied = AsyncMock(side_effect=TaskAuthorizationDenied("authorization_revoked"))
                patch.setattr(stack.authorization, "authorize", denied)
                cancelled = await stack.use_cases.cancel_task(context, queued.task_ref,
                    TaskControl(expected_revision=progress.revision))
                assert cancelled.state == "cancelled" and cancelled.reason_code == "user_cancelled"
                assert cancelled.question is None and not cancelled.question_options
                assert cancelled.question_step_ref is None
                assert _PRIVATE_QUESTION not in cancelled.model_dump_json()
                assert options[0].label not in cancelled.model_dump_json()
                denied.assert_not_awaited()
                with pytest.raises(TaskAuthorizationDenied):
                    await stack.use_cases.round(context, queued.task_ref, waiting.round.number)
            history = await stack.use_cases.round(context, queued.task_ref, waiting.round.number)
            assert history.state == "cancelled" and history.question == waiting.question
            assert tuple(history.question_options) == options and history.question_step_ref == waiting.question_step_ref
        finally:
            await stack.close()

    asyncio.run(scenario())


def test_progress_limits_events_to_latest_two_hundred_in_sequence_order(
    postgres_core_database: PostgresDatabase,
) -> None:
    """较长任务只返回当前轮最近 200 条，不把步骤输入或错误字段带到投影。"""

    assert TaskProgressData.model_json_schema()["properties"]["events"]["maxItems"] == TASK_POLICY.progress_events

    async def scenario() -> None:
        context = _context()
        stack = await _ProgressStack.create(postgres_core_database, context)
        try:
            current, parent = await _seed_delegated_round(
                stack,
                task_ref="task_progress_event_limit",
                count=201,
            )
            progress = await stack.use_cases.progress(context, current.task_ref)

            assert progress.events_truncated is True
            assert len(progress.events) == 200
            assert [event.sequence for event in progress.events] == list(range(2, 202))
            assert all(event.round_number == 1 for event in progress.events)
            assert all(
                set(event.model_dump(mode="python"))
                == {"sequence", "round_number", "kind", "state", "created_at", "completed_at"}
                for event in progress.events
            )
            assert _PRIVATE_TOOL_INPUT_CURRENT not in progress.model_dump_json()
            sequences: list[int] = []
            cursor = None
            sizes = []
            while True:
                page = await stack.use_cases.history_events(context, current.task_ref, 1, before_sequence=cursor)
                if cursor is None:
                    assert page.resume_after_sequence == 0 and page.items[0].sequence == 102
                sizes.append(len(page.items))
                sequences = [event.sequence for event in page.items] + sequences
                assert _PRIVATE_TOOL_INPUT_CURRENT not in page.model_dump_json()
                assert all(event.round_number == 1 for event in page.items)
                cursor = page.next_before_sequence
                if cursor is None:
                    break
            assert sizes == [100, 100, 1]
            assert sequences == list(range(1, 202))
            # 同一组真实步骤同时核对正向分页、闭合游标和越过轮末后的空页。
            after = 0
            for expected in (sequences[:100], sequences[100:200], sequences[200:]):
                page = await stack.use_cases.history_events(context, current.task_ref, 1, after_sequence=after)
                assert [item.sequence for item in page.items] == expected
                if after == 0:
                    assert page.items[0].activity == "delegation" and page.items[1].parent_sequence == 1
                assert page.resume_after_sequence == (0 if after == 0 else expected[-1])
                assert page.next_after_sequence == (expected[-1] if expected[-1] < sequences[-1] else None)
                after = expected[-1]
            await stack.backend.save(current, expected_revision=current.revision, claim_ref=current.claim_ref,
                                     step=parent.interrupted(_NOW))
            changed = await stack.use_cases.history_events(context, current.task_ref, 1, after_sequence=0)
            assert changed.items[0].state == "unknown" and changed.resume_after_sequence == 100
            tail = await stack.use_cases.history_events(context, current.task_ref, 1, after_sequence=after)
            assert not tail.items and tail.resume_after_sequence == after
            with pytest.raises(ValueError, match="task_event_cursor_invalid"):
                await stack.use_cases.history_events(context, current.task_ref, 1, before_sequence=1, after_sequence=0)
        finally:
            await stack.close()

    asyncio.run(scenario())


def test_attachment_reading_spans_event_pages_without_recounting_text(postgres_core_database: PostgresDatabase) -> None:
    """图片补读带回首窗时，整轮统计与当前可见的步骤分页无关。"""
    async def scenario() -> None:
        stack = await _ProgressStack.create(postgres_core_database, _context())
        try:
            run, _ = await _seed_delegated_round(stack, task_ref="task_attachment_windows", count=0)
            attachment = "01940000-0000-7000-8000-000000000001"
            binding = AttachmentSourceBinding(conversation_id=stack.conversation_id, attachment_ref=attachment,
                                              content_digest="a" * 64)
            for seq, start, size, last, image in ((2, 0, 18, False, None), (3, 18, 12, True, None),
                                                  (4, 0, 18, False, 1)):
                win = ReadingCoverage(reading_ref="attachment:" + attachment, total_units=1, start_unit=0,
                    start_character=start, end_unit=int(last), end_character=0 if last else start + size,
                    read_characters=size, reached_end=last)
                receipt = TaskObservation(tool_ref="attachment.read", status="success", text=_PRIVATE_TOOL_RESULT_OLD,
                    observation_ref=f"step_window_{seq}",
                    reading_coverage=(win,), source_bindings=(binding,), data={"page": 1, "attachment_number": 1,
                        "filename": "材料.docx", "images": {"total": 1, "read": image}})
                step = TaskStep(task_ref=run.task_ref, round_number=1, sequence=seq, step_ref=f"step_window_{seq}",
                    kind="tool", state="dispatched", created_at=_NOW, updated_at=_NOW,
                    input_json=dumps_canonical_json({"tool_ref": "attachment.read", "action": "call_tool",
                                                     "arguments": {"attachment_ref": attachment}}))
                run = await stack.backend.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=step)
                step = step.model_copy(update={"state": "completed",
                    "result_json": TypeAdapter(TaskObservation).dump_json(receipt).decode()})
                run = await stack.backend.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=step)
            for cursor in (None, 3):
                page = await stack.use_cases.history_events(stack.context, run.task_ref, 1, before_sequence=cursor)
                item, = page.attachment_readings
                assert (item.filename, item.text_state, item.characters) == ("材料.docx", "complete", 30)
                assert (item.images_read, item.images_total) == (1, 1)
                assert _PRIVATE_TOOL_RESULT_OLD not in page.model_dump_json()
        finally:
            await stack.close()
    asyncio.run(scenario())


def test_history_does_not_promote_business_data_to_rejection_metadata(postgres_core_database: PostgresDatabase) -> None:
    """普通业务观察与控制收据可以使用同名字段，历史页只公开属于当前能力的元数据。"""

    async def scenario() -> None:
        statuses: tuple[Literal["success", "rejected"], ...] = ("success", "rejected")
        values: tuple[JsonValue, ...] = (
            _PRIVATE_TOOL_RESULT_OLD,
            {"category": _PRIVATE_TOOL_RESULT_OLD, "consecutive_count": 3,
             "issues": [{"code": "business_field", "field": "data"}]},
        )
        observations = tuple(
            TaskObservation(
                tool_ref="knowledge.search", status=status, text="业务资料。",
                data={"output_rejection": value, "attachment_number": 2, "filename": _PRIVATE_TOOL_RESULT_OLD},
            )
            for status in statuses for value in values
        )
        pending = iter(observations)

        async def observed(context: TaskToolContext) -> TaskObservation:
            return next(pending)

        context = _context()
        calls: list[tuple[str, dict[str, JsonValue]]] = [
            ("knowledge.search", {"query": str(index)}) for index in range(len(observations))
        ]
        model = ScriptModel(
            native_tool_turn(*calls),
            task_answer_turns(TaskFinish(answer="已完成资料读取。")),
        )
        stack = await _ProgressStack.create(postgres_core_database, context, model=model, tools=(Tool(observed),))
        try:
            queued = await stack.backend.admit(
                _run(stack.context, task_ref="task_history_business_rejection", conversation_id=stack.conversation_id)
            )
            completed = await stack.runner.run(queued)
            assert completed.state is TaskState.COMPLETED
            page = await stack.use_cases.history_events(context, completed.task_ref, 1)
            outcomes = [event.result_status for event in page.items if event.tool_ref == "knowledge.search"]
            assert len(outcomes) == len(observations)
            assert all(outcomes.count(status) == len(values) for status in statuses)
            assert all(event.rejection_category is None and event.rejection_count is None
                       and not event.issues for event in page.items)
            assert all(event.attachment_number is None and event.attachment_filename is None for event in page.items)
            assert not page.attachment_readings
            assert _PRIVATE_TOOL_RESULT_OLD not in page.model_dump_json()
            step = next(value for value in await stack.backend.steps(stack.owner, completed.task_ref)
                        if value.kind == "tool")
            assert step.result_json is not None
            result = json.loads(step.result_json)
            assert result.pop("reading_coverage") == []
            document = json.loads(step_payload(step))
            for changed in ({"result_json": dumps_canonical_json(result)},
                            {"result_json": dumps_canonical_json({**result, "reading_coverage": "[]"})},
                            {"model_usage": "{}"}, {"dispatches": "[]"}):
                with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
                    async with postgres_core_database.transaction() as connection:
                        await connection.execute(
                            "UPDATE agent_task_steps SET step_json=%s WHERE task_ref=%s AND step_ref=%s",
                            (dumps_canonical_json({**document, **changed}), completed.task_ref, step.step_ref),
                        )
                        await read_event_history(connection, completed, 1, None)
            revoked = await stack.backend.control(stack.owner, completed.task_ref,
                expected_revision=completed.revision, action="revoke", now=completed.updated_at)
            async with postgres_core_database.transaction(read_only=True) as connection:
                erased = await read_event_history(connection, revoked, 1, None)
            assert all(not event.reading_coverage for event in erased.items)
        finally:
            await stack.close()

    asyncio.run(scenario())


def test_progress_requires_input_only_for_user_input_wait_state(postgres_core_database: PostgresDatabase) -> None:
    """运行时等待可安全展示为等待，但不会误报为等待用户补答。"""

    async def scenario() -> None:
        context = _context()
        stack = await _ProgressStack.create(postgres_core_database, context)
        try:
            queued = await stack.backend.admit(
                _run(stack.context, task_ref="task_progress_runtime_wait", conversation_id=stack.conversation_id)
            )
            running = await stack.backend.claim(
                stack.owner,
                queued.task_ref,
                expected_revision=queued.revision,
                claim_ref="claim_progress_runtime_wait",
                now=_NOW,
                lease_expires_at=_NOW + timedelta(seconds=45),
            )
            waiting = await stack.backend.control(
                stack.owner,
                queued.task_ref,
                expected_revision=running.revision,
                action="wait",
                now=_NOW,
                reason=_PRIVATE_REASON,
            )
            progress = await stack.use_cases.progress(context, waiting.task_ref)

            assert progress.state == TaskState.WAITING_INPUT.value
            assert progress.requires_input is False
            assert progress.reason_code == "runtime_blocked"
            assert _PRIVATE_REASON not in progress.model_dump_json()
        finally:
            await stack.close()

    asyncio.run(scenario())


def test_progress_revision_cancels_running_task_before_late_tool_body(postgres_core_database: PostgresDatabase) -> None:
    """用进度版本执行明确取消，迟到的真实工具正文不能落入任务记录。"""

    async def scenario() -> None:
        context = _context()
        entered = asyncio.Event()
        cancel_seen = asyncio.Event()
        release_late_result = asyncio.Event()
        late_returned = asyncio.Event()

        async def slow_tool(tool_context: TaskToolContext) -> TaskObservation:
            """在取消后刻意返回一次结果，复核数据库 claim/CAS 的最后防线。"""

            _ = tool_context
            entered.set()
            try:
                await release_late_result.wait()
            except asyncio.CancelledError:
                cancel_seen.set()
                await release_late_result.wait()
            late_returned.set()
            return TaskObservation(
                tool_ref="knowledge.search",
                status="success",
                text=_PRIVATE_LATE_RESULT,
            )

        model = ScriptModel(
            native_tool_turn(("knowledge.search", {"query": "等待后返回"})),
            task_answer_turns(TaskFinish(answer=_PRIVATE_LATE_RESULT)),
        )
        tool = Tool(slow_tool)
        stack = await _ProgressStack.create(postgres_core_database, context, model=model, tools=(tool,))
        try:
            accepted = await stack.service.submit(
                stack.owner,
                request_key="request_progress_cancel",
                goal="在安全测试中验证取消。",
                metadata={
                    "conversation_id": stack.conversation_id,
                    "identity_ref": task_identity_reference(context),
                    "trace_id": context.trace_id,
                },
            )
            await asyncio.wait_for(entered.wait(), timeout=2)
            progress = await stack.use_cases.progress(context, accepted.task_ref)
            assert progress.state == TaskState.RUNNING.value
            cancelled = await stack.use_cases.cancel_task(
                context,
                accepted.task_ref,
                TaskControl(expected_revision=progress.revision),
            )
            assert cancelled.state == TaskState.CANCELLED.value
            await asyncio.wait_for(cancel_seen.wait(), timeout=2)
            release_late_result.set()
            await asyncio.wait_for(late_returned.wait(), timeout=2)
            await stack.service.wait(stack.owner, accepted.task_ref, timeout_seconds=2)

            persisted = await stack.store.get(stack.owner, accepted.task_ref)
            steps = await stack.store.steps(stack.owner, accepted.task_ref)
            assert persisted.state is TaskState.CANCELLED
            assert persisted.result is None
            assert len(model.requests) == 1
            assert all(step.result_json is None or _PRIVATE_LATE_RESULT not in step.result_json for step in steps)
            final_progress = await stack.use_cases.progress(context, accepted.task_ref)
            assert _PRIVATE_LATE_RESULT not in final_progress.model_dump_json()
        finally:
            release_late_result.set()
            await stack.close()

    asyncio.run(scenario())
