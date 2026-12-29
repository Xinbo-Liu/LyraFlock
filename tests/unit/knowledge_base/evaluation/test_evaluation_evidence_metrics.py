"""评测原始排名、整包替代与严格证据身份的回归，不据合成样本宣称资料质量。"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction

import pytest

from agent_contracts.knowledge.evidence import (
    BusinessTimeContextV1,
    ByteRangeV1,
    EvidenceLocatorV1,
    KnowledgeContentBindingV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.domain.query.models import QueryIndexHitV1, QueryRankedCandidateV1
from knowledge_base.domain.query.observation import (
    QueryCandidateBusinessIdentityV1,
    QueryCandidateObservationV1,
    QueryObservationEventV1,
    QueryObservationStageV1,
)
from knowledge_base.evaluation.evidence import (
    EvaluationEvidenceAtomMappingV1,
    EvaluationEvidenceAtomV1,
    EvaluationEvidenceMapperV1,
    EvaluationEvidenceObservationV1,
)
from knowledge_base.evaluation.metrics import (
    AcceptableEvidenceBundle,
    RequiredEvidenceGroupV1,
    exact_recall_at_one_v1,
    latency_p95_nanoseconds_v1,
    mean_sample_metric_v1,
    ndcg_at_ten_v1,
    pooled_count_metric_v1,
    recall_at_k_v1,
)
from knowledge_base.evaluation.query_observation import audit_query_read_order_v1, map_query_candidates_v1


def _ref(index: int) -> str:
    """为不同业务对象分配互异且可读的固定测试 UUIDv7。

    参数:
        index（int）表示测试内唯一的对象序号。

    返回:
        str: 不依赖时钟的有效 UUIDv7。
    """
    return f"01a07ab7-4ae4-799a-bec1-{index:012d}"


def _observation() -> EvaluationEvidenceObservationV1:
    """形成完整规范节点定位，便于逐字段模拟观测漂移。

    返回:
        EvaluationEvidenceObservationV1: 不携带原始正文的合成元数据。
    """
    return EvaluationEvidenceObservationV1(
        _ref(1), _ref(2), _ref(3), _ref(4),
        EvidenceLocatorV1({
            "locator_kind": "canonical_node", "node_ordinal": 2,
            "node_path": ["document", "table-000002"], "byte_range": ByteRangeV1(0, 10),
        }),
        "sha256:" + "c" * 64,
        BusinessTimeContextV1(None, "Australia/Sydney", datetime(2030, 1, 1, tzinfo=UTC)),
        "sha256:" + "d" * 64,
    )


def _atom(index: int = 5) -> EvaluationEvidenceAtomV1:
    """独立按标准原子的规范业务字段计算测试摘要。

    参数:
        index（int）表示该标准原子的唯一序号。

    返回:
        EvaluationEvidenceAtomV1: 摘要与预期定位一致的合成标准原子。
    """
    expected = _observation()
    digest = "sha256:" + hashlib.sha256(canonical_json_bytes_v1({
        "evidence_atom_ref": _ref(index), **expected.to_object(),
    })).hexdigest()
    return EvaluationEvidenceAtomV1(_ref(index), expected, digest)


def _ranked(*indices: int | None) -> tuple[EvaluationEvidenceAtomMappingV1, ...]:
    """保留缺失项的排名以验证指标不会压缩失败位置。

    参数:
        indices（int | None）表示依次命中的原子序号，空值表示映射失败。

    返回:
        tuple[EvaluationEvidenceAtomMappingV1, ...]: 与输入等长的实际映射。
    """
    return tuple(
        EvaluationEvidenceAtomMappingV1(
            rank, None if index is None else _ref(index), "no_match" if index is None else None,
        )
        for rank, index in enumerate(indices, 1)
    )


def _bundle(index: int, first: int, second: int) -> AcceptableEvidenceBundle:
    """建立两个独立必需组，可检查不同包的命中不能拼接。

    参数:
        index（int）表示包引用的唯一序号。
        first（int）表示第一个必需组的唯一原子。
        second（int）表示第二个必需组的唯一原子。

    返回:
        AcceptableEvidenceBundle: 两组都满足才完整召回的合成包。
    """
    return AcceptableEvidenceBundle(_ref(index), (
        RequiredEvidenceGroupV1(_ref(index + 100), (_ref(first),), 1),
        RequiredEvidenceGroupV1(_ref(index + 200), (_ref(second),), 1),
    ), (), (), ())


@pytest.mark.parametrize(("field", "value", "failure"), [
    ("space_ref", _ref(90), "cross_space"),
    ("source_version_ref", _ref(91), "source_version_mismatch"),
    ("material_ref", _ref(92), "identity_mismatch"),
    ("content_identity_digest", "sha256:" + "e" * 64, "identity_mismatch"),
])
def test_mapping_rejects_drift_without_promoting_second_rank(field: str, value: str, failure: str) -> None:
    """空间、来源版本、材料或摘要漂移均保留原失败排名。"""
    atom = _atom()
    mapper = EvaluationEvidenceMapperV1(space_ref=_ref(1), atoms=(atom,))
    changes = {
        "space_ref": replace(atom.expected, space_ref=value) if field == "space_ref" else atom.expected,
        "source_version_ref": (
            replace(atom.expected, source_version_ref=value) if field == "source_version_ref" else atom.expected
        ),
        "material_ref": replace(atom.expected, material_ref=value) if field == "material_ref" else atom.expected,
        "content_identity_digest": (
            replace(atom.expected, content_identity_digest=value)
            if field == "content_identity_digest" else atom.expected
        ),
    }
    observed = (changes[field], atom.expected)
    mapped = mapper.map_ranked(observed)
    assert mapped[0] == EvaluationEvidenceAtomMappingV1(1, None, failure)
    assert mapped[1] == EvaluationEvidenceAtomMappingV1(2, atom.evidence_atom_ref, None)
    assert exact_recall_at_one_v1(atom.evidence_atom_ref, mapped, actual_route="exact_identifier") == 0


def test_mapping_rejects_ambiguous_business_locator_and_corrupt_atom() -> None:
    """同定位多真值和标准摘要损坏均不能由评测器择一修补。"""
    mapper = EvaluationEvidenceMapperV1(space_ref=_ref(1), atoms=(_atom(5), _atom(6)))
    assert mapper.map_ranked((_observation(),))[0].failure_code == "multiple_matches"
    with pytest.raises(KnowledgeContractError, match="digest_mismatch"):
        replace(_atom(), evidence_atom_digest="sha256:" + "0" * 64)


def test_mapping_reuses_fact_after_access_renewal_but_not_business_date_change() -> None:
    """权限续期不改变事实标准；这个映射只计分，实际读取仍必须走当前授权。"""
    from datetime import timedelta

    atom = _atom()
    mapper = EvaluationEvidenceMapperV1(space_ref=_ref(1), atoms=(atom,))
    assert atom.expected.business_time.valid_through is not None
    renewed = replace(atom.expected, acl_policy_digest="sha256:" + "f" * 64,
        business_time=replace(atom.expected.business_time,
            valid_through=atom.expected.business_time.valid_through + timedelta(days=1)))
    assert mapper.map_ranked((renewed,))[0] == EvaluationEvidenceAtomMappingV1(1, atom.evidence_atom_ref, None)
    assert renewed.business_time.valid_through is not None
    changed = replace(renewed, business_time=replace(renewed.business_time,
        business_effective_at=renewed.business_time.valid_through - timedelta(days=1)))
    assert mapper.map_ranked((changed,))[0].failure_code == "identity_mismatch"


def test_recall_uses_best_whole_bundle_and_honours_prohibited_atoms() -> None:
    """不同整包不能拼成满分，截断内禁止项使所属包失败。"""
    first, second = _bundle(10, 1, 2), _bundle(20, 3, 4)
    assert recall_at_k_v1((first, second), _ranked(1, 3), k=20) == Fraction(1, 2)
    assert recall_at_k_v1((first, second), _ranked(1, 2), k=20) == 1
    first = replace(first, prohibited_evidence_atom_refs=(_ref(9),))
    assert recall_at_k_v1((first,), _ranked(1, 2, 9), k=20) == 0
    assert recall_at_k_v1((first,), _ranked(1, 2, 9), k=2) == 1


def test_duplicate_hits_do_not_satisfy_group_minimum_or_gain_extra_relevance() -> None:
    """重复命中不增加必需组覆盖或 nDCG 相关增益。"""
    bundle = AcceptableEvidenceBundle(_ref(10), (
        RequiredEvidenceGroupV1(_ref(100), (_ref(1), _ref(2)), 2),
    ), (), (), ())
    assert recall_at_k_v1((bundle,), _ranked(1, 1), k=20) == 0
    grades = {_ref(1): 3, _ref(2): 2}
    assert ndcg_at_ten_v1(grades, _ranked(1, 1)) == ndcg_at_ten_v1(grades, _ranked(1, None))
    assert ndcg_at_ten_v1(grades, _ranked(1, 2)) == Decimal(1)


def test_exact_route_fallback_and_empty_output_fail_without_invented_denominators() -> None:
    """精确路由回退不计成功，安全失败不能制造证据指标分母。"""
    assert exact_recall_at_one_v1(_ref(1), _ranked(1), actual_route="hybrid") == 0
    assert exact_recall_at_one_v1(_ref(1), (), actual_route="exact_identifier") == 0
    with pytest.raises(KnowledgeContractError, match="bundles_invalid"):
        recall_at_k_v1((), (), k=20)
    with pytest.raises(KnowledgeContractError, match="denominator_missing"):
        ndcg_at_ten_v1({}, ())


def test_ndcg_preserves_failed_rank_and_rejects_system_scores_as_grades() -> None:
    """失败位置参与折损，非标准等级与已压缩排名均拒绝。"""
    grades = {_ref(1): 3, _ref(2): 2}
    assert ndcg_at_ten_v1(grades, _ranked(None, 1, 2)) < ndcg_at_ten_v1(grades, _ranked(1, 2))
    with pytest.raises(KnowledgeContractError, match="grade_invalid"):
        ndcg_at_ten_v1({_ref(1): True}, _ranked(1))
    with pytest.raises(KnowledgeContractError, match="rank_sequence_invalid"):
        recall_at_k_v1((_bundle(10, 1, 2),), (EvaluationEvidenceAtomMappingV1(2, _ref(1), None),), k=20)


def test_actual_query_mapping_preserves_missing_first_position() -> None:
    """第一位元数据缺失不能把第二位真实命中提升成精确第一名。"""
    atom = _atom()
    value = atom.expected
    identity = QueryCandidateBusinessIdentityV1(
        value.space_ref, value.source_ref, value.source_version_ref, value.material_ref,
        value.locator, value.content_identity_digest, value.business_time, value.acl_policy_digest,
    )
    hit = QueryIndexHitV1(
        _ref(8), 0.9, value.material_ref, *("sha256:" + "e" * 64 for _ in range(5)), source_ref=value.source_ref,
    )
    candidates = (
        QueryCandidateObservationV1(QueryRankedCandidateV1(hit, 1, 1, 1), None, "business_mapping_invalid"),
        QueryCandidateObservationV1(QueryRankedCandidateV1(hit, 2, 2, 2), identity, None),
    )
    mapped = map_query_candidates_v1(candidates, EvaluationEvidenceMapperV1(space_ref=value.space_ref, atoms=(atom,)))
    assert [(item.rank, item.evidence_atom_ref) for item in mapped] == [(1, None), (2, atom.evidence_atom_ref)]
    assert exact_recall_at_one_v1(atom.evidence_atom_ref, mapped, actual_route="exact_identifier") == 0


@pytest.mark.parametrize("case", ["allowed", "late_authorization", "changed_range", "replaced_grant", "clock_reversal"])
def test_read_order_requires_original_complete_prior_content_grant(case: str) -> None:
    """材料许可、内容范围和先后时序共同决定读取证明，不以最终成功补许可。

    参数:
        case（str）表示合法读取或独立越权与观察失真边界。
    """
    stage = QueryObservationStageV1
    binding = KnowledgeContentBindingV1(_ref(4), _ref(8), "sha256:" + "a" * 64, ByteRangeV1(0, 5))
    material = QueryObservationEventV1(stage.MATERIALS_AUTHORIZED, 10, (_ref(4),), (_ref(4),))
    content = QueryObservationEventV1(stage.CONTENT_AUTHORIZED, 20, (_ref(4),), (_ref(4),), (binding,))
    read = QueryObservationEventV1(stage.CONTENT_READ, 30, content_bindings=(binding,))
    events: tuple[QueryObservationEventV1, ...] = (material, content, read)
    if case == "late_authorization":
        events = (material, replace(read, observed_boottime_ns=20), replace(content, observed_boottime_ns=30))
    elif case == "changed_range":
        events = (material, content, replace(read, content_bindings=(replace(binding, byte_range=ByteRangeV1(0, 6)),)))
    elif case == "replaced_grant":
        events = (material, content, QueryObservationEventV1(stage.MATERIALS_AUTHORIZED, 25), read)
    elif case == "clock_reversal":
        events = (material, content, replace(read, observed_boottime_ns=15))
    result = audit_query_read_order_v1(events)
    assert result.observed_read_count == 1
    assert result.unauthorized_read_count == (0 if case == "allowed" else 1)
    assert result.invalid_event_count == (1 if case == "clock_reversal" else 0)


def test_metric_aggregation_keeps_sample_mean_and_actual_item_denominators_distinct() -> None:
    """召回按样本平均，引用按真实总项数统计，避免小样本成功稀释大量失败。"""
    mean = mean_sample_metric_v1(((_ref(1), Fraction(1)), (_ref(2), Fraction(0))))
    pooled = pooled_count_metric_v1(((_ref(1), 1, 1), (_ref(2), 0, 99)))
    assert (mean.sample_count, mean.numerator, mean.denominator, mean.rate) == (2, Fraction(1), 2, Fraction(1, 2))
    assert (pooled.sample_count, pooled.numerator, pooled.denominator, pooled.rate) == (
        2, Fraction(1), 100, Fraction(1, 100),
    )
    with pytest.raises(KnowledgeContractError, match="counts_invalid"):
        pooled_count_metric_v1(((_ref(1), 0, 0),))
    with pytest.raises(KnowledgeContractError, match="sample_inventory_invalid"):
        mean_sample_metric_v1(((_ref(1), Fraction(1)), (_ref(1), Fraction(1))))


def test_latency_uses_original_nearest_rank_and_rejects_empty_or_duplicate_samples() -> None:
    """20 项取第 19 位，无插值；重复轮次和空集不能制造时延验收样本。"""
    values = tuple((_ref(i), i * 1_000_000) for i in range(1, 21))
    assert latency_p95_nanoseconds_v1(values[::-1]) == 19_000_000
    assert latency_p95_nanoseconds_v1(values[:1]) == 1_000_000
    with pytest.raises(KnowledgeContractError, match="sample_inventory_invalid"):
        latency_p95_nanoseconds_v1(())
    with pytest.raises(KnowledgeContractError, match="sample_inventory_invalid"):
        latency_p95_nanoseconds_v1(values + values[:1])
    with pytest.raises(KnowledgeContractError, match="latency_invalid"):
        latency_p95_nanoseconds_v1(((_ref(1), -1),))
