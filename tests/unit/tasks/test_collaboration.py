"""协作图服务端校验、分支范围及故障决策。"""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.agents.defaults import INITIAL_AGENTS
from app.application.agents.directory import AgentError
from app.application.collaboration.access import CollaborationAccess
from app.application.collaboration.execution import BranchExecution, permits_document
from app.application.collaboration.inputs import collect_inputs
from app.application.collaboration.models import GroupRecord
from app.application.collaboration.scheduler import CollaborationScheduler, message
from app.application.collaboration.service import CollaborationService
from app.application.collaboration.state import control, evaluate, next_delay
from app.application.conversation.idempotency import message_idempotency_request_hash
from app.application.storage_errors import StorageCommitOutcomeUnknown
from app.application.tasks.errors import TaskAuthorizationDenied, TaskDependencyUnavailable, TaskNotFound
from app.application.tasks.history import TaskHistoryEntry
from app.application.tasks.models import TaskOwner, TaskState
from app.application.tasks.policy import DEFAULT_RUNTIME_CONFIGURATION
from app.schemas.agents import AgentIdentity
from app.schemas.collaboration import (
    CollaborationControl,
    CollaborationNode,
    CollaborationPlan,
    CollaborationView,
    Interruption,
    ResultVersion,
)
from app.schemas.collaboration_message import BranchAddress, BranchReceipt, BranchStage, CollaborationMessage
from app.schemas.conversation import WorkbenchMessageCreate
from tests.identity_access_test_support import build_test_workbench_context

pytestmark = pytest.mark.unit


def step(key: str, *needs: str, required: bool = True) -> dict[str, Any]:
    """仅用发布身份，便于针对图结构独立构造用例。"""
    return {"key": key, "goal": "整理" + key, "needs": list(needs),
            "agent": {"agent_id": "writing", "version": 1}, "required": required}


@pytest.mark.parametrize("steps", [
    [], [step("a"), step("a")], [step("a", "a")], [step("a", "b")],
    [step("a", "b"), step("b", "a"), step("c")],
    [step("a"), step("b", "a"), step("c", "b"), step("d", "c"), step("e", "d")],
    [step("a"), step("b", "a", "a")], [step("a", required=False)],
    [step("a") | {"agent": {"agent_id": "writing", "version": 1, "preview": True}}],
    [step("a") | {"sources": [{"task_ref": "task_test", "round_number": 1, "revision": 1, "text": "伪造"}]}],
    [step("a") | {"grant": {"principal_id": "other"}}],
])
def test_invalid_graph(steps: list[dict[str, Any]]) -> None:
    """无效图、草稿、额外凭据及夹带内容的结果均拒绝。"""
    with pytest.raises(ValueError):
        CollaborationPlan.model_validate({"goal": "汇总", "steps": steps})


def test_auto_limit_and_no_http_dispatch() -> None:
    """自动模式限制比手动严格，后台专用请求不能走 HTTP 入口。"""
    steps = [step("a" + str(value)) for value in range(7)]
    assert len(CollaborationPlan.model_validate({"goal": "汇总", "steps": steps}).steps) == 7
    with pytest.raises(ValueError):
        CollaborationPlan.model_validate({"goal": "汇总", "steps": steps, "mode": "auto"})
    with pytest.raises(ValueError):
        WorkbenchMessageCreate.model_validate({"message_text": "提交", "branch": {}, "claim_ref": "fake"})


def _group(required: bool = True, *, steps: list[dict[str, Any]] | None = None) -> GroupRecord:
    """只测试纯转换，数据库委托不参与本测试。"""
    plan = CollaborationPlan.model_validate({"goal": "汇总", "steps": steps or [
        step("draft", required=required), step("other"), step("end", "other", "draft"),
    ]})
    now = datetime.now(UTC)
    view = CollaborationView(
        group_ref="group_" + "b" * 32, conversation_id="conv_test", plan=plan, revision=1,
        state="running", created_at=now, updated_at=now, nodes=[
            CollaborationNode(key=s.key, agent=AgentIdentity(**s.agent.model_dump(), name="写作", icon=4))
            for s in plan.steps
        ],
    )
    record = GroupRecord.model_construct(view=view)
    evaluate(record)
    return record


@pytest.mark.parametrize("reason", ["tool_result_unknown", "model_result_unknown", "result_unknown"])
def test_unknown_requires_verified_result_first(reason: str) -> None:
    """外呼未知即使可选也不自动跳过，不允许通过整图重试绕过。"""
    record = _group(required=False)
    branch = record.node("draft")
    branch.state, branch.reason = "failed", reason
    evaluate(record)
    assert branch.actions == ["resume"] and record.node("end").state == "blocked"
    with pytest.raises(AgentError):
        control(record, CollaborationControl(action="retry", step_key="draft", expected_revision=1))
    with pytest.raises(ValueError):
        CollaborationControl(action="resume", step_key="draft", expected_revision=1)
    control(record, CollaborationControl(action="resume", step_key="draft", expected_revision=1, confirm_checked=True))
    assert branch.task_ref is None and record.node("draft").state != "running"


def test_required_input_blocks_only_dependent_branch() -> None:
    """关键项失败时仍可派发独立步骤。确认缩减后后续输入只包含保留的成果。"""
    record = _group()
    record.node("draft").state, record.node("draft").reason = "failed", "execution_failed"
    evaluate(record)
    assert [n.state for n in record.view.nodes] == ["failed", "ready", "blocked"]
    other = record.node("other")
    other.state, other.task_ref, other.round_number, other.task_revision = "completed", "task_ok", 2, 7
    evaluate(record)
    assert record.view.state == "waiting" and next_delay(record) is None
    control(record, CollaborationControl(action="skip", step_key="draft", expected_revision=1, confirm_partial=True))
    assert record.node("end").state == "ready"
    assert [item.task_ref for item in record.branch("end").sources] == ["task_ok"]
    assert record.branch("end").missing == ["draft"]
    assert record.branch("end").required_missing


def test_skipping_an_unstarted_optional_step_preserves_required_ancestors() -> None:
    """停止尚未受理的中间步骤，不能替代对上游失败的决定，也不能放开末步交付。"""
    record = _group(steps=[
        step("sign"), step("prepare", "sign", required=False), step("enrol"), step("end", "prepare", "enrol"),
    ])
    enrol = record.node("enrol")
    enrol.state, enrol.task_ref, enrol.round_number, enrol.task_revision = "completed", "task_enrol", 1, 2
    record.node("sign").state = "failed"
    evaluate(record)
    assert record.node("prepare").state == "blocked"
    control(record, CollaborationControl(action="stop_step", step_key="prepare", expected_revision=1))
    control(record, CollaborationControl(action="skip", step_key="prepare", expected_revision=1, confirm_partial=True))
    assert record.node("end").state == "blocked"
    assert record.missing_inputs("end") == {"prepare", "sign"}
    control(record, CollaborationControl(action="skip", step_key="sign", expected_revision=1, confirm_partial=True))
    assert record.node("end").state == "ready"
    branch = record.branch("end")
    assert branch.required_missing and branch.missing == ["prepare", "sign"]
    assert [item.task_ref for item in branch.sources] == ["task_enrol"]
    control(record, CollaborationControl(action="retry", step_key="sign", expected_revision=1))
    assert record.node("enrol") is enrol and record.node("sign").state == "ready"
    assert record.node("end").state == "pending" and not record.missing_inputs("end")


@pytest.mark.parametrize("required", [False, True])
def test_inherited_missing_uses_original_step_identity(required: bool) -> None:
    """同名角色经中间步骤传递缺项，能否交付取决于缺失步骤原有的必需标志。"""
    record = _group(required)
    record.step("other").needs = ["draft"]
    record.step("end").needs = ["other"]
    record.node("draft").state = "skipped"
    other = record.node("other")
    other.state, other.task_ref, other.round_number, other.task_revision = "completed", "task_ok", 2, 7
    other.missing = ["draft"]
    branch = record.branch("end")
    assert branch.missing == ["draft"] and branch.required_missing == required
    receipt = BranchReceipt(branch=branch, adopted=[], lineage=[])
    saved = receipt.model_dump(mode="json")
    restored = BranchExecution.from_receipt(BranchReceipt.model_validate(saved))
    assert restored and restored.required_missing == required
    del saved["branch"]["required_missing"]
    legacy = BranchExecution.from_receipt(BranchReceipt.model_validate(saved))
    assert legacy and legacy.required_missing


def test_legacy_branch_without_gaps_and_dispatch_replay() -> None:
    """旧回执无缺项时仍可交付。仅新增由计划推导的标记不能改变同一请求的重放身份。"""
    record = _group()
    request = message(record, record.step("draft"), "lease_test")
    raw = request.model_dump(mode="json")
    del raw["branch"]["required_missing"]
    legacy = CollaborationMessage.model_validate(raw)
    branch = BranchExecution.from_receipt(BranchReceipt(branch=legacy.branch, adopted=[], lineage=[]))
    assert branch and not branch.required_missing
    inherited = BranchReceipt(branch=legacy.branch, adopted=[], lineage=[], omissions=["步骤 1 · 场地"])
    restricted = BranchExecution.from_receipt(inherited)
    assert restricted and restricted.required_missing and restricted.missing == tuple(inherited.omissions)
    assert message_idempotency_request_hash(legacy) == message_idempotency_request_hash(request)


def test_branch_rejects_conflicting_explicit_predecessor() -> None:
    """用户已选的任务版本不能被同一任务的直接前驱版本静默覆盖。"""
    record = _group(steps=[step("draft"), step("end", "draft")])
    draft = record.node("draft")
    draft.state, draft.task_ref, draft.round_number, draft.task_revision = "completed", "task_draft", 1, 5
    version = ResultVersion(task_ref="task_draft", round_number=1, revision=5)
    record.step("end").sources = [version]
    assert record.branch("end").sources == [version]
    record.step("end").sources = [version.model_copy(update={"revision": 4})]
    with pytest.raises(AgentError, match="collaboration_input_changed"):
        record.branch("end")


@pytest.mark.anyio
@pytest.mark.parametrize("inherited_first", [True, False])
async def test_inherited_version_conflict_is_order_independent(inherited_first: bool) -> None:
    """汇总结果引用的旧修订与另选原件冲突时，交换两项的顺序也不能继续受理。"""
    record = _group()
    request = message(record, record.step("draft"), "lease_test")
    original = ResultVersion(task_ref="task_original", round_number=1, revision=5)
    report = ResultVersion(task_ref="task_report", round_number=1, revision=6)
    inherited = BranchReceipt(
        branch=BranchAddress(group_ref="group_" + "a" * 32, key="report", attempt=1),
        adopted=[], lineage=[original.model_copy(update={"revision": 4})],
    )
    request.branch.sources = [report, original] if inherited_first else [original, report]
    context = Mock(trusted_context=build_test_workbench_context("A" * 22),
                   conversation_id=record.view.conversation_id, knowledge_options=None, knowledge_scope=None)
    tasks = AsyncMock()
    tasks.get.side_effect = [
        SimpleNamespace(conversation_id=context.conversation_id, state=TaskState.COMPLETED,
                        round=SimpleNamespace(number=1), revision=item.revision,
                        receipt=inherited if item == report else None)
        for item in request.branch.sources
    ]
    tasks.history_entry.return_value = TaskHistoryEntry("已核对。", (), datetime.now(UTC))
    with pytest.raises(AgentError, match="collaboration_input_changed"):
        await collect_inputs(tasks, context, request, Mock(collaboration="manual"))


def test_optional_failure_skips_but_revocation_does_not() -> None:
    """一般失败允许部分交付；权限问题必须显式处理。"""
    record = _group(required=False)
    branch = record.node("draft")
    branch.state, branch.reason = "failed", "authorization_revoked"
    evaluate(record)
    assert branch.state == "failed" and "retry" not in branch.actions
    branch.reason = "execution_failed"
    evaluate(record)
    assert record.view.missing == ["draft"] and record.node("draft").state == "skipped"


@pytest.mark.anyio
async def test_draft_requires_current_conversation_and_published_history() -> None:
    """规划和受理共用原授权入口，只有读取受限草稿时加载会话范围并核对正式结果。"""
    context = build_test_workbench_context("A" * 22)
    record = _group()
    record.node("draft").state = "failed"
    other = record.node("other")
    other.state, other.task_ref, other.round_number, other.task_revision = "completed", "task_ok", 1, 5
    evaluate(record)
    conversations = Mock(prepare_message_execution=AsyncMock(return_value=context))
    conversations.agent_directory.resolve = AsyncMock(return_value=INITIAL_AGENTS["writing"])
    now = datetime.now(UTC)
    tasks = AsyncMock()
    tasks.get.return_value = SimpleNamespace(
        conversation_id=record.view.conversation_id, state=TaskState.COMPLETED,
        round=SimpleNamespace(number=1), revision=5, updated_at=now, receipt=None,
        result=SimpleNamespace(text="已核对。", partial_reason=None),
    )
    access = CollaborationAccess(conversations, tasks, Mock(runtime=None))
    repository = AsyncMock()
    repository.get.return_value = record
    queries = AsyncMock()
    queries.get_conversation_context.return_value = None
    service = CollaborationService(Mock(), repository, access, Mock(), queries=queries, mode="manual")
    assert not (await service.get(context, record.view.conversation_id, record.view.group_ref)).drafts
    tasks.history_entry.assert_not_awaited()
    queries.get_conversation_context.return_value = SimpleNamespace(conversation=SimpleNamespace(knowledge_scope=None))
    tasks.history_entry.return_value = TaskHistoryEntry("已核对。", (), now, state_only=True)
    assert not (await service.get(context, record.view.conversation_id, record.view.group_ref)).drafts
    tasks.history_entry.assert_awaited_once()
    tasks.history_entry.return_value = TaskHistoryEntry("已核对。", (), now)
    detail = await service.get(context, record.view.conversation_id, record.view.group_ref)
    assert detail.drafts[0].sources == {"other": "已核对。"}

    # 历史任务可能已完成，但缺项没有必需性记录，不能成为其他组的完整依据。
    previous = BranchAddress(group_ref="group_" + "d" * 32, key="before", attempt=1)
    tasks.get.return_value.receipt = BranchReceipt(
        branch=previous, adopted=[], lineage=[], omissions=["步骤 1 · 场地"],
    )
    assert not (await service.get(context, record.view.conversation_id, record.view.group_ref)).drafts
    previous.required_missing = False
    assert (await service.get(context, record.view.conversation_id, record.view.group_ref)).drafts


@pytest.mark.parametrize("reason", ["membership_revoked", "grant_expired", "dependency_unavailable"])
def test_interruption_recovers_original_dispatch_only(reason: Interruption) -> None:
    """重新核权只恢复观察，不能丢弃已受理的分支或改变其尝试次数。"""
    record = _group(required=False)
    branch = record.node("draft")
    branch.state, branch.task_ref = "running", "task_original"
    record.failures = 6
    record.view = record.view.model_copy(update={"interruption": reason})
    evaluate(record)
    assert record.view.state == "waiting" and next_delay(record) is None
    assert not any(node.actions for node in record.view.nodes)
    with pytest.raises(AgentError):
        control(record, CollaborationControl(action="retry", expected_revision=1, step_key="draft"))
    control(record, CollaborationControl(action="recheck", expected_revision=1))
    assert (record.view.interruption, record.failures, next_delay(record)) == (None, 0, 0)
    assert branch.task_ref == "task_original" and branch.attempt == 1
    assert record.node("end").state == "pending"


def test_unknown_descendant_blocks_upstream_recalculation() -> None:
    """重算前置步骤不能清除下游未核实的外部派发。"""
    record = _group()
    draft, end = record.node("draft"), record.node("end")
    draft.state, draft.task_ref = "completed", "task_keep"
    end.state, end.reason, end.task_ref = "failed", "operation_unknown", "task_unknown"
    evaluate(record)
    assert not draft.actions and end.actions == ["resume"]
    with pytest.raises(AgentError):
        control(record, CollaborationControl(action="retry", expected_revision=1, step_key="draft"))
    control(record, CollaborationControl(action="resume", expected_revision=1, step_key="end", confirm_checked=True))
    assert end.state == "failed" and end.reason == "operation_checked"
    assert draft.task_ref == "task_keep" and end.task_ref == "task_unknown" and "retry" in draft.actions
    end.attempt = 4
    evaluate(record)
    assert not draft.actions


def test_failure_progress_must_be_checked_before_publishing_terminal_state() -> None:
    """终态和末次派发记录之间读取中断时，下轮必须继续核查原任务，不能提前允许部分交付。"""
    record = _group(required=False)
    branch = record.node("draft")
    branch.state, branch.task_ref = "running", "task_recorded"
    tasks = AsyncMock()
    tasks.get.return_value = SimpleNamespace(
        state=TaskState.FAILED, reason="runtime_blocked", revision=9, round=SimpleNamespace(number=1),
    )
    tasks.progress.side_effect = [
        TaskDependencyUnavailable("模拟派发查询中断"),
        (SimpleNamespace(round_number=1, revision=9, events_truncated=False, reason=None),
         [SimpleNamespace(state="unknown")]),
    ]
    conversations = Mock()
    scheduler = CollaborationScheduler(Mock(), conversations, Mock(), Mock(), tasks=tasks)
    actor = TaskOwner(source="workbench", namespace="tests", principal_id="subject")
    with pytest.raises(TaskDependencyUnavailable):
        asyncio.run(scheduler._observe(record, actor))
    evaluate(record)
    assert record.node("draft").state == "running" and not record.view.missing
    asyncio.run(scheduler._observe(record, actor))
    evaluate(record)
    assert record.node("draft").reason == "operation_unknown" and record.node("draft").actions == ["resume"]
    assert tasks.progress.await_count == 2 and record.node("end").state == "blocked"


def test_missing_source_does_not_mean_the_waiting_task_disappeared() -> None:
    """原任务仍在等待时，来源记录缺失不能释放分支。本人进度也不存在时才结束观察。"""
    record = _group()
    node = record.node("draft")
    node.state, node.task_ref = "waiting", "task_waiting"
    tasks = AsyncMock()
    tasks.get.side_effect = TaskNotFound("tool_result_not_found")
    tasks.progress.side_effect = [
        (SimpleNamespace(state=TaskState.WAITING_INPUT, revision=7, round_number=1), ()),
        TaskNotFound("task_not_found"),
    ]
    scheduler = CollaborationScheduler(Mock(), Mock(), Mock(), Mock(), tasks=tasks)
    actor = TaskOwner(source="workbench", namespace="tests", principal_id="subject")
    asyncio.run(scheduler._observe(record, actor))
    evaluate(record)
    assert record.node("draft").state == "waiting" and record.node("draft").actions == ["stop_step"]
    assert record.node("draft").reason == "collaboration_input_unavailable"
    asyncio.run(scheduler._observe(record, actor))
    assert record.node("draft").state == "failed" and tasks.progress.await_count == 2
    tasks.cancel.assert_not_awaited()


@pytest.mark.parametrize("event", ["unknown", "dispatched", "completed", None])
def test_denied_read_does_not_lose_unresolved_dispatches(event: str | None) -> None:
    """正文撤权后只能用同轮安全进度确认派发，不能把待核实的外呼当作普通拒绝。"""
    record = _group(required=False)
    node = record.node("draft")
    node.state, node.task_ref = "running", "task_revoked"
    tasks = AsyncMock()
    tasks.get.side_effect = TaskAuthorizationDenied("task_revoked")
    tasks.progress.return_value = (SimpleNamespace(
        state=TaskState.REVOKED, reason="authorization_revoked" if event else "tool_result_unknown",
        revision=8, round_number=1, events_truncated=False,
    ), [SimpleNamespace(state=event)] if event else [])
    scheduler = CollaborationScheduler(Mock(), Mock(), Mock(), Mock(), tasks=tasks)
    actor = TaskOwner(source="workbench", namespace="tests", principal_id="subject")
    asyncio.run(scheduler._observe(record, actor))
    evaluate(record)
    node = record.node("draft")
    assert node.state == "failed" and node.task_revision == 8 and node.round_number == 1
    if event == "completed":
        assert node.reason == "authorization_revoked" and "retry" not in node.actions
    else:
        assert node.reason == "operation_unknown" and node.actions == ["resume"]
    tasks.cancel.assert_not_awaited()


def test_capacity_check_outage_backs_off_before_dispatch() -> None:
    """连续无法核对容量时应退避后询问，不能因身份查询成功而无限重置计数。"""
    record = _group()
    record.grant = Mock(deadline_at=datetime.now(UTC) + timedelta(hours=1))
    subject = SimpleNamespace(trace_id="trace_capacity", identity_source="workbench", authorization_space_ref="tests",
                              identity=SimpleNamespace(principal_id="subject"))
    conversations = Mock()
    conversations.prepare_message_execution = AsyncMock(return_value=subject)
    conversations.parallel_limits.return_value = (4, 6)
    tasks = Mock()
    tasks.list = AsyncMock(side_effect=TaskDependencyUnavailable("容量暂不可查"))
    identity, repository, execution = AsyncMock(), AsyncMock(), AsyncMock()
    scheduler = CollaborationScheduler(repository, conversations, execution, identity, tasks=tasks)
    for i in range(5):
        asyncio.run(scheduler._drive(record, f"claim_{i}"))
    assert [call.kwargs["delay"] for call in repository.save.await_args_list] == [1, 2, 4, 8, None]
    assert record.view.interruption == "dependency_unavailable" and record.view.state == "waiting"
    assert all(node.task_ref is None and not node.actions for node in record.view.nodes)
    execution.execute.assert_not_awaited()
    control(record, CollaborationControl(action="recheck", expected_revision=1))
    tasks.list = AsyncMock(return_value=[])
    asyncio.run(scheduler._drive(record, "recovered"))
    execution.execute.assert_awaited_once()
    assert not record.failures and record.node("draft").attempt == 1


@pytest.mark.parametrize("outcome", ("unknown", "empty", "claimed"))
def test_close_during_claim_never_polls_or_dispatches_again(outcome: str) -> None:
    """提交时的取消可能变成未知回执。关闭后不得重新等待、领取或派发，重启仍可领取。"""

    async def scenario() -> None:
        entered = asyncio.Event()
        again = asyncio.Event()

        async def claim(_claim: str) -> GroupRecord | None:
            if entered.is_set():
                again.set()
                return None
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if outcome == "unknown":
                    raise StorageCommitOutcomeUnknown("commit_cancelled") from None
                return _group() if outcome == "claimed" else None
            raise AssertionError("unreachable")

        repository = Mock()
        repository.claim = AsyncMock(side_effect=claim)
        identity = AsyncMock()
        scheduler = CollaborationScheduler(repository, Mock(), Mock(), identity, tasks=Mock())
        async with asyncio.timeout(2):
            await scheduler.astart()
            await entered.wait()
            await scheduler.aclose()
            assert scheduler._loop is None and not again.is_set()
            repository.claim.assert_awaited_once()
            identity.current_task_identity.assert_not_awaited()
            await scheduler.astart()
            await again.wait()
            await scheduler.aclose()
            assert repository.claim.await_count == 2 and scheduler._loop is None

    asyncio.run(scenario())

@pytest.mark.parametrize(("stage", "delegations", "document"), [
    ("manual", 2, True), ("intermediate", 0, False), ("delivery", 0, True),
])
def test_step_budget_and_delivery_without_upstream(
    stage: BranchStage, delegations: int, document: bool,
) -> None:
    """缺失上游时不传播整体目标，预算与文件交付仍按受理时的分工裁决。"""
    address = BranchAddress(group_ref="group_" + "a" * 32, key="draft", attempt=1, stage=stage,
                            objective=None if stage == "manual" else "整体交付目标", missing=["prior"])
    branch = BranchExecution.from_receipt(BranchReceipt(branch=address, adopted=[], lineage=[]))
    assert branch is not None and branch.reference_goal is None and "prior" in branch.instructions()
    limits = branch.limited(DEFAULT_RUNTIME_CONFIGURATION).limits
    assert limits.delegations == min(DEFAULT_RUNTIME_CONFIGURATION.limits.delegations, delegations)
    assert limits.model_calls <= 32 and limits.tool_calls <= 32
    assert permits_document(branch, root=True) is document
    assert not permits_document(branch, root=False)
