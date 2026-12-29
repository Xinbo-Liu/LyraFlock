"""校验删除范围映射与项目镜像构建输入的内部关系。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    json_values_equal_exact_type,
    require_mapping,
    require_sequence,
)


def _string_set(value: Any, *, label: str) -> frozenset[str]:
    """读取非空且无重复的字符串数组。"""

    items = require_sequence(value, label=label)
    if not items or any(not isinstance(item, str) or not item for item in items) or len(items) != len(set(items)):
        raise KnowledgeContractError(f"{label} 必须是非空、无重复字符串数组")
    return frozenset(items)


def _validate_deletion_mapping(fixed_policies: Mapping[str, Any]) -> None:
    """要求每种业务删除范围直接、完整地映射到物理删除目标。"""

    deletion = require_mapping(fixed_policies.get("deletion"), label="fixed_policies/deletion")
    subjects = _string_set(deletion.get("subject_kind_codes"), label="deletion/subject_kind_codes")
    targets = _string_set(deletion.get("target_kind_codes"), label="deletion/target_kind_codes")
    mapping = require_mapping(deletion.get("subject_to_target_kinds"), label="deletion/subject_to_target_kinds")
    if set(mapping) != subjects:
        raise KnowledgeContractError("每种删除范围必须恰有一条直接物理目标映射")
    used: set[str] = set()
    for subject, raw_targets in mapping.items():
        mapped = _string_set(raw_targets, label=f"deletion/subject_to_target_kinds/{subject}")
        if not mapped.issubset(targets):
            raise KnowledgeContractError(f"删除范围 {subject} 引用了未登记物理目标")
        used.update(mapped)
    if used != targets:
        raise KnowledgeContractError("物理删除目标存在未被任何业务删除范围使用的项")

    storage = require_mapping(fixed_policies.get("storage"), label="storage")
    publication = require_mapping(storage.get("canonical_evidence_publication"), label="canonical_evidence_publication")
    expected_publication = {
        "root_template": f"{storage.get('mount_path')}/canonical/<space_ref>/<knowledge_version_ref>",
        "publisher_host_entrypoint_code": "PosixDockerOneShotHostTaskEngineV1.supervise_after_client_exit",
        "staging_service_code": "kb-import-build-worker",
        "reader_service_code": "backend",
        "content_relative_path_template": "<attempt_ref>/sha256/<digest_hex_0_2>/<digest_hex_2_4>/<digest_hex>",
        "published_owner_uid": 0,
        "published_owner_gid": 0,
        "published_directory_mode": "0555",
        "published_file_mode": "0444",
        "published_file_link_count": 1,
        "publication_order_code": "verify_complete_read_only_tree_before_attempt_adoption",
        "existing_tree_action_code": "verify_same_attempt_identity_or_reject_without_replacement",
        "cas_exposure_allowed": False,
        "deletion_target_kind": "evidence_content",
        "workspace_deletion_target_kind": "build_workspace",
    }
    if not json_values_equal_exact_type(publication, expected_publication):
        raise KnowledgeContractError("规范证据必须独立发布并回读后才采用，且不得向查询暴露构建内容寻址存储")
    if not {publication["deletion_target_kind"], publication["workspace_deletion_target_kind"]}.issubset(targets):
        raise KnowledgeContractError("规范证据和未采用工作目录必须沿已有物理删除目标处理")

    release = require_mapping(fixed_policies.get("version_evaluation"), label="release evaluation")
    store = require_mapping(release.get("artifact_store"), label="release evaluation/artifact_store")
    artifact_target = store.get("deletion_target_kind")
    if not isinstance(artifact_target, str) or artifact_target not in targets:
        raise KnowledgeContractError("评测制品删除目标必须来自物理目标注册表")
    if artifact_target not in _string_set(mapping.get("evaluation_run"), label="evaluation_run deletion mapping"):
        raise KnowledgeContractError("评测运行删除范围必须覆盖评测制品")

    locator = require_mapping(deletion.get("content_log_deletion_locator_contract"), label="content log locator")
    if locator.get("unscoped_content_log_forbidden") is not True:
        raise KnowledgeContractError("内容日志必须能够按空间和内容来源定位删除")
    _string_set(locator.get("required_partition_fields"), label="content log partition fields")
    _string_set(locator.get("content_locator_fields"), label="content log locator fields")


def _validate_project_image_build_inputs(root: Mapping[str, Any]) -> None:
    """从组件关系推导基础镜像，并要求构建输入足以复算最终制品。"""

    components = require_mapping(root.get("components"), label="components")
    workers = [
        require_mapping(component.get("artifact"), label=f"components/{component_id}/artifact")
        for component_id, raw in components.items()
        if (component := require_mapping(raw, label=f"components/{component_id}")).get("champion_role_code")
        == "document_parser"
    ]
    if len(workers) != 1:
        raise KnowledgeContractError("项目镜像必须复用唯一文档解析工作器基础镜像")
    binding = require_mapping(
        require_mapping(root.get("derived_bindings"), label="derived_bindings").get(
            "knowledge-project-service-image-digest"
        ),
        label="knowledge-project-service-image-digest",
    )
    inputs = require_mapping(binding.get("build_inputs"), label="project image build_inputs")
    base = require_mapping(inputs.get("base_image"), label="project image base_image")
    worker = workers[0]
    if base.get("reference") != worker.get("base_image") or base.get("linux_amd64_manifest_digest") != worker.get(
        "base_linux_amd64_digest"
    ):
        raise KnowledgeContractError("项目镜像基础镜像必须与锁定解析工作器基础镜像逐字一致")
    for field in (
        "source_include_patterns",
        "dependency_lock_paths",
        "internal_module_codes",
    ):
        _string_set(inputs.get(field), label=f"project image/{field}")
    evidence_fields = _string_set(
        binding.get("required_evidence_fields"),
        label="project image/required_evidence_fields",
    )
    if not {
        "base_image_linux_amd64_manifest_digest",
        "containerfile_sha256",
        "dependency_lock_digest",
        "final_linux_amd64_manifest_digest",
        "final_oci_index_digest",
        "source_commit",
        "source_inventory_digest",
    }.issubset(evidence_fields):
        raise KnowledgeContractError("项目镜像回执必须足以复算基础镜像、源码、依赖和最终镜像身份")
    required_guards = (
        "untracked_input_forbidden",
        "out_of_scope_path_forbidden",
        "network_download_during_build_forbidden",
    )
    if any(inputs.get(field) is not True for field in required_guards):
        raise KnowledgeContractError("项目镜像必须拒绝未登记输入、越界路径和构建期下载")


def validate_infrastructure_contracts(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """执行删除映射与项目镜像构建输入关系检查。

    参数:
        root（Mapping[str, Any]）表示候选锁根对象。
        fixed_policies（Mapping[str, Any]）表示候选锁中的固定策略对象。
    """

    _validate_deletion_mapping(fixed_policies)
    _validate_project_image_build_inputs(root)
