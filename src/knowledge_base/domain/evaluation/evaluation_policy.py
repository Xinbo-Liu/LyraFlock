"""完整评测策略原对象的身份与充分性投影；指标计算仍归离线评测器。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QuerySufficiencyThresholdsV1

_FIELDS = frozenset({
    "schema_version", "axis_codes", "sample_contract_code", "metric_definitions", "hard_thresholds",
    "quality_thresholds", "required_cohorts", "sufficiency", "statistical_rules", "evaluator_artifact_digest",
    "randomness_settings", "reference_environment", "evaluation_policy_digest", "decision_scopes",
})


def read_evaluation_policy_object_v1(payload: bytes) -> Mapping[str, object]:
    """只接闭集规范字节，自摘要排除自身；不依据本次评测结果改政策。

    参数:
        payload（bytes）表示安装器与离线执行器共用的完整规范政策原字节。

    返回:
        Mapping[str, object]: 已核字段、自摘要及充分性结构的完整原对象。
    """
    policy = decode_canonical_json_object_v1(payload, field_name="evaluation_policy")
    if (set(policy) != _FIELDS or policy.get("schema_version") != "kb.evaluation-policy/1"
            or policy.get("sample_contract_code") != "KB-EVAL-002"):
        raise KnowledgeContractError("evaluation policy fields invalid")
    identity = {key: value for key, value in policy.items() if key != "evaluation_policy_digest"}
    if policy["evaluation_policy_digest"] != "sha256:" + hashlib.sha256(canonical_json_bytes_v1(identity)).hexdigest():
        raise KnowledgeContractError("evaluation policy digest mismatch")
    sufficiency = policy.get("sufficiency")
    if (not isinstance(sufficiency, dict) or set(sufficiency) != {"policy", "threshold_values"}
            or not isinstance(sufficiency["policy"], dict) or not isinstance(sufficiency["threshold_values"], dict)):
        raise KnowledgeContractError("evaluation policy sufficiency invalid")
    try:
        QuerySufficiencyThresholdsV1.from_verified_evidence(sufficiency["threshold_values"])
    except KnowledgeQueryFailure as exc:
        raise KnowledgeContractError("evaluation policy thresholds invalid") from exc
    return policy


def require_evaluation_sufficiency_v1(
    policy: Mapping[str, object], *, candidate_sufficiency: Mapping[str, object],
    threshold_values: Mapping[str, object],
) -> None:
    """核对政策的充分性规则与同次候选、入口固定阈值一致。

    参数:
        policy（Mapping[str, object]）表示已经核过完整规范字节与自摘要的原政策。
        candidate_sufficiency（Mapping[str, object]）表示当前候选锁内完整充分性规则。
        threshold_values（Mapping[str, object]）表示本次入口所用的固定充分性阈值。
    """
    if policy["sufficiency"] != {"policy": candidate_sufficiency, "threshold_values": threshold_values}:
        raise KnowledgeContractError("evaluation policy differs from candidate or actual calibration")
