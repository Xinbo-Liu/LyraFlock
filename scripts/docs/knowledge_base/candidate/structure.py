"""校验候选锁顶层、稳定注册表、所有权和生命周期状态固定集合。

本模块只拥有各类记录必须具备的结构语义，不复制候选数量、候选标识或
具体批准参数；批准值仍只存在于候选锁。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import Any, Final

from agent_contracts.deployment.runtime_layout import EVALUATION_EXECUTION_UID_V1, RUNTIME_UID
from scripts.docs.knowledge_base.candidate.version_baseline import (
    VERSION_BASELINE_POLICY_REF,
    validate_version_baseline_contract,
)
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    iter_nodes,
    json_values_equal_exact_type,
    require_contract_id,
    require_mapping,
    require_nonempty_string,
    require_sequence,
    require_stable_id,
    require_utf8_sorted_keys,
)

_TOP_LEVEL_KEYS: Final[tuple[str, ...]] = (
    "schema_version",
    "document_version",
    "reviewed_at",
    "target_platform",
    "components",
    "model_files",
    "fixed_policies",
    "derived_bindings",
    "forbidden_alternatives",
    "official_sources",
)

_REVIEWED_AT_PATTERN: Final[re.Pattern[str]] = re.compile(r"\d{4}-\d{2}-\d{2}")

_REGISTRIES: Final[tuple[tuple[str, str | None], ...]] = (
    ("components", None),
    ("model_files", "model_file_id"),
    ("derived_bindings", "binding_id"),
    ("forbidden_alternatives", "alternative_id"),
    ("official_sources", "source_id"),
)

_BINDING_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "binding_contract",
        "binding_id",
        "build_inputs",
        "checked_at_source_field",
        "evidence_value_contract",
        "failure_code",
        "input_identity_refs",
        "kind",
        "owner_contract_id",
        "procedure_id",
        "required_evidence_fields",
        "running_runtime_identity_summary_codes",
        "status",
        "verification_mode",
        "verification_record_ttl_seconds",
    }
)


def _validate_keyed_registry(
    root: Mapping[str, Any],
    registry_name: str,
    identity_field: str | None,
) -> Mapping[str, Any]:
    """校验一个由稳定 ID 键控且键值身份一致的注册表。"""

    registry = require_mapping(root.get(registry_name), label=registry_name)
    if not registry:
        raise KnowledgeContractError(f"{registry_name} 不得为空")
    require_utf8_sorted_keys(registry, label=registry_name)
    for key, raw_record in registry.items():
        require_stable_id(key, label=f"{registry_name} 键")
        record = require_mapping(raw_record, label=f"{registry_name}/{key}")
        if identity_field is not None and record.get(identity_field) != key:
            raise KnowledgeContractError(f"{registry_name}/{key} 的 {identity_field} 必须与对象键逐字相等")
    return registry


def _validate_policy_registry(fixed_policies: Mapping[str, Any]) -> None:
    """要求导航注册表恰覆盖每个策略组，不复制策略组批准顺序。"""

    registry = require_mapping(fixed_policies.get("policy_registry"), label="fixed_policies/policy_registry")
    require_utf8_sorted_keys(registry, label="fixed_policies/policy_registry")
    expected = set(fixed_policies) - {"policy_registry"}
    if set(registry) != expected:
        missing = sorted(expected - set(registry))
        extra = sorted(set(registry) - expected)
        raise KnowledgeContractError(f"policy_registry 覆盖不一致：缺失 {missing}；多余 {extra}")
    for policy_id, raw_record in registry.items():
        record = require_mapping(raw_record, label=f"policy_registry/{policy_id}")
        if set(record) != {"owner_contract_id"}:
            raise KnowledgeContractError(f"policy_registry/{policy_id} 只能保存不可推导的 owner 绑定")
        require_contract_id(record.get("owner_contract_id"), label=f"policy_registry/{policy_id}/owner_contract_id")


def _require_owner(record: Mapping[str, Any], *, label: str) -> None:
    """要求受所有权保护的候选记录声明唯一合同。"""

    require_contract_id(record.get("owner_contract_id"), label=f"{label}/owner_contract_id")
    if "owner_anchor" in record:
        raise KnowledgeContractError(f"{label} 不得重复 owner 注册表中的锚点")


def _validate_binding_evidence(binding: Mapping[str, Any], *, label: str) -> None:
    """要求派生绑定使用当前验证记录字段和固定时效语义。"""

    unknown_fields = set(binding) - _BINDING_FIELDS
    if unknown_fields:
        raise KnowledgeContractError(f"{label} 包含未定义字段: {', '.join(sorted(unknown_fields))}")

    fields = require_sequence(binding.get("required_evidence_fields"), label=f"{label}/required_evidence_fields")
    if not fields or any(not isinstance(field, str) or not field for field in fields):
        raise KnowledgeContractError(f"{label} 必须列出非空验证证据字段")
    if len(fields) != len(set(fields)):
        raise KnowledgeContractError(f"{label} 的验证证据字段不得重复")
    mode = binding.get("verification_mode")
    if mode not in {"content_digest", "controlled_calibration", "live_probe", "installation_observation"}:
        raise KnowledgeContractError(f"{label}/verification_mode 不属于固定集合")
    ttl = binding.get("verification_record_ttl_seconds")
    if mode == "live_probe":
        if isinstance(ttl, bool) or not isinstance(ttl, int) or not 1 <= ttl <= 86400:
            raise KnowledgeContractError(f"{label} 的实时验证记录时效必须是 1..86400 秒")
    elif ttl is not None:
        raise KnowledgeContractError(f"{label} 的离线验证记录不得虚设过期时间")


def _validate_binding_verification_record(fixed_policies: Mapping[str, Any]) -> None:
    """校验统一环境绑定验证记录的摘要、发布者与只读边界。"""

    record = require_mapping(
        fixed_policies.get("binding_verification_record"),
        label="fixed_policies/binding_verification_record",
    )
    required_fields = [
        "schema_version",
        "binding_id",
        "candidate_lock_digest",
        "version_manifest_digest",
        "resolved_input_digest",
        "procedure_id",
        "verifier_identity_digest",
        "evidence",
        "checked_at",
        "outcome",
        "record_digest",
    ]
    expected_producer = (
        "root_owned_registered_probe_or_operation_broker_resolves_version_baseline_and_uses_only_"
        "the_observation_contract_declared_by_the_registered_procedure_profile"
    )
    if (
        record.get("schema_id") != "EnvironmentBindingVerificationRecordV1"
        or record.get("version_baseline_policy_ref") != VERSION_BASELINE_POLICY_REF
        or record.get("required_fields") != required_fields
        or record.get("producer_code") != expected_producer
        or record.get("record_digest_code") != "sha256_rfc8785_excluding_record_digest"
        or record.get("candidate_lock_digest_code") != "version_baseline_resolver_candidate_lock_digest"
        or record.get("version_manifest_digest_code") != "version_baseline_resolver_version_manifest_digest"
        or not json_values_equal_exact_type(record.get("verification_record_owner_uid"), 0)
        or not json_values_equal_exact_type(record.get("verification_record_owner_gid"), 0)
        or record.get("verification_record_mode") != "0440"
        or record.get("caller_supplied_verification_record_forbidden") is not True
    ):
        raise KnowledgeContractError("环境绑定验证记录必须固定摘要来源、root 只读发布与字段闭集")
    if not json_values_equal_exact_type(
        record.get("fixed_backend_readers"),
        {
            "named_read_only_uids": [RUNTIME_UID, EVALUATION_EXECUTION_UID_V1],
            "parent_access_code": "traverse_only",
            "consumers": ["backend", "kb-release-evaluation-once"],
            "binding_ids": ["first-release-sufficiency-thresholds", "knowledge-project-service-image-digest"],
            "same_original_files_required": True,
            "arbitrary_uid_or_group_grant_allowed": False,
        },
    ):
        raise KnowledgeContractError("原 backend 记录只能精确授予 backend 和离线评测两个具名只读 UID")
    _require_owner(record, label="fixed_policies/binding_verification_record")


def _validate_binding_probe_registry(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """要求每个派生绑定由唯一登记探针或受控 broker 过程验证。"""

    registry = require_mapping(
        fixed_policies.get("binding_probe_registry"),
        label="fixed_policies/binding_probe_registry",
    )
    execution = require_mapping(registry.get("execution_contract"), label="binding_probe_registry/execution_contract")
    if not json_values_equal_exact_type(
        execution,
        {
            "caller_evidence_input_forbidden": True,
            "version_baseline_policy_ref": VERSION_BASELINE_POLICY_REF,
            "network_default": "none",
            "result_additional_fields_forbidden": True,
            "result_schema_code": "probe_function_exact_typed_result",
            "run_as_uid": 0,
            "registered_typed_provider_observation_not_evidence": True,
        },
    ):
        raise KnowledgeContractError("绑定探针只能复用固定基线并由 root 生成登记类型结果")
    runners = require_mapping(registry.get("runner_registry"), label="binding_probe_registry/runner_registry")
    if set(runners) != {"artifact_build", "content_task_broker", "controlled_calibration", "live_environment"}:
        raise KnowledgeContractError("绑定探针运行方式必须保持当前四类固定闭集")
    bindings = require_mapping(root.get("derived_bindings"), label="derived_bindings")
    procedure_modes: dict[str, str] = {}
    for binding_id, raw_binding in bindings.items():
        binding = require_mapping(raw_binding, label=f"derived_bindings/{binding_id}")
        procedure = require_nonempty_string(binding.get("procedure_id"), label=f"{binding_id}/procedure_id")
        if procedure in procedure_modes:
            raise KnowledgeContractError(f"派生绑定重复使用 procedure_id: {procedure}")
        procedure_modes[procedure] = require_nonempty_string(
            binding.get("verification_mode"),
            label=f"{binding_id}/verification_mode",
        )
    profiles = require_mapping(registry.get("procedure_profiles"), label="binding_probe_registry/procedure_profiles")
    if set(profiles) != set(procedure_modes):
        raise KnowledgeContractError("绑定探针注册表必须恰好覆盖全部派生绑定过程")
    functions: set[str] = set()
    expected_runner = {
        "content_digest": "artifact_build",
        "controlled_calibration": "controlled_calibration",
        "live_probe": "live_environment",
        "installation_observation": "live_environment",
    }
    for procedure, raw_profile in profiles.items():
        profile = require_mapping(raw_profile, label=f"procedure_profiles/{procedure}")
        function = require_nonempty_string(profile.get("probe_function"), label=f"{procedure}/probe_function")
        if re.fullmatch(r"[a-z][a-z0-9_]*", function) is None or function in functions:
            raise KnowledgeContractError(f"绑定探针 {procedure} 必须使用唯一稳定函数名")
        functions.add(function)
        runner = require_nonempty_string(profile.get("runner_code"), label=f"{procedure}/runner_code")
        if runner not in runners:
            raise KnowledgeContractError(f"绑定探针 {procedure} 引用未登记运行方式")
        if runner == "content_task_broker":
            if procedure != "bind:clamav-signature-bundle:v1":
                raise KnowledgeContractError("只有恶意内容扫描签名绑定可由内容任务 broker 产出")
        elif runner != expected_runner.get(procedure_modes[procedure]):
            raise KnowledgeContractError(f"绑定探针 {procedure} 的运行方式与验证模式不一致")
    if (
        registry.get("input_source_code") != "candidate_lock_binding_input_identity_refs_and_binding_contract_only"
        or registry.get("pass_predicate_code")
        != "probe_assertions_true_and_result_keys_exactly_equal_required_evidence_fields"
        or registry.get("verifier_identity_digest_code")
        != "sha256_rfc8785_runner_artifact_identity_entrypoint_procedure_id_probe_function"
    ):
        raise KnowledgeContractError("绑定探针输入、通过条件和验证器身份摘要算法必须固定")
    _require_owner(registry, label="fixed_policies/binding_probe_registry")


def _validate_owned_registries(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """校验当前组件、门禁、派生绑定、禁止项与延后能力状态。"""

    for component_id, raw_component in require_mapping(root.get("components"), label="components").items():
        component = require_mapping(raw_component, label=f"components/{component_id}")
        _require_owner(component, label=f"components/{component_id}")
        if component.get("status") != "TARGET-LOCKED":
            raise KnowledgeContractError(f"components/{component_id}/status 必须是 TARGET-LOCKED")
    gates = require_mapping(fixed_policies.get("gate_registry"), label="fixed_policies/gate_registry")
    for gate_id, raw_gate in gates.items():
        gate = require_mapping(raw_gate, label=f"gate_registry/{gate_id}")
        _require_owner(gate, label=f"gate_registry/{gate_id}")
        if gate.get("status") != "BLOCKED-GATE":
            raise KnowledgeContractError(f"gate_registry/{gate_id}/status 必须是 BLOCKED-GATE")
    bindings = require_mapping(root.get("derived_bindings"), label="derived_bindings")
    for binding_id, raw_binding in bindings.items():
        binding = require_mapping(raw_binding, label=f"derived_bindings/{binding_id}")
        _require_owner(binding, label=f"derived_bindings/{binding_id}")
        if binding.get("status") not in {"environment_missing", "required_binding_missing"}:
            raise KnowledgeContractError(f"derived_bindings/{binding_id}/status 不属于固定集合")
        if binding.get("kind") not in {
            "artifact_binding",
            "environment_binding",
            "evidence_binding",
            "threshold_binding",
        }:
            raise KnowledgeContractError(f"derived_bindings/{binding_id}/kind 不属于固定集合")
        _validate_binding_evidence(binding, label=f"derived_bindings/{binding_id}")
    alternatives = require_mapping(root.get("forbidden_alternatives"), label="forbidden_alternatives")
    if any(
        require_mapping(record, label=f"forbidden_alternatives/{alternative_id}").get("status") != "FORBIDDEN"
        for alternative_id, record in alternatives.items()
    ):
        raise KnowledgeContractError("禁止方案状态必须固定为 FORBIDDEN")
    deferred = require_mapping(fixed_policies.get("deferred_disabled"), label="fixed_policies/deferred_disabled")
    if not deferred or any(value is not True for value in deferred.values()):
        raise KnowledgeContractError("延后能力必须全部保持禁用")


def _validate_machine_only_fields(root: Mapping[str, Any]) -> None:
    """机器锁不保存归属文档的展示与解释字段；具体值由所属合同校验。"""

    for pointer, _value in iter_nodes(root):
        if pointer.rsplit("/", 1)[-1] in {
            "display_name_zh",
            "future_change_rule_zh",
            "owner",
            "rationale_zh",
            "role_zh",
        }:
            raise KnowledgeContractError(f"候选锁不得保存 reader-facing 中文展示或解释字段: {pointer}")


def validate_candidate_structure(root: Mapping[str, Any]) -> None:
    """执行候选锁顶层、注册表、导航覆盖和机器字段归属校验。

    参数:
        root（Mapping[str, Any]）表示严格 JSON 解码后尚未解释关系的候选锁对象。
    """

    if tuple(root) != _TOP_LEVEL_KEYS:
        raise KnowledgeContractError("candidate-lock.json 顶层必须保持十字段固定集合与固定顺序")
    schema_version = root.get("schema_version")
    if isinstance(schema_version, bool) or not isinstance(schema_version, int) or schema_version != 1:
        raise KnowledgeContractError("schema_version 必须是 JSON 整数 1")
    require_nonempty_string(root.get("document_version"), label="document_version")
    reviewed_at = require_nonempty_string(root.get("reviewed_at"), label="reviewed_at")
    if _REVIEWED_AT_PATTERN.fullmatch(reviewed_at) is None:
        raise KnowledgeContractError("reviewed_at 必须是 YYYY-MM-DD 格式的有效日历日期")
    try:
        date.fromisoformat(reviewed_at)
    except ValueError as exc:
        raise KnowledgeContractError("reviewed_at 必须是 YYYY-MM-DD 格式的有效日历日期") from exc
    require_mapping(root.get("target_platform"), label="target_platform")
    fixed_policies = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    validate_version_baseline_contract(fixed_policies, document_version=root.get("document_version"))
    _validate_binding_verification_record(fixed_policies)
    _validate_binding_probe_registry(root, fixed_policies)
    for registry_name, identity_field in _REGISTRIES:
        _validate_keyed_registry(
            root,
            registry_name,
            identity_field,
        )
    gate_root = {"gate_registry": fixed_policies.get("gate_registry")}
    _validate_keyed_registry(
        gate_root,
        "gate_registry",
        "gate_id",
    )
    _validate_policy_registry(fixed_policies)
    _validate_owned_registries(root, fixed_policies)
    _validate_machine_only_fields(root)
