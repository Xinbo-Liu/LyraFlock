"""验证当前一次性任务结果只能经独立核验后驱动控制面状态。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from scripts.docs.knowledge_base.candidate.task_receipts import validate_task_receipts
from scripts.docs.knowledge_base.candidate.validator import validate_candidate_lock
from scripts.docs.knowledge_base.schema.primitives import (
    ContractOwnerRecord,
    KnowledgeContractError,
    encode_json_object,
    resolve_json_pointer,
)


def test_current_task_results_close(
    candidate_document: dict[str, Any],
) -> None:
    """当前任务结果 profile 与真实任务引用必须形成闭集。"""

    validate_task_receipts(candidate_document["fixed_policies"])


@pytest.mark.parametrize(
    "mutation",
    (
        "envelope_field_missing",
        "version_manifest_source_drift",
        "record_digest_promoted_to_evidence",
        "worker_result_trusted",
        "predicate_field_missing",
        "verifier_not_controlled",
        "recomputed_result_missing",
        "dangling_profile_reference",
    ),
)
def test_task_result_bypass_fails(
    mutation: str,
    candidate_document: dict[str, Any],
) -> None:
    """关键来源、独立核验或引用闭包任一被破坏都必须失败关闭。"""

    document = candidate_document
    policies = document["fixed_policies"]
    task_result = policies["task_result"]
    profile = task_result["profiles"]["qdrant-control"]
    qdrant_task = policies["deployment"]["operation_task_profiles"][
        "kb-qdrant-control-once"
    ]

    if mutation == "envelope_field_missing":
        task_result["required_envelope_fields"].remove("producer_artifact_digest")
    elif mutation == "version_manifest_source_drift":
        version_manifest = next(
            item
            for item in task_result["field_contracts"]
            if item["field"] == "version_manifest_digest"
        )
        version_manifest["source_code"] = "worker_reported_digest"
    elif mutation == "record_digest_promoted_to_evidence":
        task_result["record_digest_role"] = "success_evidence"
    elif mutation == "worker_result_trusted":
        task_result["control_plane_acceptance"]["worker_result_sufficient"] = True
    elif mutation == "predicate_field_missing":
        profile["success_predicate"].pop()
    elif mutation == "verifier_not_controlled":
        task_result["independent_verifier_module"] = (
            "safe_upstream.knowledge_base.producer_result_verification"
        )
    elif mutation == "recomputed_result_missing":
        profile["independent_verification"]["recomputed_result_fields"].pop()
    else:
        qdrant_task["task_result_profile_id"] = "missing-profile"

    with pytest.raises(KnowledgeContractError):
        validate_task_receipts(policies)


@pytest.mark.parametrize("task_code", ("other-task", None, 1, ""))
def test_explicit_task_identity_cannot_be_overridden_by_its_path(
    task_code: object, candidate_document: dict[str, Any],
) -> None:
    """物理键名正确也不能遮蔽显式任务身份冲突或非法类型。"""

    policies = candidate_document["fixed_policies"]
    policies["deployment"]["operation_task_profiles"]["kb-qdrant-control-once"]["task_code"] = task_code
    with pytest.raises(KnowledgeContractError):
        validate_task_receipts(policies)


@pytest.mark.parametrize("location", ("suffix", "ancestor", "escaped-key"))
def test_implicit_task_identity_requires_the_exact_owning_key(
    location: str, candidate_document: dict[str, Any],
) -> None:
    """没有显式任务码时只认完整直接所属键，不接受前缀、祖先或含斜杠的伪路径。"""

    policies = candidate_document["fixed_policies"]
    profiles = policies["recovery"]["repository_maintenance_task_profiles"]
    code = "kb-backup-retention-once"
    task = profiles.pop(code)
    if location == "suffix":
        profiles[code + "-unrelated"] = task
    elif location == "ancestor":
        profiles[code] = {"unrelated": task}
    else:
        profiles[code + "/unrelated"] = task
    with pytest.raises(KnowledgeContractError):
        validate_task_receipts(policies)


def test_task_identity_does_not_depend_on_parent_directory_names(candidate_document: dict[str, Any]) -> None:
    """部署指针同步重定向后，显式任务可用任意键，隐式任务可更换父目录。"""

    policies = candidate_document["fixed_policies"]
    source = policies["deployment"]["operation_task_profiles"]
    policies["relocated_task"] = source.pop("kb-qdrant-control-once")
    profiles = policies["recovery"].pop("repository_maintenance_task_profiles")
    policies["relocated_maintenance"] = profiles
    services = policies["deployment"]["services"]
    services["kb-qdrant-control-once"]["task_profile_ref"] = "#/fixed_policies/relocated_task"
    for code in profiles:
        services[code]["task_profile_ref"] = f"#/fixed_policies/relocated_maintenance/{code}"
    validate_task_receipts(policies)


@pytest.mark.parametrize("profile_id", ("qdrant-control", "backup-retention"))
@pytest.mark.parametrize("identity", ("explicit", "owning-key"))
def test_result_reference_must_belong_to_the_deployed_task(
    profile_id: str, identity: str, candidate_document: dict[str, Any],
) -> None:
    """同身份影子节点不能替代部署任务持有结果引用，显式和隐式身份均不能绕过。"""

    policies = candidate_document["fixed_policies"]
    code = policies["task_result"]["profiles"][profile_id]["task_code"]
    pointer = policies["deployment"]["services"][code]["task_profile_ref"]
    task = resolve_json_pointer(candidate_document, pointer)
    detached = {"task_result_profile_id": task.pop("task_result_profile_id")}
    if identity == "explicit":
        detached["task_code"] = code
    policies["detached_results"] = {code: detached}
    with pytest.raises(KnowledgeContractError, match="实际部署任务"):
        validate_task_receipts(policies)


def test_full_candidate_rejects_result_binding_moved_out_of_the_deployed_task(
    candidate_document: dict[str, Any],
    owner_context: tuple[Mapping[str, ContractOwnerRecord], Mapping[str, frozenset[str]]],
) -> None:
    """完整候选即使保留合法部署指针，也不能接受只在影子节点上登记的结果合同。"""

    policies = candidate_document["fixed_policies"]
    task = policies["deployment"]["operation_task_profiles"]["kb-qdrant-control-once"]
    policies["deployment"]["detached_result_binding"] = {
        "task_code": task["task_code"],
        "task_result_profile_id": task.pop("task_result_profile_id"),
    }
    owners, owner_targets = owner_context
    with pytest.raises(KnowledgeContractError, match="实际部署任务"):
        validate_candidate_lock(
            encode_json_object(candidate_document), expected_document_version=candidate_document["document_version"],
            owners=owners, owner_anchor_targets=owner_targets,
        )


@pytest.mark.parametrize("mutation", ("missing-service", "missing-pointer", "dangling-pointer", "mixed-service"))
def test_result_reference_requires_one_resolvable_deployment_entry(
    mutation: str, candidate_document: dict[str, Any],
) -> None:
    """结果合同不能为未部署、悬空或混写运行参数的任务授予已闭合结论。"""

    policies = candidate_document["fixed_policies"]
    services = policies["deployment"]["services"]
    code = policies["task_result"]["profiles"]["qdrant-control"]["task_code"]
    if mutation == "missing-service":
        del services[code]
    elif mutation == "missing-pointer":
        services[code] = {}
    elif mutation == "dangling-pointer":
        services[code]["task_profile_ref"] = "#/fixed_policies/missing_task"
    else:
        services[code]["task_code"] = code
    with pytest.raises(KnowledgeContractError):
        validate_task_receipts(policies)


@pytest.mark.parametrize(
    "expected", (1, 1.0, "true", None, [], {}),
    ids=["int", "float", "text", "null", "array", "object"],
)
def test_boolean_success_predicate_requires_its_declared_json_type(
    expected: object, candidate_document: dict[str, Any],
) -> None:
    """成功判定必须匹配字段声明类型，不能利用 Python 数字相等或 null 冒充布尔值。"""

    policies = candidate_document["fixed_policies"]
    predicate = policies["task_result"]["profiles"]["qdrant-control"]["success_predicate"][2]
    predicate["expected"] = expected
    with pytest.raises(KnowledgeContractError):
        validate_task_receipts(policies)


@pytest.mark.parametrize(
    "field_type", ({}, [], None, 1, True, "unknown"),
    ids=["object", "array", "null", "int", "bool", "unknown"],
)
def test_result_type_declaration_never_leaks_hashability_errors(
    field_type: object, candidate_document: dict[str, Any],
) -> None:
    """未知和不可哈希类型必须统一报告合同错误，而非泄漏解释器异常。"""

    policies = candidate_document["fixed_policies"]
    policies["task_result"]["profiles"]["qdrant-control"]["result_fields"]["target_ref"] = field_type
    with pytest.raises(KnowledgeContractError):
        validate_task_receipts(policies)


@pytest.mark.parametrize(
    ("field_type", "value", "valid"),
    (
        ("uint64", 0, True), ("uint64", (1 << 64) - 1, True),
        ("uint64", -1, False), ("uint64", 1 << 64, False),
        ("uint64", True, False), ("uint64", 1.0, False),
        ("text", "verified", True), ("text", 1, False),
        ("sha256", "sha256:" + "a" * 64, True), ("sha256", None, False),
        ("uuidv7", "018f0a12-3456-7001-8000-000000000001", True), ("uuidv7", False, False),
        ("timestamptz_utc", "2026-01-01T00:00:00Z", True), ("timestamptz_utc", 0, False),
        ("boolean", False, True), ("boolean", True, True),
    ),
)
def test_predicate_scalar_type_and_integer_range(
    field_type: str, value: object, valid: bool,
) -> None:
    """谓词按声明类型判定，不绑定任务目录、业务字段名或某一批准常量。"""

    from scripts.docs.knowledge_base.candidate.task_receipts import _validate_predicate

    predicate = [{"field": "renamed_field", "operator": "equals", "expected": value}]
    if valid:
        _validate_predicate(predicate, result_fields={"renamed_field": field_type}, label="probe")
    else:
        with pytest.raises(KnowledgeContractError):
            _validate_predicate(predicate, result_fields={"renamed_field": field_type}, label="probe")
