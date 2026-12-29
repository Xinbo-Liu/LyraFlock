"""核对中立生成合同、公共空间与开发策略的跨对象关系。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from scripts.docs.knowledge_base.candidate.access_policy_contracts import (
    validate_acl_contract,
    validate_knowledge_space_contract,
    validate_writer_attempt_runtime_contract,
)
from scripts.docs.knowledge_base.candidate.generation_contracts import validate_generation_contract
from scripts.docs.knowledge_base.candidate.local_command_access import validate_local_command_access
from scripts.docs.knowledge_base.candidate.operational_bindings import validate_operational_bindings
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    json_values_equal_exact_type,
    require_mapping,
    require_unique_string_set,
)


def _validate_public_knowledge(fixed_policies: Mapping[str, Any]) -> None:
    """公共查询按空间和会话身份隔离，不要求开发数据集作为运行许可。"""

    policy = require_mapping(fixed_policies.get("public_knowledge"), label="fixed_policies/public_knowledge")
    expected_public_partition = {
        "classification_code": "public",
        "material_policy_code": "space_authenticated",
        "cross_audience_query_allowed": False,
        "scope_widening_allowed": False,
        "query_scope_preference_source": "authenticated_session_creation",
        "query_scope_preference_persistence": "application_conversation_v8_immutable",
        "private_precondition_code": "trusted_organization_unique_mapping",
        "public_precondition_code": "authenticated_and_public_space_available",
    }
    expected_fields = {"space_scope_schema_id", "audience_codes", "public_partition"}
    if set(policy) != expected_fields:
        raise KnowledgeContractError("公共与私有知识策略字段固定集合不一致")
    if policy.get("space_scope_schema_id") != "KnowledgeScopeV1":
        raise KnowledgeContractError("公共与私有知识策略必须绑定 KnowledgeScopeV1")
    if require_unique_string_set(policy.get("audience_codes"), label="public_knowledge/audience_codes") != {
        "organization_private",
        "platform_public",
    }:
        raise KnowledgeContractError("知识分区受众必须保持组织私有与平台公共二值固定集合")
    public_partition = require_mapping(policy.get("public_partition"), label="public_knowledge/public_partition")
    if not json_values_equal_exact_type(public_partition, expected_public_partition):
        raise KnowledgeContractError("公共分区分类、查询范围或禁止跨受众扩权合同不一致")

def _validate_sufficiency_threshold_binding(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """要求校准记录保存语义相关性阈值；名次与数量不作为证据准入阈值。"""

    sufficiency = require_mapping(fixed_policies.get("sufficiency"), label="fixed_policies/sufficiency")
    contract = require_mapping(
        sufficiency.get("threshold_runtime_contract"),
        label="sufficiency/threshold_runtime_contract",
    )
    expected_fields = ["best_dense_cosine"]
    expected_contract = {
        "binding_id": "first-release-sufficiency-thresholds",
        "blocking_gate_id": "KB-SUFFICIENCY-CALIBRATION-01",
        "threshold_value_fields": expected_fields,
        "score_evidence_scope": "packed_authorized_evidence_only",
        "decision_scope": "authorized_retrieval_candidates",
        "selection_code": "labeled_sufficient_hybrid_minimum_dense_cosine",
        "replay_contract": {
            "replay_all_development_samples_required": True, "safety_hard_failure_count_required": 0,
        },
        "empty_or_missing_value_code": "no_verification_record_execution_blocked",
        "value_encoding_code": "exact_feature_spec_type_and_domain",
        "verification_record_evidence_pointer": "/evidence/threshold_values",
        "gate_consumer_code": "require_complete_threshold_map_and_zero_safety_hard_failures",
        "query_consumer_code": "development_evaluation_only",
    }
    if not json_values_equal_exact_type(contract, expected_contract):
        raise KnowledgeContractError("开发充分性阈值必须由唯一确定算法产生，正式查询不得消费")
    binding = require_mapping(
        require_mapping(root.get("derived_bindings"), label="derived_bindings").get(contract["binding_id"]),
        label="derived_bindings/first-release-sufficiency-thresholds",
    )
    evidence_fields = require_unique_string_set(
        binding.get("required_evidence_fields"),
        label="first-release-sufficiency-thresholds/required_evidence_fields",
    )
    if "threshold_values" not in evidence_fields or "threshold_values_digest" in evidence_fields:
        raise KnowledgeContractError("充分性校准验证记录必须保存完整阈值对象，不能只保存摘要")
    feature_specs = require_mapping(sufficiency.get("feature_specs"), label="sufficiency/feature_specs")
    for field in ("best_rrf_score", "best_lexical_rank"):
        spec = require_mapping(feature_specs.get(field), label=f"feature_specs/{field}")
        if spec.get("role") != "observation_only" or set(spec) & {"threshold", "operator", "monotone_direction"}:
            raise KnowledgeContractError("通道名次仅用于排序和观察，不能登记为证据准入阈值")
    for field in expected_fields:
        if "threshold" in require_mapping(feature_specs.get(field), label=f"feature_specs/{field}"):
            raise KnowledgeContractError("数值充分性阈值只能来自已验证校准记录，策略不得保存第二份值")


def validate_policy_bindings(root: Mapping[str, Any]) -> None:
    """执行当前合同的生成、公共种子、管理授权与运行策略跨对象关系校验。

    参数:
        root（Mapping[str, Any]）表示已通过当前候选锁结构检查的完整机器对象。
    """

    fixed_policies = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    validate_knowledge_space_contract(fixed_policies)
    validate_acl_contract(fixed_policies)
    validate_local_command_access(root, fixed_policies)
    generation = require_mapping(fixed_policies.get("generation"), label="fixed_policies/generation")
    validate_generation_contract(generation)
    _validate_public_knowledge(fixed_policies)
    _validate_sufficiency_threshold_binding(root, fixed_policies)
    validate_writer_attempt_runtime_contract(fixed_policies)
    validate_operational_bindings(root, fixed_policies)
