"""校验当前一次性任务结果结构、独立核验和任务引用闭包。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_TASK_RESULT_ROOT_PATH
from scripts.docs.knowledge_base.candidate.entrypoint_layout import (
    CandidateNamingProfile,
    current_candidate_naming_profile_v1,
    require_module_responsibility,
)
from scripts.docs.knowledge_base.candidate.version_baseline import VERSION_BASELINE_POLICY_REF
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    iter_nodes,
    json_values_equal_exact_type,
    require_mapping,
    require_nonempty_string,
    require_sequence,
    require_stable_id,
    resolve_json_pointer,
)

_ENVELOPE_FIELDS: Final = (
    "schema_version",
    "outbox_ref",
    "operation_ref",
    "task_code",
    "task_result_profile_id",
    "candidate_lock_digest",
    "version_manifest_digest",
    "input_digest",
    "producer_artifact_digest",
    "started_at",
    "completed_at",
    "outcome",
    "result",
    "record_digest",
)
_RESULT_FIELD_TYPES: Final = frozenset(
    {"boolean", "sha256", "text", "timestamptz_utc", "uint64", "uuidv7"}
)
_PREDICATE_OPERATORS: Final = frozenset(
    {"equals", "equals_authoritative", "equals_task_input"}
)
_VERIFIER_FUNCTION = re.compile(r"verify_[a-z][a-z0-9_]*_v1")


def _exact_keys(value: Mapping[str, Any], expected: set[str], *, label: str) -> None:
    """要求对象字段集合精确一致。"""

    actual = set(value)
    if actual != expected:
        raise KnowledgeContractError(
            f"{label} 字段集合不一致：缺少 {sorted(expected - actual)}；多出 {sorted(actual - expected)}"
        )


def _unique_strings(value: Any, *, label: str) -> tuple[str, ...]:
    """读取非空、无重复字符串数组。"""

    items = require_sequence(value, label=label)
    if (
        not items
        or any(not isinstance(item, str) or not item or item != item.strip() for item in items)
        or len(items) != len(set(items))
    ):
        raise KnowledgeContractError(f"{label} 必须是非空、无重复字符串数组")
    return tuple(items)


def _validate_envelope(policy: Mapping[str, Any], profile: CandidateNamingProfile) -> None:
    """验证任务结果外层、基线绑定与独立核验入口。"""

    if profile.task_policy_key != "task_result" or profile.task_schema_id != "OneShotTaskResultV1":
        raise KnowledgeContractError("当前候选命名配置必须使用唯一 task_result 合同")

    temporary_key = profile.temporary_task_result_key
    _exact_keys(
        policy,
        {
            "control_plane_acceptance",
            "field_contracts",
            "independent_verifier_module",
            "outcome_codes",
            "profiles",
            "record_digest_code",
            "record_digest_role",
            "required_envelope_fields",
            "schema_id",
            temporary_key,
            "version_baseline_policy_ref",
        },
        label="task_result",
    )
    if policy.get("schema_id") != profile.task_schema_id:
        raise KnowledgeContractError("task_result/schema_id 必须是 OneShotTaskResultV1")
    if policy.get("version_baseline_policy_ref") != VERSION_BASELINE_POLICY_REF:
        raise KnowledgeContractError("任务结果必须引用唯一知识合同基线")
    require_module_responsibility(
        policy.get("independent_verifier_module"),
        expected_module=profile.task_verifier_module,
        responsibility_module=profile.control_application_module,
        label="task_result/independent_verifier_module",
        implementation_module=profile.knowledge_implementation_module,
    )
    required_envelope_fields = require_sequence(
        policy.get("required_envelope_fields"),
        label="task_result/envelope",
    )
    if tuple(required_envelope_fields) != _ENVELOPE_FIELDS:
        raise KnowledgeContractError("OneShotTaskResultV1 envelope 字段或顺序不一致")

    contracts: dict[str, Mapping[str, Any]] = {}
    for index, raw in enumerate(require_sequence(policy.get("field_contracts"), label="task_result/field_contracts")):
        contract = require_mapping(raw, label=f"task_result/field_contracts/{index}")
        _exact_keys(contract, {"field", "type", "source_code"}, label=f"task_result field {index}")
        field = require_stable_id(contract.get("field"), label=f"task_result/{index}/field")
        if field in contracts:
            raise KnowledgeContractError(f"OneShotTaskResultV1 字段约束重复: {field}")
        require_stable_id(contract.get("type"), label=f"task_result/{field}/type")
        require_stable_id(contract.get("source_code"), label=f"task_result/{field}/source_code")
        contracts[field] = contract

    if tuple(contracts) != _ENVELOPE_FIELDS:
        raise KnowledgeContractError("OneShotTaskResultV1 每个字段必须按同一顺序有且仅有一个机器约束")
    critical_contracts = {
        "task_result_profile_id": {
            "field": "task_result_profile_id",
            "type": "text",
            "source_code": "selected_task_profile.task_result_profile_id",
        },
        "candidate_lock_digest": {
            "field": "candidate_lock_digest",
            "type": "sha256",
            "source_code": "version_baseline_resolver_candidate_lock_digest",
        },
        "version_manifest_digest": {
            "field": "version_manifest_digest",
            "type": "sha256",
            "source_code": "version_baseline_resolver_version_manifest_digest",
        },
        "result": {
            "field": "result",
            "type": "object",
            "source_code": "selected_task_result_profile",
        },
    }
    if any(contracts[field] != expected for field, expected in critical_contracts.items()):
        raise KnowledgeContractError("任务结果的 profile、版本摘要或结果正文来源不一致")

    if policy.get("outcome_codes") != ["failed", "succeeded"]:
        raise KnowledgeContractError("任务进程结果只能是 failed 或 succeeded")
    if policy.get("record_digest_code") != "sha256_rfc8785_excluding_record_digest":
        raise KnowledgeContractError("任务结果摘要必须覆盖除自身外的完整 RFC 8785 对象")
    if policy.get("record_digest_role") != "transport_integrity_only_not_success_evidence":
        raise KnowledgeContractError("record_digest 只能证明传输完整性，不能充当成功证据")

    temporary = require_mapping(policy.get(temporary_key), label=f"task_result/{temporary_key}")
    _exact_keys(
        temporary,
        {
            "container_path",
            "create_mode",
            "host_path_template",
            "maximum_bytes",
            "post_acceptance_cleanup",
            "write_code",
        },
        label=f"task_result/{temporary_key}",
    )
    if not json_values_equal_exact_type(temporary, {
        "host_path_template": f"{KNOWLEDGE_TASK_RESULT_ROOT_PATH}/<outbox_ref>/result.json",
        "container_path": str(KNOWLEDGE_TASK_RESULT_ROOT_PATH / "result.json"),
        "create_mode": "create_new",
        "maximum_bytes": 1048576,
        "write_code": "single_write_fsync_close",
        "post_acceptance_cleanup": "unlink_then_remove_outbox_directory",
    }):
        raise KnowledgeContractError("任务结果临时文件路径、写入方式或清理边界不一致")


def _validate_acceptance(policy: Mapping[str, Any]) -> None:
    """验证控制面不能信任任务自报结果。"""

    acceptance = require_mapping(policy.get("control_plane_acceptance"), label="task_result/control_plane_acceptance")
    _exact_keys(
        acceptance,
        {
            "accepted_result_digest_code",
            "ambiguous_or_unverifiable_state",
            "consumer_role",
            "persistence_targets",
            "raw_result_persistence_forbidden",
            "verification_sequence_codes",
            "worker_exit_code_sufficient",
            "worker_result_sufficient",
        },
        label="task_result/control_plane_acceptance",
    )
    if (
        acceptance.get("consumer_role") != "kb_control_service"
        or acceptance.get("worker_exit_code_sufficient") is not False
        or acceptance.get("worker_result_sufficient") is not False
        or acceptance.get("raw_result_persistence_forbidden") is not True
        or acceptance.get("ambiguous_or_unverifiable_state") != "result_unknown"
        or acceptance.get("accepted_result_digest_code") != "sha256_rfc8785_independently_reconstructed_result"
    ):
        raise KnowledgeContractError("任务退出码或自报结果不得直接驱动控制面成功状态")
    if _unique_strings(acceptance.get("verification_sequence_codes"), label="task_result verification sequence") != (
        "parse_exact_envelope",
        "bind_resolved_version_baseline_outbox_operation_profile_input_and_producer",
        "recompute_record_digest",
        "run_profile_independent_verifier",
        "evaluate_profile_success_predicate",
        "persist_verified_result_digest_then_transition_state",
    ):
        raise KnowledgeContractError("控制面独立核验顺序不一致")
    persistence = require_mapping(acceptance.get("persistence_targets"), label="task_result/persistence_targets")
    if persistence != {
        "operation": "kb_control.operation.result_digest",
        "outbox": "kb_control.outbox.external_result_digest",
    }:
        raise KnowledgeContractError("独立核验结果只能持久化到 operation 与 outbox 摘要列")


def _validate_predicate(value: Any, *, result_fields: Mapping[str, Any], label: str) -> None:
    """验证成功谓词覆盖全部结果字段，常量类型必须匹配对应字段声明。"""

    seen: set[str] = set()
    for index, raw in enumerate(require_sequence(value, label=label)):
        check = require_mapping(raw, label=f"{label}/{index}")
        operator = require_stable_id(check.get("operator"), label=f"{label}/{index}/operator")
        if operator not in _PREDICATE_OPERATORS:
            raise KnowledgeContractError(f"{label}/{index}/operator 不属于固定谓词操作符")
        _exact_keys(
            check,
            {"field", "operator", "expected"} if operator == "equals" else {"field", "operator"},
            label=f"{label}/{index}",
        )
        field = require_stable_id(check.get("field"), label=f"{label}/{index}/field")
        if field not in result_fields or field in seen:
            raise KnowledgeContractError(f"{label} 必须恰好一次引用每个结果字段")
        if operator == "equals":
            expected = check["expected"]
            field_type = result_fields[field]
            if field_type == "uint64":
                if type(expected) is not int:
                    raise KnowledgeContractError(f"{label}/{index}/expected 与结果字段声明类型不一致")
                if not 0 <= expected < 1 << 64:
                    raise KnowledgeContractError(f"{label}/{index}/expected 超出 uint64 范围")
            elif field_type == "boolean":
                if type(expected) is not bool:
                    raise KnowledgeContractError(f"{label}/{index}/expected 与结果字段声明类型不一致")
            elif type(expected) is not str:
                raise KnowledgeContractError(f"{label}/{index}/expected 与结果字段声明类型不一致")
        seen.add(field)
    if seen != set(result_fields):
        raise KnowledgeContractError(f"{label} 未完整覆盖结果字段")


def _validate_profiles(policy: Mapping[str, Any]) -> tuple[Mapping[str, Any], set[str]]:
    """验证结果 profile 与独立核验函数形成闭集。"""

    profiles = require_mapping(policy.get("profiles"), label="task_result/profiles")
    if not profiles:
        raise KnowledgeContractError("task_result/profiles 不得为空")

    task_codes: set[str] = set()
    functions: set[str] = set()
    for profile_id, raw in profiles.items():
        require_stable_id(profile_id, label="task result profile id")
        profile = require_mapping(raw, label=f"task_result/profiles/{profile_id}")
        _exact_keys(
            profile,
            {"independent_verification", "result_fields", "success_predicate", "task_code"},
            label=f"task_result/profiles/{profile_id}",
        )
        task_code = require_stable_id(profile.get("task_code"), label=f"{profile_id}/task_code")
        if task_code in task_codes:
            raise KnowledgeContractError(f"task_result task_code 重复: {task_code}")
        task_codes.add(task_code)

        result_fields = require_mapping(profile.get("result_fields"), label=f"{profile_id}/result_fields")
        if not result_fields:
            raise KnowledgeContractError(f"{profile_id}/result_fields 不得为空")
        if any(
            not isinstance(field, str) or not field
            or not isinstance(field_type, str) or field_type not in _RESULT_FIELD_TYPES
            for field, field_type in result_fields.items()
        ):
            raise KnowledgeContractError(f"{profile_id} 包含非法结果字段或类型")
        _validate_predicate(
            profile.get("success_predicate"),
            result_fields=result_fields,
            label=f"{profile_id}/success_predicate",
        )

        verification = require_mapping(
            profile.get("independent_verification"),
            label=f"{profile_id}/independent_verification",
        )
        _exact_keys(
            verification,
            {
                "authoritative_source_codes",
                "function_code",
                "recomputed_result_fields",
                "worker_result_only_sufficient",
            },
            label=f"{profile_id}/independent_verification",
        )
        function = require_nonempty_string(verification.get("function_code"), label=f"{profile_id}/function_code")
        if _VERIFIER_FUNCTION.fullmatch(function) is None or function in functions:
            raise KnowledgeContractError(f"{profile_id} 必须绑定唯一独立核验函数")
        functions.add(function)
        if verification.get("worker_result_only_sufficient") is not False:
            raise KnowledgeContractError(f"{profile_id} 不得把任务自报结果当作独立核验")
        _unique_strings(
            verification.get("authoritative_source_codes"),
            label=f"{profile_id}/authoritative_source_codes",
        )
        recomputed = _unique_strings(
            verification.get("recomputed_result_fields"),
            label=f"{profile_id}/recomputed_result_fields",
        )
        if set(recomputed) != set(result_fields):
            raise KnowledgeContractError(f"{profile_id} 的全部结果字段都必须由控制面重新计算")

    return profiles, task_codes


def _validate_profile_references(
    fixed_policies: Mapping[str, Any],
    *,
    profiles: Mapping[str, Any],
    task_codes: set[str],
) -> None:
    """要求每个结果配置由对应实际部署任务恰好引用一次，不从路径子串猜测身份。

    显式 task_code 是首要身份，存在但非法时不得回退；未声明时只接受直接所属
    JSON 键与任务码完整一致。父目录、相似前缀与祖先节点不授予任务身份。
    持有结果引用的节点还必须是同任务部署服务指针解析出的运行配置，不能由
    任意位置的同身份节点替代；配置目录可变，部署引用与结果拥有者必须同步。
    """

    deployment = require_mapping(fixed_policies.get("deployment"), label="fixed_policies/deployment")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    references = {profile_id: 0 for profile_id in profiles}
    referenced_task_codes: set[str] = set()
    for pointer, node in iter_nodes(fixed_policies, pointer="#/fixed_policies"):
        if not isinstance(node, dict) or pointer.startswith("#/fixed_policies/task_result/"):
            continue
        profile_id = node.get("task_result_profile_id")
        if profile_id is None:
            continue
        profile_id = require_stable_id(profile_id, label=f"{pointer}/task_result_profile_id")
        profile = require_mapping(profiles.get(profile_id), label=f"task_result/profiles/{profile_id}")
        task_code = require_stable_id(profile.get("task_code"), label=f"task_result/profiles/{profile_id}/task_code")
        if "task_code" in node:
            identity_matches = require_stable_id(node["task_code"], label=f"{pointer}/task_code") == task_code
        else:
            escaped_task_code = task_code.replace("~", "~0").replace("/", "~1")
            identity_matches = pointer.rsplit("/", 1)[-1] == escaped_task_code
        if not identity_matches:
            raise KnowledgeContractError(f"{pointer} 的任务名称与 task_result profile/{profile_id} 不一致")
        service_label = f"deployment/services/{task_code}"
        service = require_mapping(services.get(task_code), label=service_label)
        _exact_keys(service, {"task_profile_ref"}, label=service_label)
        task_pointer = require_nonempty_string(
            service.get("task_profile_ref"), label=f"{service_label}/task_profile_ref",
        )
        deployed_task = resolve_json_pointer(
            {"fixed_policies": fixed_policies}, task_pointer, label=f"{service_label}/task_profile_ref",
        )
        if deployed_task is not node:
            raise KnowledgeContractError(f"{pointer} 的结果引用必须属于 {task_code} 的实际部署任务")
        references[profile_id] += 1
        referenced_task_codes.add(task_code)

    if set(references.values()) != {1} or referenced_task_codes != task_codes:
        raise KnowledgeContractError(f"task_result profile 必须被对应唯一任务配置恰好引用一次: {references}")


_CURRENT_PROFILE: Final = current_candidate_naming_profile_v1()


def validate_task_receipts(fixed_policies: Mapping[str, Any]) -> None:
    """执行当前 ``task_result`` 合同的完整闭合检查。

    参数:
        fixed_policies（Mapping[str, Any]）表示候选锁中的当前固定策略对象。
    """

    policy = require_mapping(fixed_policies.get("task_result"), label="fixed_policies/task_result")
    _validate_envelope(policy, _CURRENT_PROFILE)
    _validate_acceptance(policy)
    profiles, task_codes = _validate_profiles(policy)
    _validate_profile_references(fixed_policies, profiles=profiles, task_codes=task_codes)
