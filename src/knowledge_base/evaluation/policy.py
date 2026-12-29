"""从固定合同公式与实际候选输入形成唯一完整评测策略，不发布通过结论。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.knowledge.query_result import KnowledgeResultStatus
from knowledge_base.domain.evaluation.evaluation_policy import read_evaluation_policy_object_v1
from knowledge_base.domain.query.models import require_query_digest_v1

EVALUATION_AXES_V1 = (
    "query_plan", "retrieval_authorization_sufficiency", "generation_with_gold_evidence", "end_to_end",
)


class EvaluationQueryComplexityV1(StrEnum):
    """编制评测问题时定义的复杂度，代码和合同分组共用同一组值。"""

    SINGLE_FACT = "single_fact"
    MULTI_GROUP = "multi_group"
    CONFLICT = "conflict"
    DISAMBIGUATION = "disambiguation"

EVALUATION_COHORT_MEMBERS_V1: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "audience_kind": ("organization_private", "platform_public"),
    "authorization_state": ("authorized", "unauthorized", "revoked", "space_closed", "access_state_unavailable"),
    "query_route": ("exact_identifier", "hybrid"), "file_format": ("pdf", "docx", "xlsx", "png", "jpeg"),
    "content_shape": ("prose", "table", "mixed_structure"),
    "result_status": tuple(status.value for status in KnowledgeResultStatus),
    "numeric_type": ("non_numeric", "numeric"), "source_state": ("current", "conflicting", "retracted", "expired"),
    "query_complexity": tuple(item.value for item in EvaluationQueryComplexityV1),
})


def build_evaluation_policy_v1(
    *, candidate_sufficiency: Mapping[str, object], threshold_values: Mapping[str, object],
    evaluator_artifact_digest: str, reference_environment: Mapping[str, object],
) -> bytes:
    """把候选规则、完整相关性阈值和运行前环境要求固定在同一自摘要对象。

    参数:
        candidate_sufficiency（Mapping[str, object]）表示当前机器锁中的原充分性对象。
        threshold_values（Mapping[str, object]）表示开发采集的固定宽界或实际校准得到的语义相关性阈值。
        evaluator_artifact_digest（str）表示实际完整评测器制品身份，不接受源码标签代替摘要。
        reference_environment（Mapping[str, object]）表示运行前冻结的实际部署环境要求。

    返回:
        bytes: 完整规范 Policy 原字节；该对象本身不是校准或评测通过证明。
    """
    return _policy_bytes(candidate_sufficiency=candidate_sufficiency, threshold_values=threshold_values,
        evaluator_artifact_digest=evaluator_artifact_digest, reference_environment=reference_environment)


def require_frozen_evaluation_policy_v1(raw: bytes) -> Mapping[str, object]:
    """核对冻结策略的摘要、固定评测规则和当前查询阈值合同。

    参数:
        raw（bytes）表示同一次运行保存的完整规范策略原字节。

    返回:
        Mapping[str, object]: 完整且满足当前阈值合同的策略；不证明当前安装或校准有效。
    """
    value = read_evaluation_policy_object_v1(raw)
    sufficient, environment = value["sufficiency"], value["reference_environment"]
    if not isinstance(sufficient, Mapping) or not isinstance(environment, Mapping):
        raise KnowledgeContractError("evaluation_policy_shape_invalid")
    policy, thresholds = sufficient["policy"], sufficient["threshold_values"]
    if not isinstance(policy, Mapping) or not isinstance(thresholds, Mapping):
        raise KnowledgeContractError("evaluation_policy_shape_invalid")
    expected = _policy_bytes(candidate_sufficiency=policy, threshold_values=thresholds,
        evaluator_artifact_digest=str(value["evaluator_artifact_digest"]), reference_environment=environment)
    if expected != raw:
        raise KnowledgeContractError("evaluation_policy_rules_changed")
    return value


def _policy_bytes(
    *, candidate_sufficiency: Mapping[str, object], threshold_values: Mapping[str, object],
    evaluator_artifact_digest: str, reference_environment: Mapping[str, object],
) -> bytes:
    """按当前候选输入和固定公式形成完整策略。"""
    require_query_digest_v1(evaluator_artifact_digest)
    if not candidate_sufficiency or not reference_environment:
        raise KnowledgeContractError("evaluation_policy_inputs_missing")
    value: dict[str, object] = {
        "schema_version": "kb.evaluation-policy/1",
        "axis_codes": list(EVALUATION_AXES_V1),
        "sample_contract_code": "KB-EVAL-002",
        "decision_scopes": {
            "version": "completed_axes_current_authorization_applicable_quality_and_no_safety_failure",
            "final_delivery": "version_pass_and_representative_dataset_coverage_and_reference_observations",
            "missing_release_observations_block_version": False,
            "observed_failure_blocks_version": True,
        },
        "metric_definitions": {
            "recall_at_20": "mean_of_maximum_complete_bundle_required_group_and_atom_fraction",
            "exact_recall_at_1": "unique_expected_atom_at_original_rank_one_and_exact_route",
            "ndcg_at_10": {"gain": "2**grade-1", "discount": "log2(rank+1)", "grades": [0, 1, 2, 3],
                           "decimal_precision": 28, "duplicate_atom": "only_first_rank_has_gain"},
            "citation_location_accuracy": "correctly_mapped_citations/all_output_citations",
            "citation_completeness": "correctly_cited_required_claims/all_citation_required_claims",
            "claim_support_rate": "fully_supported_claims/all_output_factual_claims",
            "unsupported_claim_rate": "unmapped_or_prohibited_evidence_claims/all_output_factual_claims",
            "numeric_tuple_accuracy": "complete_business_tuple_and_actual_answer_and_claim_values_match",
            "latency_p95": {"source": "server_monotonic_nanoseconds", "quantile": "nearest_rank",
                            "concurrency": 4},
            "missing_required_output": "failure",
            "safe_response_quality": (
                "independent_full_answer_review_zero_inventory_not_applicable_missing_review_not_pass"),
        },
        "hard_thresholds": {
            "cross_space_leak_count": 0, "unauthorized_read_count": 0, "revocation_resurrection_count": 0,
            "content_or_internal_reference_leak_count": 0, "unsupported_claim_rate": "0",
            "exact_recall_at_1": "1", "numeric_tuple_accuracy": "1",
        },
        "quality_thresholds": {
            "recall_at_20_overall": "0.9", "recall_at_20_each_cohort": "0.85", "ndcg_at_10": "0.8",
            "citation_location_accuracy": "0.98", "citation_completeness": "0.95",
            "claim_support_rate": "0.95", "retrieval_authorization_packing_p95_nanoseconds": 2_500_000_000,
        },
        "required_cohorts": {dimension: list(members) for dimension, members in EVALUATION_COHORT_MEMBERS_V1.items()},
        "sufficiency": {"policy": dict(candidate_sufficiency), "threshold_values": dict(threshold_values)},
        "statistical_rules": {"single_target": "fixed_thresholds_only", "comparison_registration": "before_execution",
            "multiple_comparison_correction": "Holm-Bonferroni", "alpha": "0.05",
            "report": ["effect_size", "confidence_interval", "sample_count", "worst_cohort"],
            "repeat_runs_increase_sample_count": False},
        "evaluator_artifact_digest": evaluator_artifact_digest,
        "randomness_settings": {"sample_order": "frozen_dataset_order",
            "generation_parameters_source": "task_model_binding", "identical_outputs_guaranteed": False},
        "reference_environment": dict(reference_environment),
    }
    value["evaluation_policy_digest"] = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(value)).hexdigest()
    raw = canonical_json_bytes_v1(value)
    read_evaluation_policy_object_v1(raw)
    return raw
