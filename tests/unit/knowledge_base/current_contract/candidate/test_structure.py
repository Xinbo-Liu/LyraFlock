"""验证候选顶层、稳定 ID 注册表、策略导航和机器字段归属。"""

from __future__ import annotations

from typing import Any

import pytest

from scripts.docs.knowledge_base.candidate.structure import validate_candidate_structure
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError


def test_real_candidate_has_complete_structure_without_count_mirrors(candidate_document: dict[str, Any]) -> None:
    """真实候选只按自身十字段、键控注册表和导航关系接受，不断言记录数量。"""

    validate_candidate_structure(candidate_document)


@pytest.mark.parametrize("schema_version", (0, 2, True, 1.0, "1"))
def test_structure_requires_schema_version_one(
    schema_version: Any,
    candidate_document: dict[str, Any],
) -> None:
    """顶层 schema 版本只接受 JSON 整数 1，不允许兼容其他表示或版本。"""

    document = candidate_document
    document["schema_version"] = schema_version

    with pytest.raises(KnowledgeContractError, match="schema_version 必须是 JSON 整数 1"):
        validate_candidate_structure(document)


@pytest.mark.parametrize("reviewed_at", ("2026-8-28", "20260828", "2026-02-29", "2026-04-31"))
def test_structure_requires_reviewed_at_calendar_date(
    reviewed_at: str,
    candidate_document: dict[str, Any],
) -> None:
    """复核日期必须使用固定宽度格式并表示真实存在的日历日期。"""

    document = candidate_document
    document["reviewed_at"] = reviewed_at

    with pytest.raises(KnowledgeContractError, match="reviewed_at 必须是 YYYY-MM-DD 格式的有效日历日期"):
        validate_candidate_structure(document)


@pytest.mark.parametrize("failure_kind", ("top", "order", "identity", "presentation", "policy"))
def test_structure_rejects_one_local_registry_mutation(
    failure_kind: str,
    candidate_document: dict[str, Any],
) -> None:
    """缺顶层、键序、键值身份、展示字段或策略覆盖任一发生变化都失败。"""

    document = candidate_document
    if failure_kind == "top":
        del document["official_sources"]
    elif failure_kind == "order":
        components = document["components"]
        document["components"] = dict(reversed(tuple(components.items())))
    elif failure_kind == "identity":
        key = next(iter(document["derived_bindings"]))
        document["derived_bindings"][key]["binding_id"] = "different-binding"
    elif failure_kind == "presentation":
        key = next(iter(document["components"]))
        document["components"][key]["display_name_zh"] = "English only"
    else:
        document["fixed_policies"]["policy_registry"].pop("retrieval")

    with pytest.raises(KnowledgeContractError):
        validate_candidate_structure(document)


@pytest.mark.parametrize(
    "field",
    ("display_name_zh", "future_change_rule_zh", "owner", "rationale_zh", "role_zh"),
)
def test_structure_rejects_reader_presentation_fields(
    field: str,
    candidate_document: dict[str, Any],
) -> None:
    """机器锁不得重新保存可由 owner 文档表达的展示或解释字段。"""

    document = candidate_document
    document["components"][next(iter(document["components"]))][field] = "redundant presentation"
    with pytest.raises(KnowledgeContractError, match="reader-facing"):
        validate_candidate_structure(document)


@pytest.mark.parametrize("field", ("policy_id", "policy_pointer"))
def test_policy_registry_rejects_derived_navigation_fields(
    field: str,
    candidate_document: dict[str, Any],
) -> None:
    """策略键和 JSON Pointer 可从对象位置推导，不得在导航注册表重复保存。"""

    document = candidate_document
    policy_id = next(iter(document["fixed_policies"]["policy_registry"]))
    document["fixed_policies"]["policy_registry"][policy_id][field] = "derived"
    with pytest.raises(KnowledgeContractError, match="只能保存不可推导"):
        validate_candidate_structure(document)


@pytest.mark.parametrize(
    "failure_kind",
    (
        "component_owner",
        "component_status",
        "gate_owner",
        "gate_status",
        "binding_owner",
        "binding_status",
        "binding_verification_record",
        "binding_verification_record_manifest",
        "unknown_binding_field",
        "binding_probe_missing",
        "binding_probe_function",
        "binding_probe_runner",
        "binding_probe_verifier_digest",
        "binding_evidence",
        "binding_verification_mode",
        "binding_ttl",
        "forbidden_status",
        "deferred_enabled",
    ),
)
def test_structure_rejects_owner_and_lifecycle_bypass(
    failure_kind: str,
    candidate_document: dict[str, Any],
) -> None:
    """所有组件、门禁、绑定、禁止项和关闭能力都必须显式完整覆盖。"""

    document = candidate_document
    component = next(iter(document["components"].values()))
    gate = next(iter(document["fixed_policies"]["gate_registry"].values()))
    binding = next(iter(document["derived_bindings"].values()))
    alternative = next(iter(document["forbidden_alternatives"].values()))
    if failure_kind == "component_owner":
        component.pop("owner_contract_id")
    elif failure_kind == "component_status":
        component["status"] = "CURRENT"
    elif failure_kind == "gate_owner":
        gate.pop("owner_contract_id")
    elif failure_kind == "gate_status":
        gate["status"] = "TARGET-LOCKED"
    elif failure_kind == "binding_owner":
        binding.pop("owner_contract_id")
    elif failure_kind == "binding_status":
        binding["status"] = "ready"
    elif failure_kind == "binding_verification_record":
        document["fixed_policies"]["binding_verification_record"]["producer_code"] = "caller_supplied_json"
    elif failure_kind == "binding_verification_record_manifest":
        document["fixed_policies"]["binding_verification_record"]["required_fields"].remove("version_manifest_digest")
    elif failure_kind == "unknown_binding_field":
        binding["undefined_binding_field"] = "UndefinedValue"
    elif failure_kind == "binding_probe_missing":
        procedure_id = binding["procedure_id"]
        document["fixed_policies"]["binding_probe_registry"]["procedure_profiles"].pop(procedure_id)
    elif failure_kind == "binding_probe_function":
        profiles = document["fixed_policies"]["binding_probe_registry"]["procedure_profiles"]
        first_two = list(profiles.values())[:2]
        first_two[1]["probe_function"] = first_two[0]["probe_function"]
    elif failure_kind == "binding_probe_runner":
        procedure_id = binding["procedure_id"]
        document["fixed_policies"]["binding_probe_registry"]["procedure_profiles"][procedure_id]["runner_code"] = (
            "live_environment"
        )
    elif failure_kind == "binding_probe_verifier_digest":
        document["fixed_policies"]["binding_probe_registry"]["verifier_identity_digest_code"] = "caller_supplied_digest"
    elif failure_kind == "binding_evidence":
        binding.pop("required_evidence_fields")
    elif failure_kind == "binding_verification_mode":
        binding["verification_mode"] = "self_attested"
    elif failure_kind == "binding_ttl":
        binding["verification_mode"] = "live_probe"
        binding["verification_record_ttl_seconds"] = None
    elif failure_kind == "forbidden_status":
        alternative["status"] = "DEFERRED-DISABLED"
    else:
        deferred = document["fixed_policies"]["deferred_disabled"]
        deferred[next(iter(deferred))] = False

    with pytest.raises(KnowledgeContractError):
        validate_candidate_structure(document)
