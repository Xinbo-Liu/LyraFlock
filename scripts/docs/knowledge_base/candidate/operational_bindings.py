"""校验公开接口、显存、备份网络与当前成员访问快照的运行绑定。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CAS_ROOT_PATH,
    KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH,
)
from scripts.docs.knowledge_base.candidate.backup_restore_contracts import validate_backup_restore_contracts
from scripts.docs.knowledge_base.candidate.entrypoint_layout import require_candidate_naming_profile
from scripts.docs.knowledge_base.candidate.internal_transport import validate_internal_transport
from scripts.docs.knowledge_base.candidate.recovery_identity_contracts import (
    validate_recovery_identity_contracts,
)
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    json_values_equal_exact_type,
    require_mapping,
    require_nonempty_string,
    require_positive_integer,
    require_sequence,
    require_unique_string_set,
    resolve_json_pointer,
)

_PUBLIC_API_VERSION = re.compile(r"v[1-9][0-9]*")
_SUPPORTED_PLATFORM = {
    "operating_system": "Ubuntu 22.04 LTS",
    "architecture": "linux/amd64",
    "python": "3.12.10",
}
_MINIMUM_HOST_CPU_LOGICAL_CORES = 12
_MINIMUM_HOST_MEMORY_GIB = 64
_MINIMUM_KNOWLEDGE_GPU_MEMORY_GIB = 40


def _validate_public_api_version(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """要求公开路由主版本独立于知识库文档版本。"""

    api = require_mapping(fixed_policies.get("api"), label="fixed_policies/api")
    version = require_nonempty_string(api.get("public_api_version"), label="api/public_api_version")
    if _PUBLIC_API_VERSION.fullmatch(version) is None:
        raise KnowledgeContractError("public_api_version 必须是稳定公开路由主版本")
    if version == root.get("document_version"):
        raise KnowledgeContractError("public_api_version 不得复用知识库 document_version")


def _validate_portable_platform_resources(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """验证平台资源下限和知识单卡绑定；共享模型的资源由模型网关单独准入。"""

    profile = require_candidate_naming_profile(root.get("document_version"))
    target = require_mapping(root.get("target_platform"), label="target_platform")
    if set(target) != {
        "operating_system",
        "architecture",
        "minimum_cpu_logical_cores",
        "minimum_memory_gib",
        "required_gpu_count",
        "minimum_gpu_memory_gib",
        "python",
    }:
        raise KnowledgeContractError("target_platform 只能登记可移植的平台与最低资源要求")
    for field, value in _SUPPORTED_PLATFORM.items():
        if target.get(field) != value:
            raise KnowledgeContractError(f"target_platform/{field} 必须使用受支持的软件和架构身份")
    if require_positive_integer(
        target.get("minimum_cpu_logical_cores"), label="target_platform/minimum_cpu_logical_cores"
    ) < _MINIMUM_HOST_CPU_LOGICAL_CORES:
        raise KnowledgeContractError("宿主 CPU 准入下限不得低于 12 个逻辑核心")
    if require_positive_integer(target.get("minimum_memory_gib"), label="target_platform/minimum_memory_gib") < (
        _MINIMUM_HOST_MEMORY_GIB
    ):
        raise KnowledgeContractError("宿主内存准入下限不得低于 64 GiB")
    if not json_values_equal_exact_type(target.get("required_gpu_count"), 1):
        raise KnowledgeContractError("知识计算必须只要求一块可绑定 GPU")
    profiles = require_mapping(fixed_policies.get("gpu_profiles"), label="fixed_policies/gpu_profiles")
    gpu_memory = require_positive_integer(
        target.get("minimum_gpu_memory_gib"), label="target_platform/minimum_gpu_memory_gib"
    )
    if (profiles.get("selected_gpu_binding_ref") != "#/derived_bindings/knowledge-gpu-uuid"
            or not json_values_equal_exact_type(profiles.get("other_gpu_knowledge_compute_forbidden"), True)):
        raise KnowledgeContractError("知识计算必须绑定选定 GPU，不能使用其他 GPU")
    resolve_json_pointer(root, profiles["selected_gpu_binding_ref"])
    if "generation_memory_limit_gib" in profiles:
        raise KnowledgeContractError("知识资源合同不得为共享任务模型登记第二份显存限制")
    import_build_start_reserve = require_positive_integer(
        profiles.get(profile.import_processing_start_free_memory_field),
        label=f"gpu_profiles/{profile.import_processing_start_free_memory_field}",
    )
    if gpu_memory < _MINIMUM_KNOWLEDGE_GPU_MEMORY_GIB or import_build_start_reserve > gpu_memory:
        raise KnowledgeContractError("知识单卡必须满足原平台最低显存及资料处理启动余量")


def _validate_acl_snapshot_schema(fixed_policies: Mapping[str, Any]) -> None:
    """核对快照类型与安全策略声明，不重复登记应用内部字段映射或读取时点。

    当前权限事实由各身份适配器读取，材料授权由知识查询核心核验；本检查不替代运行时授权。
    """

    acl = require_mapping(fixed_policies.get("acl"), label="fixed_policies/acl")
    if acl.get("current_user_access_snapshot_schema_id") != "CurrentUserAccessSnapshotV1":
        raise KnowledgeContractError("ACL 必须逐字消费 owner 的 CurrentUserAccessSnapshotV1")
    expected_contract = {
        "auth_session_revocation_check_required": True,
        "client_supplied_snapshot_forbidden": True,
        "maximum_lifetime_seconds": 60,
        "persistent_storage_forbidden": True,
        "reuse_across_requests_forbidden": True,
    }
    if not json_values_equal_exact_type(acl.get("current_user_access_snapshot_contract"), expected_contract):
        raise KnowledgeContractError("当前成员访问快照声明只保留撤权、客户端输入、时效、持久化与跨请求复用约束")
    if "authentication_binding_schema_id" in acl:
        raise KnowledgeContractError("ACL 不得本地另造 AuthenticationBindingV1 schema")
    if {"policy_command_codes", "policy_event_codes"}.intersection(acl):
        raise KnowledgeContractError("ACL 不得重复保存可由外部人类意图注册表推导的命令固定集合")
    if "management_capability_codes" in acl:
        raise KnowledgeContractError("ACL 不得重新引入逐命令能力清单")


def _validate_import_build_staging_path(fixed_policies: Mapping[str, Any]) -> None:
    """让资料导入与索引构建工作区只按构建尝试身份隔离，不复用父操作身份。"""

    deployment = require_mapping(fixed_policies.get("deployment"), label="fixed_policies/deployment")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    import_build_service = require_mapping(
        services.get("kb-import-build-worker"),
        label="deployment/services/kb-import-build-worker",
    )
    persistent_writes = require_unique_string_set(
        import_build_service.get("persistent_writes"),
        label="deployment/services/kb-import-build-worker/persistent_writes",
    )
    expected = {
        str(KNOWLEDGE_CAS_ROOT_PATH),
        f"{KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH}/<attempt_ref>",
    }
    if persistent_writes != expected:
        raise KnowledgeContractError("资料导入与索引构建服务的持久写路径必须由唯一构建尝试引用隔离")
    mounts = require_sequence(import_build_service.get("mounts"), label="import build worker/mounts")
    mount_codes = [require_mapping(mount, label="import build mount").get("mount_code") for mount in mounts]
    if mount_codes != [
        "build_attempt_staging",
        "content_task_broker_socket",
        "document_parser_socket_root",
        "import_operation_identity",
        "import_package_inbox",
        "space_cas",
        "embedding_tokenizer_model",
    ]:
        raise KnowledgeContractError("工作器只能挂载本次输入、暂存与精确只读分词器，不能挂载已发布规范树")
    tei = require_mapping(services.get("kb-tei"), label="deployment/services/kb-tei")
    model_mounts = require_sequence(tei.get("mounts"), label="kb-tei/mounts")
    if len(model_mounts) != 1:
        raise KnowledgeContractError("分词器必须复用唯一嵌入模型挂载")
    model_mount = require_mapping(model_mounts[0], label="kb-tei/model mount")
    if model_mount.get("read_only") is not True or not json_values_equal_exact_type(
        mounts[-1],
        {"mount_code": "embedding_tokenizer_model", **model_mount, "recursive": False, "propagation": "rprivate"},
    ):
        raise KnowledgeContractError("构建分词器必须只读复用 TEI 的同一精确模型 revision")


def _validate_clamav_signature_version(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """校验固定特征库版本与逐次 PostgreSQL 扫描证明，禁止库龄准入和旧证明复用。"""

    content_safety = require_mapping(fixed_policies.get("content_safety"), label="content_safety")
    if content_safety.get("clamav_component_id") != "clamav-malware-scanner-1.5.4":
        raise KnowledgeContractError("内容安全策略必须使用唯一 ClamAV 组件")
    if list(content_safety.get("clamav_required_stages", ())) != ["raw_object", "canonical_output"]:
        raise KnowledgeContractError("原文件和规范输出都必须经过 ClamAV")

    if "signature_freshness" in content_safety:
        raise KnowledgeContractError("病毒特征库只允许固定版本策略，不保留库龄准入字段")
    version_policy = require_mapping(
        content_safety.get("signature_version_policy"),
        label="content_safety/signature_version_policy",
    )
    if version_policy.get("acceptance_predicate") != "signature_build_at<=observed_at":
        raise KnowledgeContractError("固定特征库构建时间不得晚于本次 PostgreSQL 观察时间，不按库龄拒绝")
    for field in (
        "verification_record_checked_at_equality_required",
        "new_scan_binding_verification_record_per_scan_required",
        "verification_record_reuse_forbidden",
        "sigtool_reexecution_per_scan_forbidden",
    ):
        if version_policy.get(field) is not True:
            raise KnowledgeContractError(f"病毒特征库扫描证明策略必须启用 {field}")
    if version_policy.get("verification_record_digest_equality_across_scans_required") is not False:
        raise KnowledgeContractError("不同扫描不得要求复用同一验证记录摘要")

    binding_ref = require_nonempty_string(
        version_policy.get("binding_ref"),
        label="content_safety/signature_version_policy/binding_ref",
    )
    binding = require_mapping(
        resolve_json_pointer(root, binding_ref, label="content_safety/signature_version_policy/binding_ref"),
        label="content_safety/signature_version_policy/binding",
    )
    if not json_values_equal_exact_type(binding.get("verification_record_ttl_seconds"), 900):
        raise KnowledgeContractError("ClamAV 单次扫描证明必须保留 900 秒有效期")
    evidence_contract = require_mapping(binding.get("evidence_value_contract"), label="clamav signature evidence")
    passed_relations = require_mapping(evidence_contract.get("passed_relations"), label="clamav passed relations")
    if "freshness_predicate_ref" in passed_relations or passed_relations.get("version_acceptance_predicate_ref") != (
        "#/fixed_policies/content_safety/signature_version_policy/acceptance_predicate"
    ):
        raise KnowledgeContractError("ClamAV 证据必须引用唯一固定版本接受规则")
    observed_at_field = require_nonempty_string(
        version_policy.get("observed_at_source_field"),
        label="content_safety/signature_version_policy/observed_at_source_field",
    )
    evidence_fields = require_unique_string_set(
        binding.get("required_evidence_fields"),
        label="clamav signature binding/required_evidence_fields",
    )
    if observed_at_field not in evidence_fields or "signature_build_at" not in evidence_fields:
        raise KnowledgeContractError("ClamAV 扫描绑定必须同时提供 PostgreSQL 观察时间与特征库构建时间")

    operation_identity_ref = require_nonempty_string(
        version_policy.get("operation_identity_contract_ref"),
        label="content_safety/signature_version_policy/operation_identity_contract_ref",
    )
    require_mapping(
        resolve_json_pointer(root, operation_identity_ref, label="signature version operation identity"),
        label="signature version operation identity",
    )
    require_unique_string_set(
        version_policy.get("per_scan_record_input_codes"),
        label="content_safety/signature_version_policy/per_scan_record_input_codes",
    )
    require_nonempty_string(
        version_policy.get("official_signature_verification_execution_scope_code"),
        label="content_safety/signature_version_policy/official_signature_verification_execution_scope_code",
    )
    require_nonempty_string(
        version_policy.get("operation_identity_change_behavior"),
        label="content_safety/signature_version_policy/operation_identity_change_behavior",
    )


def validate_operational_bindings(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """执行与生成算法无关的部署和公开接口关系校验。

    参数:
        root（Mapping[str, Any]）表示包含目标平台、组件和派生绑定的完整候选锁对象。
        fixed_policies（Mapping[str, Any]）表示候选锁中已经解析的固定策略注册表。
    """

    _validate_public_api_version(root, fixed_policies)
    _validate_portable_platform_resources(root, fixed_policies)
    validate_internal_transport(root, fixed_policies)
    validate_backup_restore_contracts(fixed_policies)
    validate_recovery_identity_contracts(root, fixed_policies)
    _validate_acl_snapshot_schema(fixed_policies)
    _validate_import_build_staging_path(fixed_policies)
    _validate_clamav_signature_version(root, fixed_policies)
