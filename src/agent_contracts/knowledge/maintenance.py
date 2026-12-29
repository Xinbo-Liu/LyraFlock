"""应用PostgreSQL在线删除的分阶段证据；逻辑擦除、关系重写与WAL退休分别核验。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from typing import Any, Protocol

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1, require_uuidv7_v1

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")


class _DeletionResultBinding(Protocol):
    @property
    def obligation_ref(self) -> str: ...

    @property
    def effect_revision(self) -> int: ...

    @property
    def effective_at(self) -> datetime: ...


@dataclass(frozen=True, slots=True, repr=False)
class ApplicationPostgresDeletionResultV1:
    """独立观察者重新读取当前关系、WAL和业务投影；此对象的形状不代替实际观察。"""

    deletion_obligation_ref: str
    application_database_identity_digest: str
    cleanup_revision: int
    logical_record_inventory_digest: str
    relation_rewrite_inventory_digest: str
    physical_inventory_digest: str
    wal_retired_through: str
    external_record_inventory_digest: str
    new_backup_safe_after: datetime
    completed_at: datetime
    result_digest: str

    def __post_init__(self) -> None:
        require_uuidv7_v1(self.deletion_obligation_ref, field_name="deletion_obligation_ref")
        for name in (
            "application_database_identity_digest", "logical_record_inventory_digest",
            "relation_rewrite_inventory_digest", "physical_inventory_digest",
            "external_record_inventory_digest", "result_digest",
        ):
            if not isinstance(getattr(self, name), str) or _DIGEST.fullmatch(getattr(self, name)) is None:
                raise KnowledgeContractError("application_deletion_digest_invalid")
        if (type(self.cleanup_revision) is not int or not 1 <= self.cleanup_revision <= 9_007_199_254_740_991
                or not isinstance(self.wal_retired_through, str)
                or re.fullmatch(r"[0-9A-F]{24}", self.wal_retired_through) is None):
            raise KnowledgeContractError("application_deletion_readback_invalid")
        for timestamp in (self.new_backup_safe_after, self.completed_at):
            _require_utc(timestamp)
        if self.new_backup_safe_after > self.completed_at or self.result_digest != _digest(self._unsigned_object()):
            raise KnowledgeContractError("application_deletion_result_invalid")

    def verify_for(self, binding: _DeletionResultBinding, due_at: datetime) -> None:
        """核对原删除义务、清理修订，以及生效时间和维护截止。"""
        _require_utc(due_at)
        if (self.deletion_obligation_ref != binding.obligation_ref
                or self.cleanup_revision != binding.effect_revision
                or not binding.effective_at <= self.new_backup_safe_after <= self.completed_at < due_at):
            raise KnowledgeContractError("application_deletion_result_binding_invalid")

    def _unsigned_object(self) -> dict[str, Any]:
        value = asdict(self)
        value.pop("result_digest")
        for name in ("new_backup_safe_after", "completed_at"):
            value[name] = getattr(self, name).isoformat(timespec="microseconds").replace("+00:00", "Z")
        return value

    def to_object(self) -> dict[str, object]:
        """返回带规范 UTC 时间和结果摘要的完整清理证明对象。"""
        return {**self._unsigned_object(), "result_digest": self.result_digest}

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> ApplicationPostgresDeletionResultV1:
        """解析精确字段和规范时间，重算并核对外部清理结果摘要。"""
        if set(value) != {field.name for field in fields(cls)}:
            raise KnowledgeContractError("application_deletion_observation_fields_invalid")
        parsed: dict[str, Any] = dict(value)
        for name in ("new_backup_safe_after", "completed_at"):
            text = parsed[name]
            if not isinstance(text, str) or re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", text,
            ) is None:
                raise KnowledgeContractError("application_deletion_time_invalid")
            parsed[name] = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return cls(**parsed)

    @classmethod
    def from_observation(cls, value: Mapping[str, object]) -> ApplicationPostgresDeletionResultV1:
        """从未带摘要的实际观察形成规范对象及唯一结果摘要。"""
        if set(value) != {field.name for field in fields(cls)} - {"result_digest"}:
            raise KnowledgeContractError("application_deletion_observation_fields_invalid")
        unsigned: dict[str, Any] = dict(value)
        for name in ("new_backup_safe_after", "completed_at"):
            unsigned[name] = _require_utc(value[name]).isoformat(timespec="microseconds").replace("+00:00", "Z")
        return cls.from_object({**unsigned, "result_digest": _digest(unsigned)})


def _require_utc(value: object) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise KnowledgeContractError("application_deletion_time_invalid")
    return value


def _digest(value: Mapping[str, object]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json_bytes_v1(dict(value))).hexdigest()
