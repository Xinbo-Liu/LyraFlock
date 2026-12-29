"""校验门禁证据结构、执行入口声明和必须同时满足的条件。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_RESTORE_ROOT_PATH
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    require_mapping,
    require_nonempty_string,
    require_sequence,
    require_unique_strings,
    resolve_json_pointer,
)

_GATE_OPERATION_CODE: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]*")
_RESTORE_ROOT_PREFIX: Final[str] = str(KNOWLEDGE_RESTORE_ROOT_PATH) + "/"
_ENTRYPOINT_KINDS: Final[frozenset[str]] = frozenset(
    {"external_command", "external_observation", "runtime", "service_start"}
)
_RULE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "always_operation_codes",
        "conditional_operation_rules",
        "entrypoint_ids",
        "entrypoint_kind",
        "required_gate_ids",
        "rule_id",
    }
)
_CONDITION_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "condition_code",
        "condition_field",
        "condition_schema_id",
        "condition_value",
        "operation_codes",
        "required_gate_ids",
    }
)


def _operation_codes(gates: Mapping[str, Any]) -> frozenset[str]:
    """直接从门禁注册表推导阻断码全集，不维护第二份操作码注册表。"""

    used = {
        code
        for gate_id, raw_gate in gates.items()
        for code in require_unique_strings(
            require_mapping(raw_gate, label=f"gate_registry/{gate_id}").get("blocked_operation_codes"),
            label=f"gate_registry/{gate_id}/blocked_operation_codes",
        )
    }
    if any(_GATE_OPERATION_CODE.fullmatch(code) is None for code in used):
        raise KnowledgeContractError("门禁操作码只能使用小写 ASCII 下划线机器码")
    return frozenset(used)


def _validate_required_bindings(
    gate_id: str,
    verification: Mapping[str, Any],
    *,
    bindings: Mapping[str, Any],
    referenced_bindings: set[str],
) -> None:
    """校验门禁引用的派生绑定存在且无重复。"""

    required = require_unique_strings(
        verification.get("required_binding_ids"),
        label=f"gate_registry/{gate_id}/required_binding_ids",
    )
    missing = [binding_id for binding_id in required if binding_id not in bindings]
    if missing:
        raise KnowledgeContractError(f"{gate_id} 引用了不存在的派生绑定: {missing}")
    referenced_bindings.update(required)


def _validate_gate_verification(
    gates: Mapping[str, Any],
    bindings: Mapping[str, Any],
) -> None:
    """校验证据声明结构；声明有效不代表实际运行检查已经通过。"""

    referenced_bindings: set[str] = set()
    for gate_id, raw_gate in gates.items():
        gate = require_mapping(raw_gate, label=f"gate_registry/{gate_id}")
        if set(gate) != {
            "blocked_operation_codes",
            "gate_id",
            "owner_contract_id",
            "status",
            "verification_contract",
        }:
            raise KnowledgeContractError(f"gate_registry/{gate_id} 含装饰性字段或缺少证明合同")
        if gate.get("gate_id") != gate_id:
            raise KnowledgeContractError(f"gate_registry/{gate_id} 的 gate_id 必须与注册键一致")
        require_nonempty_string(gate.get("owner_contract_id"), label=f"gate_registry/{gate_id}/owner_contract_id")
        require_nonempty_string(gate.get("status"), label=f"gate_registry/{gate_id}/status")

        verification = require_mapping(
            gate.get("verification_contract"),
            label=f"gate_registry/{gate_id}/verification_contract",
        )
        mode = require_nonempty_string(
            verification.get("mode"),
            label=f"gate_registry/{gate_id}/verification_contract/mode",
        )
        if mode == "owner_evidence_object":
            if set(verification) != {"mode", "owner_evidence_schema_id"}:
                raise KnowledgeContractError(f"{gate_id} 的 owner 证据合同字段集合不一致")
            require_nonempty_string(
                verification.get("owner_evidence_schema_id"),
                label=f"gate_registry/{gate_id}/owner_evidence_schema_id",
            )
            continue
        if mode == "required_binding_verification_records_all_of":
            if set(verification) != {"mode", "required_binding_ids"}:
                raise KnowledgeContractError(f"{gate_id} 的派生绑定验证记录合同字段集合不一致")
            _validate_required_bindings(
                gate_id,
                verification,
                bindings=bindings,
                referenced_bindings=referenced_bindings,
            )
            continue
        if mode == "offhost_repository_isolated_target_and_latest_full_restore":
            expected_fields = {
                "cold_start_without_primary_host_secrets_required",
                "decryption_and_readback_task_code",
                "latest_successful_record_required",
                "mode",
                "required_binding_ids",
                "required_owner_record_schema_id",
                "required_owner_record_state",
                "server_retention_snapshot_restore_required",
            }
            if set(verification) != expected_fields:
                raise KnowledgeContractError(f"{gate_id} 的恢复证明合同字段集合不一致")
            _validate_required_bindings(
                gate_id,
                verification,
                bindings=bindings,
                referenced_bindings=referenced_bindings,
            )
            for field in (
                "decryption_and_readback_task_code",
                "required_owner_record_schema_id",
                "required_owner_record_state",
            ):
                require_nonempty_string(verification.get(field), label=f"gate_registry/{gate_id}/{field}")
            for field in (
                "cold_start_without_primary_host_secrets_required",
                "latest_successful_record_required",
                "server_retention_snapshot_restore_required",
            ):
                if verification.get(field) is not True:
                    raise KnowledgeContractError(f"gate_registry/{gate_id}/{field} 必须失败关闭")
            continue
        raise KnowledgeContractError(f"{gate_id} 使用未登记的门禁证明模式: {mode}")

    unreferenced = sorted(set(bindings) - referenced_bindings, key=lambda item: item.encode("utf-8"))
    if unreferenced:
        raise KnowledgeContractError(f"派生绑定未被任一阻断条件使用: {unreferenced}")


def _gate_ids_for_operations(gates: Mapping[str, Any], operation_codes: Sequence[str]) -> frozenset[str]:
    """从阻断码动态求出必须同时满足的门禁集合。"""

    operations = set(operation_codes)
    return frozenset(
        gate_id
        for gate_id, raw_gate in gates.items()
        if operations
        & set(require_mapping(raw_gate, label=f"gate_registry/{gate_id}").get("blocked_operation_codes", ()))
    )


def _resolved_service_profile(
    fixed_policies: Mapping[str, Any],
    service_id: str,
    raw_service: Any,
) -> Mapping[str, Any]:
    """解析部署服务本体或其唯一任务 profile。"""

    service = require_mapping(raw_service, label=f"deployment/services/{service_id}")
    pointer = service.get("task_profile_ref")
    if pointer is None:
        return service
    if set(service) != {"task_profile_ref"} or not isinstance(pointer, str):
        raise KnowledgeContractError(f"部署任务 {service_id} 只能保存 task_profile_ref")
    profile = require_mapping(
        resolve_json_pointer(
            {"fixed_policies": fixed_policies},
            pointer,
            label=f"deployment/services/{service_id}/task_profile_ref",
        ),
        label=f"deployment task profile/{service_id}",
    )
    if service_id == "kb-deletion-once":
        leaves = require_mapping(profile.get("target_profiles"), label="deletion/target_profiles")
        if set(leaves) != {"local", "postgres", "application"}:
            raise KnowledgeContractError("清理任务只允许本地、PostgreSQL 和应用三个配置")
        # 服务集合需包含 PostgreSQL 叶的实际联网能力；本地叶的无网能力另按精确配置核验。
        return {**profile, **require_mapping(leaves["postgres"], label="deletion/postgres")}
    return profile


def _service_sets(fixed_policies: Mapping[str, Any]) -> tuple[set[str], set[str], set[str]]:
    """从当前部署真源推导服务全集、联网服务和正式持久写服务。"""

    deployment = require_mapping(fixed_policies.get("deployment"), label="deployment")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    service_ids = set(services)
    networked: set[str] = set()
    persistent: set[str] = set()
    for service_id, raw_service in services.items():
        profile = _resolved_service_profile(fixed_policies, service_id, raw_service)
        addresses = require_sequence(profile.get("network_addresses"), label=f"{service_id}/network_addresses")
        if list(addresses) != ["none"]:
            networked.add(service_id)
        writes = require_sequence(
            profile.get("persistent_writes", profile.get("read_write_mounts")),
            label=f"{service_id}/persistent_writes",
        )
        if writes and any(not isinstance(path, str) or not path.startswith(_RESTORE_ROOT_PREFIX) for path in writes):
            persistent.add(service_id)
    return service_ids, networked, persistent


def _validate_condition_rules(
    rule_id: str,
    raw_rules: Any,
    *,
    gates: Mapping[str, Any],
    operation_codes: frozenset[str],
) -> tuple[set[str], set[str]]:
    """校验条件路径只引用当前已登记操作码并列全命中门禁。"""

    rules = require_sequence(raw_rules, label=f"gate_enforcement/{rule_id}/conditional_operation_rules")
    used_operations: set[str] = set()
    used_gates: set[str] = set()
    for index, raw_rule in enumerate(rules):
        rule = require_mapping(raw_rule, label=f"gate_enforcement/{rule_id}/condition/{index}")
        if set(rule) != _CONDITION_FIELDS:
            raise KnowledgeContractError(f"{rule_id} 的条件门禁字段固定集合不一致")
        for field in ("condition_code", "condition_field", "condition_schema_id"):
            require_nonempty_string(rule.get(field), label=f"gate_enforcement/{rule_id}/condition/{index}/{field}")
        condition_value = rule.get("condition_value")
        if not isinstance(condition_value, str) or not condition_value:
            raise KnowledgeContractError(f"{rule_id} 的条件值必须是非空机器字符串")
        if rule_id == "runtime_query" and (
            rule.get("condition_code") != "query_space_audience_is_platform_public"
            or rule.get("condition_schema_id") != "KnowledgeScopeV1"
            or rule.get("condition_field") != "audience_kind"
            or condition_value != "platform_public"
        ):
            raise KnowledgeContractError("运行时查询条件必须直接绑定公开知识空间受众字段")
        operations = require_unique_strings(
            rule.get("operation_codes"),
            label=f"gate_enforcement/{rule_id}/condition/{index}/operation_codes",
        )
        if any(code not in operation_codes for code in operations):
            raise KnowledgeContractError(f"{rule_id} 的条件门禁引用未登记操作码")
        required = require_unique_strings(
            rule.get("required_gate_ids"),
            label=f"gate_enforcement/{rule_id}/condition/{index}/required_gate_ids",
        )
        if set(required) != set(_gate_ids_for_operations(gates, operations)):
            raise KnowledgeContractError(f"{rule_id} 的条件路径没有列全全部命中门禁")
        used_operations.update(operations)
        used_gates.update(required)
    return used_operations, used_gates


def _validate_entrypoint_rules(
    fixed_policies: Mapping[str, Any],
    gates: Mapping[str, Any],
    operation_codes: frozenset[str],
) -> None:
    """按当前命令、服务和门禁注册表验证入口闭包，不维护第二份入口全集。"""

    enforcement = require_mapping(fixed_policies.get("gate_enforcement"), label="gate_enforcement")
    if set(enforcement) != {"entrypoint_rules", "evaluation_mode", "unresolved_condition_code"}:
        raise KnowledgeContractError("gate_enforcement 字段固定集合不一致")
    if (
        enforcement.get("evaluation_mode") != "all_matching_gates_required"
        or enforcement.get("unresolved_condition_code") != "fail_closed"
    ):
        raise KnowledgeContractError("入口必须失败关闭并同时满足全部命中门禁")

    local_access = require_mapping(fixed_policies.get("local_command_access"), label="local_command_access")
    commands = set(
        require_mapping(
            local_access.get("external_state_change_commands"),
            label="local_command_access/external_state_change_commands",
        )
    )
    service_ids, networked_services, persistent_services = _service_sets(fixed_policies)
    application_boundary = require_mapping(
        fixed_policies.get("application_query_boundary"),
        label="application_query_boundary",
    )
    query_entrypoint = require_nonempty_string(
        application_boundary.get("query_entrypoint_id"),
        label="application_query_boundary/query_entrypoint_id",
    )
    if re.fullmatch(r"knowledge_query_port_v[1-9][0-9]*", query_entrypoint) is None:
        raise KnowledgeContractError("知识查询入口必须使用规范正整数版本的固定基础名")

    rules = require_sequence(enforcement.get("entrypoint_rules"), label="gate_enforcement/entrypoint_rules")
    rule_ids: list[str] = []
    used_operations: set[str] = set()
    used_gates: set[str] = set()
    external_commands: set[str] = set()
    network_guarded: set[str] = set()
    persistent_guarded: set[str] = set()

    for raw_rule in rules:
        rule = require_mapping(raw_rule, label="gate_enforcement/rule")
        if set(rule) != _RULE_FIELDS:
            raise KnowledgeContractError("门禁入口规则字段固定集合不一致")
        rule_id = require_nonempty_string(rule.get("rule_id"), label="gate_enforcement/rule_id")
        rule_ids.append(rule_id)
        kind = require_nonempty_string(rule.get("entrypoint_kind"), label=f"gate_enforcement/{rule_id}/entrypoint_kind")
        if kind not in _ENTRYPOINT_KINDS:
            raise KnowledgeContractError(f"{rule_id} 使用未登记的入口类型: {kind}")
        entrypoint_ids = require_unique_strings(
            rule.get("entrypoint_ids"),
            label=f"gate_enforcement/{rule_id}/entrypoint_ids",
        )
        if rule_id == "runtime_query" and entrypoint_ids != (query_entrypoint,):
            raise KnowledgeContractError("运行时查询门禁入口必须与应用查询边界逐字一致")
        operations = require_unique_strings(
            rule.get("always_operation_codes"),
            label=f"gate_enforcement/{rule_id}/always_operation_codes",
            allow_empty=True,
        )
        if any(code not in operation_codes for code in operations):
            raise KnowledgeContractError(f"{rule_id} 引用了未登记门禁操作码")
        required = require_unique_strings(
            rule.get("required_gate_ids"),
            label=f"gate_enforcement/{rule_id}/required_gate_ids",
            allow_empty=True,
        )
        if set(required) != set(_gate_ids_for_operations(gates, operations)):
            raise KnowledgeContractError(f"{rule_id} 没有列全全部无条件命中门禁")

        if kind == "external_command":
            unknown = sorted(set(entrypoint_ids) - commands, key=lambda item: item.encode("utf-8"))
            if unknown:
                raise KnowledgeContractError(f"{rule_id} 引用了不存在的外部命令: {unknown}")
            external_commands.update(entrypoint_ids)
        elif kind == "service_start":
            unknown = sorted(set(entrypoint_ids) - service_ids, key=lambda item: item.encode("utf-8"))
            if unknown:
                raise KnowledgeContractError(f"{rule_id} 引用了不存在的部署服务: {unknown}")
            if "knowledge_network_connect" in operations:
                network_guarded.update(entrypoint_ids)
            if "formal_persistent_write" in operations:
                persistent_guarded.update(entrypoint_ids)

        condition_operations, condition_gates = _validate_condition_rules(
            rule_id,
            rule.get("conditional_operation_rules"),
            gates=gates,
            operation_codes=operation_codes,
        )
        used_operations.update(operations)
        used_operations.update(condition_operations)
        used_gates.update(required)
        used_gates.update(condition_gates)

    if len(rule_ids) != len(set(rule_ids)):
        raise KnowledgeContractError("门禁入口规则标识必须唯一")
    if external_commands != commands:
        missing = sorted(commands - external_commands, key=lambda item: item.encode("utf-8"))
        raise KnowledgeContractError(f"外部状态变更命令未全部进入门禁入口闭包: {missing}")
    if not networked_services.issubset(network_guarded):
        missing = sorted(networked_services - network_guarded, key=lambda item: item.encode("utf-8"))
        raise KnowledgeContractError(f"联网服务缺少 knowledge_network_connect 门禁: {missing}")
    if not persistent_services.issubset(persistent_guarded):
        missing = sorted(persistent_services - persistent_guarded, key=lambda item: item.encode("utf-8"))
        raise KnowledgeContractError(f"正式持久写服务缺少 formal_persistent_write 门禁: {missing}")
    if used_operations != set(operation_codes):
        missing = sorted(set(operation_codes) - used_operations, key=lambda item: item.encode("utf-8"))
        extra = sorted(used_operations - set(operation_codes), key=lambda item: item.encode("utf-8"))
        raise KnowledgeContractError(f"真实入口与门禁操作码闭包不一致：缺少 {missing}；多出 {extra}")
    if used_gates != set(gates):
        missing = sorted(set(gates) - used_gates, key=lambda item: item.encode("utf-8"))
        raise KnowledgeContractError(f"真实入口没有消费全部活动门禁: {missing}")


def validate_gate_contracts(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """执行阻断条件证明合同、操作码和真实入口全量校验。

    参数:
        root（Mapping[str, Any]）表示候选锁根对象。
        fixed_policies（Mapping[str, Any]）表示候选锁中已经解析的固定策略对象。
    """

    gates = require_mapping(fixed_policies.get("gate_registry"), label="fixed_policies/gate_registry")
    bindings = require_mapping(root.get("derived_bindings"), label="derived_bindings")
    operation_codes = _operation_codes(gates)
    _validate_gate_verification(gates, bindings)
    _validate_entrypoint_rules(fixed_policies, gates, operation_codes)
