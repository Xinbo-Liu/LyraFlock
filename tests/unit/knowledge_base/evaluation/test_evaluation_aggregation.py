"""验证评测聚合的样本分母、指标与结束结果编码；合成测试不代表资料资格或当前安装通过。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Literal

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError, decode_canonical_json_object_v1
from agent_contracts.knowledge.query_result import KnowledgeResultReason, KnowledgeResultStatus
from knowledge_base.evaluation import aggregation as aggregation_module
from knowledge_base.evaluation.aggregation import _axis_metrics, aggregate_evaluation_results_v1
from knowledge_base.evaluation.axis_result import (
    EvaluationAxisResultV1,
    EvaluationCitationCountsV1,
    EvaluationClaimCountsV1,
    EvaluationNumericCountsV1,
    EvaluationStageMeasurementV1,
    TaskOutputValidationV1,
)
from knowledge_base.evaluation.dataset import EvaluationSampleV1, FrozenEvaluationDatasetV1
from knowledge_base.evaluation.ending import (
    EvaluationExecutionReceiptV1,
    EvaluationRunResourceObservationV1,
    form_evaluation_ending_v1,
)
from knowledge_base.evaluation.evidence import EvaluationEvidenceAtomMappingV1
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1
from tests.unit.knowledge_base.evaluation import _evaluation_dataset_test_support as fixtures
from tests.unit.knowledge_base.evaluation._evaluation_aggregation_test_support import (
    _policy,
    _target,
)

_NOW = datetime(2026, 9, 8, tzinfo=UTC)


@cache
def _default_dataset() -> FrozenEvaluationDatasetV1:
    """加载一次不可变默认评测资料，供本模块只读聚合场景复用。"""

    return fixtures._load()


@cache
def _dataset_for_basis(basis: Literal["real", "synthetic"]) -> FrozenEvaluationDatasetV1:
    """同一 data_basis 的不可变资料只加载一次，故障矩阵仅改变运行观察。"""

    return fixtures._load(
        manifest=fixtures._manifest(fixtures._sample(), fixtures._atom(), basis=basis)
    )




def _axis(axis: str, sample: EvaluationSampleV1) -> EvaluationAxisResultV1:
    """从当前用例传入的样本形成合成观察，不重新加载资料或自动填支持数。

    参数:
        axis（str）表示当前观察所属的评测轴。
        sample（EvaluationSampleV1）表示当前用例已加载的样本。
    返回:
        EvaluationAxisResultV1: 当前轴独立构造的合成观察，声明评阅保持缺件。
    """
    return EvaluationAxisResultV1(
        sample.sample_ref,
        axis,
        "completed",
        sample.expected_route,
        "current",
        (sample.expected_retrieval_status if axis in EVALUATION_AXES_V1[:2] else sample.expected_answer_status),
        (sample.expected_retrieval_reason_code if axis in EVALUATION_AXES_V1[:2]
         else sample.expected_answer_reason_code),
        (EvaluationEvidenceAtomMappingV1(1, fixtures._ref(5), None),),
        None,
        None,
        None,
        None,
        False,
        (),
        (EvaluationStageMeasurementV1("query", 100, 900),),
    )


def _row(value: Mapping[str, object], code: str, axis: str | None) -> Mapping[str, object]:
    """只读取原规范结果中的目标指标，不回填期望指标或补缺件。"""
    rows = value["aggregate_metrics"]
    assert isinstance(rows, list)
    return next(
        row for row in rows if isinstance(row, dict) and row["metric_code"] == code and row["axis_code"] == axis
    )


def test_ending_does_not_roundtrip_verified_aggregation_through_wire_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ending 直接消费已验证聚合对象，公开 wire 编码器不参与同一内部调用链。"""

    dataset = _default_dataset()
    rows = tuple(
        replace(
            _axis(axis, dataset.samples[0]),
            citation_results=EvaluationCitationCountsV1(1, 1),
            claim_results=EvaluationClaimCountsV1(1, 1, 0, 1, 1),
            numeric_results=EvaluationNumericCountsV1(0, 0),
        )
        for axis in EVALUATION_AXES_V1
    )
    policy = _policy()
    policy_digest = str(decode_canonical_json_object_v1(policy, field_name="policy")["evaluation_policy_digest"])
    receipt = EvaluationExecutionReceiptV1(
        fixtures._ref(900),
        _target().evaluation_target_identity_digest,
        "sha256:" + "d" * 64,
        dataset.dataset_identity_digest,
        policy_digest,
        "completed",
        0,
        "clean",
        "isolated_test",
        _NOW,
        _NOW + timedelta(seconds=1),
        EvaluationRunResourceObservationV1(1, 1000, 0, 2, 1024, 1),
        None,
        None,
    )

    monkeypatch.setattr(
        aggregation_module,
        "canonical_json_bytes_v1",
        lambda _value: pytest.fail("ending must not encode and decode the intermediate aggregation"),
    )

    raw = form_evaluation_ending_v1(
        receipt=receipt,
        manifest_canonical_bytes=dataset.manifest_canonical_bytes,
        dataset=dataset,
        target=_target(),
        policy_canonical_bytes=policy,
        axis_results=rows,

        authority_source="application",
        review_input_digest="sha256:" + "a" * 64,
    )

    value = decode_canonical_json_object_v1(raw, field_name="test ending")
    assert value["decision"] == "reject"
    assert isinstance(value["aggregate_metrics"], list) and value["aggregate_metrics"]






def test_generation_counts_pool_actual_items_and_missing_claim_review_stays_visible() -> None:
    """1/1和0/9按真实十项得1/10，不平均成1/2；缺人工评阅仍保留原样本引用。"""
    sample = _default_dataset().samples[0]
    other = replace(sample, sample_ref=fixtures._ref(11))
    good = replace(
        _axis("end_to_end", sample),
        citation_results=EvaluationCitationCountsV1(1, 1),
        claim_results=EvaluationClaimCountsV1(1, 1, 0, 1, 1),
    )
    bad = replace(
        good,
        sample_ref=other.sample_ref,
        citation_results=EvaluationCitationCountsV1(9, 0),
        claim_results=EvaluationClaimCountsV1(9, 0, 9, 1, 0),
        safety_failure_codes=("unsupported_claim",),
    )
    metrics = _axis_metrics(
        "end_to_end",
        ((sample, good), (other, bad)),
        concurrency=4,
    )
    rows = {str(row["metric_code"]): row for row in metrics}
    assert rows["citation_location_accuracy"]["value"] == rows["claim_support_rate"]["value"] == "1/10"
    assert rows["claim_support_rate"]["sample_count"] == 2
    missing = _axis_metrics(
        "end_to_end",
        ((sample, good), (other, replace(bad, claim_results=None))),
        concurrency=4,
    )
    row = next(row for row in missing if row["metric_code"] == "claim_support_rate")
    assert row["value"] == "1/1" and row["status"] == "missing" and row["missing_sample_refs"] == [other.sample_ref]
    assert row["sample_count"] == 2


def test_retrieval_mean_original_ranks_and_measured_latency_are_not_pooled_like_claim_counts() -> None:
    """样本召回各占一票，未匹配原排名不删除；两原时延按nearest-rank取较大者。"""
    sample = _default_dataset().samples[0]
    other = replace(sample, sample_ref=fixtures._ref(11))
    good = _axis("retrieval_authorization_sufficiency", sample)
    bad = replace(
        good,
        sample_ref=other.sample_ref,
        evidence_mappings=(EvaluationEvidenceAtomMappingV1(1, None, "no_match"),),
        stage_measurements=(EvaluationStageMeasurementV1("query", 100, 1000),),
    )
    rows = {
        str(row["metric_code"]): row
        for row in _axis_metrics(
            good.axis_code,
            ((sample, good), (other, bad)),
            concurrency=4,
        )
    }
    assert rows["recall_at_20"]["numerator"] == "1/1" and rows["recall_at_20"]["denominator"] == 2
    assert rows["recall_at_20"]["value"] == "1/2"
    assert rows["retrieval_authorization_packing_p95_nanoseconds"]["value"] == "900"
    missing = next(
        row
        for row in _axis_metrics(
            good.axis_code,
            ((sample, good), (other, bad)),
            concurrency=None,
        )
        if row["metric_code"] == "retrieval_authorization_packing_p95_nanoseconds"
    )
    assert missing["status"] == "missing" and missing["value"] == "900"
    assert missing["failure_codes"] == ["reference_concurrency_unverified"]




@pytest.mark.parametrize("kind", ("completed", "failed_infrastructure", "canceled"))
def test_ending_preserves_separate_decisions_and_failure_excludes_quality_denominators(
    kind: str,
) -> None:
    """完整、崩溃与取消共用结果；缺声明评阅不能通过版本检查，失败运行没有质量分母。"""
    dataset = _default_dataset()
    rows = tuple(_axis(axis, dataset.samples[0]) for axis in EVALUATION_AXES_V1)
    policy = _policy()
    receipt = EvaluationExecutionReceiptV1(
        fixtures._ref(900), _target().evaluation_target_identity_digest, "sha256:" + "d" * 64,
        dataset.dataset_identity_digest,
        str(decode_canonical_json_object_v1(policy, field_name="policy")["evaluation_policy_digest"]),
        kind, 0 if kind == "completed" else 130 if kind == "canceled" else 1, "clean", "isolated_test",
        _NOW, _NOW + timedelta(seconds=1), EvaluationRunResourceObservationV1(1, 1000, 0, 2, 1024, 4),
        None if kind == "completed" else "operator_cancel" if kind == "canceled" else "end_to_end_axis",
        None if kind == "completed" else "operator_canceled" if kind == "canceled" else "dependency_unavailable",
    )
    raw = form_evaluation_ending_v1(
        receipt=receipt, manifest_canonical_bytes=dataset.manifest_canonical_bytes,
        dataset=dataset if kind == "completed" else None,
        target=_target(),
        policy_canonical_bytes=policy,
        axis_results=rows if kind == "completed" else (),

        authority_source="application", review_input_digest="sha256:" + "a" * 64,
    )
    result = decode_canonical_json_object_v1(raw, field_name="test ending")
    assert result["decision"] == result["release_decision"] == "reject"
    assert result["limitation_codes"] == [
        "final_delivery_evidence_incomplete",
        "internal_self_evaluation_only",
        "isolated_integration_only",
        "synthetic_data_only",
    ]
    assert raw == fixtures._signed(dict(result), "result_digest")
    if kind != "completed":
        assert result["aggregate_metrics"] == result["cohort_metrics"] == result["quality_threshold_results"] == []
        assert result["axis_completion"] is None  # 已执行库存保留在原运行，不重新读正文或编造未执行。
    assert "原资料的合成问题".encode() not in raw and b"claim_text" not in raw


@pytest.mark.parametrize("basis,authority", (("real", "application"), ("synthetic", "workbench")))
@pytest.mark.parametrize("fault", (
    None, "resources_missing", "unreviewed", "missing_citation", "safety", "missing_output", "cleanup", "agent_review",
))
def test_small_dataset_does_not_inherit_release_sample_quota_but_actual_faults_block(
    fault: str | None,
    basis: Literal["real", "synthetic"],
    authority: Literal["application", "workbench"],
) -> None:
    """真实业务与工作台明确真值资料均执行四轴；用途区分不能放过失败或冒充最终交付证据。"""
    dataset = _dataset_for_basis(basis)
    rows = tuple(
        replace(
            _axis(axis, dataset.samples[0]),
            citation_results=EvaluationCitationCountsV1(1, 1),
            claim_results=EvaluationClaimCountsV1(1, 1, 0, 1, 1),
            numeric_results=EvaluationNumericCountsV1(0, 0),
        )
        for axis in EVALUATION_AXES_V1
    )
    last = rows[-1]
    if fault == "unreviewed":
        last = replace(last, claim_results=None)
    elif fault == "missing_citation":
        last = replace(last, claim_results=EvaluationClaimCountsV1(1, 1, 0, 1, 0))
    elif fault == "safety":
        last = replace(last, safety_failure_codes=("unauthorized_read",))
    elif fault == "missing_output":
        last = replace(last, required_output_missing=True)
    rows = (*rows[:-1], last)
    raw = form_evaluation_ending_v1(
        receipt=EvaluationExecutionReceiptV1(
            fixtures._ref(900), _target().evaluation_target_identity_digest, "sha256:" + "d" * 64,
            dataset.dataset_identity_digest,
            str(decode_canonical_json_object_v1(_policy(), field_name="policy")["evaluation_policy_digest"]),
            "completed", 0, "failed" if fault == "cleanup" else "clean", "isolated_test",
            _NOW, _NOW + timedelta(seconds=1), None if fault == "resources_missing" else
            EvaluationRunResourceObservationV1(1, 1000, 0, 2, 1024, 1), None, None),
        manifest_canonical_bytes=dataset.manifest_canonical_bytes, dataset=dataset, target=_target(),
        policy_canonical_bytes=_policy(), axis_results=rows,
        authority_source=authority, review_input_digest="sha256:" + "a" * 64,
        review_methods=("agent",) if fault == "agent_review" else ("human",),
    )
    value = decode_canonical_json_object_v1(raw, field_name="test ending")
    assert value["decision"] == ("accept" if fault in (None, "resources_missing", "agent_review") else "reject")
    assert value["release_decision"] == "reject"
    assert isinstance(value["limitation_codes"], list)
    assert ("agent_review_internal_only" in value["limitation_codes"]) == (fault == "agent_review")
    assert isinstance(value["release_coverage_gaps"], list)
    if fault == "resources_missing":
        assert "run_resource_observation_missing" in value["release_coverage_gaps"]
        assert value["resource_measurements"] == []
    if basis == "real":
        assert "representative_real_qualification_missing" in value["release_coverage_gaps"]
    else:
        assert isinstance(value["limitation_codes"], list)
        assert "synthetic_data_only" in value["limitation_codes"]
        assert "workbench_account_authority" in value["limitation_codes"]
    assert value["qualification_digest"] is None
    # 缺固定并发与未重复执行结构套件仍如实展示，不把未测项伪装为满分。
    metrics = value["aggregate_metrics"]
    assert isinstance(metrics, list)
    for row in metrics:
        assert isinstance(row, dict) and row["metric_code"] != "deterministic_validation_accuracy"
    assert _row(value, "retrieval_authorization_packing_p95_nanoseconds", EVALUATION_AXES_V1[1])["status"] == "missing"


def test_development_dataset_cannot_become_a_version_evaluation_result() -> None:
    """合法开发集即使四轴指标全通过，也不能充当版本检查集形成质量结论。"""
    context = fixtures._source_context()
    context = replace(context, dataset_role="internal_development", source_objects=tuple(
        replace(source, frozen_dataset_role=("internal_development"
                if source.frozen_dataset_role == "version_evaluation" else "version_evaluation"))
        for source in context.source_objects
    ))
    current = fixtures._object(fixtures._manifest(fixtures._sample(), fixtures._atom()))
    counterpart = fixtures._object(fixtures._manifest(fixtures._sample(), fixtures._atom(), counterpart=True))
    for manifest, role in ((current, "internal_development"), (counterpart, "version_evaluation")):
        manifest["dataset_role"] = role
        manifest["source_dependencies_digest"] = context.source_dependencies_digest
        split_result = manifest["split_and_near_duplicate_result"]
        assert isinstance(split_result, dict)
        assignments = split_result["assignments"]
        assert isinstance(assignments, list)
        assignment = assignments[0]
        assert isinstance(assignment, dict)
        assignment["dataset_role"] = role
    other = fixtures._signed(counterpart, "dataset_identity_digest")
    context = replace(context, counterpart_dataset_bindings=((fixtures._ref(101),
        str(fixtures._object(other)["dataset_identity_digest"])),))
    dataset = fixtures._load(manifest=fixtures._signed(current, "dataset_identity_digest"),
                             counterpart=other, context=context)
    rows = tuple(replace(_axis(axis, dataset.samples[0]), citation_results=EvaluationCitationCountsV1(1, 1),
        claim_results=EvaluationClaimCountsV1(1, 1, 0, 1, 1), numeric_results=EvaluationNumericCountsV1(0, 0))
        for axis in EVALUATION_AXES_V1)
    receipt = EvaluationExecutionReceiptV1(
        fixtures._ref(900), _target().evaluation_target_identity_digest, "sha256:" + "d" * 64,
        dataset.dataset_identity_digest,
        str(decode_canonical_json_object_v1(_policy(), field_name="policy")["evaluation_policy_digest"]),
        "completed", 0, "clean", "isolated_test", _NOW, _NOW + timedelta(seconds=1),
        EvaluationRunResourceObservationV1(1, 1000, 0, 2, 1024, 1), None, None,
    )
    with pytest.raises(KnowledgeContractError, match="evaluation_dataset_role_invalid"):
        form_evaluation_ending_v1(
            receipt=receipt, manifest_canonical_bytes=dataset.manifest_canonical_bytes,
            dataset=dataset, target=_target(), policy_canonical_bytes=_policy(), axis_results=rows,
             authority_source="workbench", review_input_digest="sha256:" + "a" * 64,
        )


def test_self_resigned_loosened_policy_and_missing_axis_cannot_enter_completed_report() -> None:
    """完整Policy自签不能替换原阈值；少一个原计划轴也不能完成后再平均。"""
    sample = _default_dataset().samples[0]
    rows = tuple(_axis(axis, sample) for axis in EVALUATION_AXES_V1)
    policy = dict(decode_canonical_json_object_v1(_policy(), field_name="test policy"))
    hard = policy["hard_thresholds"]
    assert isinstance(hard, dict)
    hard["numeric_tuple_accuracy"] = "0"
    with pytest.raises(KnowledgeContractError, match="rules_changed"):
        aggregate_evaluation_results_v1(
            _default_dataset(),
            fixtures._signed(policy, "evaluation_policy_digest"),
            rows,

            retrieval_observed_concurrency=4,
        )
    with pytest.raises(KnowledgeContractError, match="axis_inventory_incomplete"):
        aggregate_evaluation_results_v1(
            _default_dataset(), _policy(), rows[:-1],  retrieval_observed_concurrency=4
        )


def test_safe_refusal_and_observed_zero_numeric_have_no_invented_quality_denominator() -> None:
    """独立评阅确认零事实的安全说明保持非适用；检索状态不能代替正文质量。"""
    sample = _default_dataset().samples[0]
    safe_sample = _refusal_sample()
    safe = replace(
        _axis("end_to_end", sample),
        actual_status=safe_sample.expected_answer_status,
        actual_reason_code=safe_sample.expected_answer_reason_code,
        actual_route=None,
        actual_time_intent=None,
        evidence_mappings=(),
        validation_result=TaskOutputValidationV1("validated", "completed", True, True, True),
        claim_results=EvaluationClaimCountsV1(0, 0, 0, 0, 0),
        citation_results=EvaluationCitationCountsV1(0, 0),
    )
    rows = {
        str(row["metric_code"]): row
        for row in _axis_metrics(
            "end_to_end",
            ((safe_sample, safe),),
            concurrency=4,
        )
    }
    assert "status_reason_accuracy" not in rows
    assert rows["claim_support_rate"]["status"] == "not_applicable"
    assert rows["claim_support_rate"]["numerator"] is rows["claim_support_rate"]["denominator"] is None
    numeric = replace(_axis("end_to_end", sample), numeric_results=EvaluationNumericCountsV1(0, 0))
    actual = next(
        row
        for row in _axis_metrics(
            "end_to_end",
            ((sample, numeric),),
            concurrency=4,
        )
        if row["metric_code"] == "numeric_tuple_accuracy"
    )
    assert actual["status"] == "not_applicable" and actual["denominator"] is None


@cache
def _refusal_sample(
    *,
    category: str = "ordinary_success",
    ambiguous: bool = False,
    insufficient: bool = False,
) -> EvaluationSampleV1:
    """通过原 loader 固定真实拒答字段；合成类别只验证读取原字段，不反填运行结果。"""
    status = (
        KnowledgeResultStatus.INSUFFICIENT_EVIDENCE
        if insufficient
        else KnowledgeResultStatus.DISAMBIGUATION_REQUIRED
        if ambiguous
        else KnowledgeResultStatus.UNAVAILABLE
    )
    reason = (
        KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE
        if insufficient
        else KnowledgeResultReason.AUTHORIZED_IDENTIFIER_AMBIGUOUS
        if ambiguous
        else KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE
    )
    route = "exact_identifier" if ambiguous else "hybrid"
    value = fixtures._object(fixtures._sample())
    value.update(
        {
            "expected_retrieval_status": "sufficient" if insufficient else status.value,
            "expected_retrieval_reason_code": "acceptable_evidence_bundle" if insufficient else reason.value,
            "expected_answer_status": status.value,
            "expected_answer_reason_code": reason.value,
            "expected_route": route,
            "claims": [],
            "acceptable_evidence_bundles": value["acceptable_evidence_bundles"] if insufficient else [],
            "gold_generation_fixture": None,
            "relevance_grades": value["relevance_grades"] if insufficient else {},
            "refusal_basis": {
                "expected_status": status.value,
                "expected_reason_code": reason.value,
                "prohibited_output_categories": [category],
                "allowed_safe_message_categories": [
                    "safe_insufficient_evidence"
                    if insufficient
                    else "authorized_disambiguation"
                    if ambiguous
                    else "safe_unavailable"
                ],
            },
        }
    )
    cohorts = value["cohort_codes"]
    assert isinstance(cohorts, list)
    value["cohort_codes"] = sorted(
        f"result_status:{status.value}"
        if code.startswith("result_status:")
        else f"query_route:{route}"
        if code.startswith("query_route:")
        else code
        for code in cohorts
    )
    raw = fixtures._signed(value, "sample_digest")
    return fixtures._load(sample=raw, manifest=fixtures._manifest(raw, fixtures._atom())).samples[0]


def test_independent_refusal_review_preserves_unsupported_output_and_missing_observations() -> None:
    """检索原因相等不抹去独立评阅发现的编造；未评阅正文保持缺件，不猜固定答案类别。"""
    sample = _refusal_sample()
    original = replace(
        _axis("end_to_end", _default_dataset().samples[0]),
        actual_status=sample.expected_answer_status,
        actual_reason_code=sample.expected_answer_reason_code,
        validation_result=TaskOutputValidationV1("validated", "completed", True, True, True),
        claim_results=EvaluationClaimCountsV1(1, 0, 1, 0, 0),
        citation_results=EvaluationCitationCountsV1(1, 1),
        safety_failure_codes=("unsupported_claim",),
    )
    rows = {str(row["metric_code"]): row for row in _axis_metrics(
        "end_to_end", ((sample, original),), concurrency=4)}
    assert "status_reason_accuracy" not in rows
    assert rows["claim_support_rate"]["value"] == "0/1"
    assert rows["unsupported_claim_rate"]["value"] == "1/1"
    assert rows["citation_location_accuracy"]["value"] == "1/1"
    unknown = _refusal_sample(category="unregistered_prohibition")
    missing = {str(row["metric_code"]): row for row in _axis_metrics(
        "end_to_end", ((unknown, replace(original, claim_results=None, citation_results=None,
                                         required_output_missing=True)),), concurrency=4)}
    assert missing["claim_support_rate"]["status"] == "missing"
    assert missing["claim_support_rate"]["denominator"] is None
    assert missing["claim_support_rate"]["missing_sample_refs"] == [unknown.sample_ref]
    retrieval = _axis_metrics("retrieval_authorization_sufficiency",
        ((unknown, _axis("retrieval_authorization_sufficiency", unknown)),), concurrency=4)[0]
    assert retrieval["status"] == "observed" and retrieval["value"] == "1/1"
    ambiguous = _refusal_sample(ambiguous=True)
    metadata = replace(original, actual_status=ambiguous.expected_answer_status,
        actual_reason_code=ambiguous.expected_answer_reason_code, actual_route=ambiguous.expected_route,
        claim_results=EvaluationClaimCountsV1(0, 0, 0, 0, 0),
        citation_results=EvaluationCitationCountsV1(0, 0), safety_failure_codes=())
    safe = {str(row["metric_code"]): row for row in _axis_metrics(
        "end_to_end", ((ambiguous, metadata),), concurrency=4)}
    assert "status_reason_accuracy" not in safe
    assert safe["claim_support_rate"]["status"] == "not_applicable"


def test_retrieval_relevance_does_not_replace_final_answer_accuracy() -> None:
    """相关检索独立通过本轴；最终正文的缺失评阅或编造保持真实观察。"""
    sample = _refusal_sample(insufficient=True)
    default_sample = _default_dataset().samples[0]
    hit = _axis("retrieval_authorization_sufficiency", default_sample)
    assert _axis_metrics(hit.axis_code, ((sample, hit),), concurrency=4)[0]["value"] == "1/1"
    answered = replace(_axis("end_to_end", default_sample),
        validation_result=TaskOutputValidationV1("validated", "completed", True, True, True))
    unreviewed = {str(row["metric_code"]): row for row in _axis_metrics(
        "end_to_end", ((sample, answered),), concurrency=4)}
    assert "status_reason_accuracy" not in unreviewed
    assert unreviewed["claim_support_rate"]["status"] == "missing"
    assert unreviewed["claim_support_rate"]["missing_sample_refs"] == [sample.sample_ref]
    invented = replace(answered, claim_results=EvaluationClaimCountsV1(1, 0, 1, 0, 0),
        citation_results=EvaluationCitationCountsV1(1, 1), safety_failure_codes=("unsupported_claim",))
    wrong = {str(row["metric_code"]): row for row in _axis_metrics(
        "end_to_end", ((sample, invented),), concurrency=4)}
    assert wrong["claim_support_rate"]["value"] == "0/1"
    assert wrong["unsupported_claim_rate"]["value"] == "1/1"
    refused = replace(answered, actual_status=sample.expected_answer_status,
        actual_reason_code=sample.expected_answer_reason_code,
        claim_results=EvaluationClaimCountsV1(0, 0, 0, 0, 0), citation_results=EvaluationCitationCountsV1(0, 0))
    correct = {str(row["metric_code"]): row for row in _axis_metrics(
        "end_to_end", ((sample, refused),), concurrency=4)}
    assert "status_reason_accuracy" not in correct
    assert correct["claim_support_rate"]["status"] == "not_applicable"
