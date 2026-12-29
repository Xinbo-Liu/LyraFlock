"""验证候选引用、owner 与真实入口门禁关系。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from scripts.docs.knowledge_base.candidate.references import validate_candidate_references
from scripts.docs.knowledge_base.schema.primitives import ContractOwnerRecord, KnowledgeContractError


def _validate(
    document: Mapping[str, Any],
    owner_context: tuple[Mapping[str, ContractOwnerRecord], Mapping[str, frozenset[str]]],
) -> None:
    """用固定合同 owner 注册表运行候选引用完整性检查。"""

    owners, targets = owner_context
    validate_candidate_references(document, owners=owners, owner_anchor_targets=targets)


def _rule(document: Mapping[str, Any], rule_id: str) -> dict[str, Any]:
    """按稳定规则标识读取一条入口规则。"""

    return next(
        rule
        for rule in document["fixed_policies"]["gate_enforcement"]["entrypoint_rules"]
        if rule["rule_id"] == rule_id
    )


def test_real_candidate_references_close_without_opaque_gate_verifiers(
    candidate_document: dict[str, Any],
    owner_context: tuple[Mapping[str, ContractOwnerRecord], Mapping[str, frozenset[str]]],
) -> None:
    """门禁只使用 owner 对象或完整派生绑定回执，并覆盖四类真实入口。"""

    _validate(candidate_document, owner_context)
    policies = candidate_document["fixed_policies"]
    gates = policies["gate_registry"]
    assert {
        "KB-ACL-REAL-01",
        "KB-AUTHORITY-01",
        "KB-CAPACITY-01",
        "KB-QDRANT-BM25-01",
    }.isdisjoint(gates)
    assert "KB-REAL-DATA-SECURITY-01" not in gates
    assert all("verifier_id" not in gate and "failure_code" not in gate for gate in gates.values())
    assert {
        rule["entrypoint_kind"] for rule in policies["gate_enforcement"]["entrypoint_rules"]
    } == {"external_command", "external_observation", "runtime", "service_start"}
    observation = _rule(candidate_document, "external_operation_status")
    assert observation["entrypoint_ids"] == ["operation-status"]
    assert candidate_document["fixed_policies"]["local_command_access"]["operation_status_read_contract"][
        "request_object_forbidden"
    ] is True
    assert "KB-GENERATION-EVALUATION-01" not in gates
    assert policies["version_evaluation"]["result_contract"]["development_observation_only"] is True
    assert _rule(candidate_document, "external_knowledge_version_activate")["conditional_operation_rules"] == []
    assert _rule(candidate_document, "runtime_query")["required_gate_ids"] == []
    assert _rule(candidate_document, "development_evaluation")["required_gate_ids"] == [
        "KB-SUFFICIENCY-CALIBRATION-01"
    ]


def test_runtime_entrypoint_version_is_owned_by_candidate_lock(
    candidate_document: dict[str, Any],
    owner_context: tuple[Mapping[str, ContractOwnerRecord], Mapping[str, frozenset[str]]],
) -> None:
    """项目入口版本只在候选锁声明，检查器不得复制当前版本号。"""

    document = candidate_document
    _rule(document, "runtime_query")["entrypoint_ids"] = ["knowledge_query_port_v23"]
    document["fixed_policies"]["application_query_boundary"]["query_entrypoint_id"] = (
        "knowledge_query_port_v23"
    )

    _validate(document, owner_context)


def test_reference_validation_revisits_nested_nodes_and_preserves_error_priority(
    candidate_document: dict[str, Any],
    owner_context: tuple[Mapping[str, ContractOwnerRecord], Mapping[str, frozenset[str]]],
) -> None:
    """新增列表内对象逐轮重新读取，指针、注册引用与 owner 错误仍按原次序报告原始位置。"""
    document = candidate_document
    _validate(document, owner_context)
    node = {
        "target": "#/components/missing", "component_id": "missing-component", "owner_contract_id": "KB-MISSING-999",
    }
    document["reference/probe~current"] = {"children": [node]}
    location = "#/reference~1probe~0current/children/0"

    with pytest.raises(KnowledgeContractError) as pointer_failure:
        _validate(document, owner_context)
    assert str(pointer_failure.value).startswith(f"{location}/target ")

    node["target"] = "#/components"
    with pytest.raises(KnowledgeContractError) as registry_failure:
        _validate(document, owner_context)
    assert str(registry_failure.value).startswith(f"{location}/component_id 引用不存在")

    node["component_id"] = next(iter(document["components"]))
    with pytest.raises(KnowledgeContractError) as owner_failure:
        _validate(document, owner_context)
    assert str(owner_failure.value).startswith(f"{location} 引用未登记 owner 合同")

    node["owner_contract_id"] = next(iter(owner_context[0]))
    _validate(document, owner_context)


@pytest.mark.parametrize(
    "invalid_entrypoint_id",
    (
        "knowledge_query_port_v0",
        "knowledge_query_port_v01",
        "knowledge_query_port_v1_extra",
        "other_knowledge_query_port_v1",
    ),
)
def test_runtime_entrypoint_requires_exact_base_and_canonical_positive_version(
    invalid_entrypoint_id: str,
    candidate_document: dict[str, Any],
    owner_context: tuple[Mapping[str, ContractOwnerRecord], Mapping[str, frozenset[str]]],
) -> None:
    """版本化入口只接受固定基础名与无前导零的正整数版本。"""

    document = candidate_document
    _rule(document, "runtime_query")["entrypoint_ids"] = [invalid_entrypoint_id]
    document["fixed_policies"]["application_query_boundary"]["query_entrypoint_id"] = invalid_entrypoint_id

    with pytest.raises(KnowledgeContractError):
        _validate(document, owner_context)


@pytest.mark.parametrize(
    "failure_kind",
    (
        "broken_pointer",
        "numeric_pointer",
        "candidate",
        "procedure",
        "source",
        "owner",
        "gate_operation_unregistered",
        "gate_operation_withdrawn",
        "gate_decorative_verifier",
        "gate_binding_missing",
        "gate_recovery_cold_start_missing",
        "gate_entrypoint_missing",
        "gate_evaluation_mode",
        "gate_all_of_missing",
        "gate_activation_extra_evaluation",
        "gate_dev_evaluation_missing",
        "gate_network_service_missing",
        "gate_external_command_missing",
    ),
)
def test_reference_mutations_fail(
    failure_kind: str,
    candidate_document: dict[str, Any],
    owner_context: tuple[Mapping[str, ContractOwnerRecord], Mapping[str, frozenset[str]]],
) -> None:
    """单点破坏引用、证明或入口关系时必须失败。"""

    document = candidate_document
    bindings = list(document["derived_bindings"].values())
    gates = list(document["fixed_policies"]["gate_registry"].values())
    if failure_kind == "broken_pointer":
        target = next(item for item in bindings if item["input_identity_refs"])
        target["input_identity_refs"][0] = "#/components/missing"
    elif failure_kind == "numeric_pointer":
        next(item for item in bindings if item["input_identity_refs"])["input_identity_refs"][0] = "#/components/0"
    elif failure_kind == "candidate":
        next(
            item for item in document["fixed_policies"]["deployment"]["services"].values() if "component_id" in item
        )["component_id"] = "missing-candidate"
    elif failure_kind == "procedure":
        bindings[1]["procedure_id"] = bindings[0]["procedure_id"]
    elif failure_kind == "source":
        next(iter(document["official_sources"].values()))["subject_id"] = "wrong-subject"
    elif failure_kind == "owner":
        next(iter(document["components"].values()))["owner_contract_id"] = "KB-MISSING-999"
    elif failure_kind == "gate_operation_unregistered":
        gates[0]["blocked_operation_codes"][0] = "unregistered_operation"
    elif failure_kind == "gate_operation_withdrawn":
        gates[0]["blocked_operation_codes"][0] = "operation_start"
    elif failure_kind == "gate_decorative_verifier":
        gates[0]["verifier_id"] = "verify:opaque:v1"
    elif failure_kind == "gate_binding_missing":
        gates[0]["verification_contract"]["required_binding_ids"].clear()
    elif failure_kind == "gate_recovery_cold_start_missing":
        document["fixed_policies"]["gate_registry"]["RECOVERY-OFFHOST-01"]["verification_contract"][
            "cold_start_without_primary_host_secrets_required"
        ] = False
    elif failure_kind == "gate_entrypoint_missing":
        document["fixed_policies"]["gate_enforcement"]["entrypoint_rules"].pop()
    elif failure_kind == "gate_evaluation_mode":
        document["fixed_policies"]["gate_enforcement"]["evaluation_mode"] = "any_matching_gate_allowed"
    elif failure_kind == "gate_all_of_missing":
        _rule(document, "external_restore_claim")["required_gate_ids"].pop()
    elif failure_kind == "gate_activation_extra_evaluation":
        _rule(document, "external_knowledge_version_activate")["required_gate_ids"].append(
            "KB-SUFFICIENCY-CALIBRATION-01"
        )
    elif failure_kind == "gate_dev_evaluation_missing":
        _rule(document, "development_evaluation")["always_operation_codes"].clear()
    elif failure_kind == "gate_network_service_missing":
        _rule(document, "service_networked")["entrypoint_ids"].pop()
    else:
        _rule(document, "external_local_state_change")["entrypoint_ids"].pop()

    with pytest.raises(KnowledgeContractError):
        _validate(document, owner_context)
