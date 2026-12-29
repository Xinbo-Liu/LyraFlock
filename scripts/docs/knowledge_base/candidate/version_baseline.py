"""校验知识合同基线的只读来源、解析身份及各入口的消费边界。

本模块只拥有候选锁中版本基线的只读输入、解析结果与复用关系；验证记录字段、
任务结果和部署拓扑仍由各自检查器负责。
"""

from __future__ import annotations

import posixpath
from collections.abc import Mapping
from typing import Any, Final

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
)
from scripts.docs.knowledge_base.candidate.entrypoint_layout import (
    VERSION_BASELINE_FUNCTION,
    CandidateNamingProfile,
    require_candidate_naming_profile,
    require_entrypoint_responsibility,
)
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    iter_nodes,
    require_mapping,
    require_sequence,
    resolve_json_pointer,
)

VERSION_BASELINE_POLICY_REF: Final[str] = "#/fixed_policies/version_baseline"
_CANDIDATE_LOCK_SOURCE: Final[str] = str(KNOWLEDGE_CANDIDATE_LOCK_PATH)
_VERSION_MANIFEST_SOURCE: Final[str] = str(KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH)
_RUNTIME_BASELINE_PATH: Final[str] = str(KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH)


def _allowed_policy_ref_pointers(profile: CandidateNamingProfile) -> frozenset[str]:
    """返回当前版本允许复用知识合同基线的四个精确位置。"""

    return frozenset(
        {
            "#/fixed_policies/binding_probe_registry/execution_contract/version_baseline_policy_ref",
            f"#/fixed_policies/{profile.binding_verification_policy_key}/version_baseline_policy_ref",
            "#/fixed_policies/deployment/version_baseline_policy_ref",
            f"#/fixed_policies/{profile.task_policy_key}/version_baseline_policy_ref",
        }
    )


def _allowed_baseline_path_pointers(profile: CandidateNamingProfile) -> Mapping[str, frozenset[str]]:
    """返回两份合同输入与一份运行记录的精确挂载位置。"""

    return {
        _CANDIDATE_LOCK_SOURCE: frozenset(
            {
                "#/fixed_policies/version_baseline/candidate_lock_source",
            }
        ),
        _VERSION_MANIFEST_SOURCE: frozenset({"#/fixed_policies/version_baseline/version_manifest_source"}),
        _RUNTIME_BASELINE_PATH: frozenset(
            {f"#/fixed_policies/version_baseline/{profile.runtime_baseline_field_prefix}_path"}
        ),
    }


def _approved_source_mount_pointers(fixed_policies: Mapping[str, Any]) -> Mapping[str, frozenset[str]]:
    """在批准任务角色中核对原件消费；数组位置不承担授权身份。

    参数:
        fixed_policies（Mapping[str, Any]）表示同一候选的全部固定策略，不能由任务声明新增消费角色。

    返回:
        Mapping[str, frozenset[str]]: 每份受保护原文件在已核只读列表中的实际位置。
    """
    approved = {
        "#/recovery/backup_pipeline/task_profiles/kb-backup-once": frozenset({
            _CANDIDATE_LOCK_SOURCE,
        }),
        "#/version_evaluation/execution/task_profile": frozenset({
            _CANDIDATE_LOCK_SOURCE, _VERSION_MANIFEST_SOURCE,
        }),
        "#/version_evaluation/execution/calibration_inputs": frozenset({
            _CANDIDATE_LOCK_SOURCE, _VERSION_MANIFEST_SOURCE,
        }),
    }
    result: dict[str, set[str]] = {}
    for profile_pointer, required_paths in approved.items():
        task_profile = require_mapping(resolve_json_pointer(fixed_policies, profile_pointer), label=profile_pointer)
        mounts = require_sequence(task_profile.get("read_only_mounts"), label=f"{profile_pointer}/read_only_mounts")
        observed: set[str] = set()
        for index, mount in enumerate(mounts):
            if not isinstance(mount, str) or not mount.startswith("/"):
                raise KnowledgeContractError(f"批准的知识合同原件消费必须声明只读绝对路径: {profile_pointer}")
            normalized = _canonical_absolute_path(mount)
            if normalized not in required_paths:
                continue
            if normalized in observed:
                raise KnowledgeContractError(f"同一任务配置不得重复挂载知识合同原件: {profile_pointer}")
            observed.add(normalized)
            pointer = f"#/fixed_policies{profile_pointer[1:]}/read_only_mounts/{index}"
            result.setdefault(normalized, set()).add(pointer)
        if observed != required_paths:
            raise KnowledgeContractError(f"批准任务缺少知识合同原件的精确只读挂载: {profile_pointer}")
    return {path: frozenset(pointers) for path, pointers in result.items()}


def build_version_baseline_policy(profile: CandidateNamingProfile) -> dict[str, Any]:
    """根据固定合同命名配置构造唯一知识合同基线策略。

    参数:
        profile（CandidateNamingProfile）表示固定合同的机器命名配置。

    返回:
        dict[str, Any]: 固定输入、摘要闭包、失败策略与唯一解析入口组成的基线策略对象。
    """

    runtime_prefix = profile.runtime_baseline_field_prefix
    return {
        "schema_id": "KnowledgeContractBaselineV1",
        "resolver_entrypoint": profile.version_baseline_entrypoint,
        "resolution_code": "read_release_selected_version_then_verify_candidate_and_manifest_exact_bytes_once",
        "result_fields": [
            "document_version",
            "candidate_lock_digest",
            "version_manifest_digest",
        ],
        "consumer_codes": [
            "application_integration_binding",
            "environment_binding_probe",
            "management_build_admission",
            "one_shot_task_launcher",
        ],
        "candidate_lock_source": _CANDIDATE_LOCK_SOURCE,
        "candidate_lock_read_only": True,
        "candidate_lock_digest_code": "sha256_exact_candidate_lock_bytes",
        "candidate_lock_manifest_binding_code": "SHA256SUMS_candidate-lock.json_entry_equals_loaded_bytes",
        "version_manifest_source": _VERSION_MANIFEST_SOURCE,
        "version_manifest_read_only": True,
        "source_installation_code": (
            "atomic_release_identity_and_root_owned_contract_bundle_before_any_consumer_start"
        ),
        "source_owner_uid": 0,
        "source_owner_gid": 0,
        "source_mode": "0444",
        "version_selector_code": "release_identity.knowledge_base_contract",
        "release_identity_source": (
            "agent_contracts.release_identity:KNOWLEDGE_BASE_CONTRACT_VERSION"
        ),
        "release_identity_origin": (
            "release/current.json#/module_versions/knowledge_base_contract"
        ),
        "candidate_version_assertion_code": (
            "candidate_lock.document_version_equals_release_selected_contract"
        ),
        "version_manifest_digest_code": "sha256_exact_manifest_bytes",
        f"{runtime_prefix}_path": _RUNTIME_BASELINE_PATH,
        f"{runtime_prefix}_code": "root_owned_launcher_rfc8785_single_write_read_only_mount",
        f"{runtime_prefix}_owner_uid": 0,
        f"{runtime_prefix}_owner_gid": 0,
        f"{runtime_prefix}_mode": "0444",
        "caller_supplied_version_or_digest_forbidden": True,
        "resolution_failure_codes": [
            "candidate_lock_digest_mismatch",
            "candidate_lock_unreadable",
            "selected_contract_candidate_version_mismatch",
            f"{runtime_prefix}_unavailable_or_invalid",
            "version_manifest_unreadable",
        ],
        "owner_contract_id": "KB-CAND-001",
    }


def _canonical_absolute_path(value: str) -> str:
    """折叠绝对 POSIX 路径的多余前导斜杠和点路径。"""

    return posixpath.normpath("/" + value.lstrip("/"))


def _protected_path_exposed_by(candidate: str, protected: str) -> bool:
    """判断候选路径是否直接指向或作为目录覆盖受保护文件。"""

    if candidate == protected:
        return True
    prefix = candidate.rstrip("/") + "/"
    return protected.startswith(prefix)


def validate_version_baseline_contract(
    fixed_policies: Mapping[str, Any],
    *,
    document_version: object,
) -> None:
    """要求所有验证与任务入口复用同一知识合同基线解析结果。

    参数:
        fixed_policies（Mapping[str, Any]）表示候选锁中的固定策略对象。
        document_version（object）表示必须匹配固定合同的文档版本。

    异常:
        KnowledgeContractError: 输入路径、版本选择、摘要关系、失败关闭或复用引用不一致时抛出。
    """

    profile = require_candidate_naming_profile(document_version)
    policy = require_mapping(
        fixed_policies.get("version_baseline"),
        label="fixed_policies/version_baseline",
    )
    if policy != build_version_baseline_policy(profile):
        raise KnowledgeContractError("知识合同基线必须固定两份只读输入、摘要闭包和唯一复用解析器")
    require_entrypoint_responsibility(
        policy.get("resolver_entrypoint"),
        expected_module=profile.version_baseline_module,
        expected_function=VERSION_BASELINE_FUNCTION,
        responsibility_module=profile.filesystem_adapter_module,
        label="fixed_policies/version_baseline/resolver_entrypoint",
        implementation_module=profile.knowledge_implementation_module,
    )

    binding_record = require_mapping(
        fixed_policies.get(profile.binding_verification_policy_key),
        label=f"fixed_policies/{profile.binding_verification_policy_key}",
    )
    if binding_record.get("version_baseline_policy_ref") != VERSION_BASELINE_POLICY_REF:
        raise KnowledgeContractError("环境绑定验证记录必须复用知识合同基线解析器")

    probe_registry = require_mapping(
        fixed_policies.get("binding_probe_registry"),
        label="fixed_policies/binding_probe_registry",
    )
    probe_execution = require_mapping(
        probe_registry.get("execution_contract"),
        label="binding_probe_registry/execution_contract",
    )
    if probe_execution.get("version_baseline_policy_ref") != VERSION_BASELINE_POLICY_REF:
        raise KnowledgeContractError("环境探针必须复用知识合同基线解析器")

    task_result = require_mapping(
        fixed_policies.get(profile.task_policy_key),
        label=f"fixed_policies/{profile.task_policy_key}",
    )
    if task_result.get("version_baseline_policy_ref") != VERSION_BASELINE_POLICY_REF:
        raise KnowledgeContractError("一次性任务必须复用知识合同基线解析器")

    deployment = require_mapping(
        fixed_policies.get("deployment"),
        label="fixed_policies/deployment",
    )
    if deployment.get("version_baseline_policy_ref") != VERSION_BASELINE_POLICY_REF:
        raise KnowledgeContractError("部署策略必须引用唯一知识合同基线")

    allowed_policy_refs = _allowed_policy_ref_pointers(profile)
    allowed_baseline_paths = _allowed_baseline_path_pointers(profile)
    approved_source_mounts = _approved_source_mount_pointers(fixed_policies)
    for pointer, value in iter_nodes(fixed_policies, pointer="#/fixed_policies"):
        if value == VERSION_BASELINE_POLICY_REF and pointer not in allowed_policy_refs:
            raise KnowledgeContractError(f"知识合同基线出现未批准的重复引用: {pointer}")
        if isinstance(value, str) and value.startswith("safe_upstream.knowledge_base."):
            raise KnowledgeContractError(f"本地知识库实现不得进入网络出站边界: {pointer}")
        if not isinstance(value, str) or not value.startswith("/"):
            continue
        normalized = _canonical_absolute_path(value)
        allowed_pointers = allowed_baseline_paths.get(normalized)
        if allowed_pointers is not None:
            if pointer not in allowed_pointers | approved_source_mounts.get(normalized, frozenset()):
                raise KnowledgeContractError(f"知识合同基线输入或副本不得在单个服务中重复挂载: {pointer}")
            continue
        if any(_protected_path_exposed_by(normalized, protected) for protected in allowed_baseline_paths):
            raise KnowledgeContractError(f"知识合同基线输入或副本不得经父目录重复暴露: {pointer}")
