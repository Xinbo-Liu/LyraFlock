"""以窄来源和执行替身核对真实受理协调的失败窗口，不运行账户库或宿主程序。"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, create_autospec

import pytest

from agent_contracts.knowledge.analysis import AcceptedKnowledgeActorV1
from business_workbench.control.knowledge import KnowledgeManagementCoordinator
from business_workbench.control.publication import start_publication
from business_workbench.management_contracts import KnowledgeManagementError
from business_workbench.operation_contracts import OperationRuntimePort
from knowledge_base.application.control.continuation import operation_continuation_plan_v1
from knowledge_base.domain.governance.control import (
    AdministrativeCommandRequestV1,
    AdministrativeCommandTypeV1,
    BuildAttemptCancelPayloadV1,
    OperationCommandTypeV1,
    OperationFollowUpV1,
    OperationNextActionV1,
    OperationProgressPhaseV1,
    OperationProgressV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
)
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1, ManagementRoleV1
from knowledge_base.domain.governance.operation_continuation import (
    OperationBackgroundActionV1,
    OperationContinuationActionV1,
)
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.domain.governance.publication import publication_request_digest_v1
from knowledge_base.ports.control import KnowledgeControlApplicationPort
from knowledge_base.ports.errors import KnowledgeCommandError, KnowledgeCommandFailureV1
from knowledge_base.ports.publication import PublicationRepositoryPortV1

pytestmark = pytest.mark.anyio
_REF = "0195b623-2a7e-7001-8000-000000000001"
_DIGEST = "sha256:" + "a" * 64
_AUTHORITY = ManagementAccessContextV1(
    AcceptedKnowledgeActorV1("workbench", "member", "organization", ("department",), (), ()),
    ManagementRoleV1.MEMBER,
)


class _Origin:
    """只交付当前主体和登记能力，故障发生在真正核心受理之前。"""

    authority = _AUTHORITY

    def __init__(self, events: list[str], digest: bytes, failure: BaseException | None) -> None:
        self.events, self.digest, self.failure = events, digest, failure

    async def bind(self, operation_ref: str, request_digest: bytes) -> None:
        assert operation_ref == _REF and request_digest == self.digest
        self.events.append("origin")
        if self.failure is not None:
            raise self.failure


async def test_management_without_host_identity_rejects_before_registration() -> None:
    """无 POSIX 主体的开发装配可只读；管理写入拒绝且不留下登记或宿主副作用。"""
    events: list[str] = []
    command = AdministrativeCommandRequestV1(
        _REF, AdministrativeCommandTypeV1.BUILD_ATTEMPT_CANCEL, _REF, 1, BuildAttemptCancelPayloadV1(_REF),
    )
    origin = _Origin(events, command.request_digest, None)
    control = create_autospec(KnowledgeControlApplicationPort, instance=True)
    runtime = create_autospec(OperationRuntimePort, instance=True)
    coordinator = KnowledgeManagementCoordinator(control, runtime, next_imports=AsyncMock(), caller_uid=None)
    with pytest.raises(KnowledgeManagementError, match="knowledge_environment_unavailable"):
        await coordinator.accept(command, origin=origin)
    assert events == []
    control.accept.assert_not_awaited()
    runtime.wake.assert_not_awaited()


@pytest.mark.parametrize("stage", ["origin", "rejected", "unknown", "wake", "accepted", "idle"])
async def test_management_acceptance_preserves_stage_and_original_receipt(
    stage: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """登记和核心失败停止后续动作；无可执行工作不误报故障，唤醒失败仍保留原回执。"""
    events: list[str] = []
    command = AdministrativeCommandRequestV1(
        _REF, AdministrativeCommandTypeV1.BUILD_ATTEMPT_CANCEL, _REF, 1, BuildAttemptCancelPayloadV1(_REF),
    )
    failure = PermissionError("origin_revoked") if stage == "origin" else KnowledgeCommandError(
        KnowledgeCommandFailureV1.REJECTED if stage == "rejected" else KnowledgeCommandFailureV1.UNAVAILABLE,
    )
    origin = _Origin(events, command.request_digest, failure if stage == "origin" else None)
    now = datetime.now(UTC)
    progress = OperationProgressV1(
        OperationProgressPhaseV1.CLEANING, True, OperationNextActionV1.WAIT,
        None, None, None, (OutboxTaskTypeV1.DELETION,),
    )
    status = OperationStatusV1(
        _REF, _REF, OperationCommandTypeV1.BUILD_ATTEMPT_CANCEL, OperationStateV1.ACCEPTED,
        None, None, now, None, OperationStatusDetailV1({"progress": progress.to_json_object()}), now,
    )
    action = OperationBackgroundActionV1(OutboxTaskTypeV1.DELETION)
    control = create_autospec(KnowledgeControlApplicationPort, instance=True)
    control.plan_continuation.side_effect = operation_continuation_plan_v1
    control.read_follow_up.return_value = OperationFollowUpV1(
        _REF, () if stage == "idle" else (OutboxTaskTypeV1.DELETION,), False,
    )
    runtime = create_autospec(OperationRuntimePort, instance=True)

    async def accept(
        request: AdministrativeCommandRequestV1, *, caller_uid: int, authority: ManagementAccessContextV1,
    ) -> OperationStatusV1:
        assert request is command and caller_uid == 10001 and authority is _AUTHORITY
        events.append("accept")
        if stage in {"rejected", "unknown"}:
            raise failure
        return status

    async def wake(actions: tuple[OperationContinuationActionV1, ...]) -> None:
        assert actions == (action,)
        events.append("wake")
        if stage == "wake":
            raise OSError("host_unavailable")

    control.accept.side_effect, runtime.wake.side_effect = accept, wake
    coordinator = KnowledgeManagementCoordinator(control, runtime, next_imports=AsyncMock(), caller_uid=10001)
    if stage in {"origin", "rejected", "unknown"}:
        with pytest.raises(type(failure)) as caught:
            await coordinator.accept(command, origin=origin)
        assert caught.value is failure
    else:
        assert await coordinator.accept(command, origin=origin) is status
    assert events == (["origin"] if stage == "origin" else ["origin", "accept"]
                      if stage in {"rejected", "unknown", "idle"} else ["origin", "accept", "wake"])
    if stage == "idle":
        with pytest.raises(KnowledgeManagementError, match="knowledge_operation_has_no_background_action"):
            await coordinator.resume(status)
    assert [record.getMessage() for record in caplog.records] == (
        [f"management_followup_unavailable operation_ref={_REF}"] if stage == "wake" else []
    )


@pytest.mark.parametrize("stage", ["origin", "rejected", "unknown", "accepted"])
async def test_publication_origin_precedes_core_and_preserves_unknown_identity(stage: str) -> None:
    """来源候选不是发布回执，核心拒绝或断线保持同一引用、完整摘要和原错误。"""
    events: list[str] = []
    failure = PermissionError("origin_revoked") if stage == "origin" else KnowledgeCommandError(
        KnowledgeCommandFailureV1.REJECTED if stage == "rejected" else KnowledgeCommandFailureV1.UNAVAILABLE,
    )
    origin = _Origin(
        events, publication_request_digest_v1(_REF, _DIGEST, "3"), failure if stage == "origin" else None,
    )
    repository = create_autospec(PublicationRepositoryPortV1, instance=True)
    if stage in {"rejected", "unknown"}:
        repository.start.side_effect = failure
    if stage != "accepted":
        with pytest.raises(type(failure)) as caught:
            await start_publication(repository, _REF, _REF, _DIGEST, "3", origin=origin, caller_uid=10001)
        assert caught.value is failure
    else:
        result = await start_publication(repository, _REF, _REF, _DIGEST, "3", origin=origin, caller_uid=10001)
        assert result is repository.start.return_value
    assert events == ["origin"]
    if stage == "origin":
        repository.start.assert_not_awaited()
    else:
        repository.start.assert_awaited_once_with(_REF, _REF, _DIGEST, "3", _AUTHORITY, caller_uid=10001)
