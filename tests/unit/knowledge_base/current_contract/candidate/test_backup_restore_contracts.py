"""验证备份与隔离恢复任务不会越过锁定镜像、网络、卷和凭据。"""

from __future__ import annotations

from typing import Any

import pytest

from scripts.docs.knowledge_base.candidate.backup_restore_contracts import validate_backup_restore_contracts
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError


def test_real_backup_and_restore_pipelines_close(candidate_document: dict[str, Any]) -> None:
    """真实候选的备份、下载、隔离验证和最终验证具备完整输入。"""

    validate_backup_restore_contracts(candidate_document["fixed_policies"])


@pytest.mark.parametrize(
    "mutation",
    (
        "backup_order",
        "restic_bulk_resource",
        "restic_host_memory",
        "restic_environment",
        "restic_cache_directory_mode",
        "postgres_backup_runtime",
        "qdrant_backup_hardening",
        "restic_backup_profile_ref",
        "postgres_backup_image",
        "qdrant_backup_secret",
        "restic_database_access",
        "backup_repository_access",
        "restore_repository_access",
        "retention_repository_access",
        "restore_order",
        "restore_incomplete_mode",
        "restic_restore_runtime",
        "postgres_restore_tmpfs",
        "qdrant_restore_host_port",
        "recovery_restore_resources",
        "restic_restore_network",
        "postgres_restore_mount",
        "qdrant_restore_image",
        "recovery_receipt",
        "restore_network_member",
        "operation_scoped_service",
        "backup_route_missing",
        "verify_route_recaptures_sources",
        "retention_route_task",
        "metadata_profile_orphan",
        "retention_secret",
        "retention_runtime_uid",
        "retention_service_projection",
        "retention_network_member",
        "retention_operation_scope",
        "access_change_record_fields",
        "access_change_prepare",
        "access_change_type",
        "access_change_remote_order",
        "legacy_inventory_sort",
        "space_inventory_sort",
        "source_inventory_sort",
        "artifact_inventory_sort",
        "inventory_field_order",
        "inventory_field_missing",
    ),
)
def test_backup_and_restore_mutations_fail(mutation: str, candidate_document: dict[str, Any]) -> None:
    """逐项改变备份或恢复约束，核对候选合同能拒绝不一致的配置。"""

    policies = candidate_document["fixed_policies"]
    backup = policies["recovery"]["backup_pipeline"]
    restore = policies["recovery"]["restore_pipeline"]
    inventory = policies["database_blueprint"]["controlled_schema_relationships"]["global_backup_set"]
    if mutation == "access_change_record_fields":
        policies["recovery"]["access_change_publish"]["record_fields"].remove("object_ref")
    elif mutation == "access_change_prepare":
        policies["recovery"]["access_change_publish"]["local_prepare_code"] = "digest_only"
    elif mutation == "access_change_type":
        policies["recovery"]["access_change_publish"]["required_change_type_codes"][0] = (
            "material_policy_tightened"
        )
    elif mutation == "access_change_remote_order":
        policies["recovery"]["access_change_publish"]["remote_sequence_codes"].reverse()
    elif mutation == "inventory_field_order":
        inventory["canonical_member_fields"].reverse()
    elif mutation == "inventory_field_missing":
        inventory["source_inventory_fields"].remove("captured_at")
    elif mutation == "legacy_inventory_sort":
        for field in (
            "space_inventory_sort_code",
            "source_inventory_sort_code",
            "artifact_inventory_sort_code",
        ):
            inventory.pop(field)
        inventory["inventory_sort_code"] = "utf8_relative_path_then_identity"
    elif mutation == "space_inventory_sort":
        inventory["space_inventory_sort_code"] = "space_ref_text_ascending"
    elif mutation == "source_inventory_sort":
        inventory["source_inventory_sort_code"] = "source_object_ref_then_relative_path"
    elif mutation == "artifact_inventory_sort":
        inventory["artifact_inventory_sort_code"] = "artifact_id_only"
    elif mutation == "backup_order":
        backup["sequence_codes"].reverse()
    elif mutation == "restic_bulk_resource":
        policies["recovery"]["restic_task_resource_profiles"]["bulk"]["memory_limit"] = "2GiB"
    elif mutation == "restic_host_memory":
        policies["recovery"]["restic_task_resource_profiles"]["bulk"]["minimum_host_free_memory_gib"] = 12
    elif mutation == "restic_environment":
        policies["recovery"]["restic_task_resource_profiles"]["bulk"]["environment"]["HOME"] = "/root"
    elif mutation == "restic_cache_directory_mode":
        policies["recovery"]["restic_task_resource_profiles"]["metadata"]["ephemeral_directory_setup"]["mode"] = "0755"
    elif mutation == "postgres_backup_runtime":
        backup["task_profiles"]["kb-postgres-backup-once"]["runtime"]["uid"] = 0
    elif mutation == "qdrant_backup_hardening":
        backup["task_profiles"]["kb-qdrant-snapshot-once"]["runtime"]["read_only_rootfs"] = False
    elif mutation == "restic_backup_profile_ref":
        backup["task_profiles"]["kb-backup-once"]["runtime"]["resource_profile_ref"] = (
            "#/fixed_policies/recovery/restic_task_resource_profiles/metadata"
        )
    elif mutation == "postgres_backup_image":
        backup["task_profiles"]["kb-postgres-backup-once"]["component_id"] = "restic-backup-0.19.1"
    elif mutation == "qdrant_backup_secret":
        backup["task_profiles"]["kb-qdrant-snapshot-once"]["file_secret_ids"].append(
            "postgres_backup_reader_credentials"
        )
    elif mutation == "restic_database_access":
        backup["task_profiles"]["kb-backup-once"]["database_or_qdrant_access_forbidden"] = False
    elif mutation == "backup_repository_access":
        backup["task_profiles"]["kb-backup-once"]["repository_access_code"] = "read_only"
    elif mutation == "restore_repository_access":
        restore["task_profiles"]["kb-restic-restore-once"]["repository_access_code"] = "write_only"
    elif mutation == "retention_repository_access":
        policies["recovery"]["repository_maintenance_task_profiles"]["kb-backup-retention-once"][
            "repository_access_code"
        ] = "read_only"
    elif mutation == "restore_order":
        restore["sequence_codes"][1:3] = reversed(restore["sequence_codes"][1:3])
    elif mutation == "restore_incomplete_mode":
        restore["missing_required_data_mode"] = "implementation_choice"
    elif mutation == "restic_restore_runtime":
        restore["task_profiles"]["kb-restic-restore-once"]["runtime"]["maximum_runtime_seconds"] = 3600
    elif mutation == "postgres_restore_tmpfs":
        restore["task_profiles"]["kb-postgres-restore-verify-once"]["runtime"]["tmpfs_mounts"][1][
            "mount_options"
        ].remove("noexec")
    elif mutation == "qdrant_restore_host_port":
        restore["task_profiles"]["kb-qdrant-restore-verify-once"]["runtime"]["host_port"] = True
    elif mutation == "recovery_restore_resources":
        restore["task_profiles"]["kb-recovery-verify-once"]["runtime"]["cpu_limit"] = "1"
    elif mutation == "restic_restore_network":
        restore["task_profiles"]["kb-restic-restore-once"]["network_addresses"] = ["knowledge_restore:172.30.4.5"]
    elif mutation == "postgres_restore_mount":
        restore["task_profiles"]["kb-postgres-restore-verify-once"]["read_only_mounts"].clear()
    elif mutation == "qdrant_restore_image":
        restore["task_profiles"]["kb-qdrant-restore-verify-once"]["component_id"] = "restic-backup-0.19.1"
    elif mutation == "recovery_receipt":
        restore["task_profiles"]["kb-recovery-verify-once"]["task_receipt_profile_id"] = "opaque"
    elif mutation == "restore_network_member":
        policies["deployment"]["networks"]["knowledge_restore"]["members"]["kb-recovery-verify-once"] = "172.30.4.5"
    elif mutation == "operation_scoped_service":
        policies["deployment"]["operation_scoped_service_codes"].remove("kb-recovery-verify-once")
    elif mutation == "backup_route_missing":
        policies["recovery"]["scheduled_repository_operations"].pop("backup_due")
    elif mutation == "verify_route_recaptures_sources":
        policies["recovery"]["scheduled_repository_operations"]["backup_verify_due"]["task_profile_refs"][0] = (
            "#/fixed_policies/recovery/backup_pipeline/task_profiles/kb-postgres-backup-once"
        )
    elif mutation == "retention_route_task":
        policies["recovery"]["scheduled_repository_operations"]["backup_retention_due"]["task_profile_refs"][0] = (
            "#/fixed_policies/recovery/backup_pipeline/task_profiles/kb-backup-once"
        )
    elif mutation == "metadata_profile_orphan":
        policies["recovery"]["repository_maintenance_task_profiles"]["kb-backup-retention-once"]["runtime"][
            "resource_profile_ref"
        ] = "#/fixed_policies/recovery/restic_task_resource_profiles/bulk"
    elif mutation == "retention_runtime_uid":
        policies["recovery"]["repository_maintenance_task_profiles"]["kb-backup-retention-once"]["runtime"]["uid"] = 0
    elif mutation == "retention_secret":
        policies["recovery"]["repository_maintenance_task_profiles"]["kb-backup-retention-once"][
            "file_secret_ids"
        ].append("postgres_control_service_credentials")
    elif mutation == "retention_service_projection":
        policies["deployment"]["services"]["kb-backup-retention-once"]["persistent_writes"] = ["/unexpected"]
    elif mutation == "retention_network_member":
        policies["deployment"]["networks"]["knowledge_backup"]["members"]["kb-backup-retention-once"] = (
            "172.30.3.5"
        )
    else:
        policies["deployment"]["operation_scoped_service_codes"].remove("kb-backup-retention-once")

    with pytest.raises(KnowledgeContractError):
        validate_backup_restore_contracts(policies)
