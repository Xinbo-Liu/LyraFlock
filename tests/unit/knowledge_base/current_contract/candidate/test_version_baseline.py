"""验证知识合同基线只有一套输入、摘要闭包和复用入口。"""

from __future__ import annotations

from typing import Any

import pytest

from scripts.docs.knowledge_base.candidate.entrypoint_layout import (
    require_candidate_naming_profile,
)
from scripts.docs.knowledge_base.candidate.version_baseline import validate_version_baseline_contract
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError


def _original_input_consumer(document: dict[str, Any], role: str) -> dict[str, Any]:
    """选择本回归涉及的已批准的备份、评测和校准输入，不从候选声明发现额外消费者。

    参数:
        document（dict[str, Any]）表示本次独立候选克隆。
        role（str）表示参数化节点固定的备份、评测或校准用途。

    返回:
        dict[str, Any]: 原任务配置对象，用于单点挂载变异。
    """
    policies = document["fixed_policies"]
    if role == "backup":
        result = policies["recovery"]["backup_pipeline"]["task_profiles"]["kb-backup-once"]
    else:
        result = policies["version_evaluation"]["execution"][
            "calibration_inputs" if role == "calibration" else "task_profile"]
    assert isinstance(result, dict)
    return result


@pytest.mark.parametrize("role", ("backup", "evaluation", "calibration"))
def test_baseline_input_authority_does_not_depend_on_mount_array_position(
    candidate_document: dict[str, Any], role: str,
) -> None:
    """基线检查只负责精确文件和消费角色；任务完整配置的顺序仍由其所有者检查。

    参数:
        candidate_document（dict[str, Any]）表示本次只重排挂载数组的候选克隆。
        role（str）表示原件消费用途。
    """
    _original_input_consumer(candidate_document, role)["read_only_mounts"].reverse()
    validate_version_baseline_contract(
        candidate_document["fixed_policies"], document_version=candidate_document["document_version"],
    )


@pytest.mark.parametrize("role", ("backup", "evaluation", "calibration"))
@pytest.mark.parametrize("mutation", ("duplicate", "other_field", "parent"))
def test_approved_baseline_consumer_cannot_expand_its_mount_authority(
    candidate_document: dict[str, Any], role: str, mutation: str,
) -> None:
    """批准角色不能重复挂原件、经父目录扩大读取或在任意字段借用文件路径。

    参数:
        candidate_document（dict[str, Any]）表示仅改变一个消费边界的独立候选克隆。
        role（str）表示备份、评测或校准用途。
        mutation（str）表示原件重复、额外字段或父目录暴露的具体故障。
    """
    consumer = _original_input_consumer(candidate_document, role)
    if mutation == "duplicate":
        consumer["read_only_mounts"].append("//etc/lyraflock-kb/candidate-lock.json")
    elif mutation == "other_field":
        consumer["extra_source"] = "/etc/lyraflock-kb/candidate-lock.json"
    else:
        consumer["read_only_mounts"].append("/etc/lyraflock-kb")
    with pytest.raises(KnowledgeContractError):
        validate_version_baseline_contract(
            candidate_document["fixed_policies"], document_version=candidate_document["document_version"],
        )


def test_real_version_baseline_contract_is_closed(candidate_document: dict[str, Any]) -> None:
    """真实候选锁须登记只读来源、运行记录与构建受理等消费入口。"""

    validate_version_baseline_contract(
        candidate_document["fixed_policies"],
        document_version=candidate_document["document_version"],
    )


@pytest.mark.parametrize(
    "mutation",
    (
        "manifest_path",
        "resolver_entrypoint",
        "hidden_network_boundary",
        "version_selector",
        "caller_digest",
        "candidate_manifest_binding",
        "failure_code",
        "consumer",
        "binding_ref",
        "probe_ref",
        "task_ref",
        "deployment_ref",
        "candidate_mount",
        "contract_parent_mount",
        "double_slash_manifest_mount",
        "projection_mount",
        "projection_parent_mount",
        "service_ref",
    ),
)
def test_version_baseline_rejects_parallel_or_unbound_resolution(
    mutation: str,
    candidate_document: dict[str, Any],
) -> None:
    """路径、版本来源、摘要关系或任一使用方脱离唯一解析器都必须失败。"""

    document = candidate_document
    profile = require_candidate_naming_profile(document["document_version"])
    policies = document["fixed_policies"]
    baseline = policies["version_baseline"]
    if mutation == "manifest_path":
        baseline["version_manifest_source"] = "/tmp/caller-manifest.txt"
    elif mutation == "resolver_entrypoint":
        baseline["resolver_entrypoint"] = (
            "safe_upstream.knowledge_base.version_baseline:resolve_knowledge_contract_baseline_v1"
        )
    elif mutation == "hidden_network_boundary":
        policies["deployment"]["no_host_ports"] = "safe_upstream.knowledge_base.parallel_resolver"
    elif mutation == "version_selector":
        baseline["version_selector_code"] = "caller.document_version"
    elif mutation == "caller_digest":
        baseline["caller_supplied_version_or_digest_forbidden"] = False
    elif mutation == "candidate_manifest_binding":
        baseline["candidate_lock_manifest_binding_code"] = "trust_loaded_candidate_lock"
    elif mutation == "failure_code":
        baseline["resolution_failure_codes"].remove("candidate_lock_digest_mismatch")
    elif mutation == "consumer":
        baseline["consumer_codes"].append("parallel_custom_resolver")
    elif mutation == "binding_ref":
        policies[profile.binding_verification_policy_key]["version_baseline_policy_ref"] = (
            f"#/fixed_policies/{profile.binding_verification_policy_key}"
        )
    elif mutation == "probe_ref":
        policies["binding_probe_registry"]["execution_contract"]["version_baseline_policy_ref"] = "caller"
    elif mutation == "task_ref":
        policies[profile.task_policy_key]["version_baseline_policy_ref"] = f"#/fixed_policies/{profile.task_policy_key}"
    elif mutation == "deployment_ref":
        policies["deployment"]["version_baseline_policy_ref"] = "#/fixed_policies/deployment"
    elif mutation == "candidate_mount":
        policies["deployment"]["operation_task_profiles"]["kb-qdrant-control-once"]["read_only_mounts"] = [
            "/etc/lyraflock-kb/candidate-lock.json"
        ]
    elif mutation == "contract_parent_mount":
        policies["deployment"]["operation_task_profiles"]["kb-qdrant-control-once"]["read_only_mounts"] = [
            "/etc/lyraflock-kb"
        ]
    elif mutation == "double_slash_manifest_mount":
        policies["deployment"]["operation_task_profiles"]["kb-qdrant-control-once"]["read_only_mounts"] = [
            "//etc/lyraflock-kb/SHA256SUMS.txt"
        ]
    elif mutation == "projection_mount":
        policies["deployment"]["operation_task_profiles"]["kb-qdrant-control-once"]["read_only_mounts"] = [
            "/run/lyraflock-kb/version-baseline.json"
        ]
    elif mutation == "projection_parent_mount":
        policies["deployment"]["operation_task_profiles"]["kb-qdrant-control-once"]["read_only_mounts"] = [
            "/run/lyraflock-kb"
        ]
    else:
        policies["deployment"]["services"]["kb-qdrant-control-once"]["version_baseline_policy_ref"] = (
            "#/fixed_policies/version_baseline"
        )

    with pytest.raises(KnowledgeContractError):
        validate_version_baseline_contract(policies, document_version=document["document_version"])
