"""推进已确认的空间发布；业务编排与页面、数据库和宿主唤醒彼此隔离。"""

from collections.abc import Callable
from dataclasses import dataclass

from knowledge_base.domain.governance.control import (
    AdministrativeCommandRequestV1,
    AdministrativeCommandTypeV1,
    KnowledgeVersionActivatePayloadV1,
    KnowledgeVersionBuildPayloadV1,
    OperationStateV1,
    OperationStatusV1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1, ManagementRoleV1
from knowledge_base.domain.governance.management_catalog import SpaceCatalogRowV1
from knowledge_base.domain.governance.publication import (
    PublicationClaimV1,
    PublicationPhaseV1,
    PublicationStepKindV1,
    SpaceRulePublicationV1,
    publication_usage_batch_v1,
)
from knowledge_base.ports.control import KnowledgeControlApplicationPort
from knowledge_base.ports.errors import KnowledgeCommandError, KnowledgeCommandFailureV1
from knowledge_base.ports.operation_authority import OperationAuthorityProbePortV1
from knowledge_base.ports.publication import PublicationRepositoryPortV1, PublicationWakePortV1


@dataclass(frozen=True, slots=True)
class PublicationAdvanceResultV1:
    """一次领取循环中已确认的发布优先权、单项故障，以及队列本身的领取故障。"""

    prioritize_publication: bool
    publication_errors: tuple[Exception, ...] = ()
    claim_error: Exception | None = None


class PublicationAdvancerV1:
    """逐个领取并推进有界步骤；周期扫描负责遗漏唤醒、重启和租约恢复。"""

    def __init__(
        self,
        repository: PublicationRepositoryPortV1,
        control: KnowledgeControlApplicationPort,
        authority: OperationAuthorityProbePortV1,
        wake: PublicationWakePortV1,
        *,
        new_ref: Callable[[], str], published: Callable[[], None] | None = None,
    ) -> None:
        """组合根注入控制、原主体复核和固定唤醒能力。"""
        self._repository, self._control, self._authority, self._wake = repository, control, authority, wake
        self._new_ref = new_ref
        self._published = published

    async def run_due(self) -> PublicationAdvanceResultV1:
        """逐个领取到期发布，保留已取得的进展。单项故障由原空间租约接续。"""
        errors: list[Exception] = []
        priority = False
        for _ in range(10):
            try:
                claims = await self._repository.claim_due(self._new_ref())
            except (RuntimeError, OSError, ValueError) as error:
                return PublicationAdvanceResultV1(priority, tuple(errors), claim_error=error)
            if not claims:
                break
            claim, = claims
            try:
                if await self._advance_claim(claim):
                    priority = True
            except (RuntimeError, OSError, ValueError) as error:
                errors.append(error)
        return PublicationAdvanceResultV1(priority, tuple(errors))

    async def _advance_claim(self, claim: PublicationClaimV1) -> bool:
        """业务拒绝记入原发布，租约易主后由新持有人继续处理。"""
        try:
            return await self._advance(claim)
        except KnowledgeCommandError as error:
            if error.reason is not KnowledgeCommandFailureV1.REJECTED:
                raise
            if error.failure_code != "publication_lease_lost":
                try:
                    await self._repository.checkpoint(claim, "blocked", blocker=error.failure_code)
                except KnowledgeCommandError as conflict:
                    if conflict.failure_code != "publication_lease_lost":
                        raise
            return False

    async def _advance(self, claim: PublicationClaimV1) -> bool:
        """先收敛已经受理的步骤；停止与撤权仅拦截尚未受理的后续动作。"""
        run = claim.publication
        steps = tuple(step for step in run.steps if step.confirmation_revision == run.confirmation_revision)
        latest = steps[-1] if steps else None
        if latest is not None and latest.state != "prepared":
            status = await self._control.read_status(latest.operation_ref)
            if status.state in {OperationStateV1.ACCEPTED, OperationStateV1.RUNNING, OperationStateV1.RESULT_UNKNOWN}:
                # 未知结果仍占用原有子操作身份；停止不能把它改写成已结束或产生新尝试。
                woken = await self._wake.wake(status)
                phase = "stopping" if run.stop_requested else run.phase
                if status.state is OperationStateV1.RESULT_UNKNOWN:
                    await self._repository.checkpoint(claim, phase, blocker="publication_result_unknown")
                else:
                    await self._repository.checkpoint(claim, phase)
                return woken
            if status.status_detail.progress.needs_refresh:
                woken = await self._wake.wake(status)
                await self._repository.checkpoint(claim, "stopping" if run.stop_requested else run.phase)
                return woken
            if status.state is not OperationStateV1.SUCCEEDED and (
                not claim.retry_requested or run.stop_requested
            ):
                await self._repository.checkpoint(
                    claim,
                    "stopped" if run.stop_requested else "blocked",
                    blocker=None if run.stop_requested else status.failure_code or "publication_result_unknown",
                )
                return False
            if status.state is OperationStateV1.SUCCEEDED and latest.kind == "activate":
                await self._verify(claim)
                return False
            if (
                status.state is OperationStateV1.SUCCEEDED
                and latest.kind == "build"
                and run.candidate_version_ref is None
            ):
                await self._build_ready(claim, status)
                return not run.stop_requested and not run.require_second_confirmation

        if run.stop_requested:
            await self._repository.checkpoint(claim, "stopped")
            return False
        authority: ManagementAccessContextV1 | SpaceRulePublicationV1 | None = claim.rule_origin
        if authority is None:
            authority = await self._authority.resolve(
                operation_ref=run.publication_ref, request_digest=claim.request_digest,
            )
            if authority is None or authority.role is ManagementRoleV1.MEMBER:
                await self._repository.checkpoint(claim, "blocked", blocker="publication_authority_revoked")
                return False
        remaining = await self._repository.remaining_usage(claim)
        if isinstance(authority, SpaceRulePublicationV1):
            access_revision, sync_pending = int(claim.access_revision), claim.sync_pending
        else:
            space = await self._space(run.space_ref, authority)
            access_revision, sync_pending = int(space.access_revision), space.pending_access_revision is not None
        if sync_pending:
            await self._repository.checkpoint(claim, "waiting_for_sync")
            return False
        if remaining:
            expected = {item.source_version_ref for item in run.snapshot.selection.exceptions}
            needed = tuple(ref for ref in remaining[:50] if ref in expected)
            exceptions = (await self._repository.frozen_exceptions(claim, needed)).items if needed else ()
            request = publication_usage_batch_v1(
                run.snapshot,
                remaining,
                operation_ref=self._new_ref(),
                access_revision=access_revision,
                authority=authority,
                exception_terms=exceptions,
            )
            if request is not None:
                return await self._submit(claim, "usage", request, authority)
            return False
        if run.candidate_version_ref is None:
            request = AdministrativeCommandRequestV1(
                self._new_ref(),
                AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
                run.space_ref,
                access_revision,
                KnowledgeVersionBuildPayloadV1("space", run.snapshot.review),
            )
            return await self._submit(claim, "build", request, authority)
        if run.phase == "awaiting_confirmation":
            await self._repository.checkpoint(claim, "awaiting_confirmation")
            return False
        build_step = next(
            (item for item in reversed(steps) if item.kind == "build" and item.state == "succeeded"), None
        )
        reusable = run.snapshot.reusable_candidate
        build_ref = (
            build_step.operation_ref if build_step is not None else reusable.build_operation_ref if reusable else None
        )
        if build_ref is None:
            raise KnowledgeCommandError(
                KnowledgeCommandFailureV1.REJECTED, failure_code="publication_candidate_binding_invalid"
            )
        status = await self._control.read_status(build_ref)
        version = status.status_detail.to_json_object().get("knowledge_version")
        if not isinstance(version, dict) or version.get("knowledge_version_ref") != run.candidate_version_ref:
            raise KnowledgeCommandError(
                KnowledgeCommandFailureV1.REJECTED, failure_code="publication_candidate_binding_invalid"
            )
        revision = version.get("state_revision")
        if not isinstance(revision, str):
            raise KnowledgeCommandError(
                KnowledgeCommandFailureV1.REJECTED, failure_code="publication_candidate_revision_invalid"
            )
        request = AdministrativeCommandRequestV1(
            self._new_ref(),
            AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE,
            run.space_ref,
            access_revision,
            KnowledgeVersionActivatePayloadV1(
                run.candidate_version_ref,
                int(revision),
                run.snapshot.active_knowledge_version_ref,
            ),
        )
        return await self._submit(claim, "activate", request, authority)

    async def _space(self, space_ref: str, authority: ManagementAccessContextV1) -> SpaceCatalogRowV1:
        """空间状态来自核心目录；等待同步不靠客户端的旧修订猜测。"""
        page = await self._control.read_management_page(
            ManagementQueryV1(
                ManagementViewV1.SPACE,
                authority.actor.organization_context_ref,
                space_ref,
                authority=authority,
            )
        )
        if page.view != "space" or len(page.items) != 1:
            raise KnowledgeCommandError(
                KnowledgeCommandFailureV1.REJECTED, failure_code="publication_space_unavailable"
            )
        return page.items[0]

    async def _submit(
        self,
        claim: PublicationClaimV1,
        kind: PublicationStepKindV1,
        request: AdministrativeCommandRequestV1,
        authority: ManagementAccessContextV1 | SpaceRulePublicationV1,
    ) -> bool:
        """先登记请求再受理；准备与受理之间崩溃时只恢复原请求。"""
        prepared = await self._repository.prepare_step(claim, kind, request)
        if prepared is None:
            return False
        status = await self._repository.accept_step(claim, prepared, authority)
        if status is None:
            return False
        if (prepared.command_type is AdministrativeCommandTypeV1.KNOWLEDGE_VERSION_ACTIVATE
                and status.operation_ref == prepared.operation_ref and status.state is OperationStateV1.SUCCEEDED
                and not status.status_detail.progress.needs_refresh):
            await self._verify(claim)
            return False
        woken = await self._wake.wake(status)
        phases: dict[PublicationStepKindV1, PublicationPhaseV1] = {
            "usage": "confirming_usage",
            "build": "building",
            "activate": "activating",
        }
        await self._repository.checkpoint(claim, phases[kind])
        return woken

    async def _build_ready(self, claim: PublicationClaimV1, status: OperationStatusV1) -> None:
        """核心构建终态包含清理与封存；仅此时可以安排二次确认或自动启用。"""
        version = status.status_detail.to_json_object().get("knowledge_version")
        if not isinstance(version, dict) or not isinstance(version.get("knowledge_version_ref"), str):
            raise KnowledgeCommandError(
                KnowledgeCommandFailureV1.REJECTED, failure_code="publication_candidate_missing"
            )
        run = claim.publication
        phase: PublicationPhaseV1 = (
            "stopped"
            if run.stop_requested
            else ("awaiting_confirmation" if run.require_second_confirmation else "activating")
        )
        await self._repository.checkpoint(claim, phase, candidate_ref=version["knowledge_version_ref"])

    async def _verify(self, claim: PublicationClaimV1) -> None:
        """结果一致才显示已发布；停止在子操作收敛后释放占用，不撤回已有启用。"""
        candidate = claim.publication.candidate_version_ref
        if candidate is not None and await self._repository.verify_result(claim, candidate):
            await self._repository.checkpoint(claim, "published")
            if self._published is not None:
                self._published()
        elif claim.publication.stop_requested:
            await self._repository.checkpoint(claim, "stopped")
        else:
            await self._repository.checkpoint(claim, "blocked", blocker="publication_result_mismatch")
