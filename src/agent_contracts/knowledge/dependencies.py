"""历史知识依赖身份；不保存正文、凭据或已允许结论。"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.reauthorization import (
    HistoryReauthorizationRequestV1,
    KnowledgeAclPolicyIdentityV1,
    KnowledgeHistoricalDisambiguationBindingV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
    validate_history_targets_v1,
)

HistoryTargets = (
    tuple[KnowledgeHistoricalEvidenceBindingV1, ...]
    | tuple[KnowledgeHistoricalDisambiguationBindingV1, ...]
)


@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeDependencyGroupV1:
    """一次原回答的完整证据组；保留原序号及版本，不将依赖伪装为新回答的可见引用。"""

    knowledge_scope: KnowledgeScopeV1
    space_ref: str
    knowledge_version_ref: str
    access_revision: int
    targets: HistoryTargets

    def __post_init__(self) -> None:
        """核对单组完整性，跨版本依赖以独立组保留。"""
        if type(self.knowledge_scope) is not KnowledgeScopeV1:
            raise KnowledgeContractError("knowledge_dependency_scope_invalid")
        for name in ("space_ref", "knowledge_version_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        if type(self.access_revision) is not int or not 1 <= self.access_revision < (1 << 63):
            raise KnowledgeContractError("knowledge_dependency_revision_invalid")
        validate_history_targets_v1(self.targets)

    def request(self, snapshot: CurrentUserAccessSnapshotV1,
                deadline: KnowledgeCallerDeadlineV1) -> HistoryReauthorizationRequestV1:
        """使用本次账户快照与原调用截止，生成真实历史绑定重授权请求。"""
        return HistoryReauthorizationRequestV1(
            self.knowledge_scope, snapshot, deadline, self.space_ref, self.knowledge_version_ref,
            self.access_revision, self.targets,
        )

    def to_object(self) -> dict[str, Any]:
        """返回持久化所需的来源身份；没有标签、资料片段或授权结果。"""
        rows = []
        for target in self.targets:
            material = target.material_binding
            policy = material.acl_policy
            row = {
                "source_ref": material.source_ref, "source_version_ref": material.source_version_ref,
                "material_ref": material.material_ref, "acl_policy_ref": policy.acl_policy_ref,
                "acl_policy_version": policy.acl_policy_version, "acl_policy_digest": policy.acl_policy_digest,
            }
            if isinstance(target, KnowledgeHistoricalEvidenceBindingV1):
                row.update(kind="evidence", ordinal=target.citation_ordinal, target_ref=target.evidence_unit_ref,
                           target_digest=target.evidence_unit_digest)
            else:
                row.update(kind="identifier", ordinal=target.display_ordinal,
                           target_ref=target.identifier_alias_ref, target_digest=None)
            rows.append(row)
        import json

        return {
            "knowledge_scope": json.loads(self.knowledge_scope.canonical_bytes()), "space_ref": self.space_ref,
            "knowledge_version_ref": self.knowledge_version_ref, "access_revision": str(self.access_revision),
            "targets": rows,
        }

    @classmethod
    def from_object(cls, value: Any) -> KnowledgeDependencyGroupV1:
        """严格读取已保存的规范身份，未知字段和不连续绑定均拒绝。"""
        if not isinstance(value, dict) or set(value) != {
            "knowledge_scope", "space_ref", "knowledge_version_ref", "access_revision", "targets",
        } or not isinstance(value["targets"], list):
            raise KnowledgeContractError("knowledge_dependency_fields_invalid")
        targets: list[Any] = []
        for row in value["targets"]:
            if not isinstance(row, dict) or set(row) != {
                "source_ref", "source_version_ref", "material_ref", "acl_policy_ref", "acl_policy_version",
                "acl_policy_digest", "kind", "ordinal", "target_ref", "target_digest",
            }:
                raise KnowledgeContractError("knowledge_dependency_target_invalid")
            if type(row["ordinal"]) is not int:
                raise KnowledgeContractError("knowledge_dependency_target_invalid")
            material = KnowledgeHistoricalMaterialBindingV1(
                row["source_ref"], row["source_version_ref"], row["material_ref"],
                KnowledgeAclPolicyIdentityV1(
                    row["acl_policy_ref"], row["acl_policy_version"], row["acl_policy_digest"],
                ),
            )
            if row["kind"] == "evidence":
                targets.append(KnowledgeHistoricalEvidenceBindingV1(
                    material, row["ordinal"], f"CIT-{row['ordinal']:02}", row["target_ref"], row["target_digest"],
                ))
            elif row["kind"] == "identifier" and row["target_digest"] is None:
                targets.append(KnowledgeHistoricalDisambiguationBindingV1(
                    material, row["ordinal"], f"choice-{row['ordinal']}", row["target_ref"],
                ))
            else:
                raise KnowledgeContractError("knowledge_dependency_target_invalid")
        try:
            revision = int(value["access_revision"])
            if str(revision) != value["access_revision"]:
                raise ValueError
        except (ValueError, TypeError):
            raise KnowledgeContractError("knowledge_dependency_revision_invalid") from None
        result = cls(KnowledgeScopeV1.from_canonical_bytes(canonical_json_bytes_v1(value["knowledge_scope"])),
                     value["space_ref"], value["knowledge_version_ref"], revision, tuple(targets))
        if result.to_object() != value:
            raise KnowledgeContractError("knowledge_dependency_encoding_invalid")
        return result

    @property
    def identity(self) -> str:
        """同一来源组沿多轮传播时去重，不沿父回答形成递归查找或删除链。"""
        return "sha256:" + sha256(canonical_json_bytes_v1(self.to_object())).hexdigest()
