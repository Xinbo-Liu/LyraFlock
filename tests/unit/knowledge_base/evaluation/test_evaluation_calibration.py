"""开发阈值的真实分数边界与完整策略身份；不以合成观测宣称校准通过。"""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction

import pytest

import knowledge_base.domain.query.models as query_domain
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_result import KnowledgeResultStatus
from knowledge_base.application.query.core import _hybrid_sufficient
from knowledge_base.domain.evaluation.evaluation_policy import (
    read_evaluation_policy_object_v1,
    require_evaluation_sufficiency_v1,
)
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QuerySufficiencyThresholdsV1, query_decimal_v1
from knowledge_base.domain.query.observation import QuerySufficiencyObservationV1
from knowledge_base.evaluation.calibration import CalibrationLabelV1, select_sufficiency_thresholds_v1
from knowledge_base.evaluation.policy import build_evaluation_policy_v1
from tests.unit.knowledge_base.evaluation._calibration_test_support import _observed

_FIRST = "01a07ab7-4ae4-799a-bec1-000000000001"
_SECOND = "01a07ab7-4ae4-799a-bec1-000000000002"


def _label(ref: str, *, route: str = "hybrid", sufficient: bool = True) -> CalibrationLabelV1:
    """为合成实际特征提供独立且不会随其值变化的冻结标签。"""
    return CalibrationLabelV1(ref, route, sufficient, ("hybrid", "pdf"))


@pytest.mark.parametrize("lexical_rank", (None, 9, 50))
def test_relevant_packed_evidence_does_not_require_matching_channel_ranks(lexical_rank: int | None) -> None:
    """相同语义证据不因词法缺失或名次变化被拒；低相关、缺失和安全边界仍拒绝。"""
    calibrated = select_sufficiency_thresholds_v1((_label(_FIRST),), {_FIRST: _observed()})
    thresholds = QuerySufficiencyThresholdsV1.from_verified_evidence(calibrated)
    actual = replace(_observed(), best_rrf_score=Fraction(1, 1000), best_dense_cosine=Decimal("0.85"),
                     best_lexical_rank=lexical_rank)
    assert _hybrid_sufficient(actual, thresholds)
    for missing in (replace(actual, best_dense_cosine=None), replace(actual, best_dense_cosine=Decimal("0.1")),
                    replace(actual, required_relations_complete=False), replace(actual, packing_complete=False),
                    replace(actual, conflict_absent=False), replace(actual, freshness_allowed=False)):
        assert not _hybrid_sufficient(missing, thresholds)


def test_calibration_uses_minimum_dense_score_without_rank_thresholds() -> None:
    """词法缺失或融合名次变化不改变语义阈值，有限十进制边界保持原值。"""
    values = select_sufficiency_thresholds_v1(
        (_label(_FIRST), _label(_SECOND)),
        {_FIRST: _observed(), _SECOND: replace(_observed(), best_rrf_score=Fraction(1, 90), best_lexical_rank=None,
                                             best_dense_cosine=Decimal("0.600000000000000001"))},
    )
    assert values == {"best_dense_cosine": "0.600000000000000001"}
    thresholds = QuerySufficiencyThresholdsV1.from_verified_evidence(values)
    assert thresholds.accepts_cosine(Decimal("0.600000000000000001"))
    assert not thresholds.accepts_cosine(Decimal("0.6"))


@pytest.mark.parametrize(("route", "sufficient"), [("exact_identifier", True), ("hybrid", False)])
def test_exact_and_labeled_rejection_do_not_supply_channel_thresholds(route: str, sufficient: bool) -> None:
    """精确路由与拒绝标签的缺失通道保持空值，不能当作零值拉低合格阈值。"""
    values = select_sufficiency_thresholds_v1(
        (_label(_FIRST), _label(_SECOND, route=route, sufficient=sufficient)),
        {_FIRST: _observed(), _SECOND: QuerySufficiencyObservationV1()},
    )
    assert values["best_dense_cosine"] == "0.61"


def test_labeled_sufficient_missing_channel_prevents_a_calibration_record() -> None:
    """合格标签缺实际特征时明确拒绝，而不是跳过该样本制造完整结果。"""
    with pytest.raises(KnowledgeContractError, match="required_feature_missing"):
        select_sufficiency_thresholds_v1((_label(_FIRST),), {_FIRST: QuerySufficiencyObservationV1()})


def test_missing_or_extra_observation_is_not_silently_dropped() -> None:
    """实际观测必须与完整开发标签逐项对应。"""
    with pytest.raises(KnowledgeContractError, match="inventory_invalid"):
        select_sufficiency_thresholds_v1((_label(_FIRST),), {_FIRST: _observed(), _SECOND: _observed()})


def test_policy_identity_covers_environment_and_uses_actual_six_statuses() -> None:
    """策略正文包含全部六状态，环境变化会改变完整身份；局部替换无法保留旧摘要。"""
    thresholds = select_sufficiency_thresholds_v1((_label(_FIRST),), {_FIRST: _observed()})
    rule = {"policy_kind": "closed_monotone_threshold_rule"}
    first = build_evaluation_policy_v1(candidate_sufficiency=rule, threshold_values=thresholds,
        evaluator_artifact_digest="sha256:" + "a" * 64, reference_environment={"target_platform": "linux/amd64"})
    second = build_evaluation_policy_v1(candidate_sufficiency=rule, threshold_values=thresholds,
        evaluator_artifact_digest="sha256:" + "a" * 64, reference_environment={"target_platform": "linux/arm64"})
    original = read_evaluation_policy_object_v1(first)
    changed = read_evaluation_policy_object_v1(second)
    assert original["evaluation_policy_digest"] != changed["evaluation_policy_digest"]
    cohorts = json.loads(first)["required_cohorts"]
    assert set(cohorts["result_status"]) == {status.value for status in KnowledgeResultStatus}
    require_evaluation_sufficiency_v1(original, candidate_sufficiency=rule, threshold_values=thresholds)
    with pytest.raises(KnowledgeContractError, match="differs"):
        require_evaluation_sufficiency_v1(original, candidate_sufficiency=rule,
                                         threshold_values={**thresholds, "best_dense_cosine": "0.6"})


@pytest.mark.parametrize("value", ("1e2000000", "1E-2000000", "0e-2000000", "-0E-2000000", "1e2", "1E-2"))
def test_query_threshold_rejects_exponents_before_fixed_point_expansion(
    value: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非规范指数不能先膨胀成定点大字符串；测试拒绝实际进入格式化而非设置计时阈值。"""
    def reject_expansion(number: object, specification: str) -> str:
        """记录不应发生的定点展开，避免反例本身分配大型输出。"""
        raise AssertionError("noncanonical decimal reached fixed-point expansion")

    monkeypatch.setattr(query_domain, "format", reject_expansion, raising=False)
    with pytest.raises(KnowledgeQueryFailure):
        query_decimal_v1(value)


@pytest.mark.parametrize("value", (None, False, 0.5, 1, "-1.1", "1.1"))
def test_current_threshold_requires_exact_decimal_type_and_domain(value: object) -> None:
    """阈值保持精确字符串与余弦值域，缺失、布尔或浮点输入均拒绝。"""
    with pytest.raises(KnowledgeQueryFailure):
        QuerySufficiencyThresholdsV1.from_verified_evidence({"best_dense_cosine": value})


def test_result_counts_do_not_make_single_source_evidence_insufficient() -> None:
    """同样相关的证据不因结果规模不同而拒绝；数量仍完整保留在实际观察中。"""
    large = replace(_observed(), authorized_candidate_count=20, lexical_dense_intersection_count=20,
                    source_diversity_count=12)
    single = replace(_observed(), authorized_candidate_count=1, lexical_dense_intersection_count=1,
                     source_diversity_count=1)
    calibrated = select_sufficiency_thresholds_v1((_label(_FIRST),), {_FIRST: large})
    assert calibrated == select_sufficiency_thresholds_v1((_label(_FIRST),), {_FIRST: single})
    thresholds = QuerySufficiencyThresholdsV1.from_verified_evidence(calibrated)
    assert _hybrid_sufficient(single, thresholds)
    assert not _hybrid_sufficient(replace(single, best_dense_cosine=Decimal("0.1")), thresholds)
    assert not _hybrid_sufficient(replace(single, packing_complete=False), thresholds)
    assert not _hybrid_sufficient(replace(single, conflict_absent=False), thresholds)
    assert _hybrid_sufficient(replace(single, best_dense_cosine=Decimal("0.1")), None)
    assert not _hybrid_sufficient(replace(single, packing_complete=False), None)
    assert not _hybrid_sufficient(replace(single, conflict_absent=False), None)


@pytest.mark.parametrize("field", (
    "authorized_candidate_count", "lexical_dense_intersection_count", "source_diversity_count",
    "best_rrf_score", "best_lexical_rank",
))
def test_observation_counts_cannot_be_published_as_thresholds(field: str) -> None:
    """观测名次和结果数量不能成为当前查询阈值。"""
    values = dict(select_sufficiency_thresholds_v1((_label(_FIRST),), {_FIRST: _observed()}))
    with pytest.raises(KnowledgeQueryFailure):
        QuerySufficiencyThresholdsV1.from_verified_evidence({**values, field: 1})


@pytest.mark.parametrize("value", ("0", "1", "-1", "0.01", "-0.01", "9" * 128, "0." + "0" * 125 + "1"))
def test_query_decimal_preserves_canonical_values_and_length_boundary(value: str) -> None:
    """规范小数、整数及原一百二十八字符边界保持精确，不改变阈值值域。"""
    assert query_decimal_v1(value) == Decimal(value)


@pytest.mark.parametrize("value", ("", "-0", "01", "+1", "1.0", "1_0", "NaN", "Infinity", "0." + "0" * 126 + "1"))
def test_query_decimal_keeps_existing_noncanonical_rejections(value: str) -> None:
    """非指数语法和非有限数继续沿原完整性错误出口拒绝。"""
    with pytest.raises(KnowledgeQueryFailure):
        query_decimal_v1(value)
