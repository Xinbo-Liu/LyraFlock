"""评测作业权限在受理与执行之间收窄，原候选、轮次和截止不可替换。"""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from app.application.auth.task_identity_models import TaskOperationExecutionGrant
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskConflict
from app.application.tasks.models import ExecutionRound, TaskOwner, TaskRun, TaskState
from app.evaluation.identity import EvaluationTaskAuthority
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _Query, _uuid
from tests.unit.knowledge_base.agent_tools.reading_support import _ReadingWorld
from tests.unit.knowledge_base.evaluation._evaluation_end_to_end_test_support import _Authority
from tests.unit.tasks.support import MemoryStore


class _ExpandedScopeAuthority(_Authority):
    """每次读取都返回初始双权限快照，用于验证原授权上限不能扩大。"""

    async def current_snapshot(
        self, scenario_ref: str, *, caller_deadline: KnowledgeCallerDeadlineV1,
    ) -> CurrentUserAccessSnapshotV1:
        snapshot = await super().current_snapshot(scenario_ref, caller_deadline=caller_deadline)
        return replace(snapshot, effective_scope_refs=("chat", "knowledge"))


async def _fixture() -> tuple[EvaluationTaskAuthority, TaskRun, MemoryStore]:
    """真实执行授权配合可控存储与身份与授权快照；不模拟授权判断或签发。"""
    reader = _ExpandedScopeAuthority()
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)
    original = await reader.current_snapshot(_uuid(80), caller_deadline=deadline)
    store = MemoryStore()
    query = _Query(change_before_write=False)
    runtime = KnowledgeConversationRuntime(
        query=query,
        analysis=_ReadingWorld().analysis_service(),
        authenticator=None,
        clock=lambda: (_NOW, 1_000_000_000),
        new_uuidv7=lambda: _uuid(99),
        as_of_label=lambda material: None,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org_test", use_context="general_assistance")
    owner = TaskOwner(source="workbench", namespace="evaluation_namespace", principal_id="user_test")
    authority = EvaluationTaskAuthority(reader=reader, run_ref=_uuid(81), target_digest="sha256:" + "e" * 64,
        scenario_ref=_uuid(80), owner=owner, original=original, scope=scope, source_refs=(),
        deadline=deadline, clock=lambda: (_NOW, 1_000_000_000), runtime=runtime, store=store)
    run = TaskRun(task_ref="task_evaluation", owner=owner, request_key="request_evaluation", input_digest="digest",
        goal="分析资料", created_at=_NOW, updated_at=_NOW,
        round=ExecutionRound(
            time_calibration=TimeCalibrationSnapshot(),
            number=1, started_at=_NOW, deadline_at=deadline.expires_at),
        metadata={"knowledge_scope": json.loads(scope.canonical_bytes()), "evaluation_run_ref": _uuid(81),
                  "evaluation_target_digest": "sha256:" + "e" * 64, "evaluation_scenario_ref": _uuid(80)})
    return authority, run, store


def test_restored_account_permission_does_not_expand_accepted_conversation_or_grant() -> None:
    """后续权威恢复两个Scope，已受理会话仍只允许原交集，原轮授权沿用该上限。"""
    async def scenario() -> None:
        authority, run, store = await _fixture()
        authority.restrict_scope(("chat",))
        authority.restrict_scope(("chat", "knowledge"))
        assert (await authority.current()).effective_scope_refs == ("chat",)
        run = run.model_copy(update={"round": await authority.prepare_round(run)})
        await store.admit(run)
        current = await authority.snapshot(run.owner, run.metadata,
            execution_identity=run.round.execution_identity, execution=True)
        assert current.effective_scope_refs == ("chat",)
        grant = run.round.execution_identity
        assert isinstance(grant, TaskOperationExecutionGrant)
        assert grant.scope_refs == ("chat",)
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["candidate", "round", "cancelled", "deadline"])
def test_execution_rejects_rebound_candidate_round_cancellation_and_extended_deadline(change: str) -> None:
    """伪造候选、非当前轮委托、取消及延长期限均在工具读取前拒绝。"""
    async def scenario() -> None:
        authority, run, store = await _fixture()
        if change == "deadline":
            run = run.model_copy(update={"round": run.round.model_copy(update={
                "deadline_at": authority.deadline.expires_at + timedelta(seconds=1)})})
            with pytest.raises(TaskAuthorizationDenied, match="deadline_extended"):
                await authority.prepare_round(run)
            return
        run = run.model_copy(update={"round": await authority.prepare_round(run)})
        await store.admit(run)
        grant = run.round.execution_identity
        assert isinstance(grant, TaskOperationExecutionGrant)
        if change == "candidate":
            grant = grant.model_copy(update={"target_digest": "sha256:" + "f" * 64})
        elif change == "round":
            grant = grant.model_copy(update={"round_number": 2})
        else:
            store.runs[run.task_ref] = run.model_copy(update={"state": TaskState.CANCELLED})
        with pytest.raises((TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskConflict)):
            await authority.snapshot(run.owner, run.metadata, execution_identity=grant, execution=True)
    asyncio.run(scenario())
