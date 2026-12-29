"""验证会话知识范围、一次请求身份与新旧成员访问快照不能扩大权限或复用旧时效。"""

import pickle
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal, cast

import pytest

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.evidence import (
    BusinessTimeContextV1,
    ByteRangeV1,
    Evidence,
    EvidenceBundle,
    EvidenceLocatorV1,
    EvidenceRankingV1,
    GroundedGenerationInputV1,
    KnowledgeConflictCandidateV1,
    KnowledgeContentBindingV1,
    KnowledgeFinalizationBasisV1,
    KnowledgeSourceConflictV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.purpose import KnowledgeUsePolicyV1
from agent_contracts.knowledge.query_request import (
    KnowledgeQueryBudgetsV1,
    KnowledgeQueryPlan,
    KnowledgeQueryRequest,
    KnowledgeQueryRoute,
)
from agent_contracts.knowledge.query_result import (
    KnowledgeMissingActiveVersionV1,
    KnowledgeQueryEnvelopeV1,
    KnowledgeQueryResult,
    KnowledgeResultReason,
)


def _snapshot() -> CurrentUserAccessSnapshotV1:
    """只构造本测试的内存值，不把类型构造当作登录或材料授权。"""
    now = datetime(2026, 9, 7, tzinfo=UTC)
    return CurrentUserAccessSnapshotV1(
        identity_source="workbench",
        user_account_ref="user-one",
        organization_context_ref="org-one",
        department_refs=("dept-one",),
        position_refs=(),
        effective_scope_refs=("chat",),
        auth_session_ref="session-one",
        created_at=now,
        expires_at=now + timedelta(seconds=60),
    )


def test_stored_scope_cannot_be_repaired_or_switch_private_and_public() -> None:
    """公共空组织参与规范身份；错范围、未知字段和等价非规范字节均不能升级为有效范围。"""
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    raw = scope.canonical_bytes()
    assert b'"organization_context_ref":null' in raw
    assert KnowledgeScopeV1.from_canonical_bytes(raw) == scope
    with pytest.raises(FrozenInstanceError):
        # 负向类型测试：故意修改冻结的授权分区字段，验证运行时同样拒绝非法赋值。
        scope.organization_context_ref = "other"  # type: ignore[misc]
    for audience, organization in (
        (KnowledgeAudienceKind.PLATFORM_PUBLIC, "org-one"),
        (KnowledgeAudienceKind.ORGANIZATION_PRIVATE, None),
    ):
        with pytest.raises(KnowledgeContractError):
            KnowledgeScopeV1(audience, organization, use_context="general_assistance")
    for invalid in (b" " + raw, raw[:-1] + b',"space_ref":"caller-chosen"}'):
        with pytest.raises(KnowledgeContractError):
            KnowledgeScopeV1.from_canonical_bytes(invalid)


def test_scope_preserves_explicit_use_context_and_product_policy_is_separate() -> None:
    """用途完整参与原规范字节；结构有效的合成用途不会自动进入产品支持集合。"""
    original = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    assert original.canonical_bytes() == (
        b'{"audience_kind":"platform_public","organization_context_ref":null,'
        b'"schema_version":1,"use_context":"general_assistance"}'
    )
    synthetic = replace(original, use_context="synthetic_research")
    restored = KnowledgeScopeV1.from_canonical_bytes(synthetic.canonical_bytes())
    assert restored == synthetic and restored.canonical_bytes() == synthetic.canonical_bytes()
    assert restored.canonical_bytes() != original.canonical_bytes()
    policy = KnowledgeUsePolicyV1("synthetic_research", frozenset({"synthetic_research"}))
    assert policy.allows(restored.use_context) and not policy.allows(original.use_context)
    for invalid in ("", "Synthetic", " padded", "space/value", "a" * 65):
        with pytest.raises(KnowledgeContractError, match="knowledge_use_context_invalid"):
            replace(original, use_context=invalid)
    with pytest.raises(KnowledgeContractError, match="default_unsupported"):
        KnowledgeUsePolicyV1("synthetic_research", frozenset({"another_use"}))


def test_fresh_snapshot_identity_comparison_never_extends_old_snapshot() -> None:
    """同一身份的新快照可以有不同摘要；旧快照仍到期，账号或有效范围变化也必须可见。"""
    original = _snapshot()
    fresh = replace(
        original,
        created_at=original.created_at + timedelta(seconds=30),
        expires_at=original.expires_at + timedelta(seconds=30),
    )
    assert fresh.canonical_digest != original.canonical_digest
    assert fresh.subject_and_session_digest == original.subject_and_session_digest
    assert original.has_same_subject_and_session(fresh)
    fresh.verify_at(original.expires_at)
    with pytest.raises(KnowledgeContractError, match="unavailable"):
        original.verify_at(original.expires_at)
    assert not original.has_same_subject_and_session(replace(fresh, effective_scope_refs=()))
    assert not original.has_same_subject_and_session(replace(fresh, auth_session_ref="session-other"))
    assert replace(fresh, effective_scope_refs=()).subject_and_session_digest != original.subject_and_session_digest
    assert (replace(fresh, auth_session_ref="session-other").subject_and_session_digest
            != original.subject_and_session_digest)
    with pytest.raises(KnowledgeContractError, match="not_canonical"):
        replace(original, department_refs=("dept-two", "dept-one"))
    with pytest.raises(TypeError, match="not_serializable"):
        pickle.dumps(original)
    assert "user-one" not in repr(original)


def test_request_normalizes_only_nfc_and_binds_original_caller_deadline() -> None:
    """完整文本不截断；时限变化改变请求摘要，敏感请求不形成可复用 pickle 或字段 repr。"""
    snapshot = _snapshot()
    # 长时间开机的纳秒值超过 JSON safe integer，仍须完整绑定为 uint64 十进制文本。
    deadline = KnowledgeCallerDeadlineV1(snapshot.created_at + timedelta(seconds=45), (1 << 64) - 1)
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org-one", use_context="general_assistance")
    request = KnowledgeQueryRequest(
        request_ref="0199a005-0000-7000-8000-000000000001",
        conversation_id="conv-one",
        user_message_id="msg-one",
        query_text=" e\u0301 ",
        knowledge_scope=scope,
        current_user_access_snapshot=snapshot,
        caller_deadline=deadline,
    )
    assert request.query_text == " é " and request.knowledge_scope is scope
    assert (
        replace(request, caller_deadline=replace(deadline, deadline_boottime_ns=44_000_000_000)).request_digest
        != request.request_digest
    )
    with pytest.raises(KnowledgeContractError, match="text_invalid"):
        replace(request, query_text="  ")
    with pytest.raises(TypeError, match="not_serializable"):
        pickle.dumps(request)
    assert "query_text" not in repr(request)
    plan = KnowledgeQueryPlan(
        request_digest=request.request_digest,
        query_text=request.query_text,
        knowledge_scope=scope,
        user_access_snapshot_digest=snapshot.canonical_digest,
        space_ref="0199a005-0000-7000-8000-000000000002",
        access_revision=(1 << 64) - 1,
        route=KnowledgeQueryRoute.HYBRID,
        identifier_values=(),
        effective_time=snapshot.created_at,
        knowledge_version_ref="0199a005-0000-7000-8000-000000000003",
        freshness_snapshot_ref="0199a005-0000-7000-8000-000000000004",
        budgets=KnowledgeQueryBudgetsV1(),
        deadline_boottime_ns=(1 << 64) - 1,
    )
    plan.verify_request(request)
    with pytest.raises(KnowledgeContractError, match="request_mismatch"):
        replace(plan, knowledge_scope=replace(scope)).verify_request(request)
    with pytest.raises(KnowledgeContractError, match="route_invalid"):
        replace(plan, route=KnowledgeQueryRoute.EXACT_IDENTIFIER)
    with pytest.raises(KnowledgeContractError, match="budget_invalid"):
        replace(plan.budgets, retrieval_milliseconds=8001)
    for invalid in (True, 0, -1, 1 << 64):
        with pytest.raises(KnowledgeContractError, match="caller_deadline_invalid"):
            replace(deadline, deadline_boottime_ns=invalid)
    with pytest.raises(KnowledgeContractError, match="access_revision_invalid"):
        replace(plan, access_revision=0)


def _evidence(index: int = 1) -> Evidence:
    """形成已知正文的测试证据值，不把构造器视为真实授权或冻结事实提取器。"""
    return Evidence(
        citation_id=f"CIT-{index:02}",
        evidence_unit_ref=f"0199a005-0000-7000-8000-{index:012}",
        source_ref="0199a005-0000-7000-8000-000000000050",
        source_version_ref="0199a005-0000-7000-8000-000000000051",
        source_label="测试资料",
        version_label="测试版本",
        material_ref="0199a005-0000-7000-8000-000000000052",
        material_kind="prose",
        classification_ref="public",
        business_time=BusinessTimeContextV1(None, "UTC", datetime(2027, 1, 1, tzinfo=UTC)),
        locator=EvidenceLocatorV1(
            {
                "locator_kind": "canonical_node",
                "node_ordinal": 1,
                "node_path": ["document", "pdf-page", "1", "text-000001"],
                "byte_range": ByteRangeV1(0, 6),
            }
        ),
        content="证据",
        content_digest="sha256:" + sha256("证据".encode()).hexdigest(),
        evidence_fact_refs=(),
        ranking=EvidenceRankingV1(1, None, None, None, None),
    )


def test_complete_evidence_cannot_be_mutated_or_repacked_beyond_total_limit() -> None:
    """定位投影与原入参均无写回能力；正文身份变化和超总量装包均明确拒绝。"""
    evidence = _evidence()
    projection = evidence.locator.to_object()
    node_path = projection["node_path"]
    assert isinstance(node_path, list)
    node_path.append("later")
    assert evidence.locator.to_object()["node_path"] == ["document", "pdf-page", "1", "text-000001"]
    with pytest.raises(KnowledgeContractError, match="option_label_invalid"):
        replace(evidence, source_label="")
    with pytest.raises(KnowledgeContractError, match="option_label_invalid"):
        replace(evidence, version_label="\x00")
    with pytest.raises(KnowledgeContractError, match="digest_mismatch"):
        replace(evidence, content="改变正文")
    invalid_kinds: tuple[object, ...] = (None, [], "other")
    for invalid_kind in invalid_kinds:
        with pytest.raises(KnowledgeContractError, match="knowledge_evidence_material_kind_invalid"):
            replace(evidence, material_kind=cast(Literal["prose", "table"], invalid_kind))
    with pytest.raises(KnowledgeContractError, match="fields_invalid"):
        EvidenceLocatorV1(
            {
                "locator_kind": "canonical_node",
                "node_ordinal": 1,
                "node_path": ["document", "pdf-page", "1", "text-000001"],
                "byte_range": ByteRangeV1(0, 6),
                "unexpected": None,
            }
        )
    bundle = EvidenceBundle("sha256:" + "a" * 64, (evidence,), 2)
    assert bundle.source_count == 1
    changed = replace(bundle, evidence=(replace(evidence, ranking=EvidenceRankingV1(None, 1, 1, 1, "0.03")),))
    assert changed.bundle_digest != bundle.bundle_digest
    assert replace(bundle, evidence=(replace(evidence, material_kind="table"),)).bundle_digest != bundle.bundle_digest
    single_source = EvidenceBundle(bundle.query_plan_digest, tuple(_evidence(index) for index in range(1, 21)), 40)
    assert single_source.source_count == 1 and len(single_source.evidence) == 20
    with pytest.raises(KnowledgeContractError, match="size_invalid"):
        EvidenceBundle(bundle.query_plan_digest, single_source.evidence + (evidence,), 42)


def test_missing_active_version_is_bound_to_reason_space_and_revision() -> None:
    """缺失事实只能随专门原因返回，修改空间或修订改变摘要，不能绑定到另一选定空间。"""
    snapshot = _snapshot()
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org-one", use_context="general_assistance")
    missing = KnowledgeMissingActiveVersionV1("0199a005-0000-7000-8000-000000000002", (1 << 64) - 1)
    request = KnowledgeQueryRequest(
        "0199a005-0000-7000-8000-000000000001", "conv-one", "msg-one", "问题", scope, snapshot,
        KnowledgeCallerDeadlineV1(snapshot.expires_at, 100_000_000_000), expected_space_ref=missing.space_ref,
    )
    result = KnowledgeQueryResult(request.request_ref, None, KnowledgeResultReason.ACTIVE_VERSION_MISSING,
                                  (), None, None, None, missing_active_version=missing)
    envelope = KnowledgeQueryEnvelopeV1(result, None)
    envelope.verify_request(request)
    assert (replace(result, missing_active_version=replace(missing, access_revision=1)).result_digest
            != result.result_digest)
    with pytest.raises(KnowledgeContractError, match="space_mismatch"):
        envelope.verify_request(replace(request, expected_space_ref="0199a005-0000-7000-8000-000000000003"))
    for reason, basis in ((KnowledgeResultReason.SNAPSHOT_UNAVAILABLE, missing),
                          (KnowledgeResultReason.ACTIVE_VERSION_MISSING, None)):
        with pytest.raises(KnowledgeContractError, match="missing_version_invalid"):
            replace(result, reason=reason, missing_active_version=basis)
    with pytest.raises(KnowledgeContractError, match="access_revision_invalid"):
        replace(missing, access_revision=True)


def test_query_failure_nulls_and_grounded_basis_cannot_be_interchanged() -> None:
    """未成计划的错误保留null；充分结果没有完整提交依据或绑定错字节范围均不能出端口。"""
    request_ref = "0199a005-0000-7000-8000-000000000001"
    reason = KnowledgeResultReason.SPACE_UNCONFIGURED
    failure = KnowledgeQueryResult(request_ref, None, reason, (), None, None, None)
    envelope = KnowledgeQueryEnvelopeV1(failure, None)
    with pytest.raises(TypeError, match="not_serializable"):
        pickle.dumps(envelope)
    with pytest.raises(KnowledgeContractError, match="relations_mismatch"):
        replace(failure, required_relations_digest="sha256:" + "b" * 64)
    assert replace(failure, query_plan_digest="sha256:" + "c" * 64).result_digest != failure.result_digest
    snapshot = _snapshot()
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org-one", use_context="general_assistance")
    request = KnowledgeQueryRequest(
        request_ref,
        "conv-one",
        "msg-one",
        "问题",
        scope,
        snapshot,
        KnowledgeCallerDeadlineV1(snapshot.expires_at, 100_000_000_000),
    )
    plan = KnowledgeQueryPlan(
        request.request_digest,
        request.query_text,
        scope,
        snapshot.canonical_digest,
        "0199a005-0000-7000-8000-000000000002",
        1,
        KnowledgeQueryRoute.EXACT_IDENTIFIER,
        ("123456.SH",),
        snapshot.created_at,
        "0199a005-0000-7000-8000-000000000003",
        "0199a005-0000-7000-8000-000000000004",
        KnowledgeQueryBudgetsV1(),
        99_000_000_000,
    )
    evidence = _evidence()
    bundle = EvidenceBundle(plan.query_plan_digest, (evidence,), 2)
    generation = GroundedGenerationInputV1(request.query_text, bundle, ())
    reason = KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    result = KnowledgeQueryResult(
        request_ref,
        plan.query_plan_digest,
        reason,
        (),
        "sha256:" + "d" * 64,
        bundle,
        generation,
    )
    with pytest.raises(KnowledgeContractError, match="basis_mismatch"):
        KnowledgeQueryEnvelopeV1(result, None)
    binding = KnowledgeContentBindingV1(
        evidence.material_ref, evidence.evidence_unit_ref, evidence.content_digest, ByteRangeV1(0, 6)
    )
    basis = KnowledgeFinalizationBasisV1(plan, (evidence.material_ref,), (binding,), ())
    KnowledgeQueryEnvelopeV1(result, basis).verify_request(request)
    second_evidence = replace(
        _evidence(2),
        citation_id="CIT-02",
        source_ref="0199a005-0000-7000-8000-000000000053",
        source_version_ref="0199a005-0000-7000-8000-000000000054",
        material_ref="0199a005-0000-7000-8000-000000000055",
    )
    conflict_bundle = EvidenceBundle(plan.query_plan_digest, (evidence, second_evidence), 4)
    conflict_generation = GroundedGenerationInputV1(request.query_text, conflict_bundle, ())
    conflict_basis = KnowledgeFinalizationBasisV1(
        plan,
        tuple(sorted((evidence.material_ref, second_evidence.material_ref))),
        (
            binding,
            KnowledgeContentBindingV1(
                second_evidence.material_ref,
                second_evidence.evidence_unit_ref,
                second_evidence.content_digest,
                ByteRangeV1(0, 6),
            ),
        ),
        (),
    )
    conflict_group = KnowledgeSourceConflictV1(
        "0199a005-0000-7000-8000-000000000056",
        (
            KnowledgeConflictCandidateV1(
                evidence.source_ref,
                evidence.source_version_ref,
                evidence.material_ref,
                evidence.evidence_unit_ref,
                evidence.source_label,
                evidence.version_label,
                evidence.locator,
            ),
            KnowledgeConflictCandidateV1(
                second_evidence.source_ref,
                second_evidence.source_version_ref,
                second_evidence.material_ref,
                second_evidence.evidence_unit_ref,
                second_evidence.source_label,
                second_evidence.version_label,
                second_evidence.locator,
            ),
        ),
    )
    conflicting_result = KnowledgeQueryResult(
        request_ref,
        plan.query_plan_digest,
        KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED,
        (),
        "sha256:" + "d" * 64,
        conflict_bundle,
        conflict_generation,
        source_conflict_groups=(conflict_group,),
        conflict_evidence_complete=True,
    )
    conflicting_envelope = KnowledgeQueryEnvelopeV1(conflicting_result, conflict_basis)
    assert conflicting_result.status.value == "conflicting_evidence"
    assert (
        conflicting_result.evidence_bundle is conflict_bundle
        and conflicting_envelope.finalization_basis is conflict_basis
    )
    gap_result = replace(
        conflicting_result,
        evidence_bundle=None,
        generation_input=None,
        conflict_evidence_complete=False,
    )
    KnowledgeQueryEnvelopeV1(gap_result, conflict_basis).verify_request(request)
    with pytest.raises(KnowledgeContractError, match="conflict_candidate_mismatch"):
        altered_group = replace(
            conflict_group,
            candidates=(
                replace(conflict_group.candidates[0], material_ref="0199a005-0000-7000-8000-000000000056"),
                conflict_group.candidates[1],
            ),
        )
        KnowledgeQueryEnvelopeV1(replace(gap_result, source_conflict_groups=(altered_group,)), conflict_basis)
    with pytest.raises(KnowledgeContractError, match="content_mismatch"):
        KnowledgeQueryEnvelopeV1(
            result, replace(basis, content_bindings=(replace(binding, byte_range=ByteRangeV1(0, 3)),))
        )
