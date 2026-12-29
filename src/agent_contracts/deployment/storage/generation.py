"""PostgreSQL 候选代次的状态合同，绑定数据库身份、各域结构与发布证据。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal

from agent_contracts.deployment.postgres_roles import ApplicationDeploymentKind, application_domains
from agent_contracts.foundation.references import is_managed_storage_reference
from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json

StorageGenerationStateFormatVersion = Literal[3]
StorageGenerationLockMode = Literal["shared", "exclusive"]
STORAGE_GENERATION_STATE_FORMAT_VERSION: Final[StorageGenerationStateFormatVersion] = 3
STORAGE_GENERATION_STATE_FILE_NAME: Final[str] = (
    f"postgres-generation-state-v{STORAGE_GENERATION_STATE_FORMAT_VERSION}.json"
)
STORAGE_GENERATION_LOCK_FILE_NAME: Final[str] = (
    f".postgres-generation-state-v{STORAGE_GENERATION_STATE_FORMAT_VERSION}.lock"
)
STORAGE_GENERATION_STATE_MAX_BYTES: Final[int] = 1024 * 1024
SHA256_HEX_PATTERN: Final[str] = r"^[0-9a-f]{64}$"
SHA256_DIGEST_PATTERN: Final[str] = r"^sha256:[0-9a-f]{64}$"


class StorageGenerationStateValidationError(ValueError):
    """仅暴露格式或摘要分类，不回显 Secret、端点或数据内容。"""

    def __init__(self, category: Literal["format", "digest"], message: str) -> None:
        super().__init__(message)
        self.category = category


class StoragePhase(StrEnum):
    """一个候选控制目录只管理自己的 PG；不自动退休其他实例。"""

    EMPTY = "empty"
    PREPARING = "preparing"
    PREPARED = "prepared"
    PUBLISHING = "publishing"
    ACTIVE = "active"


class StorageGenerationCommand(StrEnum):
    """备份和物理恢复由独立 postgres_backup 入口负责。"""

    STATUS = "status"
    PREPARE_EMPTY = "prepare-empty"
    ADOPT_RESTORE = "adopt-restore"
    PROMOTE = "promote"
    DISCARD_PREPARED = "discard-prepared"

    @property
    def instance_lock_mode(self) -> StorageGenerationLockMode:
        """为只读状态和变更命令选择共享或独占实例锁。"""
        return "shared" if self is StorageGenerationCommand.STATUS else "exclusive"


@dataclass(frozen=True, slots=True)
class StorageGenerationBindingProjection:
    """跨进程维护所需的稳定数据库、代次、实例与 Schema 身份。"""

    generation_ref: str
    instance_ref: str
    database_id: str
    deployment_kind: Literal["production", "workbench"]
    source: Literal["empty", "restored"]
    source_digest: str | None
    schemas: Mapping[str, Mapping[str, int | str]]


@dataclass(frozen=True, slots=True)
class StoragePreparationProjection:
    """首次安装的持久意图；随机引用及输入摘要区分同名数据库上的不同准备操作。"""

    preparation_ref: str
    generation_ref: str
    instance_ref: str
    database_id: str
    deployment_kind: Literal["production", "workbench"]
    inputs_digest: str
    created_at_us: int


@dataclass(frozen=True, slots=True)
class StorageGenerationStateProjection:
    """向宿主暴露已校验修订、阶段及候选和活动实例身份。"""
    revision: int
    phase: StoragePhase
    prepared: StorageGenerationBindingProjection | None
    active: StorageGenerationBindingProjection | None
    preparation: StoragePreparationProjection | None = None


def canonical_storage_generation_json_bytes(value: object) -> bytes:
    """所有状态使用相同规范 UTF-8 字节，拒绝浮点特殊值。"""
    return canonical_json_bytes(value)


def parse_storage_generation_json_document(raw: str) -> dict[str, object]:
    """限定状态字节预算并解析严格 JSON 对象，拒绝重复键和非对象输入。"""
    if not isinstance(raw, str):
        raise ValueError("PostgreSQL 状态大小非法")
    _check_state_size(raw)
    return _parse_state_object(raw)


def _check_state_size(raw: str | bytes) -> None:
    """先按原始长度检查预算，非 ASCII 文本还须核对实际 UTF-8 字节数。"""
    if not 0 < len(raw) <= STORAGE_GENERATION_STATE_MAX_BYTES or (
        isinstance(raw, str) and not raw.isascii() and len(raw.encode("utf-8")) > STORAGE_GENERATION_STATE_MAX_BYTES
    ):
        raise ValueError("PostgreSQL 状态大小非法")


def _parse_state_object(raw: str | bytes) -> dict[str, object]:
    """解析已核对字节预算的严格 JSON 对象。"""
    document = loads_strict_json(raw if isinstance(raw, str) else raw.decode("utf-8"))
    if not isinstance(document, dict):
        raise ValueError("PostgreSQL 状态必须是 object")
    return document


def parse_storage_generation_state_bytes(raw: bytes) -> StorageGenerationStateProjection:
    """校验规范表示、摘要、身份和状态机。"""
    try:
        _check_state_size(raw)
        document = _parse_state_object(raw)
        if (set(document) != {"envelope_version", "payload_sha256", "payload"}
                or type(document["envelope_version"]) is not int
                or document["envelope_version"] != STORAGE_GENERATION_STATE_FORMAT_VERSION
                or canonical_storage_generation_json_bytes(document) != raw):
            raise ValueError("envelope")
        expected = hashlib.sha256(canonical_storage_generation_json_bytes(document["payload"])).hexdigest()
        if document["payload_sha256"] != expected:
            raise StorageGenerationStateValidationError("digest", "PostgreSQL 状态摘要不一致")
        return _state_projection(document["payload"])
    except StorageGenerationStateValidationError:
        raise
    except (ValueError, TypeError, KeyError) as error:
        raise StorageGenerationStateValidationError("format", "PostgreSQL 状态格式非法") from error


def canonical_storage_generation_state_payload(document: object) -> bytes:
    """核对状态机、结构和字节预算，返回供持久化及摘要使用的规范 payload。"""
    _state_projection(document)
    payload = canonical_storage_generation_json_bytes(document)
    _check_state_size(payload)
    return payload


def validate_storage_generation_state_document(document: object) -> dict[str, object]:
    """核验完整阶段状态并返回独立 JSON 文档。"""
    return _parse_state_object(canonical_storage_generation_state_payload(document))


def validate_storage_generation_command_document(
    command: StorageGenerationCommand, document: object,
) -> dict[str, object]:
    """按命令返回合同核验状态、修订和实例投影，拒绝错绑回执。"""
    if not isinstance(command, StorageGenerationCommand):
        raise ValueError("PostgreSQL 命令身份非法")
    return validate_storage_generation_state_document(document)


def _binding_projection(value: object) -> StorageGenerationBindingProjection | None:
    if value is None:
        return None
    names = {"generation_ref", "instance_ref", "database_id", "deployment_kind", "source", "source_digest", "schemas"}
    if not isinstance(value, dict) or set(value) != names:
        raise ValueError("PostgreSQL 绑定字段非法")
    if any(not is_managed_storage_reference(value[key]) for key in ("generation_ref", "instance_ref", "database_id")):
        raise ValueError("PostgreSQL 身份引用非法")
    kind, source, digest = value["deployment_kind"], value["source"], value["source_digest"]
    if kind not in {"production", "workbench"} or source not in {"empty", "restored"}:
        raise ValueError("PostgreSQL 来源或部署类型非法")
    if (source == "empty" and digest is not None) or (
        source != "empty" and not _digest(digest, SHA256_DIGEST_PATTERN)
    ):
        raise ValueError("PostgreSQL 来源摘要非法")
    deployment_kind: ApplicationDeploymentKind = "workbench" if kind == "workbench" else "production"
    expected = set(application_domains(deployment_kind))
    evidence = value["schemas"]
    if not isinstance(evidence, dict) or set(evidence) != expected:
        raise ValueError("PostgreSQL Schema 职责闭集非法")
    identities: dict[str, dict[str, int | str]] = {}
    for domain, entry in evidence.items():
        if (not isinstance(entry, dict)
                or set(entry) != {"schema_version", "schema_fingerprint", "catalog_fingerprint"}
                or type(entry["schema_version"]) is not int or entry["schema_version"] < 1
                or not _digest(entry["schema_fingerprint"], SHA256_HEX_PATTERN)
                or not _digest(entry["catalog_fingerprint"], SHA256_HEX_PATTERN)):
            raise ValueError("PostgreSQL Schema 证据非法")
        identities[domain] = dict(entry)
    return StorageGenerationBindingProjection(
        value["generation_ref"], value["instance_ref"], value["database_id"], kind, source, digest, identities,
    )


def _preparation_projection(value: object) -> StoragePreparationProjection | None:
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != {
        "preparation_ref", "generation_ref", "instance_ref", "database_id", "deployment_kind",
        "inputs_digest", "created_at_us",
    } or not _digest(value["preparation_ref"], SHA256_HEX_PATTERN)
            or not _digest(value["inputs_digest"], SHA256_DIGEST_PATTERN)
            or any(not is_managed_storage_reference(value[key]) for key in (
                "generation_ref", "instance_ref", "database_id",
            )) or value["deployment_kind"] not in {"production", "workbench"}
            or type(value["created_at_us"]) is not int or value["created_at_us"] < 1):
        raise ValueError("PostgreSQL 准备意图非法")
    return StoragePreparationProjection(**value)


def _state_projection(document: object) -> StorageGenerationStateProjection:
    if (not isinstance(document, dict)
            or set(document) != {"format_version", "revision", "phase", "preparation", "prepared", "active"}
            or type(document["format_version"]) is not int
            or document["format_version"] != STORAGE_GENERATION_STATE_FORMAT_VERSION
            or type(document["revision"]) is not int or document["revision"] < 0):
        raise ValueError("PostgreSQL 状态字段非法")
    phase = StoragePhase(document["phase"])
    prepared, active = _binding_projection(document["prepared"]), _binding_projection(document["active"])
    preparation = _preparation_projection(document["preparation"])
    if phase is StoragePhase.EMPTY:
        valid = prepared is None and active is None and preparation is None
    elif phase is StoragePhase.PREPARING:
        valid = preparation is not None and prepared is None and active is None
    elif phase in {StoragePhase.PREPARED, StoragePhase.PUBLISHING}:
        valid = prepared is not None and active is None and preparation is None
    else:
        valid = active is not None and prepared is None and preparation is None
    if not valid or document["revision"] == 0 and phase is not StoragePhase.EMPTY:
        raise ValueError("PostgreSQL 代次状态不变量不成立")
    return StorageGenerationStateProjection(document["revision"], phase, prepared, active, preparation)


def _digest(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None
