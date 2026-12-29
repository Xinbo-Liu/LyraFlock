"""校验异机访问变化记录、发布顺序与独立回读边界。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_ACCESS_CHANGE_RECORD_ROOT_PATH,
    KNOWLEDGE_ACCESS_CHANGE_TASK_ROOT_PATH,
    KNOWLEDGE_SSH_RESTIC_HELPER_PATH,
)
from knowledge_base.domain.execution.task_diagnostic import task_diagnostic_profile_v1
from knowledge_base.domain.governance.access_change import ACCESS_CHANGE_OBJECT_KINDS_V1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError, require_mapping, require_sequence

_ACCESS_CHANGE_RECORD_FIELDS: Final[tuple[str, ...]] = (
    "schema_version",
    "space_ref",
    "access_revision",
    "change_ref",
    "change_type",
    "object_kind",
    "object_ref",
    "details",
    "operation_ref",
    "changed_at",
)


def validate_access_change_record(recovery: Mapping[str, Any]) -> None:
    """核对完整访问变化记录及其写入、回读、提交顺序。

    参数:
        recovery（Mapping[str, Any]）表示候选锁中的备份恢复策略对象。
    """

    publish = require_mapping(recovery.get("access_change_publish"), label="recovery/access_change_publish")
    if publish.get("record_schema_id") != "AccessChangePublishRecordV1":
        raise KnowledgeContractError("异机访问变化记录必须使用固定模式")
    record_fields = require_sequence(publish.get("record_fields"), label="access_change_publish/record_fields")
    if tuple(record_fields) != _ACCESS_CHANGE_RECORD_FIELDS:
        raise KnowledgeContractError("异机访问变化记录必须逐字段覆盖本机 access_change 业务字段")
    if publish.get("required_change_type_codes") != sorted(ACCESS_CHANGE_OBJECT_KINDS_V1):
        raise KnowledgeContractError("异机记录必须覆盖全部控制面访问变化，包括空间创建和资料导入")
    if publish.get("local_prepare_code") != (
        "atomic_local_access_change_and_deletion_obligations_or_pending_publication_when_backup_history_exists"
    ) or publish.get("material_assignment_publish_predicate") != "backup_history_exists":
        raise KnowledgeContractError("访问变化必须按不可撤销的备份历史决定同步要求，并保持本地事务完整")
    expected = {
        "remote_sequence_codes": [
            "write_encrypted_canonical_record",
            "read_back_and_decrypt_same_record",
            "verify_exact_canonical_bytes",
        ],
        "local_success_code": "finalize_business_change_access_revision_access_change_and_operation",
        "failure_code": "keep_space_blocked_and_deletion_obligations_pending_until_required_publication_is_verified",
    }
    if any(publish.get(field) != value for field, value in expected.items()):
        raise KnowledgeContractError("启用备份后的访问变化必须保持异机写入、独立回读和实际状态提交顺序")
    profile = require_mapping(publish.get("task_profile"), label="access_change_publish/task_profile")
    if (
        profile.get("artifact_binding_id") != "knowledge-project-service-image-digest"
        or profile.get("component_id") != "restic-backup-0.19.1"
        or profile.get("read_only_mounts") != []
        or profile.get("request_mount")
        != {
            "host_source": f"{KNOWLEDGE_ACCESS_CHANGE_TASK_ROOT_PATH}/<outbox_ref>/request.json",
            "container_target": f"{KNOWLEDGE_ACCESS_CHANGE_RECORD_ROOT_PATH}/<space_ref>/<access_revision>/record.json",
            "read_only": True,
        }
        or profile.get("reconciliation_diagnostic")
        != task_diagnostic_profile_v1(OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH)
        or publish.get("record_digest_input_code")
        != "sha256_original_ten_field_canonical_bytes_equal_outbox_payload_digest"
        or publish.get("producer_execution_deadline_code")
        != ("minimum_preclaim_plus_900_seconds_and_original_profile_deadline")
        or publish.get("unknown_result_readback_code")
        != (
            "same_boot_exited_exact_producer_then_independent_read_only_decrypt_without_producer_receipt_or_republication"
        )
        or publish.get("runtime_tool_paths")
        != {
            "restic": "/opt/lyraflock-kb/runtime-tools/restic",
            "ssh": str(KNOWLEDGE_SSH_RESTIC_HELPER_PATH),
        }
    ):
        raise KnowledgeContractError("访问发布必须复用项目包装器、锁定工具和原输入摘要，未知结果只能独立只读回验")
