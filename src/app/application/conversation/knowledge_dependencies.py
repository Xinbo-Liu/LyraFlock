"""回答实际消费的来源依赖及本次授权；不保存正文、不复制资料或缓存允许结论。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
)

if TYPE_CHECKING:
    from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
    from agent_contracts.knowledge.reauthorization import HistoryReauthorizationRequestV1


@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeDependencyObservationV1:
    """单组本次重授权请求与结果；允许及暂时不可用结果受原时限约束。"""

    request: HistoryReauthorizationRequestV1
    result: KnowledgeReauthorizationResultV1

    def _verify_identity_at(self, now: datetime) -> None:
        """任何状态都核原请求绑定与观察时间，不用确定拒绝掩盖错误身份。"""
        self.result.verify_for(self.request)
        if now < self.result.observed_at:
            raise KnowledgeContractError("knowledge_dependency_authorization_unavailable")

    def verify_at(self, now: datetime, boottime_ns: int) -> None:
        """核原请求；允许及暂时不可用结果另核当前快照与双截止，确定拒绝保留原结论。"""
        self._verify_identity_at(now)
        if self.result.status not in {
            KnowledgeReauthorizationStatus.ALLOWED, KnowledgeReauthorizationStatus.UNAVAILABLE,
        }:
            return
        self.request.user_access_snapshot.verify_at(now)
        self.request.caller_deadline.verify_at(now, boottime_ns)
        if self.result.status is KnowledgeReauthorizationStatus.ALLOWED and (
            self.result.authorization_expiry is None or now >= self.result.authorization_expiry
        ):
            raise KnowledgeContractError("knowledge_dependency_authorization_unavailable")


@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeDependencyCheckV1:
    """保留全部请求组与实际观察前缀；确定拒绝即可阻止整批采用，允许必须覆盖全组。"""

    groups: tuple[KnowledgeDependencyGroupV1, ...]
    observations: tuple[KnowledgeDependencyObservationV1, ...]

    def verify_at(self, now: datetime, boottime_ns: int) -> None:
        """核实际前缀的同次身份和访问修订；没有确定拒绝时须全量覆盖且仍可交付。"""
        if not self.groups or not self.observations or len(self.observations) > len(self.groups):
            raise KnowledgeContractError("knowledge_dependency_check_incomplete")
        denied = self.status not in {
            KnowledgeReauthorizationStatus.ALLOWED, KnowledgeReauthorizationStatus.UNAVAILABLE,
        }
        if not denied and len(self.groups) != len(self.observations):
            raise KnowledgeContractError("knowledge_dependency_check_incomplete")
        first = self.observations[0].request
        revisions: dict[str, int] = {}
        for group, observation in zip(self.groups[:len(self.observations)], self.observations, strict=True):
            if group.request(first.user_access_snapshot, first.caller_deadline) != observation.request:
                raise KnowledgeContractError("knowledge_dependency_request_mismatch")
            if denied:
                observation._verify_identity_at(now)
            else:
                observation.verify_at(now, boottime_ns)
            result = observation.result
            revision = result.current_access_revision
            if revision is not None and revisions.setdefault(result.space_ref, revision) != revision:
                raise KnowledgeContractError("knowledge_dependency_revision_changed")

    @property
    def status(self) -> KnowledgeReauthorizationStatus:
        """聚合实际观察；完整性、永久或临时拒绝优先于暂时不可用。"""
        statuses = {item.result.status for item in self.observations}
        for state in (KnowledgeReauthorizationStatus.INTEGRITY_ERROR,
                      KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE,
                      KnowledgeReauthorizationStatus.TEMPORARILY_DENIED,
                      KnowledgeReauthorizationStatus.UNAVAILABLE):
            if state in statuses:
                return state
        if statuses != {KnowledgeReauthorizationStatus.ALLOWED}:
            raise KnowledgeContractError("knowledge_dependency_check_incomplete")
        return KnowledgeReauthorizationStatus.ALLOWED

    @property
    def failure_reason(self) -> KnowledgeResultReason | None:
        """只归并已知临时原因；任一核验故障原因未知时，不推断为容量不足。"""
        if self.status is not KnowledgeReauthorizationStatus.UNAVAILABLE:
            return None
        reasons = {item.result.failure_reason for item in self.observations
                   if item.result.status is KnowledgeReauthorizationStatus.UNAVAILABLE}
        if None in reasons:
            return None
        if KnowledgeResultReason.DEADLINE_EXHAUSTED in reasons:
            return KnowledgeResultReason.DEADLINE_EXHAUSTED
        return KnowledgeResultReason.RESOURCE_SATURATED

    def require_allowed(self, now: datetime, boottime_ns: int) -> None:
        """仅全部依赖当前可读时允许消费或提交内容。"""
        self.verify_at(now, boottime_ns)
        if self.status is not KnowledgeReauthorizationStatus.ALLOWED:
            raise KnowledgeContractError("knowledge_dependency_not_allowed")
