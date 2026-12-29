"""PostgreSQL全量备份控制面公共文档：闭合字段、调用绑定与保留分区验证。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from enum import StrEnum
from typing import TypeGuard

POSTGRES_BACKUP_PREVIEW_SCHEMA = "lyraflockPostgresBackupCatalog/v1"
POSTGRES_BACKUP_VERIFICATION_SCHEMA = "lyraflockPostgresBackupVerification/v1"
POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA = "lyraflockPostgresBackupPrune/v1"
POSTGRES_BACKUP_RETAIN_COUNT = 10
# 容器备份客户端只连接登记的隔离数据库网络，该链路不使用 TLS。
POSTGRES_BACKUP_CONTAINER_SSLMODE = "disable"


class PostgresBackupCommand(StrEnum):
    """部署控制面可以发起的 PostgreSQL 备份操作。"""

    CREATE = "create"
    LIST = "list"
    VERIFY = "verify"
    PRUNE_PREVIEW = "prune-preview"
    PRUNE = "prune"


def is_backup_reference(value: object) -> TypeGuard[str]:
    """检查备份回执和制品文件名使用的单段资源标识。"""
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) is not None


def _digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def validate_postgres_backup_document(
    command: PostgresBackupCommand | str,
    document: object,
    *,
    expected_backup_set_ref: str | None = None,
    expected_catalog_digest: str | None = None,
    expected_retain_count: int = POSTGRES_BACKUP_RETAIN_COUNT,
) -> dict[str, object]:
    """未知字段及另一调用的回执一律拒绝，列表不声称执行过解密或WAL验证。"""
    operation = PostgresBackupCommand(command)
    if type(expected_retain_count) is not int or expected_retain_count < 1:
        raise ValueError("postgres_backup_retention_invalid")
    if not isinstance(document, dict):
        raise ValueError("postgres_backup_document_invalid")
    if operation in {PostgresBackupCommand.CREATE, PostgresBackupCommand.VERIFY}:
        if set(document) != {
            "schema",
            "operation",
            "backup_set_ref",
            "instance_id",
            "database_id",
            "storage_generation",
            "created_at_us",
            "verified",
            "manifest_sha256",
            "ciphertext_sha256",
            "plaintext_bytes",
        }:
            raise ValueError("postgres_backup_verification_fields_invalid")
        if (
            document["schema"] != POSTGRES_BACKUP_VERIFICATION_SCHEMA
            or document["operation"] != operation.value
            or document["verified"] is not True
            or not is_backup_reference(document["backup_set_ref"])
            or expected_backup_set_ref is not None
            and document["backup_set_ref"] != expected_backup_set_ref
            or any(
                not is_backup_reference(document[key]) for key in ("instance_id", "database_id", "storage_generation")
            )
            or any(not _digest(document[key]) for key in ("manifest_sha256", "ciphertext_sha256"))
            or type(document["created_at_us"]) is not int
            or document["created_at_us"] < 0
            or type(document["plaintext_bytes"]) is not int
            or document["plaintext_bytes"] <= 0
        ):
            raise ValueError("postgres_backup_verification_invalid")
    elif operation in {PostgresBackupCommand.LIST, PostgresBackupCommand.PRUNE_PREVIEW}:
        if (
            set(document)
            != {
                "schema",
                "catalog_digest",
                "total_count",
                "anomaly_count",
                "retain_count",
                "retain_refs",
                "delete_refs",
                "sets",
            }
            or document["schema"] != POSTGRES_BACKUP_PREVIEW_SCHEMA
        ):
            raise ValueError("postgres_backup_catalog_fields_invalid")
        if any(
            type(document[key]) is not int or document[key] < 0
            for key in ("total_count", "anomaly_count", "retain_count")
        ) or not _digest(document["catalog_digest"]):
            raise ValueError("postgres_backup_catalog_counts_invalid")
        entries, retained, deleted = document["sets"], document["retain_refs"], document["delete_refs"]
        if not isinstance(entries, list) or not isinstance(retained, list) or not isinstance(deleted, list):
            raise ValueError("postgres_backup_catalog_partition_invalid")
        keys = []
        for item in entries:
            if (
                not isinstance(item, dict)
                or set(item) != {"backup_set_ref", "created_at_us", "verified", "manifest_sha256"}
                or not is_backup_reference(item["backup_set_ref"])
                or not _digest(item["manifest_sha256"])
                or item["verified"] is not False
                or type(item["created_at_us"]) is not int
                or item["created_at_us"] < 0
            ):
                raise ValueError("postgres_backup_catalog_entry_invalid")
            keys.append((item["created_at_us"], item["backup_set_ref"]))
        refs = [item["backup_set_ref"] for item in entries]
        count = min(len(refs), expected_retain_count)
        if (
            keys != sorted(keys, reverse=True)
            or len(set(refs)) != len(refs)
            or document["total_count"] != len(refs)
            or document["retain_count"] != count
            or retained != refs[:count]
            or deleted != refs[count:]
        ):
            raise ValueError("postgres_backup_catalog_partition_invalid")
    else:
        if (
            set(document) != {"schema", "catalog_digest", "deleted_count", "deleted_refs"}
            or document["schema"] != POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA
            or document["catalog_digest"] != expected_catalog_digest
            or not _digest(expected_catalog_digest)
        ):
            raise ValueError("postgres_backup_prune_binding_invalid")
        refs = document["deleted_refs"]
        if (
            not isinstance(refs, list)
            or any(not is_backup_reference(item) for item in refs)
            or len(set(refs)) != len(refs)
            or type(document["deleted_count"]) is not int
            or document["deleted_count"] != len(refs)
        ):
            raise ValueError("postgres_backup_prune_counts_invalid")
    normalized = json.loads(json.dumps(document, allow_nan=False))
    if not isinstance(normalized, dict):
        raise ValueError("postgres_backup_document_invalid")
    return normalized


def parse_postgres_backup_document(raw: str) -> Mapping[str, object]:
    """严格JSON拒绝重复键，输出只在闭合validator通过后继续传递。"""
    from agent_contracts.foundation.strict_json import loads_strict_json

    value = loads_strict_json(raw)
    if not isinstance(value, dict):
        raise ValueError("postgres_backup_document_invalid")
    return value
