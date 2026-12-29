"""提交前重验已绑定材料；同版恢复重验原持久化材料，且区分内容与单元身份。"""

import pickle
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.evidence import (
    ByteRangeV1,
    KnowledgeContentBindingV1,
    KnowledgeFinalizationBasisV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_request import (
    KnowledgeQueryBudgetsV1,
    KnowledgeQueryPlan,
    KnowledgeQueryRoute,
)
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeAclPolicyIdentityV1,
    KnowledgeCommitAuthorizationBindingsV1,
    KnowledgeCommitContentBindingV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
    KnowledgeMaterialAuthorizationV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
    KnowledgeReauthorizedEvidenceV1,
)


def _ref(number: int) -> str:
    """产生本测试固定且可区分的合法 UUIDv7，不冒充实际目录身份。"""
    return f"0199a005-0000-7000-8000-{number:012}"


def _case() -> tuple[FinalizationReauthorizationRequestV1, KnowledgeReauthorizationResultV1]:
    """形成核对两份材料但只装一份正文的原请求与当前重新授权结果。"""
    now = datetime(2026, 9, 7, tzinfo=UTC)
    deadline = KnowledgeCallerDeadlineV1(now + timedelta(seconds=40), 40_000_000_000)
    snapshot = CurrentUserAccessSnapshotV1(
        "user-one", "org-one", (), (), ("chat",), "session-one", now, now + timedelta(seconds=60),
        identity_source="workbench",
    )
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    plan = KnowledgeQueryPlan(
        "sha256:" + "a" * 64,
        "公开经济问题",
        scope,
        snapshot.canonical_digest,
        _ref(1),
        5,
        KnowledgeQueryRoute.HYBRID,
        (),
        now,
        _ref(2),
        _ref(3),
        KnowledgeQueryBudgetsV1(),
        3_000_000_000,
    )
    materials = tuple(
        KnowledgeMaterialAuthorizationV1(
            _ref(10 + index),
            _ref(20 + index),
            _ref(30 + index),
            "公开资料",
            "二〇二六年",
            KnowledgeAclPolicyIdentityV1(_ref(40 + index), 2, "sha256:" + "c" * 64),
            deadline.expires_at,
            "hidden", None, "UTC",
        )
        for index in range(2)
    )
    evidence = KnowledgeReauthorizedEvidenceV1(
        materials[0], _ref(50), "sha256:" + "d" * 64, "sha256:" + "e" * 64, ByteRangeV1(10, 40)
    )
    basis = KnowledgeFinalizationBasisV1(
        plan,
        tuple(item.material_ref for item in materials),
        (
            KnowledgeContentBindingV1(
                materials[0].material_ref, evidence.evidence_unit_ref, evidence.content_digest, evidence.byte_range
            ),
        ),
        (),
    )
    request = FinalizationReauthorizationRequestV1(scope, snapshot, deadline, basis)
    result = KnowledgeReauthorizationResultV1(
        KnowledgeReauthorizationStatus.ALLOWED,
        plan.space_ref,
        plan.knowledge_version_ref,
        6,
        now + timedelta(seconds=1),
        deadline.expires_at,
        materials[:1],
        (evidence,),
        (),
        None,
    )
    return request, result


def test_finalization_reauthorization_matches_bound_materials_and_original_deadline() -> None:
    """只重验已读取资料；新增正文绑定不能漏验，未读候选不能混入结果。"""
    request, result = _case()
    assert request.basis.checked_material_refs == (_ref(30), _ref(31))
    assert request.basis.bound_material_refs == (_ref(30),)
    result.verify_for(request)
    second_binding = KnowledgeContentBindingV1(
        _ref(31), _ref(51), result.evidence_bindings[0].content_digest, result.evidence_bindings[0].byte_range,
    )
    expanded_request = replace(
        request, basis=replace(request.basis, content_bindings=request.basis.content_bindings + (second_binding,)),
    )
    with pytest.raises(KnowledgeContractError, match="scope_mismatch"):
        result.verify_for(expanded_request)
    with pytest.raises(KnowledgeContractError, match="scope_mismatch"):
        replace(result, materials=result.materials + (replace(result.materials[0], material_ref=_ref(31)),)).verify_for(
            request,
        )
    with pytest.raises(KnowledgeContractError, match="scope_mismatch"):
        result.verify_for(
            replace(
                request,
                caller_deadline=replace(request.caller_deadline, expires_at=result.observed_at + timedelta(seconds=2)),
            )
        )
    with pytest.raises(KnowledgeContractError, match="binding_mismatch"):
        replace(
            result, evidence_bindings=(replace(result.evidence_bindings[0], byte_range=ByteRangeV1(11, 40)),)
        ).verify_for(request)
    for value in (request, result, result.materials[0]):
        with pytest.raises(TypeError, match="not_serializable"):
            pickle.dumps(value)


def test_history_uses_unit_identity_and_current_policy_without_reconstructing_old_query() -> None:
    """旧策略变化后可重新授权，但原单元摘要不能改为正文摘要或另一个单元。"""
    finalization, result = _case()
    material, evidence = result.materials[0], result.evidence_bindings[0]
    historical = KnowledgeHistoricalEvidenceBindingV1(
        KnowledgeHistoricalMaterialBindingV1(
            material.source_ref,
            material.source_version_ref,
            material.material_ref,
            replace(material.acl_policy, acl_policy_version=1, acl_policy_digest="sha256:" + "f" * 64),
        ),
        1,
        "CIT-01",
        evidence.evidence_unit_ref,
        evidence.unit_identity_digest,
    )
    request = HistoryReauthorizationRequestV1(
        finalization.knowledge_scope,
        finalization.user_access_snapshot,
        finalization.caller_deadline,
        result.space_ref,
        result.knowledge_version_ref,
        5,
        (historical,),
    )
    current = replace(result, materials=(material,))
    current.verify_for(request)
    with pytest.raises(KnowledgeContractError, match="binding_mismatch"):
        current.verify_for(
            replace(request, targets=(replace(historical, evidence_unit_digest=evidence.content_digest),))
        )
    with pytest.raises(KnowledgeContractError, match="denied_data"):
        replace(current, status=KnowledgeReauthorizationStatus.TEMPORARILY_DENIED)
    denied = replace(
        current,
        status=KnowledgeReauthorizationStatus.TEMPORARILY_DENIED,
        authorization_expiry=None,
        materials=(),
        evidence_bindings=(),
    )
    denied.verify_for(request)
    assert denied.revocation is None
    with pytest.raises(KnowledgeContractError, match="revocation_invalid"):
        replace(denied, status=KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE)


@pytest.mark.parametrize("reason", (
    KnowledgeResultReason.RESOURCE_SATURATED, KnowledgeResultReason.DEADLINE_EXHAUSTED,
))
def test_reauthorization_failure_reason_cannot_disguise_allowed_or_denied_results(
    reason: KnowledgeResultReason,
) -> None:
    """已知临时原因只附于无材料的不可用结果，不改写允许、拒绝或完整性裁决。"""
    request, allowed = _case()
    unavailable = replace(
        allowed, status=KnowledgeReauthorizationStatus.UNAVAILABLE, authorization_expiry=None,
        materials=(), evidence_bindings=(), failure_reason=reason,
    )
    unavailable.verify_for(request)
    assert unavailable.failure_reason is reason and unavailable.materials == ()
    with pytest.raises(KnowledgeContractError, match="failure_reason_invalid"):
        replace(allowed, failure_reason=reason)
    for status in (KnowledgeReauthorizationStatus.TEMPORARILY_DENIED, KnowledgeReauthorizationStatus.INTEGRITY_ERROR):
        with pytest.raises(KnowledgeContractError, match="failure_reason_invalid"):
            replace(unavailable, status=status)
    with pytest.raises(KnowledgeContractError, match="failure_reason_invalid"):
        replace(unavailable, failure_reason=KnowledgeResultReason.SNAPSHOT_UNAVAILABLE)


def test_restart_recovery_preserves_full_materials_and_distinct_unit_identity() -> None:
    """过期只读复核采用本次预算，仍保留原全部材料及独立单元摘要，不恢复原查询或缩成引用子集。"""
    original, result = _case()
    second = replace(
        result.materials[0], source_ref=_ref(11), source_version_ref=_ref(21), material_ref=_ref(31),
        acl_policy=replace(result.materials[0].acl_policy, acl_policy_ref=_ref(41)),
    )
    result = replace(result, materials=result.materials + (second,))
    metadata = KnowledgeCommitAuthorizationBindingsV1(
        tuple(KnowledgeHistoricalMaterialBindingV1(item.source_ref, item.source_version_ref,
                                                   item.material_ref, item.acl_policy) for item in result.materials),
        tuple(KnowledgeCommitContentBindingV1(item.material.material_ref, item.evidence_unit_ref,
                                              item.unit_identity_digest, item.content_digest, item.byte_range)
              for item in result.evidence_bindings), (),
    )
    assert KnowledgeCommitAuthorizationBindingsV1.from_object(metadata.to_object()) == metadata
    request = CommitRecoveryReauthorizationRequestV1(
        original.knowledge_scope, original.user_access_snapshot, original.caller_deadline,
        result.space_ref, result.knowledge_version_ref, 5, result.observed_at - timedelta(seconds=1), metadata,
    )
    result.verify_for(request)
    with pytest.raises(KnowledgeContractError, match="scope_mismatch"):
        replace(result, materials=result.materials[:1]).verify_for(request)
    with pytest.raises(KnowledgeContractError, match="binding_mismatch"):
        replace(result, evidence_bindings=(replace(result.evidence_bindings[0],
                                                   unit_identity_digest=result.evidence_bindings[0].content_digest),)
                ).verify_for(request)
    malformed = metadata.to_object()
    malformed["content"] = "禁止持久化原正文"
    with pytest.raises(KnowledgeContractError, match="fields_invalid"):
        KnowledgeCommitAuthorizationBindingsV1.from_object(malformed)
    with pytest.raises(TypeError, match="not_serializable"):
        pickle.dumps(request)
