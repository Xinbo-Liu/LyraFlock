"""真实任务受理及补答共同遵守宿主作业的外层截止。"""

import asyncio
import json
from datetime import datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.documents import DocumentSourceChoice
from agent_contracts.knowledge.ports import KnowledgeAnalysisPort, KnowledgeQueryPort
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.runtime.execution_budget import remaining_execution_seconds
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from agent_contracts.tasks.models import TaskAskUser, TaskFinish
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.tasks.authorization import TaskExecutionAuthorization, TaskKnowledgeAuthorization
from app.application.tasks.errors import TaskBudgetExhausted
from app.application.tasks.models import TaskOwner, TaskRun, TaskState
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from tests.unit.tasks.identity_support import CredentialReader, TaskAuthority, identity_run, identity_service
from tests.unit.tasks.support import (
    OWNER,
    Clock,
    MemoryStore,
    ScriptModel,
    native_assistant_turn,
    setup_run,
    task_answer_turns,
    task_ask_user_turn,
)


def test_followup_round_cannot_renew_original_job_deadline() -> None:
    """补答在原期限内受理，但新轮不能再获得完整六百秒。"""
    async def scenario() -> None:
        runner, store, auth, clock, _ = await setup_run(
            ScriptModel(
                task_ask_user_turn(TaskAskUser(question="需要核验哪个版本？")),
                task_answer_turns(TaskFinish(answer="已按第二个版本完成。")),
            )
        )
        deadline = clock() + timedelta(seconds=10)
        service = TaskService(store, runner, auth, clock=clock, maximum_deadline=deadline)
        try:
            admitted = await service.submit(OWNER, request_key="bounded", goal="核验", metadata={})
            first = await service.wait(OWNER, admitted.task_ref, timeout_seconds=1)
            assert first.round.deadline_at == deadline and first.question_step_ref is not None
            assert first.round.model_calls == first.round.tool_calls == 1
            clock.now += timedelta(seconds=9)
            await service.answer_input(OWNER, first.task_ref, request_key="bounded_answer",
                expected_revision=first.revision, round_number=1, question_step_ref=first.question_step_ref,
                answer="第二个")
            second = await service.wait(OWNER, first.task_ref, timeout_seconds=1)
            assert second.round.number == 2 and second.round.deadline_at == deadline
            assert second.state is TaskState.COMPLETED
            assert second.round.model_calls == 2 and second.round.tool_calls == 1
            clock.now += timedelta(seconds=2)
            count = len(store.runs)
            with pytest.raises(TaskBudgetExhausted, match="caller_deadline_exhausted"):
                await service.submit(OWNER, request_key="late", goal="过期后新目标", metadata={})
            assert len(store.runs) == count
        finally:
            await service.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("expiry", ("worker_budget", "utc_deadline"))
def test_expired_worker_budget_stops_preclaim_knowledge_authorization(
    monkeypatch: pytest.MonkeyPatch, expiry: str,
) -> None:
    """领取前单调预算耗尽或身份读取后 UTC 到期，均暂停原轮而不再读取目录。"""
    async def scenario() -> None:
        clock, store = Clock(), MemoryStore()
        reader, source = CredentialReader(clock), TaskAuthority(clock)
        space_ref, source_ref, version_ref = (f"01940000-0000-7000-8000-{index:012d}" for index in (1, 2, 3))
        catalog = AsyncMock(return_value=(DocumentSourceChoice(source_ref, version_ref, "选定资料", published=True),))
        tick, clock_reads = monotonic(), 0

        def knowledge_clock() -> tuple[datetime, int]:
            nonlocal clock_reads
            clock_reads += 1
            if expiry == "utc_deadline" and clock_reads == 2:
                clock.now += timedelta(seconds=2)
            return clock(), int(tick * 1e9)

        runtime = KnowledgeConversationRuntime(
            cast(KnowledgeQueryPort, object()), reader, knowledge_clock,
            lambda: space_ref, lambda _: None,
            analysis=cast(KnowledgeAnalysisPort, SimpleNamespace(describe_documents=catalog)),
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        authorization = TaskKnowledgeAuthorization(
            runtime, workbench_execution_identity=identity_service(clock, reader, source), task_store=store,
        )
        authorization.bind(reader.context)
        run = identity_run(clock, reader.context)
        scope = KnowledgeScopeV1(
            KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org_context_unit", use_context="general_assistance"
        )
        run = run.model_copy(update={
            "round": run.round.model_copy(update={"deadline_at": clock() + timedelta(seconds=41)}),
            "source_scope": (source_ref,),
            "metadata": {**run.metadata, "knowledge_mode": "auto", "space_ref": space_ref,
                         "knowledge_scope": json.loads(scope.canonical_bytes())},
        })
        run = run.model_copy(update={"round": await authorization.prepare_round(run)})
        run = await store.admit(run)
        clock.now += timedelta(seconds=40)
        inspect, delayed = store.inspect, False

        async def delayed_inspect(owner: TaskOwner, task_ref: str) -> TaskRun:
            """只移动时钟，任务存储的身份、原轮和 CAS 继续使用既有实现。"""
            nonlocal delayed, tick
            current = await inspect(owner, task_ref)
            if not delayed:
                delayed = True
                if expiry == "worker_budget":
                    tick += 2
                    clock.now -= timedelta(seconds=30)
            return current

        monkeypatch.setattr(store, "inspect", delayed_inspect)
        monkeypatch.setattr("app.application.tasks.service.monotonic", lambda: tick)
        monkeypatch.setattr("agent_contracts.runtime.execution_budget.monotonic", lambda: tick)
        model = ScriptModel()
        runner = TaskRunner(store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization), clock=clock)
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            result = await service._execute(run)
            catalog.assert_not_awaited()
            assert len(source.calls) == (1 if expiry == "utc_deadline" else 0)
            assert not model.requests
            assert result.state is TaskState.WAITING_INPUT and result.reason == "deadline_exhausted"
            assert result.round == run.round and clock() >= run.updated_at
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_claimed_round_keeps_monotonic_budget_after_wall_clock_rollback(monkeypatch: pytest.MonkeyPatch) -> None:
    """领取前 UTC 回拨仍晚于持久时间，但不能延长工作者已冻结的十秒预算。"""
    async def scenario() -> None:
        observed: list[float] = []

        def answer(request: ModelRequest) -> ModelTurn:
            observed.append(remaining_execution_seconds(600))
            return native_assistant_turn("核验完成。")

        runner, store, authorization, clock, run = await setup_run(ScriptModel(answer))
        clock.now += timedelta(seconds=100)
        run = run.model_copy(update={"round": run.round.model_copy(update={
            "deadline_at": clock() + timedelta(seconds=10),
        })})
        store.runs[run.task_ref] = run
        authorize = authorization.authorize
        rewound = False

        async def rewind_once(current: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
            nonlocal rewound
            if not rewound:
                clock.now -= timedelta(seconds=60)
                rewound = True
            await authorize(current, source_bindings=source_bindings)

        monkeypatch.setattr(authorization, "authorize", rewind_once)
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            result = await service._execute(run)
            assert result.state is TaskState.COMPLETED
            assert result.round.deadline_at == run.round.deadline_at
            assert clock() >= run.updated_at
            assert len(observed) == 1 and 0 < observed[0] <= 10
        finally:
            await service.aclose()

    asyncio.run(scenario())
