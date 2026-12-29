"""从已领取任务恢复原十字段访问变化记录，保留同一规范字节和修订身份。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from types import MappingProxyType

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1

ACCESS_CHANGE_PUBLISH_TASK_UID_V1 = 10027
ACCESS_CHANGE_PUBLISH_TASK_GID_V1 = 10027

ACCESS_CHANGE_RESULT_FIELDS_V1 = (
    "access_revision",
    "readback_digest",
    "readback_matches",
    "record_digest",
    "repository_snapshot_ref",
    "space_ref",
)
_FIELDS = frozenset(
    {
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
    }
)
ACCESS_CHANGE_OBJECT_KINDS_V1 = MappingProxyType(
    {
        "space_created": "space",
        "import_package_accepted": "space",
        "material_policy_assigned": "material",
        "source_policy_assigned": "source",
        "source_revoked": "source",
        "source_recycled": "source",
        "source_restored": "source",
        "source_rights_confirmed": "space",
        "source_rights_expired": "source",
        "space_closing": "space",
        "space_closed": "space",
    }
)


@dataclass(frozen=True, slots=True)
class AccessChangePublishRecordV1:
    """保存不可变访问记录及其唯一远端逻辑键，不增加数据库业务字段。"""

    space_ref: str
    access_revision: int
    canonical_bytes: bytes

    @classmethod
    def from_task_input(cls, task_input: OneShotTaskInputV1) -> AccessChangePublishRecordV1:
        """核对已认证任务与十字段记录属于同一操作、空间、修订和对象。

        参数:
            task_input（OneShotTaskInputV1）表示从本次领取绑定到 producer 的完整输入。

        返回:
            AccessChangePublishRecordV1: 仅保存原记录规范字节的不可变身份。
        """
        if task_input.task_code != "kb-access-change-publish-once":
            raise KnowledgeContractError("access_change_input_fields_invalid")
        return cls.from_canonical_bytes(
            canonical_json_bytes_v1(task_input.task_input_object()), operation_ref=task_input.operation_ref
        )

    @classmethod
    def from_canonical_bytes(cls, raw: bytes, *, operation_ref: str) -> AccessChangePublishRecordV1:
        """核对数据库原规范记录；只读诊断不需要虚构旧生产者输入或运行锚点。

        参数:
            raw（bytes）表示已领取访问发布任务持久保存的原十字段规范字节。
            operation_ref（str）表示同一 outbox 原操作引用。

        返回:
            AccessChangePublishRecordV1: 与原操作和规范字节精确一致的访问记录。
        """
        require_uuidv7_v1(operation_ref, field_name="operation_ref")
        value = decode_canonical_json_object_v1(raw, field_name="access_change_record")
        if set(value) != _FIELDS:
            raise KnowledgeContractError("access_change_input_fields_invalid")
        if type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise KnowledgeContractError("access_change_schema_invalid")
        space = require_uuidv7_v1(value["space_ref"], field_name="space_ref")
        require_uuidv7_v1(value["change_ref"], field_name="change_ref")
        require_uuidv7_v1(value["object_ref"], field_name="object_ref")
        if value["operation_ref"] != operation_ref:
            raise KnowledgeContractError("access_change_operation_mismatch")
        revision = value["access_revision"]
        if type(revision) is not int or not 1 <= revision <= (1 << 64) - 1:
            raise KnowledgeContractError("access_change_revision_invalid")
        change = value["change_type"]
        if (not isinstance(change, str) or change not in ACCESS_CHANGE_OBJECT_KINDS_V1
                or value["object_kind"] != ACCESS_CHANGE_OBJECT_KINDS_V1[change]):
            raise KnowledgeContractError("access_change_type_invalid")
        if value["object_kind"] == "space" and value["object_ref"] != space:
            raise KnowledgeContractError("access_change_space_identity_invalid")
        if not isinstance(value["details"], Mapping):
            raise KnowledgeContractError("access_change_details_invalid")
        changed_text = value["changed_at"]
        if not isinstance(changed_text, str):
            raise KnowledgeContractError("access_change_timestamp_invalid")
        try:
            changed = datetime.fromisoformat(changed_text.replace("Z", "+00:00"))
            if changed.utcoffset() != UTC.utcoffset(changed):
                raise ValueError("non-UTC change")
        except (ValueError, TypeError, AttributeError):
            raise KnowledgeContractError("access_change_timestamp_invalid") from None
        return cls(space, revision, raw)

    @property
    def repository_path(self) -> str:
        """返回 Restic 内按空间及二十位修订序号唯一定位的记录路径。

        返回:
            str: 仓库内的绝对逻辑路径，不作为宿主路径使用。
        """
        return f"/access-changes/{self.space_ref}/{self.access_revision:020d}.json"

    @property
    def record_digest(self) -> str:
        """对原十字段规范记录求摘要，不把摘要追加回原记录形成循环。

        返回:
            str: 带 sha256 前缀的原字节摘要。
        """
        return "sha256:" + sha256(self.canonical_bytes).hexdigest()


__all__ = ["ACCESS_CHANGE_OBJECT_KINDS_V1", "ACCESS_CHANGE_RESULT_FIELDS_V1", "AccessChangePublishRecordV1"]
