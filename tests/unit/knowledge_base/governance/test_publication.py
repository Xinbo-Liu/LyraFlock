"""用真实领域合同验证发布编排的受理边界、恢复、停止和分批规则。"""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from itertools import count, cycle
from typing import Literal
from unittest.mock import AsyncMock

import pytest

from agent_contracts.knowledge.analysis import AcceptedKnowledgeActorV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.application.publication import PublicationAdvancerV1
from knowledge_base.domain.governance.control import (
    KnowledgeAudienceKindV1,
    OperationCommandTypeV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
)
from knowledge_base.domain.governance.management_access_context import (
    ManagementAccessContextV1,
    ManagementRoleV1,
    management_scope_refs_v1,
)
from knowledge_base.domain.governance.management_catalog import ManagementPageV1, SpaceCatalogRowV1
from knowledge_base.domain.governance.publication import (
    PublicationCandidateV1,
    PublicationClaimV1,
    PublicationExceptionRefV1,
    PublicationPolicyV1,
    PublicationSelectionV1,
    PublicationSnapshotV1,
    PublicationSourceV1,
    PublicationStepKindV1,
    PublicationStepV1,
    PublicationViewV1,
    publication_usage_batch_v1,
)
from knowledge_base.domain.governance.rights import (
    SourceRightsConfirmationItemV1,
    SourceRightsConfirmPayloadV1,
    SourceUseTermsV1,
)
from knowledge_base.ports.control import KnowledgeControlApplicationPort
from knowledge_base.ports.errors import KnowledgeCommandError, KnowledgeCommandFailureV1
from knowledge_base.ports.operation_authority import OperationAuthorityProbePortV1
from knowledge_base.ports.publication import PublicationRepositoryPortV1, PublicationWakePortV1

_NOW = datetime(2026, 10, 29, tzinfo=UTC)
_TIME = "2026-10-29T00:00:00.000000Z"
_DIGEST = "sha256:" + "ab" * 32


def _ref(number: int) -> str:
    """生成确定性且不同的 UUIDv7 测试身份。"""
    return f"01940000-0000-7000-8000-{number:012d}"


def test_selection_modes_are_unambiguous_and_bounded() -> None:
    """指定采用只保存所选版本，混合反向选择或重复身份必须失败关闭。"""
    selection = PublicationSelectionV1(mode="selected", included_version_refs=(_ref(1), _ref(2)))
    assert selection.included_version_refs == (_ref(1), _ref(2))
    for invalid in (
        {"included_version_refs": (_ref(1),)},
        {"mode": "selected", "excluded_version_refs": (_ref(1),)},
        {"mode": "selected", "included_version_refs": (_ref(1), _ref(1))},
        {"mode": "unknown"},
    ):
        with pytest.raises(KnowledgeContractError, match="publication_selection_invalid"):
            PublicationSelectionV1(**invalid)


def _authority() -> ManagementAccessContextV1:
    """认证替身只提供当前组织管理员，不能接受客户端自报权限。"""
    role = ManagementRoleV1.ORGANIZATION_ADMIN
    return ManagementAccessContextV1(
        AcceptedKnowledgeActorV1(
            "workbench", "original-admin", "org", (), (), tuple(sorted(management_scope_refs_v1(role)))
        ),
        role,
    )


def _claim(*, second: bool = False) -> PublicationClaimV1:
    """固定一个已确认资料，测试时通过不可变替换表达不同推进边界。"""
    snapshot = PublicationSnapshotV1(
        _ref(1),
        "2",
        "3",
        None,
        PublicationPolicyV1(_ref(1), "4", second),
        "5",
        PublicationSelectionV1(),
        (PublicationSourceV1(_ref(2), _ref(3), "资料", "版本", _DIGEST, _DIGEST, False, None, ()),),
        (),
        (),
        _DIGEST,
    )
    run = PublicationViewV1(
        _ref(10),
        _ref(1),
        "1",
        1,
        "confirming_usage",
        False,
        second,
        None,
        snapshot,
        (),
        ("stop",),
        None,
        _TIME,
        None,
        _TIME,
    )
    return PublicationClaimV1(run, _ref(11), _DIGEST, False)


def _step(
    kind: PublicationStepKindV1 = "build",
    state: Literal[
        "prepared", "accepted", "running", "succeeded", "failed_retryable", "failed_terminal", "result_unknown"
    ] = "running",
) -> PublicationStepV1:
    """返回仓库已固定的子操作身份，而不是模拟重新生成请求。"""
    return PublicationStepV1(_ref(20), kind, 0, 1, 1, _ref(21), _DIGEST, state, _TIME, None, None)


def _status(step: PublicationStepV1, *, refresh: bool = False, candidate: bool = False) -> OperationStatusV1:
    """核心状态包含真实终态语义；清理未完成的失败仍然要求继续观察。"""
    state = OperationStateV1(step.state)
    terminal = state in {
        OperationStateV1.SUCCEEDED,
        OperationStateV1.FAILED_RETRYABLE,
        OperationStateV1.FAILED_TERMINAL,
    }
    detail: dict[str, object] = {
        "progress": {
            "phase": "cleaning" if refresh else "completed",
            "needs_refresh": refresh,
            "next_action": "none",
            "next_attempt_at": None,
            "reason_code": None,
            "evaluation_run_ref": None,
            "task_types": [],
        }
    }
    if candidate:
        detail["knowledge_version"] = {
            "knowledge_version_ref": _ref(30),
            "source_snapshot_ref": _DIGEST,
            "build_input_digest": _DIGEST,
            "built_access_revision": "2",
            "state": "ready",
            "state_revision": "7",
        }
    command = {
        "usage": "source.rights.confirm.v1",
        "build": "knowledge_version.build.v1",
        "activate": "knowledge_version.activate.v1",
    }
    return OperationStatusV1(
        step.operation_ref,
        _ref(1),
        OperationCommandTypeV1(command[step.kind]),
        state,
        b"d" * 32 if terminal else None,
        "synthetic_failure" if state.value.startswith("failed") else None,
        _NOW,
        _NOW if terminal else None,
        OperationStatusDetailV1(detail),
        _NOW,
    )


def _services(claim: PublicationClaimV1, *, published: Callable[[], None] | None = None) -> tuple[
    PublicationAdvancerV1, AsyncMock, AsyncMock, AsyncMock, AsyncMock,
]:
    """替换窄端口，保留实际编排与领域载荷；SQL 原子性由数据库回归另行验证。"""
    repo, control = AsyncMock(spec=PublicationRepositoryPortV1), AsyncMock(spec=KnowledgeControlApplicationPort)
    authority, wake = AsyncMock(spec=OperationAuthorityProbePortV1), AsyncMock(spec=PublicationWakePortV1)
    repo.claim_due.side_effect = cycle(((claim,), ()))
    repo.remaining_usage.return_value = ()
    repo.prepare_step.side_effect = lambda _claim, _kind, request: request
    repo.accept_step.return_value = _status(_step(state="succeeded"))
    repo.verify_result.return_value = True
    authority.resolve.return_value = _authority()
    space = SpaceCatalogRowV1(
        _ref(1),
        _ref(1),
        KnowledgeAudienceKindV1.ORGANIZATION_PRIVATE,
        "org",
        "active",
        "2",
        None,
        None,
        "general_assistance",
        "3",
        None,
        False,
    )
    control.read_management_page.return_value = ManagementPageV1("space", (space,), None)
    sequence = count(100)
    service = PublicationAdvancerV1(
        repo, control, authority, wake, new_ref=lambda: _ref(next(sequence)), published=published,
    )
    return service, repo, control, authority, wake


def test_one_failed_publication_does_not_prevent_another_space_from_advancing() -> None:
    """首个空间临时失败仍保留原租约恢复，后续空间继续推进并向维护层报告故障。"""
    first = _claim()
    second = replace(first, publication=replace(first.publication, publication_ref=_ref(12), space_ref=_ref(13)))
    service, repo, _, authority, wake = _services(first)
    claim_error, space_error = OSError("temporary queue failure"), OSError("temporary account failure")
    repo.claim_due.side_effect = [(first,), (second,), claim_error]
    authority.resolve.side_effect = [space_error, _authority()]
    wake.wake.return_value = True

    outcome = asyncio.run(service.run_due())
    assert outcome.prioritize_publication
    assert outcome.publication_errors == (space_error,)
    assert outcome.claim_error is claim_error

    assert authority.resolve.await_count == 2
    assert repo.accept_step.await_count == 1
    assert repo.accept_step.await_args.args[0] == second


def test_fixed_scope_is_submitted_once_and_prepared_identity_survives_restart() -> None:
    """首次构建使用确认集合；准备后崩溃恢复使用仓库返回的原请求。"""
    claim = _claim()
    service, repo, _, _, _ = _services(claim)
    asyncio.run(service.run_due())
    first = repo.accept_step.await_args.args[1]
    assert first.payload.source_governance_review == claim.publication.snapshot.review
    assert repo.prepare_step.await_args.args[1] == "build"
    repo.prepare_step.side_effect = None
    repo.prepare_step.return_value = first
    asyncio.run(service.run_due())
    assert repo.accept_step.await_args.args[1] is first
    assert repo.prepare_step.await_args.args[2].operation_ref != first.operation_ref


@pytest.mark.parametrize(
    "second,stopped,expected",
    [(False, False, "activating"), (True, False, "awaiting_confirmation"), (False, True, "stopped")],
)
def test_sealed_build_respects_frozen_policy_and_soft_stop(second: bool, stopped: bool, expected: str) -> None:
    """构建成功才产生候选；停止保留候选，二次确认仅依据原发布策略。"""
    step = _step(state="succeeded")
    claim = _claim(second=second)
    claim = replace(
        claim, publication=replace(claim.publication, steps=(step,), phase="building", stop_requested=stopped)
    )
    service, repo, control, authority, _ = _services(claim)
    control.read_status.return_value = _status(step, candidate=True)
    asyncio.run(service.run_due())
    repo.checkpoint.assert_awaited_once_with(claim, expected, candidate_ref=_ref(30))
    authority.resolve.assert_not_awaited()
    repo.accept_step.assert_not_awaited()


def test_completed_build_without_candidate_blocks_instead_of_spinning_forever() -> None:
    """核心终态缺少候选是可诊断的阻断，不能让整个发布一直显示正在构建。"""
    step, claim = _step(state="succeeded"), _claim()
    claim = replace(claim, publication=replace(claim.publication, steps=(step,), phase="building"))
    service, repo, control, _, _ = _services(claim)
    control.read_status.return_value = _status(step)
    asyncio.run(service.run_due())
    repo.checkpoint.assert_awaited_once_with(claim, "blocked", blocker="publication_candidate_missing")
    repo.accept_step.assert_not_awaited()


@pytest.mark.parametrize("kind", ["usage", "build", "activate"])
def test_stop_waits_for_accepted_work_and_cleanup(kind: PublicationStepKindV1) -> None:
    """已受理确认、构建和启用继续收敛，不因停止、登出或撤权被取消。"""
    step = _step(kind, "running")
    claim = _claim()
    claim = replace(claim, publication=replace(claim.publication, steps=(step,), stop_requested=True))
    service, repo, control, authority, wake = _services(claim)
    control.read_status.return_value = _status(step, refresh=True)
    asyncio.run(service.run_due())
    repo.checkpoint.assert_awaited_once_with(claim, "stopping")
    wake.wake.assert_awaited_once()
    authority.resolve.assert_not_awaited()
    repo.accept_step.assert_not_awaited()


@pytest.mark.parametrize(
    "stopped,matches,expected",
    [(False, False, "blocked"), (False, True, "published"), (True, False, "stopped"), (True, True, "published")],
)
def test_accepted_activation_cannot_be_undone_by_stop_and_requires_result_match(
    stopped: bool, matches: bool, expected: str,
) -> None:
    """停止不撤回成功启用；结果不一致且已收敛时仍结束停止，释放空间占用。"""
    step = _step("activate", "succeeded")
    claim = _claim()
    claim = replace(
        claim,
        publication=replace(claim.publication, steps=(step,), stop_requested=stopped, candidate_version_ref=_ref(30)),
    )
    notification = asyncio.Event()
    service, repo, control, _, _ = _services(claim, published=notification.set)
    control.read_status.return_value = _status(step)
    repo.verify_result.return_value = matches
    asyncio.run(service.run_due())
    assert notification.is_set() is matches
    assert repo.checkpoint.await_args.args[1] == expected
    repo.accept_step.assert_not_awaited()


@pytest.mark.parametrize("reason", ["stop", "authority", "snapshot", "sync"])
def test_unaccepted_steps_are_blocked_by_current_authority_or_changed_snapshot(reason: str) -> None:
    """停止、撤权、快照改变和权限同步均不能受理新子步骤。"""
    claim = _claim()
    if reason == "stop":
        claim = replace(claim, publication=replace(claim.publication, stop_requested=True))
    service, repo, control, authority, _ = _services(claim)
    if reason == "authority":
        authority.resolve.return_value = None
    if reason == "snapshot":
        repo.remaining_usage.side_effect = KnowledgeCommandError(
            KnowledgeCommandFailureV1.REJECTED, failure_code="publication_snapshot_changed"
        )
    if reason == "sync":
        page = control.read_management_page.return_value
        control.read_management_page.return_value = replace(
            page, items=(replace(page.items[0], pending_access_revision="3"),)
        )
    asyncio.run(service.run_due())
    repo.accept_step.assert_not_awaited()
    if reason in {"stop", "authority"}:
        repo.remaining_usage.assert_not_awaited()
    else:
        repo.remaining_usage.assert_awaited_once_with(claim)
    if reason == "snapshot":
        control.read_management_page.assert_not_awaited()
    expected = {"stop": "stopped", "authority": "blocked", "snapshot": "blocked", "sync": "waiting_for_sync"}
    assert repo.checkpoint.await_args.args[1] == expected[reason]


@pytest.mark.parametrize(
    "state,retry,refresh,submitted",
    [
        ("failed_retryable", False, False, False),
        ("failed_retryable", True, True, False),
        ("failed_retryable", True, False, True),
        ("result_unknown", True, False, False),
    ],
)
def test_retry_needs_explicit_failure_and_converged_cleanup(
    state: Literal["failed_retryable", "result_unknown"], retry: bool, refresh: bool, submitted: bool
) -> None:
    """未知结果沿原身份对账；明确失败且清理收敛后才能产生新尝试。"""
    step, claim = _step(state=state), _claim()
    claim = replace(claim, publication=replace(claim.publication, steps=(step,)), retry_requested=retry)
    service, repo, control, _, _ = _services(claim)
    control.read_status.return_value = _status(step, refresh=refresh)
    asyncio.run(service.run_due())
    assert bool(repo.accept_step.await_count) is submitted


def test_stop_with_unknown_child_reconciles_original_identity_until_real_terminal() -> None:
    """即便旧进度提示不刷新，未知子操作也不能释放空间占用或被当作停止完成。"""
    step, claim = _step(state="result_unknown"), _claim()
    claim = replace(claim, publication=replace(claim.publication, steps=(step,), stop_requested=True))
    service, repo, control, authority, wake = _services(claim)
    control.read_status.return_value = _status(step)
    asyncio.run(service.run_due())
    wake.wake.assert_awaited_once_with(control.read_status.return_value)
    repo.checkpoint.assert_awaited_once_with(claim, "stopping", blocker="publication_result_unknown")
    authority.resolve.assert_not_awaited()
    repo.accept_step.assert_not_awaited()


def test_reused_candidate_uses_original_build_but_new_activation_identity() -> None:
    """已核验候选保留原构建历史，新的发布只受理自己的启用子操作。"""
    claim = _claim()
    snapshot = replace(claim.publication.snapshot, reusable_candidate=PublicationCandidateV1(_ref(30), _ref(21), "7"))
    claim = replace(
        claim,
        publication=replace(claim.publication, snapshot=snapshot, candidate_version_ref=_ref(30), phase="activating"),
    )
    service, repo, control, _, wake = _services(claim)
    control.read_status.return_value = _status(_step(state="succeeded"), candidate=True)
    repo.accept_step.side_effect = lambda _, request, __: _status(
        replace(_step("activate", "succeeded"), operation_ref=request.operation_ref)
    )
    asyncio.run(service.run_due())
    control.read_status.assert_awaited_once_with(_ref(21))
    assert repo.prepare_step.await_args.args[1] == "activate"
    assert repo.accept_step.await_args.args[1].payload.expected_version_revision == 7
    repo.verify_result.assert_awaited_once_with(claim, _ref(30))
    repo.checkpoint.assert_awaited_once_with(claim, "published")
    wake.wake.assert_not_awaited()


@pytest.mark.parametrize("large", [False, True])
def test_usage_batches_respect_count_bytes_and_keep_successful_prefix_out(large: bool) -> None:
    """51 项和多字节大例外都分批；下一批只取尚未完成的版本。"""
    snapshot = _claim().publication.snapshot
    references = tuple(_ref(number) for number in range(200, 251))
    exceptions: tuple[SourceRightsConfirmationItemV1, ...] = ()
    if large:
        terms = SourceUseTermsV1(
            "内部资料", "范围" * 250, "owner_permission", "授权" * 1000, None, "2020-01-01T00:00:00.000000Z", None
        )
        digest = "sha256:" + sha256(canonical_json_bytes_v1(terms.to_canonical_object())).hexdigest()
        exceptions = tuple(SourceRightsConfirmationItemV1(ref, terms) for ref in references)
        snapshot = replace(
            snapshot,
            selection=PublicationSelectionV1(
                exceptions=tuple(PublicationExceptionRefV1(ref, digest) for ref in references)
            ),
        )
    batch = publication_usage_batch_v1(
        snapshot, references, operation_ref=_ref(40), access_revision=2, authority=_authority(),
        exception_terms=exceptions,
    )
    assert batch is not None and len(batch.canonical_bytes) <= 60000
    assert isinstance(batch.payload, SourceRightsConfirmPayloadV1)
    size = len(batch.payload.confirmations)
    assert 1 <= size < 50 if large else size == 50
    remainder = publication_usage_batch_v1(
        snapshot, references[size:], operation_ref=_ref(41), access_revision=3, authority=_authority(),
        exception_terms=exceptions,
    )
    assert remainder is not None and isinstance(remainder.payload, SourceRightsConfirmPayloadV1)
    assert remainder.payload.confirmations[0].source_version_ref == references[size]
    assert remainder.payload.expected_rule_revision == 3


def test_usage_batch_rejects_missing_or_changed_frozen_terms() -> None:
    """固定摘要与实际条款不符时不能退化成套用空间默认规则。"""
    reference = _ref(200)
    terms = SourceUseTermsV1("依据", "范围", "owner_permission", "授权", None, _TIME, None)
    digest = "sha256:" + sha256(canonical_json_bytes_v1(terms.to_canonical_object())).hexdigest()
    snapshot = replace(_claim().publication.snapshot,
                       selection=PublicationSelectionV1(exceptions=(PublicationExceptionRefV1(reference, digest),)))
    for items in ((), (SourceRightsConfirmationItemV1(reference, replace(terms, title="已更改")),)):
        with pytest.raises(KnowledgeContractError, match="publication_exception_snapshot_invalid"):
            publication_usage_batch_v1(snapshot, (reference,), operation_ref=_ref(40), access_revision=2,
                                       authority=_authority(), exception_terms=items)
