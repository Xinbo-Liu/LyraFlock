"""提交恢复、历史读取与结果最终化共用的重授权合同。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import NoReturn, SupportsIndex

from agent_contracts.knowledge._validation import (
    _option_identity,
    _public_label,
    _require_digest,
    _uint64,
    _utc,
)
from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
    _EphemeralKnowledgeValue,
)
from agent_contracts.knowledge.evidence import (
    ByteRangeV1,
    KnowledgeContentBindingV1,
    KnowledgeDisambiguationBindingV1,
    KnowledgeFinalizationBasisV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from agent_contracts.knowledge.query_result import KnowledgeResultReason


@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeAclPolicyIdentityV1(_EphemeralKnowledgeValue):
    """材料绑定的完整策略身份；身份本身不表示当前允许。"""

    acl_policy_ref: str
    acl_policy_version: int
    acl_policy_digest: str

    def __post_init__(self) -> None:
        """拒绝残缺策略、非 UUIDv7 引用、布尔版本和非规范摘要。"""
        require_uuidv7_v1(self.acl_policy_ref, field_name="acl_policy_ref")
        _uint64(self.acl_policy_version, "acl_policy_version", minimum=1)
        _require_digest(self.acl_policy_digest)

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeHistoricalMaterialBindingV1(_EphemeralKnowledgeValue):
    """历史内部行中的来源、版本、材料与当时策略，不含公开标签或内容。"""

    source_ref: str
    source_version_ref: str
    material_ref: str
    acl_policy: KnowledgeAclPolicyIdentityV1

    def __post_init__(self) -> None:
        """核对内部引用和原策略身份；当前策略仍须由知识库另行读取。"""
        for name in ("source_ref", "source_version_ref", "material_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        if type(self.acl_policy) is not KnowledgeAclPolicyIdentityV1:
            raise KnowledgeContractError("knowledge_history_policy_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeHistoricalEvidenceBindingV1(_EphemeralKnowledgeValue):
    """历史引用的全部内部身份；单元摘要不是正文摘要，不重建旧查询或字节区间。"""

    material_binding: KnowledgeHistoricalMaterialBindingV1
    citation_ordinal: int
    citation_id: str
    evidence_unit_ref: str
    evidence_unit_digest: str

    def __post_init__(self) -> None:
        """验证存储引用序号、单元身份和材料闭集形状。"""
        if type(self.material_binding) is not KnowledgeHistoricalMaterialBindingV1:
            raise KnowledgeContractError("knowledge_history_material_invalid")
        if type(self.citation_ordinal) is not int or not 1 <= self.citation_ordinal <= 12:
            raise KnowledgeContractError("knowledge_history_citation_ordinal_invalid")
        if self.citation_id != f"CIT-{self.citation_ordinal:02}":
            raise KnowledgeContractError("knowledge_history_citation_identity_invalid")
        require_uuidv7_v1(self.evidence_unit_ref, field_name="evidence_unit_ref")
        _require_digest(self.evidence_unit_digest)

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeHistoricalDisambiguationBindingV1(_EphemeralKnowledgeValue):
    """历史选项的内部绑定，不读取显示卡片或把 choice 序号当成授权。"""

    material_binding: KnowledgeHistoricalMaterialBindingV1
    display_ordinal: int
    public_option_id: str
    identifier_alias_ref: str

    def __post_init__(self) -> None:
        """核对原选项序号及别名引用。"""
        if type(self.material_binding) is not KnowledgeHistoricalMaterialBindingV1:
            raise KnowledgeContractError("knowledge_history_material_invalid")
        _option_identity(self.display_ordinal, self.public_option_id)
        require_uuidv7_v1(self.identifier_alias_ref, field_name="identifier_alias_ref")

@dataclass(frozen=True, slots=True, repr=False)
class FinalizationReauthorizationRequestV1(_EphemeralKnowledgeValue):
    """采用原查询或 Gold 证据前的重核输入，携带原来源依据、调用方已验证的身份快照与调用期限。

    调用方必须保留完整原材料绑定；本输入不沿用前次允许结论，也不授予读取许可。
    """

    knowledge_scope: KnowledgeScopeV1
    user_access_snapshot: CurrentUserAccessSnapshotV1
    caller_deadline: KnowledgeCallerDeadlineV1
    basis: KnowledgeFinalizationBasisV1

    def __post_init__(self) -> None:
        """拒绝替换原查询范围或用历史材料绑定替代原查询核对依据。"""
        _reauthorization_input(self.knowledge_scope, self.user_access_snapshot, self.caller_deadline)
        if (
            type(self.basis) is not KnowledgeFinalizationBasisV1
            or self.knowledge_scope != self.basis.query_plan.knowledge_scope
        ):
            raise KnowledgeContractError("knowledge_reauthorization_basis_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class HistoryReauthorizationRequestV1(_EphemeralKnowledgeValue):
    """历史元数据专用重授权输入；不能携带正文、公开引用或旧查询计划。"""

    knowledge_scope: KnowledgeScopeV1
    user_access_snapshot: CurrentUserAccessSnapshotV1
    caller_deadline: KnowledgeCallerDeadlineV1
    space_ref: str
    knowledge_version_ref: str
    access_revision_at_commit: int
    targets: tuple[KnowledgeHistoricalEvidenceBindingV1, ...] | tuple[KnowledgeHistoricalDisambiguationBindingV1, ...]

    def __post_init__(self) -> None:
        """要求单一知识种类的连续完整绑定数组，从数组导出材料全集。"""
        _reauthorization_input(self.knowledge_scope, self.user_access_snapshot, self.caller_deadline)
        require_uuidv7_v1(self.space_ref, field_name="space_ref")
        require_uuidv7_v1(self.knowledge_version_ref, field_name="knowledge_version_ref")
        _uint64(self.access_revision_at_commit, "access_revision_at_commit", minimum=1)
        validate_history_targets_v1(self.targets)

def validate_history_targets_v1(
    targets: tuple[KnowledgeHistoricalEvidenceBindingV1, ...] | tuple[KnowledgeHistoricalDisambiguationBindingV1, ...],
) -> None:
    """验证原回答完整有序绑定；持久来源依赖和本次历史授权使用同一规则。"""
    if type(targets) is not tuple or not targets:
        raise KnowledgeContractError("knowledge_history_targets_invalid")
    first = targets[0]
    if type(first) is KnowledgeHistoricalEvidenceBindingV1:
        if len(targets) > 12:
            raise KnowledgeContractError("knowledge_history_targets_invalid")
        seen: set[str] = set()
        for index, target in enumerate(targets, 1):
            if (
                type(target) is not KnowledgeHistoricalEvidenceBindingV1
                or target.citation_ordinal != index
                or target.evidence_unit_ref in seen
            ):
                raise KnowledgeContractError("knowledge_history_targets_invalid")
            seen.add(target.evidence_unit_ref)
    elif type(first) is KnowledgeHistoricalDisambiguationBindingV1:
        if not 2 <= len(targets) <= 20:
            raise KnowledgeContractError("knowledge_history_targets_invalid")
        aliases: set[str] = set()
        materials: list[str] = []
        for index, option in enumerate(targets, 1):
            if (
                type(option) is not KnowledgeHistoricalDisambiguationBindingV1
                or option.display_ordinal != index
                or option.identifier_alias_ref in aliases
            ):
                raise KnowledgeContractError("knowledge_history_targets_invalid")
            aliases.add(option.identifier_alias_ref)
            materials.append(option.material_binding.material_ref)
        if materials != sorted(set(materials)):
            raise KnowledgeContractError("knowledge_history_targets_invalid")
    else:
        raise KnowledgeContractError("knowledge_history_targets_invalid")
    by_material: dict[str, KnowledgeHistoricalMaterialBindingV1] = {}
    for target in targets:
        material = target.material_binding
        previous = by_material.setdefault(material.material_ref, material)
        if previous != material:
            raise KnowledgeContractError("knowledge_history_material_conflict")

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeMaterialAuthorizationV1(_EphemeralKnowledgeValue):
    """重新授权后才可返回的当前材料元数据；不授予后续请求读取能力。"""

    source_ref: str
    source_version_ref: str
    material_ref: str
    source_label: str
    version_label: str
    acl_policy: KnowledgeAclPolicyIdentityV1
    authorization_expiry: datetime
    citation_as_of_visibility: str
    business_effective_at: datetime | None
    business_timezone: str

    def __post_init__(self) -> None:
        """核对当前来源、策略、公开标签与授权失效上界。"""
        KnowledgeHistoricalMaterialBindingV1(
            self.source_ref, self.source_version_ref, self.material_ref, self.acl_policy
        )
        _public_label(self.source_label, maximum=80)
        _public_label(self.version_label, maximum=48)
        _utc(self.authorization_expiry)
        if self.citation_as_of_visibility not in {"hidden", "business_date"}:
            raise KnowledgeContractError("knowledge_citation_visibility_invalid")
        if self.business_effective_at is not None:
            _utc(self.business_effective_at)
        if (
            not isinstance(self.business_timezone, str)
            or re.fullmatch(r"[A-Za-z0-9_.+-]+(?:/[A-Za-z0-9_.+-]+)*", self.business_timezone) is None
            or any(part in {".", ".."} for part in self.business_timezone.split("/"))
        ):
            raise KnowledgeContractError("knowledge_business_timezone_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeReauthorizedEvidenceV1(_EphemeralKnowledgeValue):
    """当前目录回读的完整单元身份与正文身份，明确区分两种摘要。"""

    material: KnowledgeMaterialAuthorizationV1
    evidence_unit_ref: str
    unit_identity_digest: str
    content_digest: str
    byte_range: ByteRangeV1

    def __post_init__(self) -> None:
        """核验重新取得的元数据形状，不读取正文。"""
        if type(self.material) is not KnowledgeMaterialAuthorizationV1:
            raise KnowledgeContractError("knowledge_reauthorization_material_invalid")
        require_uuidv7_v1(self.evidence_unit_ref, field_name="evidence_unit_ref")
        _require_digest(self.unit_identity_digest)
        _require_digest(self.content_digest)
        if type(self.byte_range) is not ByteRangeV1:
            raise KnowledgeContractError("knowledge_reauthorization_range_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeReauthorizedDisambiguationV1(_EphemeralKnowledgeValue):
    """当前别名与材料元数据的完整关联，按原选项顺序返回。"""

    material: KnowledgeMaterialAuthorizationV1
    identifier_alias_ref: str
    display_ordinal: int
    public_option_id: str

    def __post_init__(self) -> None:
        """拒绝替换材料类型、原选项序号或别名身份。"""
        if type(self.material) is not KnowledgeMaterialAuthorizationV1:
            raise KnowledgeContractError("knowledge_reauthorization_material_invalid")
        _option_identity(self.display_ordinal, self.public_option_id)
        require_uuidv7_v1(self.identifier_alias_ref, field_name="identifier_alias_ref")

class KnowledgeReauthorizationStatus(StrEnum):
    """区分允许、本次访问被拒、全局永久不可用及授权核验失败。"""

    ALLOWED = "allowed"
    TEMPORARILY_DENIED = "temporarily_denied"
    PERMANENTLY_UNAVAILABLE = "permanently_unavailable"
    UNAVAILABLE = "unavailable"
    INTEGRITY_ERROR = "integrity_error"

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgePermanentRevocationV1(_EphemeralKnowledgeValue):
    """来自原操作已生效访问变化及真实删除义务的 T0，不等待其自身删除完成。"""

    reason: str
    revocation_operation_ref: str
    deletion_obligation_ref: str
    effective_at: datetime
    trigger_kind: str
    trigger_ref: str

    def __post_init__(self) -> None:
        """只接收已经登记的永久原因、触发对象和真实操作引用。"""
        if self.reason not in {"permanent_revocation", "space_disabled", "rights_expired"}:
            raise KnowledgeContractError("knowledge_revocation_reason_invalid")
        if self.trigger_kind not in {"space", "source_lineage", "source_version", "material"}:
            raise KnowledgeContractError("knowledge_revocation_trigger_invalid")
        for name in ("revocation_operation_ref", "deletion_obligation_ref", "trigger_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        _utc(self.effective_at)

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeReauthorizationResultV1(_EphemeralKnowledgeValue):
    """整批重授权结果；拒绝分支不返回材料信息，已知容量与局部截止原因仅附于不可用结果。"""

    status: KnowledgeReauthorizationStatus
    space_ref: str
    knowledge_version_ref: str
    current_access_revision: int | None
    observed_at: datetime
    authorization_expiry: datetime | None
    materials: tuple[KnowledgeMaterialAuthorizationV1, ...]
    evidence_bindings: tuple[KnowledgeReauthorizedEvidenceV1, ...]
    disambiguation_bindings: tuple[KnowledgeReauthorizedDisambiguationV1, ...]
    revocation: KnowledgePermanentRevocationV1 | None
    failure_reason: KnowledgeResultReason | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        """核对允许与拒绝的互斥字段、完整材料关系及有限授权期限。"""
        if type(self.status) is not KnowledgeReauthorizationStatus:
            raise KnowledgeContractError("knowledge_reauthorization_status_invalid")
        if self.failure_reason is not None and (
            self.status is not KnowledgeReauthorizationStatus.UNAVAILABLE
            or type(self.failure_reason) is not KnowledgeResultReason
            or self.failure_reason not in {
                KnowledgeResultReason.RESOURCE_SATURATED, KnowledgeResultReason.DEADLINE_EXHAUSTED,
            }
        ):
            raise KnowledgeContractError("knowledge_reauthorization_failure_reason_invalid")
        require_uuidv7_v1(self.space_ref, field_name="space_ref")
        require_uuidv7_v1(self.knowledge_version_ref, field_name="knowledge_version_ref")
        _utc(self.observed_at)
        if self.current_access_revision is not None:
            _uint64(self.current_access_revision, "current_access_revision", minimum=1)
        if any(
            type(value) is not tuple for value in (self.materials, self.evidence_bindings, self.disambiguation_bindings)
        ):
            raise KnowledgeContractError("knowledge_reauthorization_bindings_invalid")
        if self.status is not KnowledgeReauthorizationStatus.ALLOWED:
            if (
                self.materials
                or self.evidence_bindings
                or self.disambiguation_bindings
                or self.authorization_expiry is not None
            ):
                raise KnowledgeContractError("knowledge_reauthorization_denied_data")
            if self.status is KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE:
                if (
                    type(self.revocation) is not KnowledgePermanentRevocationV1
                    or self.revocation.effective_at > self.observed_at
                ):
                    raise KnowledgeContractError("knowledge_reauthorization_revocation_invalid")
            elif self.revocation is not None:
                raise KnowledgeContractError("knowledge_reauthorization_revocation_invalid")
            return
        if (
            self.current_access_revision is None
            or self.authorization_expiry is None
            or self.revocation is not None
            or not self.materials
            or bool(self.evidence_bindings) == bool(self.disambiguation_bindings)
        ):
            raise KnowledgeContractError("knowledge_reauthorization_allowed_shape_invalid")
        _utc(self.authorization_expiry)
        if self.authorization_expiry <= self.observed_at:
            raise KnowledgeContractError("knowledge_reauthorization_expired")
        materials: dict[str, KnowledgeMaterialAuthorizationV1] = {}
        for material in self.materials:
            if (
                type(material) is not KnowledgeMaterialAuthorizationV1
                or material.authorization_expiry < self.authorization_expiry
            ):
                raise KnowledgeContractError("knowledge_reauthorization_material_invalid")
            materials[material.material_ref] = material
        if tuple(materials) != tuple(sorted(materials)) or len(materials) != len(self.materials):
            raise KnowledgeContractError("knowledge_reauthorization_materials_not_canonical")
        seen: set[str] = set()
        for evidence in self.evidence_bindings:
            if type(evidence) is not KnowledgeReauthorizedEvidenceV1 or evidence.evidence_unit_ref in seen:
                raise KnowledgeContractError("knowledge_reauthorization_evidence_invalid")
            if materials.get(evidence.material.material_ref) != evidence.material:
                raise KnowledgeContractError("knowledge_reauthorization_material_mismatch")
            seen.add(evidence.evidence_unit_ref)
        for index, option in enumerate(self.disambiguation_bindings, 1):
            if type(option) is not KnowledgeReauthorizedDisambiguationV1 or option.display_ordinal != index:
                raise KnowledgeContractError("knowledge_reauthorization_option_invalid")
            if materials.get(option.material.material_ref) != option.material:
                raise KnowledgeContractError("knowledge_reauthorization_material_mismatch")

    def verify_for(
        self,
        request: FinalizationReauthorizationRequestV1
        | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
    ) -> None:
        """逐项核对原请求身份；允许结果须匹配请求材料集合与原单元。

        参数:
            request（FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1 |
                CommitRecoveryReauthorizationRequestV1）
                表示同次实际提交、历史或完整计划恢复重授权请求。
        """
        if type(request) is FinalizationReauthorizationRequestV1:
            space = request.basis.query_plan.space_ref
            version = request.basis.query_plan.knowledge_version_ref
            original_revision = request.basis.query_plan.access_revision
            material_refs = request.basis.bound_material_refs
        elif type(request) is HistoryReauthorizationRequestV1:
            space, version = request.space_ref, request.knowledge_version_ref
            original_revision = request.access_revision_at_commit
            material_refs = tuple(sorted({item.material_binding.material_ref for item in request.targets}))
        elif type(request) is CommitRecoveryReauthorizationRequestV1:
            space, version = request.space_ref, request.knowledge_version_ref
            original_revision = request.access_revision_at_commit
            material_refs = tuple(item.material_ref for item in request.authorization_bindings.materials)
        else:
            raise KnowledgeContractError("knowledge_reauthorization_request_invalid")
        if self.space_ref != space or self.knowledge_version_ref != version:
            raise KnowledgeContractError("knowledge_reauthorization_partition_mismatch")
        if self.current_access_revision is not None and self.current_access_revision < original_revision:
            raise KnowledgeContractError("knowledge_reauthorization_revision_rollback")
        if self.status is not KnowledgeReauthorizationStatus.ALLOWED:
            return
        if (
            tuple(item.material_ref for item in self.materials) != material_refs
            or self.authorization_expiry is None
            or self.authorization_expiry
            > min(request.caller_deadline.expires_at, request.user_access_snapshot.expires_at)
        ):
            raise KnowledgeContractError("knowledge_reauthorization_scope_mismatch")
        request.user_access_snapshot.verify_at(self.observed_at)
        if type(request) is CommitRecoveryReauthorizationRequestV1:
            recovery_content = tuple(
                KnowledgeCommitContentBindingV1(
                    item.material.material_ref,
                    item.evidence_unit_ref,
                    item.unit_identity_digest,
                    item.content_digest,
                    item.byte_range,
                )
                for item in self.evidence_bindings
            )
            recovery_options = tuple(
                KnowledgeDisambiguationBindingV1(
                    item.display_ordinal,
                    item.public_option_id,
                    item.material.source_ref,
                    item.material.source_version_ref,
                    item.material.material_ref,
                    item.identifier_alias_ref,
                )
                for item in self.disambiguation_bindings
            )
            actual_identities = tuple(
                (item.source_ref, item.source_version_ref, item.material_ref) for item in self.materials
            )
            original_identities = tuple(
                (item.source_ref, item.source_version_ref, item.material_ref)
                for item in request.authorization_bindings.materials
            )
            if (
                actual_identities != original_identities
                or recovery_content != request.authorization_bindings.content_bindings
                or recovery_options != request.authorization_bindings.disambiguation_bindings
            ):
                raise KnowledgeContractError("knowledge_reauthorization_binding_mismatch")
            return
        if type(request) is FinalizationReauthorizationRequestV1:
            actual_content = tuple(
                KnowledgeContentBindingV1(
                    item.material.material_ref, item.evidence_unit_ref, item.content_digest, item.byte_range
                )
                for item in self.evidence_bindings
            )
            actual_options = tuple(
                KnowledgeDisambiguationBindingV1(
                    item.display_ordinal,
                    item.public_option_id,
                    item.material.source_ref,
                    item.material.source_version_ref,
                    item.material.material_ref,
                    item.identifier_alias_ref,
                )
                for item in self.disambiguation_bindings
            )
            if (
                actual_content != request.basis.content_bindings
                or actual_options != request.basis.disambiguation_bindings
            ):
                raise KnowledgeContractError("knowledge_reauthorization_binding_mismatch")
            return
        assert isinstance(request, HistoryReauthorizationRequestV1)
        bindings: tuple[KnowledgeReauthorizedEvidenceV1 | KnowledgeReauthorizedDisambiguationV1, ...]
        bindings = self.evidence_bindings if self.evidence_bindings else self.disambiguation_bindings
        history_targets: tuple[KnowledgeHistoricalEvidenceBindingV1 | KnowledgeHistoricalDisambiguationBindingV1, ...]
        history_targets = request.targets
        if len(bindings) != len(request.targets):
            raise KnowledgeContractError("knowledge_reauthorization_binding_mismatch")
        for index in range(len(history_targets)):
            target = history_targets[index]
            actual = bindings[index]
            original = target.material_binding
            if (actual.material.source_ref, actual.material.source_version_ref, actual.material.material_ref) != (
                original.source_ref,
                original.source_version_ref,
                original.material_ref,
            ):
                raise KnowledgeContractError("knowledge_reauthorization_binding_mismatch")
            if isinstance(target, KnowledgeHistoricalEvidenceBindingV1):
                if not isinstance(actual, KnowledgeReauthorizedEvidenceV1) or (
                    target.evidence_unit_ref,
                    target.evidence_unit_digest,
                ) != (actual.evidence_unit_ref, actual.unit_identity_digest):
                    raise KnowledgeContractError("knowledge_reauthorization_binding_mismatch")
            elif not isinstance(actual, KnowledgeReauthorizedDisambiguationV1) or (
                target.identifier_alias_ref,
                target.display_ordinal,
                target.public_option_id,
            ) != (actual.identifier_alias_ref, actual.display_ordinal, actual.public_option_id):
                raise KnowledgeContractError("knowledge_reauthorization_binding_mismatch")

def _reauthorization_input(
    scope: KnowledgeScopeV1, snapshot: CurrentUserAccessSnapshotV1, deadline: KnowledgeCallerDeadlineV1
) -> None:
    """两个明确用途共用形状核验，不能因此把最终提交和历史目标互换。"""
    if (
        type(scope) is not KnowledgeScopeV1
        or type(snapshot) is not CurrentUserAccessSnapshotV1
        or type(deadline) is not KnowledgeCallerDeadlineV1
    ):
        raise KnowledgeContractError("knowledge_reauthorization_request_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeCommitContentBindingV1:
    """原完整内容绑定增加实际单元身份摘要，不能用正文摘要代替单元身份。"""

    material_ref: str
    evidence_unit_ref: str
    unit_identity_digest: str
    content_digest: str
    byte_range: ByteRangeV1

    def __post_init__(self) -> None:
        """共用内容身份检查，并独立校验完整单元 SHA-256。"""
        KnowledgeContentBindingV1(self.material_ref, self.evidence_unit_ref, self.content_digest, self.byte_range)
        if (
            not isinstance(self.unit_identity_digest, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", self.unit_identity_digest) is None
        ):
            raise KnowledgeContractError("knowledge_commit_unit_digest_invalid")

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeCommitAuthorizationBindingsV1:
    """原查询整批材料和内容或消歧绑定，独立于最终选中的公开引用子集。"""

    materials: tuple[KnowledgeHistoricalMaterialBindingV1, ...]
    content_bindings: tuple[KnowledgeCommitContentBindingV1, ...]
    disambiguation_bindings: tuple[KnowledgeDisambiguationBindingV1, ...]

    def __post_init__(self) -> None:
        """保持全材料排序去重、全部原内容顺序和完整选项对应，不自动修补。"""
        if (
            type(self.materials) is not tuple
            or not 1 <= len(self.materials) <= 20
            or type(self.content_bindings) is not tuple
            or type(self.disambiguation_bindings) is not tuple
            or bool(self.content_bindings) == bool(self.disambiguation_bindings)
            or len(self.content_bindings) > 20
        ):
            raise KnowledgeContractError("knowledge_commit_authorization_shape_invalid")
        materials: dict[str, KnowledgeHistoricalMaterialBindingV1] = {}
        for item in self.materials:
            if type(item) is not KnowledgeHistoricalMaterialBindingV1 or item.material_ref in materials:
                raise KnowledgeContractError("knowledge_commit_materials_invalid")
            materials[item.material_ref] = item
        if tuple(materials) != tuple(sorted(materials)):
            raise KnowledgeContractError("knowledge_commit_materials_not_canonical")
        seen: set[str] = set()
        for content in self.content_bindings:
            if (
                type(content) is not KnowledgeCommitContentBindingV1
                or content.material_ref not in materials
                or content.evidence_unit_ref in seen
            ):
                raise KnowledgeContractError("knowledge_commit_content_invalid")
            seen.add(content.evidence_unit_ref)
        if self.disambiguation_bindings:
            if not 2 <= len(self.disambiguation_bindings) <= 20:
                raise KnowledgeContractError("knowledge_commit_options_invalid")
            option_materials: list[str] = []
            aliases: set[str] = set()
            for ordinal, option in enumerate(self.disambiguation_bindings, 1):
                if type(option) is not KnowledgeDisambiguationBindingV1:
                    raise KnowledgeContractError("knowledge_commit_options_invalid")
                material = materials.get(option.material_ref)
                if (
                    material is None
                    or option.display_ordinal != ordinal
                    or (option.source_ref, option.source_version_ref)
                    != (material.source_ref, material.source_version_ref)
                    or option.identifier_alias_ref in aliases
                ):
                    raise KnowledgeContractError("knowledge_commit_options_invalid")
                option_materials.append(option.material_ref)
                aliases.add(option.identifier_alias_ref)
            if option_materials != sorted(set(option_materials)):
                raise KnowledgeContractError("knowledge_commit_options_not_canonical")

    def to_object(self) -> dict[str, object]:
        """投影唯一计划字段中的固定结构；所有 uint64 使用十进制文本。

        返回:
            dict[str, object]: 固定三数组规范投影，不含正文、授权快照、公开标签或查询计划。
        """
        return {
            "materials": [
                {
                    "source_ref": item.source_ref,
                    "source_version_ref": item.source_version_ref,
                    "material_ref": item.material_ref,
                    "acl_policy": {
                        "acl_policy_ref": item.acl_policy.acl_policy_ref,
                        "acl_policy_version": str(item.acl_policy.acl_policy_version),
                        "acl_policy_digest": item.acl_policy.acl_policy_digest,
                    },
                }
                for item in self.materials
            ],
            "content_bindings": [
                {
                    "material_ref": item.material_ref,
                    "evidence_unit_ref": item.evidence_unit_ref,
                    "unit_identity_digest": item.unit_identity_digest,
                    "content_digest": item.content_digest,
                    "byte_range": {
                        "start_byte": str(item.byte_range.start_byte),
                        "end_byte_exclusive": str(item.byte_range.end_byte_exclusive),
                    },
                }
                for item in self.content_bindings
            ],
            "disambiguation_bindings": [
                {
                    "display_ordinal": item.display_ordinal,
                    "public_option_id": item.public_option_id,
                    "source_ref": item.source_ref,
                    "source_version_ref": item.source_version_ref,
                    "material_ref": item.material_ref,
                    "identifier_alias_ref": item.identifier_alias_ref,
                }
                for item in self.disambiguation_bindings
            ],
        }

    @classmethod
    def from_object(cls, value: object) -> KnowledgeCommitAuthorizationBindingsV1:
        """严格恢复计划中的完整身份，不从引用子集推断遗漏材料或接受额外字段。

        参数:
            value（object）表示已经解码的 authorization_bindings 字段。

        返回:
            KnowledgeCommitAuthorizationBindingsV1: 不含正文的完整不可变恢复元数据。
        """
        outer = _fields(value, ("materials", "content_bindings", "disambiguation_bindings"))
        materials: list[KnowledgeHistoricalMaterialBindingV1] = []
        for item in _array(outer["materials"]):
            row = _fields(item, ("source_ref", "source_version_ref", "material_ref", "acl_policy"))
            policy = _fields(row["acl_policy"], ("acl_policy_ref", "acl_policy_version", "acl_policy_digest"))
            materials.append(
                KnowledgeHistoricalMaterialBindingV1(
                    _text(row["source_ref"]),
                    _text(row["source_version_ref"]),
                    _text(row["material_ref"]),
                    KnowledgeAclPolicyIdentityV1(
                        _text(policy["acl_policy_ref"]),
                        _uint(policy["acl_policy_version"]),
                        _text(policy["acl_policy_digest"]),
                    ),
                )
            )
        content: list[KnowledgeCommitContentBindingV1] = []
        for item in _array(outer["content_bindings"]):
            row = _fields(
                item, ("material_ref", "evidence_unit_ref", "unit_identity_digest", "content_digest", "byte_range")
            )
            byte_range = _fields(row["byte_range"], ("start_byte", "end_byte_exclusive"))
            content.append(
                KnowledgeCommitContentBindingV1(
                    _text(row["material_ref"]),
                    _text(row["evidence_unit_ref"]),
                    _text(row["unit_identity_digest"]),
                    _text(row["content_digest"]),
                    ByteRangeV1(_uint(byte_range["start_byte"]), _uint(byte_range["end_byte_exclusive"])),
                )
            )
        options: list[KnowledgeDisambiguationBindingV1] = []
        for item in _array(outer["disambiguation_bindings"]):
            row = _fields(
                item,
                (
                    "display_ordinal",
                    "public_option_id",
                    "source_ref",
                    "source_version_ref",
                    "material_ref",
                    "identifier_alias_ref",
                ),
            )
            ordinal = row["display_ordinal"]
            if type(ordinal) is not int:
                raise KnowledgeContractError("knowledge_commit_option_ordinal_invalid")
            options.append(
                KnowledgeDisambiguationBindingV1(
                    ordinal,
                    _text(row["public_option_id"]),
                    _text(row["source_ref"]),
                    _text(row["source_version_ref"]),
                    _text(row["material_ref"]),
                    _text(row["identifier_alias_ref"]),
                )
            )
        return cls(tuple(materials), tuple(content), tuple(options))

@dataclass(frozen=True, slots=True, repr=False)
class CommitRecoveryReauthorizationRequestV1:
    """重启只重授权原完整元数据；本次读取截止不能延长原计划的写入截止。"""

    knowledge_scope: KnowledgeScopeV1
    user_access_snapshot: CurrentUserAccessSnapshotV1
    caller_deadline: KnowledgeCallerDeadlineV1
    space_ref: str
    knowledge_version_ref: str
    access_revision_at_commit: int
    commit_by: datetime
    authorization_bindings: KnowledgeCommitAuthorizationBindingsV1

    def __post_init__(self) -> None:
        """拒绝残缺范围、可变恢复集合及无时区截止，不把快照当作允许结论。"""
        if (
            type(self.knowledge_scope) is not KnowledgeScopeV1
            or type(self.user_access_snapshot) is not CurrentUserAccessSnapshotV1
            or type(self.caller_deadline) is not KnowledgeCallerDeadlineV1
            or type(self.authorization_bindings) is not KnowledgeCommitAuthorizationBindingsV1
            or type(self.access_revision_at_commit) is not int
            or not 1 <= self.access_revision_at_commit < (1 << 64)
            or not isinstance(self.commit_by, datetime)
            or self.commit_by.utcoffset() != timedelta(0)
        ):
            raise KnowledgeContractError("knowledge_commit_recovery_request_invalid")
        require_uuidv7_v1(self.space_ref, field_name="space_ref")
        require_uuidv7_v1(self.knowledge_version_ref, field_name="knowledge_version_ref")

    def __reduce_ex__(self, protocol: SupportsIndex) -> NoReturn:
        """当前认证快照仅限当前调用栈，禁止通过 pickle 持久化整个请求。

        参数:
            protocol（SupportsIndex）表示pickle 请求的协议编号；所有编号均明确拒绝序列化当前认证请求。

        返回:
            NoReturn: 本方法始终抛出 TypeError，当前认证快照不得持久化。
        """
        raise TypeError("knowledge_ephemeral_value_not_serializable")

def _fields(value: object, names: tuple[str, ...]) -> Mapping[str, object]:
    """只接受字段集合与规定名称完全一致的 JSON 对象。"""
    if not isinstance(value, dict) or set(value) != set(names):
        raise KnowledgeContractError("knowledge_commit_authorization_fields_invalid")
    return value

def _array(value: object) -> list[object]:
    """仅接受 JSON 数组，内部构造后冻结为 tuple。"""
    if type(value) is not list:
        raise KnowledgeContractError("knowledge_commit_authorization_array_invalid")
    return value

def _text(value: object) -> str:
    """类型先收窄，再由各身份真源检查实际语义。"""
    if not isinstance(value, str):
        raise KnowledgeContractError("knowledge_commit_authorization_text_invalid")
    return value

def _uint(value: object) -> int:
    """完整 uint64 使用唯一十进制文本，不接受 JSON 数值、前导零或符号。"""
    if not isinstance(value, str) or re.fullmatch(r"0|[1-9][0-9]{0,19}", value) is None:
        raise KnowledgeContractError("knowledge_commit_authorization_integer_invalid")
    result = int(value)
    if result >= (1 << 64):
        raise KnowledgeContractError("knowledge_commit_authorization_integer_invalid")
    return result
