"""用真实任务和会话存储验证端到端与 Gold 生成评测，覆盖多轮补答和授权拒绝。"""

import asyncio
import json
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import timedelta
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest

from agent_contracts.knowledge.context import (
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.runtime.native_model import MessageRole as ModelMessageRole
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from agent_contracts.tasks.models import TaskAskUser, TaskFinish
from app.application.auth.task_identity_models import TaskOperationExecutionGrant
from app.application.tasks.models import TaskOwner, TaskState
from app.application.tasks.ports import TaskReadGuard
from app.application.tasks.service import PublishedRound, TaskService
from app.evaluation.flow import EvaluationGoldGenerationObservationV1
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.conversation import MessageRole
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _uuid
from tests.unit.knowledge_base.evaluation._evaluation_end_to_end_test_support import (
    _EvaluationQuery,
    _GoldQuery,
    _task_flow,
    _TaskGateway,
)
from tests.unit.tasks.support import ScriptModel, ScriptResult, task_answer_turns, task_ask_user_turn

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("gold", [False, True])
def test_task_evaluation_allows_followup_retrieval_and_natural_synthesis(
    gold: bool, postgres_core_database: PostgresDatabase,
) -> None:
    """核对两次补查、答案准备及最终回答的调用、预算与原文引用。"""
    query = _GoldQuery(deny=False) if gold else _EvaluationQuery(deny=False)
    gateway = _TaskGateway()
    flow = _task_flow(query, gateway, postgres_core_database)
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org_test", use_context="general_assistance")
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)
    if isinstance(query, _GoldQuery):
        observation = asyncio.run(flow.execute_gold("请综合资料", scope, _uuid(80), deadline, query.targets))
        assert isinstance(observation, EvaluationGoldGenerationObservationV1)
        task = observation.task
        assert query.gold_calls == 1 and query.calls == 0
        assert all(item.ranking is None for item in observation.preparation.generation_input.evidence_bundle.evidence)
    else:
        task = asyncio.run(flow.execute_end_to_end("请综合资料", scope, _uuid(80), deadline))
        assert query.calls == len(task.queries) == 2
        assert all(
            item.request.expected_space_ref == _uuid(1) and item.request.knowledge_scope == scope
            for item in task.queries
        )
    assert task.request.expected_space_ref == task.run.metadata["space_ref"] == _uuid(1)
    assert [item.tool_ref for item in task.observations] == [
        "knowledge.search",
        "knowledge.search",
        "task.prepare_answer",
    ]
    assert all(item.status == "success" for item in task.observations)
    assert task.run.state is TaskState.COMPLETED and task.run.result is not None
    assert task.run.result.text.startswith("两份资料需要结合理解")
    assert task.validation.status == "validated"
    assert task.run.round.model_calls == 4 and task.run.round.tool_calls == 3
    assert task.run.round.deadline_at == deadline.expires_at
    assert task.run.round.time_calibration.revision == 7
    assert task.run.round.time_calibration.configuration.timezone == "UTC"
    assert len(task.steps) == 8 and task.source_bindings
    assert len(gateway.requests) == 4
    for request in gateway.requests:
        assert request.host_observation is not None and request.host_observation.tool_ref == "time_calibration"
        context = json.loads(request.host_observation.content_text.splitlines()[0])
        assert context["configuration_revision"] == 7
        assert context["current_time"]["zone"] == "UTC"
    assert not {"expected_answer", "gold_generation_fixture"} & asdict(gateway.requests[-1]).keys()
    model_input = str([asdict(request) for request in gateway.requests])
    assert "expected_answer" not in model_input and "gold_generation_fixture" not in model_input
    assert {item.source_ref for item in task.run.result.citations} == {_uuid(10), _uuid(11)}
    assert all(item.quote in {source.content for source in query.source.evidence} for item in task.run.result.citations)


@pytest.mark.parametrize("gold", [False, True])
def test_task_evaluation_denied_source_never_reaches_model_or_review(
    gold: bool, postgres_core_database: PostgresDatabase,
) -> None:
    """资料重新授权拒绝时真实执行器撤权，不暴露工具正文或待评阅输出。"""
    query = _GoldQuery(deny=True) if gold else _EvaluationQuery(deny=True)
    gateway = _TaskGateway()
    flow = _task_flow(query, gateway, postgres_core_database)
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org_test", use_context="general_assistance")
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)
    if isinstance(query, _GoldQuery):
        observed = asyncio.run(flow.execute_gold("请综合资料", scope, _uuid(80), deadline, query.targets))
        assert isinstance(observed, EvaluationGoldGenerationObservationV1)
        task = observed.task
    else:
        task = asyncio.run(flow.execute_end_to_end("请综合资料", scope, _uuid(80), deadline))
    assert task.run.state is TaskState.REVOKED and task.run.result is None
    assert task.validation.status == "rejected"
    assert task.observations == () and len(gateway.requests) == 1
    assert not any(message.role is ModelMessageRole.TOOL for message in gateway.requests[0].messages)


@pytest.mark.anyio
async def test_multi_turn_answers_use_shared_message_receipts_and_original_deadline(
    postgres_core_database: PostgresDatabase,
) -> None:
    """短补答经正式事务推进同一任务，已提交历史轮保持原问题关系。"""

    class Gateway(_TaskGateway):
        """只依据每轮实际收到的原生消息历史继续任务，不读取预期标签。"""

        def __init__(self) -> None:
            self.searches = 0
            ScriptModel.__init__(self, self._ask_first, self._ask_second, self._finish)
            self.inputs = self.requests

        @staticmethod
        def _visible_history(request: ModelRequest) -> tuple[str, ...]:
            """从原生问答交换投影语义顺序，保持原问题和结构化补答的关联。"""
            history: list[str] = []
            for message in request.messages:
                if message.role is ModelMessageRole.USER:
                    history.append(message.content_text)
                for call in message.tool_calls:
                    if call.tool_ref == "task.ask_user":
                        history.append(json.loads(call.arguments_json)["question"])
                if message.role is ModelMessageRole.TOOL and message.tool_ref == "task.ask_user":
                    history.append(json.loads(message.content_text)["answer"])
            return tuple(history)

        def _ask_first(self, request: ModelRequest) -> ModelTurn:
            assert "请选择分析来源并确认是否继续。" in self._visible_history(request)
            return task_ask_user_turn(TaskAskUser(question="要分析第一个来源还是第二个来源？"))

        def _ask_second(self, request: ModelRequest) -> ModelTurn:
            history = self._visible_history(request)
            assert history.index("要分析第一个来源还是第二个来源？") < history.index("第二个")
            return task_ask_user_turn(TaskAskUser(question="是否继续核验第二个来源？"))

        def _finish(self, request: ModelRequest) -> ScriptResult:
            history = self._visible_history(request)
            first_question = history.index("要分析第一个来源还是第二个来源？")
            first_answer = history.index("第二个")
            second_question = history.index("是否继续核验第二个来源？")
            second_answer = history.index("是")
            assert first_question < first_answer < second_question < second_answer
            return task_answer_turns(TaskFinish(answer="已确认选择第二个来源，并继续核验。", citation_ids=()))

    query, gateway = _EvaluationQuery(deny=False), Gateway()
    flow = _task_flow(query, gateway, postgres_core_database)
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)
    async with flow._open_conversations() as bundle:
        flow._open_conversations = lambda: nullcontext(bundle)
        observed = await flow.execute_end_to_end(
            "请选择分析来源并确认是否继续。",
            KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"),
            _uuid(80), deadline, user_replies=("第二个", "是"),
        )
        owner, conversation_id = observed.run.owner, observed.request.conversation_id
        page = await bundle.conversations.list_messages_page(
            authorization_space_ref=owner.namespace, conversation_id=conversation_id, limit=20, before_message_id=None,
        )
        rows = await bundle.tasks.conversation_candidates(owner, conversation_id)
        assert [row.task_ref for row in rows] == [observed.run.task_ref]
        inspected, bindings = await bundle.tasks.inspect_sources(owner, observed.run.task_ref)
        guard = TaskReadGuard.capture(inspected, bindings)
        first = await bundle.tasks.round_snapshot_authorized(guard, 1)
        stored = await bundle.tasks.read_authorized(guard)
    assert observed.validation.status == "validated", (
        f"run_state={observed.validation.task_state}, reason={observed.validation.reason_code}, "
        f"citation_check={observed.validation.citation_check}, "
        f"budget_check={observed.validation.budget_check}, "
        f"authorization_check={observed.validation.authorization_check}, "
        f"model_calls={observed.run.round.model_calls}, tool_calls={observed.run.round.tool_calls}, "
        f"steps={[(item.kind, item.state) for item in observed.steps]}"
    )
    assert observed.run.round.number == 3
    assert observed.run.round.deadline_at == deadline.expires_at
    assert isinstance(observed.run.round.execution_identity, TaskOperationExecutionGrant)
    assert tuple(item.answer for item in stored.user_inputs) == ("第二个", "是")
    assert observed.run.user_inputs == () and observed.run.runtime_state is None
    assert "history" not in observed.run.metadata
    messages = page.items
    assert [message.role for message in messages] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.USER,
        MessageRole.ASSISTANT,
    ]
    assert [message.created_at for message in messages] == sorted(message.created_at for message in messages)
    assert first.question == "要分析第一个来源还是第二个来源？"
    assert [card.task_round_number for message in messages for card in message.display.cards] == [1, 2, 3]


def test_evaluation_rejects_committed_result_when_current_round_has_advanced(
    postgres_core_database: PostgresDatabase,
) -> None:
    """消息仍绑定旧轮时，不能用新轮预算和身份给旧答案评分。"""
    query, gateway = _EvaluationQuery(deny=False), _TaskGateway()
    flow = _task_flow(query, gateway, postgres_core_database)
    original_read = TaskService.read_round

    async def advanced_round(
        self: TaskService, owner: TaskOwner, task_ref: str, round_number: int | None = None,
    ) -> PublishedRound:
        published = await original_read(self, owner, task_ref, round_number)
        if published.snapshot.state is TaskState.COMPLETED:
            run = published.current
            advanced = run.round.model_copy(update={"number": published.snapshot.round_number + 1})
            return replace(published, current=run.model_copy(update={"round": advanced}))
        return published

    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)
    with patch.object(TaskService, "read_round", advanced_round):
        observed = asyncio.run(
            flow.execute_end_to_end(
                "请综合资料",
                KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"),
                _uuid(80),
                deadline,
            )
        )

    assert observed.validation.status == "rejected" and not observed.validation.authorization_check
    assert observed.run.result is None
    assert observed.queries == () and observed.steps == ()
    assert observed.observations == () and observed.source_bindings == ()


@pytest.mark.parametrize("reply", ("x" * 4_001, " \t ", "\ud800"))
def test_invalid_user_replies_fail_before_any_query_or_task_admission(
    reply: str,
) -> None:
    """所有补答先过正式消息文本约束，超限、空白和非标量输入不触发查询或受理。"""
    query, gateway = _EvaluationQuery(deny=False), _TaskGateway()
    # 故障注入替身：非法补答不能打开会话资源；无方法对象使任何意外数据库访问立即失败。
    unused_database = cast(PostgresDatabase, object())
    flow = _task_flow(query, gateway, unused_database)
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)

    with (
        patch.object(flow, "_request", new_callable=AsyncMock) as request,
        pytest.raises(KnowledgeContractError, match="evaluation_user_replies_invalid"),
    ):
        asyncio.run(flow.execute_end_to_end("请综合资料", scope, _uuid(80), deadline, user_replies=(reply,)))

    request.assert_not_awaited()
    assert query.calls == 0 and gateway.requests == []
