"""知识查询原因穿过真实工具、任务适配、有限恢复和持久投影，不改变原轮身份。"""

from dataclasses import asdict
from datetime import timedelta
from itertools import count
from unittest.mock import create_autospec

import pytest
from pydantic import JsonValue

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest
from agent_contracts.knowledge.query_result import KnowledgeQueryEnvelopeV1, KnowledgeQueryResult, KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
)
from agent_contracts.knowledge.tooling import KnowledgeToolRuntime
from agent_contracts.observability.diagnostics import DiagnosticEvent
from agent_contracts.observability.task_authorization import is_task_authorization_measurement_v1
from app.application.tasks.knowledge_adapter import KnowledgeTaskAdapter
from app.application.tasks.models import TaskOwner, TaskState
from app.application.tasks.reasons import public_task_reason
from app.application.tasks.tools import TaskToolBindings
from app.evaluation.flow import EvaluationApplicationFlowV1, _GoldTool
from app.evaluation.identity import EvaluationTaskAuthority
from knowledge_base.application.agent_tools.tools import KnowledgeAgentTool
from knowledge_base.application.query.evaluation import EvaluationQuerySessionV1
from knowledge_base.application.query.reauthorization import reauthorization_denied_v1
from tests.unit.knowledge_base.agent_tools.query_support import _Query, _uuid, _values
from tests.unit.knowledge_base.evaluation._evaluation_query_catalog_test_support import _core, _target
from tests.unit.knowledge_base.query import _knowledge_query_service_test_support as query_fixtures
from tests.unit.tasks.support import ScriptModel, native_tool_turn, setup_run


@pytest.mark.anyio
@pytest.mark.parametrize(("failure_phase", "reason", "public_reason", "attempts", "exhaust_round"), [
    ("query", KnowledgeResultReason.RESOURCE_SATURATED, "knowledge_resource_saturated", 3, False),
    ("query", KnowledgeResultReason.RETRIEVAL_UNAVAILABLE, "knowledge_read_unavailable", 3, False),
    ("query", KnowledgeResultReason.DEADLINE_EXHAUSTED, "knowledge_query_timeout", 3, False),
    ("query", KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE, "reauthorization_unavailable", 3, False),
    ("query", KnowledgeResultReason.INTEGRITY_FAILED, "knowledge_integrity_failed", 1, False),
    ("query", KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED, "knowledge_integrity_failed", 1, False),
    ("query", KnowledgeResultReason.RESOURCE_SATURATED, "deadline_exhausted", 1, True),
    ("reauthorization", KnowledgeResultReason.RESOURCE_SATURATED, "knowledge_resource_saturated", 3, False),
    ("reauthorization", KnowledgeResultReason.DEADLINE_EXHAUSTED, "knowledge_query_timeout", 3, False),
    ("reauthorization", KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE, "reauthorization_unavailable", 3, False),
    ("reauthorization", KnowledgeResultReason.INTEGRITY_FAILED, "knowledge_integrity_failed", 1, False),
    ("reauthorization", KnowledgeResultReason.RESOURCE_SATURATED, "deadline_exhausted", 1, True),
])
async def test_query_failure_keeps_its_reason_through_task_recovery(
    monkeypatch: pytest.MonkeyPatch, reason: KnowledgeResultReason,
    public_reason: str, attempts: int, exhaust_round: bool, failure_phase: str,
) -> None:
    """查询或交付前重核失败均经过真实工具、恢复和暂停链，原轮预算及原因保持不变。"""
    model = ScriptModel(native_tool_turn(("knowledge.search", {"query": "资料依据"})))
    runner, store, _, clock, run = await setup_run(model)
    requests: list[KnowledgeQueryRequest] = []
    ids = count(90)
    started = clock()
    measurements: list[DiagnosticEvent] = []
    monkeypatch.setattr("app.application.tasks.authorization_diagnostics.emit_diagnostic", measurements.append)

    class Query(_Query):
        async def query(self, request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
            requests.append(request)
            if failure_phase == "reauthorization":
                return await super().query(request)
            if exhaust_round:
                clock.now = run.round.deadline_at
            return KnowledgeQueryEnvelopeV1(
                KnowledgeQueryResult(request.request_ref, None, reason, (), None, None, None), None,
            )

        async def reauthorize(
            self, request: FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1
            | CommitRecoveryReauthorizationRequestV1,
        ) -> KnowledgeReauthorizationResultV1:
            self.checks.append(request)
            if exhaust_round:
                clock.now = run.round.deadline_at
            integrity = reason in {
                KnowledgeResultReason.INTEGRITY_FAILED, KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED,
            }
            return reauthorization_denied_v1(
                request, observed_at=clock(),
                status=(KnowledgeReauthorizationStatus.INTEGRITY_ERROR if integrity
                        else KnowledgeReauthorizationStatus.UNAVAILABLE),
                failure_reason=reason if reason in {
                    KnowledgeResultReason.RESOURCE_SATURATED, KnowledgeResultReason.DEADLINE_EXHAUSTED,
                } else None,
            )

    class Access:
        async def snapshot(
            self, owner: TaskOwner, metadata: dict[str, JsonValue], **_kwargs: object,
        ) -> CurrentUserAccessSnapshotV1:
            return CurrentUserAccessSnapshotV1(
                owner.principal_id, "org_test", (), (), (), "session_test",
                clock(), clock() + timedelta(seconds=60), identity_source="workbench",
            )

    query = Query(change_before_write=False)
    adapter = KnowledgeTaskAdapter(KnowledgeAgentTool("search", KnowledgeToolRuntime(
        query, None,
        lambda: (clock(), 1_000_000_000 + int((clock() - started).total_seconds() * 1_000_000_000)),
        lambda: _uuid(next(ids)),
    )), Access())
    runner.tools = TaskToolBindings((adapter,))
    run = run.model_copy(update={"metadata": {
        **run.metadata, **_values(), "space_ref": _uuid(1),
        "conversation_id": "conversation_test", "user_message_id": "message_test",
        "trace_id": "trc_query_failure",
    }})
    store.runs[run.task_ref] = run

    async def sleep(delay: float) -> None:
        clock.now += timedelta(seconds=delay)

    monkeypatch.setattr("app.application.tasks.recovery.asyncio.sleep", sleep)
    result = await runner.run(run)
    assert result.state is TaskState.WAITING_INPUT and result.reason == public_reason
    assert public_task_reason(result.reason) == public_reason
    assert result.round.number == run.round.number and result.round.deadline_at == run.round.deadline_at
    assert len(model.requests) == 1 and len(requests) == attempts
    assert len(query.checks) == (attempts if failure_phase == "reauthorization" else 0)
    assert len({request.request_ref for request in requests}) == attempts
    assert all(request.caller_deadline.expires_at == run.round.deadline_at for request in requests)
    assert not await store.bindings(run.owner, run.task_ref)
    recovery = [step for step in store.journal[run.task_ref] if step.kind == "validation"]
    assert [step.error_code for step in recovery] == [public_reason] * (attempts - 1)
    assert len(measurements) == attempts
    for event in measurements:
        assert is_task_authorization_measurement_v1(asdict(event))
        assert isinstance(event.context, dict)
        if reason is KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE:
            assert "reason_code" not in event.context
        else:
            expected = "knowledge_query_timeout" if exhaust_round else public_reason
            assert event.context["reason_code"] == expected


@pytest.mark.anyio
@pytest.mark.parametrize(("status", "reason", "public_reason"), (
    (KnowledgeReauthorizationStatus.UNAVAILABLE, KnowledgeResultReason.RESOURCE_SATURATED,
     "knowledge_resource_saturated"),
    (KnowledgeReauthorizationStatus.UNAVAILABLE, KnowledgeResultReason.DEADLINE_EXHAUSTED,
     "knowledge_query_timeout"),
    (KnowledgeReauthorizationStatus.INTEGRITY_ERROR, None, "knowledge_integrity_failed"),
    (KnowledgeReauthorizationStatus.UNAVAILABLE, None, "reauthorization_unavailable"),
    (KnowledgeReauthorizationStatus.TEMPORARILY_DENIED, None, "authorization_revoked"),
))
async def test_gold_reauthorization_keeps_reason_without_replaying_a_blocked_tool(
    status: KnowledgeReauthorizationStatus, reason: KnowledgeResultReason | None, public_reason: str,
) -> None:
    """真实 Gold 工具经任务执行器保留核验原因；未声明安全恢复的能力只执行一次。"""
    model = ScriptModel(native_tool_turn(("knowledge.search", {"query": "参考原文"})))
    runner, store, _, _, run = await setup_run(model)
    world = query_fixtures._World()
    request = query_fixtures._request()
    preparation = await _core(world).prepare_gold_generation(request, (_target(world),))
    check = FinalizationReauthorizationRequestV1(
        request.knowledge_scope, request.current_user_access_snapshot, request.caller_deadline,
        preparation.finalization_basis,
    )
    query = create_autospec(EvaluationQuerySessionV1, instance=True)
    query.reauthorize_candidate.return_value = reauthorization_denied_v1(
        check, status=status, observed_at=query_fixtures._NOW, failure_reason=reason,
    )
    flow = create_autospec(EvaluationApplicationFlowV1, instance=True)
    flow._query = query
    authority = create_autospec(EvaluationTaskAuthority, instance=True)
    authority.current.return_value = request.current_user_access_snapshot
    authority.deadline = request.caller_deadline
    runner.tools = TaskToolBindings((_GoldTool(preparation, flow, authority),))
    result = await runner.run(run)
    expected_state = (TaskState.REVOKED if status is KnowledgeReauthorizationStatus.TEMPORARILY_DENIED
                      else TaskState.WAITING_INPUT)
    assert result.state is expected_state and result.reason == public_reason
    assert result.round.number == run.round.number and result.round.deadline_at == run.round.deadline_at
    query.reauthorize_candidate.assert_awaited_once_with(check)
    assert len(model.requests) == 1
    assert not [step for step in store.journal[run.task_ref] if step.kind == "validation"]
