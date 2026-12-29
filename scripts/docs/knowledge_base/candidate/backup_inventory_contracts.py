"""校验全局备份清单字段、制品位置和快照封闭顺序。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    require_mapping,
    require_nonempty_string,
    require_sequence,
)

_SPACE_INVENTORY_FIELDS: Final[tuple[str, ...]] = (
    "schema_version",
    "backup_set_ref",
    "captured_at",
    "members",
)
_SPACE_MEMBER_FIELDS: Final[tuple[str, ...]] = (
    "space_ref",
    "access_revision",
    "active_knowledge_version_ref",
    "qdrant_snapshot_ref",
)
_SOURCE_INVENTORY_FIELDS: Final[tuple[str, ...]] = (
    "schema_version",
    "backup_set_ref",
    "captured_at",
    "members",
)
_SOURCE_MEMBER_FIELDS: Final[tuple[str, ...]] = (
    "space_ref",
    "source_ref",
    "source_version_ref",
    "import_package_ref",
    "source_object_ref",
    "classification_code",
    "rights_basis_ref",
    "rights_declaration_ref",
    "source_lineage_ref",
    "source_object_relative_path",
    "source_object_sha256",
    "source_object_size_bytes",
    "cas_relative_path",
    "manifest_relative_path",
    "manifest_sha256",
    "manifest_size_bytes",
    "canonical_members",
)
_CANONICAL_MEMBER_FIELDS: Final[tuple[str, ...]] = (
    "canonical_relative_path",
    "canonical_sha256",
    "canonical_size_bytes",
)
_ARTIFACT_INVENTORY_FIELDS: Final[tuple[str, ...]] = (
    "schema_version",
    "backup_set_ref",
    "captured_at",
    "members",
    "recovery_key_refs",
)
_ARTIFACT_MEMBER_FIELDS: Final[tuple[str, ...]] = (
    "artifact_kind",
    "artifact_id",
    "location_kind",
    "relative_path",
    "durable_ref",
    "sha256",
    "size_bytes",
)
_INVENTORY_SORT_CODES: Final[dict[str, str]] = {
    "space_inventory_sort_code": "space_ref_uuid_bytes_ascending",
    "source_inventory_sort_code": "source_object_relative_path_utf8_then_source_object_ref_utf8",
    "artifact_inventory_sort_code": ("location_kind_utf8_then_relative_path_or_durable_ref_utf8_then_artifact_id_utf8"),
}


def _ordered_strings(value: Any, *, label: str) -> tuple[str, ...]:
    """读取保留顺序且无重复的非空字符串数组。"""

    items = require_sequence(value, label=label)
    if not items or any(not isinstance(item, str) or not item for item in items):
        raise KnowledgeContractError(f"{label} 必须是非空字符串顺序")
    if len(items) != len(set(items)):
        raise KnowledgeContractError(f"{label} 不得包含重复值")
    return tuple(items)


def _validate_inventory_fields(inventory: Mapping[str, Any]) -> None:
    """核对三份备份清单的完整字段顺序、成员排序与制品位置类型。"""

    expected_fields = {
        "space_inventory_fields": _SPACE_INVENTORY_FIELDS,
        "space_inventory_member_fields": _SPACE_MEMBER_FIELDS,
        "source_inventory_fields": _SOURCE_INVENTORY_FIELDS,
        "source_member_fields": _SOURCE_MEMBER_FIELDS,
        "canonical_member_fields": _CANONICAL_MEMBER_FIELDS,
        "artifact_inventory_fields": _ARTIFACT_INVENTORY_FIELDS,
        "artifact_member_fields": _ARTIFACT_MEMBER_FIELDS,
    }
    for field, expected in expected_fields.items():
        if _ordered_strings(inventory.get(field), label=f"global_backup_set/{field}") != expected:
            raise KnowledgeContractError(f"全实例备份清单 {field} 偏离固定字段集合")
    if "inventory_sort_code" in inventory or any(
        inventory.get(field) != expected for field, expected in _INVENTORY_SORT_CODES.items()
    ):
        raise KnowledgeContractError("三份备份清单的机器排序规则必须分别固定")
    if _ordered_strings(
        inventory.get("artifact_location_kind_codes"),
        label="global_backup_set/artifact_location_kind_codes",
    ) != ("durable_artifact_ref", "local_file"):
        raise KnowledgeContractError("制品清单位置类型只能是耐久引用或本地文件")


def validate_global_backup_inventory(
    fixed_policies: Mapping[str, Any],
    recovery: Mapping[str, Any],
) -> None:
    """校验三份清单的字段关系和备份暂存最终定稿边界。

    参数:
        fixed_policies（Mapping[str, Any]）表示候选锁中的固定策略对象。
        recovery（Mapping[str, Any]）表示已经从固定策略中读取的备份恢复对象。
    """

    database = require_mapping(fixed_policies.get("database_blueprint"), label="database_blueprint")
    relationships = require_mapping(
        database.get("controlled_schema_relationships"),
        label="database_blueprint/controlled_schema_relationships",
    )
    inventory = require_mapping(relationships.get("global_backup_set"), label="global_backup_set")
    _validate_inventory_fields(inventory)
    if inventory.get("artifact_member_verification_code") != (
        "local_file_read_size_sha256_or_durable_ref_fetch_identity_size_sha256"
    ):
        raise KnowledgeContractError("制品位置必须按 local_file 或 durable_artifact_ref 两个互斥分支核验")

    backup = require_mapping(recovery.get("backup_pipeline"), label="recovery/backup_pipeline")
    sequence = _ordered_strings(backup.get("sequence_codes"), label="backup sequence")
    try:
        required_order = tuple(
            sequence.index(code)
            for code in ("qdrant_snapshot_staging", "space_inventory_finalize", "sealed_capture_release")
        )
    except ValueError as exc:
        raise KnowledgeContractError("备份顺序缺少 Qdrant 快照、空间清单定稿或封闭释放阶段") from exc
    if required_order != tuple(sorted(required_order)):
        raise KnowledgeContractError("空间清单只能在全部 Qdrant 快照结果后定稿，并在定稿后解除冻结")

    if "staging_seal_code" in backup:
        raise KnowledgeContractError("备份流水线包含未定义字段 staging_seal_code")
    for field in ("space_inventory_finalize_code", "staging_finalization_code"):
        require_nonempty_string(backup.get(field), label=f"backup_pipeline/{field}")

    consistency = require_mapping(backup.get("capture_consistency"), label="backup/capture_consistency")
    require_nonempty_string(
        consistency.get("release_mutation_freeze_after_code"),
        label="backup/capture_consistency/release_mutation_freeze_after_code",
    )
    if (
        consistency.get("import_build_activation_and_access_change_freeze_required") is not True
        or consistency.get("pin_must_not_delay_deletion_due_at") is not True
    ):
        raise KnowledgeContractError("备份期间必须冻结导入构建/访问变化，且内容保护不得拖过删除期限")
    maximum_freeze = consistency.get("maximum_mutation_freeze_seconds")
    if isinstance(maximum_freeze, bool) or not isinstance(maximum_freeze, int) or maximum_freeze < 1:
        raise KnowledgeContractError("备份变更冻结上限必须是正 JSON 整数")
