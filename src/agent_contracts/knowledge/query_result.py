"""知识检索结果状态、证据结果与固定 envelope 合同。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

from agent_contracts.knowledge._validation import _digest, _require_digest, _schema_one, _uint64
from agent_contracts.knowledge.context import _EphemeralKnowledgeValue
from agent_contracts.knowledge.evidence import (
    AuthorizedDisambiguationOptionV1,
    EvidenceBundle,
    GroundedGenerationInputV1,
    KnowledgeFinalizationBasisV1,
    KnowledgeSourceConflictV1,
    _bundle_object,
    _generation_object,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest, KnowledgeQueryRoute


class KnowledgeResultStatus(StrEnum):
    """查询端口唯一六值状态，模型或提交失败不改写为查询状态。"""

    SUFFICIENT = "sufficient"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    DISAMBIGUATION_REQUIRED = "disambiguation_required"
    CONFLICTING_EVIDENCE = "conflicting_evidence"
    POLICY_BLOCKED = "policy_blocked"
    UNAVAILABLE = "unavailable"

class KnowledgeResultReason(StrEnum):
    """冻结查询原因，不接受组件异常或自由诊断文本。"""

    ACCEPTABLE_EVIDENCE_BUNDLE = "acceptable_evidence_bundle"
    EXACT_IDENTIFIER_NOT_FOUND = "exact_identifier_not_found"
    RETRIEVAL_BUDGET_EXHAUSTED = "retrieval_budget_exhausted"
    REQUIRED_RELATIONS_LIMIT_EXCEEDED = "required_relations_limit_exceeded"
    PACKING_BUDGET_EXHAUSTED = "packing_budget_exhausted"
    NO_ACCEPTABLE_EVIDENCE_BUNDLE = "no_acceptable_evidence_bundle"
    AUTHORIZED_IDENTIFIER_AMBIGUOUS = "authorized_identifier_ambiguous"
    SOURCE_CONFLICT_UNRESOLVED = "source_conflict_unresolved"
    FRESHNESS_POLICY_BLOCKED = "freshness_policy_blocked"
    USE_CONTEXT_POLICY_BLOCKED = "use_context_policy_blocked"
    QUERY_TOO_LONG = "query_too_long"
    SPACE_UNCONFIGURED = "space_unconfigured"
    SPACE_MAPPING_NOT_UNIQUE = "space_mapping_not_unique"
    ACCESS_STATE_UNAVAILABLE = "access_state_unavailable"
    SNAPSHOT_UNAVAILABLE = "snapshot_unavailable"
    ACTIVE_VERSION_MISSING = "active_version_missing"
    RETRIEVAL_UNAVAILABLE = "retrieval_unavailable"
    RESOURCE_SATURATED = "resource_saturated"
    DEADLINE_EXHAUSTED = "deadline_exhausted"
    KNOWLEDGE_VERSION_CHANGED = "knowledge_version_changed"
    INTEGRITY_FAILED = "integrity_failed"

_REASON_STATUS = MappingProxyType(
    {
        KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE: KnowledgeResultStatus.SUFFICIENT,
        **{
            reason: KnowledgeResultStatus.INSUFFICIENT_EVIDENCE
            for reason in (
                KnowledgeResultReason.EXACT_IDENTIFIER_NOT_FOUND,
                KnowledgeResultReason.RETRIEVAL_BUDGET_EXHAUSTED,
                KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED,
                KnowledgeResultReason.PACKING_BUDGET_EXHAUSTED,
                KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE,
            )
        },
        KnowledgeResultReason.AUTHORIZED_IDENTIFIER_AMBIGUOUS: KnowledgeResultStatus.DISAMBIGUATION_REQUIRED,
        KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED: KnowledgeResultStatus.CONFLICTING_EVIDENCE,
        **{
            reason: KnowledgeResultStatus.POLICY_BLOCKED
            for reason in (
                KnowledgeResultReason.FRESHNESS_POLICY_BLOCKED,
                KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED,
                KnowledgeResultReason.QUERY_TOO_LONG,
            )
        },
        **{
            reason: KnowledgeResultStatus.UNAVAILABLE
            for reason in (
                KnowledgeResultReason.SPACE_UNCONFIGURED,
                KnowledgeResultReason.SPACE_MAPPING_NOT_UNIQUE,
                KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE,
                KnowledgeResultReason.SNAPSHOT_UNAVAILABLE,
                KnowledgeResultReason.ACTIVE_VERSION_MISSING,
                KnowledgeResultReason.RESOURCE_SATURATED,
                KnowledgeResultReason.RETRIEVAL_UNAVAILABLE,
                KnowledgeResultReason.DEADLINE_EXHAUSTED,
                KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED,
                KnowledgeResultReason.INTEGRITY_FAILED,
            )
        },
    }
)

_RELATIONS_REQUIRED = frozenset(
    {
        KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE,
        KnowledgeResultReason.EXACT_IDENTIFIER_NOT_FOUND,
        KnowledgeResultReason.RETRIEVAL_BUDGET_EXHAUSTED,
        KnowledgeResultReason.PACKING_BUDGET_EXHAUSTED,
        KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE,
        KnowledgeResultReason.AUTHORIZED_IDENTIFIER_AMBIGUOUS,
        KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED,
    }
)

def knowledge_result_status_for_reason_v1(reason: KnowledgeResultReason) -> KnowledgeResultStatus:
    """按查询结果唯一映射取得状态，供冻结样本核验复用。

    参数:
        reason（KnowledgeResultReason）表示已解析的固定查询原因。

    返回:
        KnowledgeResultStatus: 原结果类型使用的唯一六值状态，不执行查询或授权。
    """
    if type(reason) is not KnowledgeResultReason:
        raise KnowledgeContractError("knowledge_result_reason_invalid")
    return _REASON_STATUS[reason]

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeMissingActiveVersionV1:
    """目录在已解析空间与访问修订下确认没有活动版本；不表示身份或资料读取获准。"""

    space_ref: str
    access_revision: int

    def __post_init__(self) -> None:
        """保留原空间和完整访问修订，拒绝占位引用及布尔修订。"""
        require_uuidv7_v1(self.space_ref, field_name="space_ref")
        _uint64(self.access_revision, "access_revision", minimum=1)


@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeQueryResult:
    """一次查询的证据、授权选项和原因；应用按状态决定后续编排。"""

    request_ref: str
    query_plan_digest: str | None
    reason: KnowledgeResultReason
    authorized_disambiguation_options: tuple[AuthorizedDisambiguationOptionV1, ...]
    required_relations_digest: str | None
    evidence_bundle: EvidenceBundle | None
    generation_input: GroundedGenerationInputV1 | None
    source_conflict_groups: tuple[KnowledgeSourceConflictV1, ...] = field(default=(), kw_only=True)
    conflict_evidence_complete: bool = field(default=False, kw_only=True)
    missing_active_version: KnowledgeMissingActiveVersionV1 | None = field(default=None, kw_only=True)
    schema_version: int = 1
    status: KnowledgeResultStatus = field(init=False)
    result_digest: str = field(init=False)

    def __post_init__(self) -> None:
        """核对原因、授权选项及证据与重核依据的完整关联，拒绝占位计划摘要。"""
        _schema_one(self.schema_version)
        require_uuidv7_v1(self.request_ref, field_name="request_ref")
        if type(self.reason) is not KnowledgeResultReason:
            raise KnowledgeContractError("knowledge_result_invalid")
        missing = self.missing_active_version
        if ((self.reason is KnowledgeResultReason.ACTIVE_VERSION_MISSING) != (missing is not None)
                or missing is not None and type(missing) is not KnowledgeMissingActiveVersionV1):
            raise KnowledgeContractError("knowledge_result_missing_version_invalid")
        options = self.authorized_disambiguation_options
        if type(options) is not tuple:
            raise KnowledgeContractError("knowledge_result_options_invalid")
        if self.reason is KnowledgeResultReason.AUTHORIZED_IDENTIFIER_AMBIGUOUS:
            if not 2 <= len(options) <= 20:
                raise KnowledgeContractError("knowledge_result_options_invalid")
            for ordinal, option in enumerate(options, 1):
                if type(option) is not AuthorizedDisambiguationOptionV1 or option.display_ordinal != ordinal:
                    raise KnowledgeContractError("knowledge_result_option_order_invalid")
        elif options:
            raise KnowledgeContractError("knowledge_result_options_unexpected")
        if type(self.source_conflict_groups) is not tuple or type(self.conflict_evidence_complete) is not bool:
            raise KnowledgeContractError("knowledge_result_conflict_invalid")
        if self.reason is KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED:
            if (
                not self.source_conflict_groups
                or any(type(item) is not KnowledgeSourceConflictV1 for item in self.source_conflict_groups)
                or tuple(sorted(item.conflict_group_ref for item in self.source_conflict_groups))
                != tuple(item.conflict_group_ref for item in self.source_conflict_groups)
                or len({item.conflict_group_ref for item in self.source_conflict_groups})
                != len(self.source_conflict_groups)
                or self.conflict_evidence_complete != (self.evidence_bundle is not None)
            ):
                raise KnowledgeContractError("knowledge_result_conflict_invalid")
        elif self.source_conflict_groups or self.conflict_evidence_complete:
            raise KnowledgeContractError("knowledge_result_conflict_unexpected")
        for digest in (self.query_plan_digest, self.required_relations_digest):
            if digest is not None:
                _require_digest(digest)
        if (self.required_relations_digest is not None) != (self.reason in _RELATIONS_REQUIRED):
            raise KnowledgeContractError("knowledge_result_relations_mismatch")
        if self.required_relations_digest is not None and self.query_plan_digest is None:
            raise KnowledgeContractError("knowledge_result_plan_missing")
        evidence_result = self.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE or (
            self.reason is KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED and self.evidence_bundle is not None
        )
        if evidence_result:
            if (
                type(self.evidence_bundle) is not EvidenceBundle
                or type(self.generation_input) is not GroundedGenerationInputV1
                or self.generation_input.evidence_bundle is not self.evidence_bundle
                or self.evidence_bundle.query_plan_digest != self.query_plan_digest
            ):
                raise KnowledgeContractError("knowledge_result_evidence_mismatch")
        elif self.evidence_bundle is not None or self.generation_input is not None:
            raise KnowledgeContractError("knowledge_result_evidence_unexpected")
        object.__setattr__(self, "status", knowledge_result_status_for_reason_v1(self.reason))
        object.__setattr__(self, "result_digest", _digest(_result_object(self)))

@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeQueryEnvelopeV1(_EphemeralKnowledgeValue):
    """进程内查询结果及其材料、内容重核依据，不提供公开或持久化传输形式。"""

    result: KnowledgeQueryResult
    finalization_basis: KnowledgeFinalizationBasisV1 | None

    def __post_init__(self) -> None:
        """保证只有证据或消歧结果携带重核依据，计划、正文及公开选项均逐项对应。"""
        if type(self.result) is not KnowledgeQueryResult:
            raise KnowledgeContractError("knowledge_envelope_result_invalid")
        reason = self.result.reason
        conflict_result = reason is KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED
        evidence_result = (
            reason
            in {
                KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE,
                KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED,
            }
            and self.result.evidence_bundle is not None
        )
        basis = self.finalization_basis
        required = evidence_result or conflict_result or reason is KnowledgeResultReason.AUTHORIZED_IDENTIFIER_AMBIGUOUS
        if (basis is not None) != required:
            raise KnowledgeContractError("knowledge_envelope_basis_mismatch")
        if basis is None:
            return
        if (
            type(basis) is not KnowledgeFinalizationBasisV1
            or basis.query_plan.query_plan_digest != self.result.query_plan_digest
        ):
            raise KnowledgeContractError("knowledge_envelope_plan_mismatch")
        if evidence_result:
            generation = self.result.generation_input
            if (
                generation is None
                or generation.query_text != basis.query_plan.query_text
                or basis.disambiguation_bindings
            ):
                raise KnowledgeContractError("knowledge_envelope_generation_mismatch")
            bindings = {item.evidence_unit_ref: item for item in basis.content_bindings}
            for evidence in generation.evidence_bundle.evidence:
                ranking = evidence.ranking
                if basis.query_plan.route is KnowledgeQueryRoute.DOCUMENT_SCOPE:
                    if ranking is not None:
                        raise KnowledgeContractError("knowledge_envelope_document_ranking_invalid")
                elif ranking is None or (ranking.exact_rank is not None) != (
                    basis.query_plan.route is KnowledgeQueryRoute.EXACT_IDENTIFIER
                ):
                    raise KnowledgeContractError("knowledge_envelope_ranking_route_mismatch")
                binding = bindings.get(evidence.evidence_unit_ref)
                if (
                    binding is None
                    or (binding.material_ref, binding.content_digest)
                    != (
                        evidence.material_ref,
                        evidence.content_digest,
                    )
                    or binding.byte_range.end_byte_exclusive - binding.byte_range.start_byte
                    != len(evidence.content.encode("utf-8"))
                ):
                    raise KnowledgeContractError("knowledge_envelope_content_mismatch")
            if conflict_result:
                packed_versions = {item.source_version_ref for item in generation.evidence_bundle.evidence}
                packed_candidates = {
                    (item.material_ref, item.evidence_unit_ref) for item in generation.evidence_bundle.evidence
                }
                if any(
                    candidate.source_version_ref not in packed_versions
                    or (candidate.material_ref, candidate.evidence_unit_ref) not in packed_candidates
                    for group in self.result.source_conflict_groups
                    for candidate in group.candidates
                ):
                    raise KnowledgeContractError("knowledge_envelope_conflict_coverage_mismatch")
        elif conflict_result:
            if basis.disambiguation_bindings:
                raise KnowledgeContractError("knowledge_envelope_conflict_basis_invalid")
        else:
            options = self.result.authorized_disambiguation_options
            if (
                basis.content_bindings
                or len(options) != len(basis.disambiguation_bindings)
                or any(
                    (public.display_ordinal, public.public_option_id)
                    != (binding.display_ordinal, binding.public_option_id)
                    for public, binding in zip(options, basis.disambiguation_bindings, strict=True)
                )
            ):
                raise KnowledgeContractError("knowledge_envelope_disambiguation_mismatch")
        if conflict_result:
            conflict_bindings = {(item.material_ref, item.evidence_unit_ref) for item in basis.content_bindings}
            if any(
                (candidate.material_ref, candidate.evidence_unit_ref) not in conflict_bindings
                or candidate.material_ref not in basis.checked_material_refs
                for group in self.result.source_conflict_groups
                for candidate in group.candidates
            ):
                raise KnowledgeContractError("knowledge_envelope_conflict_candidate_mismatch")

    def verify_request(self, request: KnowledgeQueryRequest) -> None:
        """接收方用保留的同次请求核对查询返回对象的请求引用及原计划，不接受其他请求复用。

        参数:
            request（KnowledgeQueryRequest）表示产生本结果的原查询请求对象。
        """
        if self.result.request_ref != request.request_ref:
            raise KnowledgeContractError("knowledge_envelope_request_mismatch")
        missing = self.result.missing_active_version
        if (missing is not None and request.expected_space_ref is not None
                and missing.space_ref != request.expected_space_ref):
            raise KnowledgeContractError("knowledge_envelope_space_mismatch")
        if self.finalization_basis is not None:
            self.finalization_basis.query_plan.verify_request(request)

def _result_object(result: KnowledgeQueryResult) -> dict[str, object]:
    """结果摘要覆盖完整显式空值，不包含本进程的 finalization_basis。"""
    return {
        "schema_version": result.schema_version,
        "request_ref": result.request_ref,
        "query_plan_digest": result.query_plan_digest,
        "status": result.status.value,
        "reason": result.reason.value,
        "missing_active_version": None if result.missing_active_version is None else {
            "space_ref": result.missing_active_version.space_ref,
            "access_revision": str(result.missing_active_version.access_revision),
        },
        "authorized_disambiguation_options": tuple(
            {
                "display_ordinal": option.display_ordinal,
                "public_option_id": option.public_option_id,
                "display_label": option.display_label,
                "qualifier_label": option.qualifier_label,
                "resubmission_text": option.resubmission_text,
            }
            for option in result.authorized_disambiguation_options
        ),
        "source_conflict_groups": tuple(
            {
                "conflict_group_ref": group.conflict_group_ref,
                "candidates": tuple(
                    {
                        "source_ref": candidate.source_ref,
                        "source_version_ref": candidate.source_version_ref,
                        "material_ref": candidate.material_ref,
                        "evidence_unit_ref": candidate.evidence_unit_ref,
                        "source_label": candidate.source_label,
                        "version_label": candidate.version_label,
                        "locator": candidate.locator.to_object(),
                    }
                    for candidate in group.candidates
                ),
            }
            for group in result.source_conflict_groups
        ),
        "conflict_evidence_complete": result.conflict_evidence_complete,
        "required_relations_digest": result.required_relations_digest,
        "evidence_bundle": None
        if result.evidence_bundle is None
        else _bundle_object(result.evidence_bundle, include_digest=True),
        "generation_input": None if result.generation_input is None else _generation_object(result.generation_input),
    }
