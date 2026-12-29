"""单一PG全量制品目录的保留分区与摘要CAS清理，任何异常条目都保持零删除。"""

import hashlib
import json
import stat
from dataclasses import asdict
from pathlib import Path

from agent_contracts.deployment.storage.backup import (
    POSTGRES_BACKUP_PREVIEW_SCHEMA,
    POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
    POSTGRES_BACKUP_RETAIN_COUNT,
    POSTGRES_BACKUP_VERIFICATION_SCHEMA,
    is_backup_reference,
    validate_postgres_backup_document,
)
from app.filesystem.private_files import read_private_bytes
from app.infrastructure.storage.postgres_backup import PostgresBackupArtifact, PostgresBackupError
from app.infrastructure.storage.postgres_backup.archive import canonical, digest_file
from host_filesystem.durability import fsync_directory
from scripts.postgres_backup.config import ManagedBackupBinding

_ARTIFACT_SUFFIX = ".pgfull.aesgcm"


def _receipt(binding: ManagedBackupBinding, reference: str, path: Path) -> PostgresBackupArtifact:
    value = json.loads(read_private_bytes(binding.receipts_root / (reference + ".json"), purpose="完整PG备份回执"))
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "artifact"}
        or value["schema"] != "lyraflockPostgresBackupArtifact/v1"
    ):
        raise PostgresBackupError("postgres_backup_catalog_receipt_invalid")
    artifact = PostgresBackupArtifact(**{**value["artifact"], "path": Path(value["artifact"]["path"])})
    validate_postgres_backup_document("verify", {
        "schema": POSTGRES_BACKUP_VERIFICATION_SCHEMA,
        "operation": "verify", "backup_set_ref": artifact.backup_ref,
        "instance_id": artifact.instance_id, "database_id": artifact.database_id,
        "storage_generation": artifact.storage_generation, "created_at_us": artifact.created_at_us,
        "verified": True, "manifest_sha256": artifact.manifest_sha256,
        "ciphertext_sha256": artifact.ciphertext_sha256, "plaintext_bytes": artifact.plaintext_bytes,
    })
    source = binding.source()
    if (
        artifact.path,
        artifact.backup_ref,
        artifact.instance_id,
        artifact.database_id,
        artifact.storage_generation,
    ) != (path, reference, source.instance_id, source.database_id, source.storage_generation):
        raise PostgresBackupError("postgres_backup_catalog_receipt_binding_invalid")
    return artifact


def _snapshot(
    binding: ManagedBackupBinding,
) -> tuple[dict[str, object], dict[str, tuple[PostgresBackupArtifact, tuple[int, ...]]]]:
    """列表不解密；摘要绑定回执与真实单链接文件身份，遗留partial及外部条目不被略过。"""
    records: dict[str, tuple[PostgresBackupArtifact, tuple[int, ...]]] = {}
    anomalies: list[str] = []
    entries = list(binding.destination.root.iterdir())
    if len(entries) > 10000:
        raise PostgresBackupError("postgres_backup_catalog_entry_limit")
    for path in entries:
        reference = path.name.removesuffix(_ARTIFACT_SUFFIX)
        metadata = path.lstat()
        if (reference == path.name or not is_backup_reference(reference)
                or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1):
            anomalies.append(path.name)
            continue
        try:
            artifact = _receipt(binding, reference, path)
        except (ValueError, TypeError, KeyError, OSError, PostgresBackupError):
            anomalies.append(path.name)
            continue
        snapshot = (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_mode,
            metadata.st_nlink,
        )
        records[artifact.backup_ref] = artifact, snapshot
    ordered = sorted(records.values(), key=lambda item: (item[0].created_at_us, item[0].backup_ref), reverse=True)
    identities: list[dict[str, object]] = []
    for item, identity in ordered:
        receipt: dict[str, object] = asdict(item)
        receipt["path"] = item.path.name
        identities.append({"receipt": receipt, "identity": identity})
    digest = hashlib.sha256(
        canonical(
            {
                "artifacts": identities,
                "anomalies": sorted(anomalies),
            }
        )
    ).hexdigest()
    refs = [item.backup_ref for item, _ in ordered]
    count = min(POSTGRES_BACKUP_RETAIN_COUNT, len(refs))
    document = {
        "schema": POSTGRES_BACKUP_PREVIEW_SCHEMA,
        "catalog_digest": digest,
        "total_count": len(refs),
        "anomaly_count": len(anomalies),
        "retain_count": count,
        "retain_refs": refs[:count],
        "delete_refs": refs[count:],
        "sets": [
            {
                "backup_set_ref": item.backup_ref,
                "created_at_us": item.created_at_us,
                "manifest_sha256": item.manifest_sha256,
                "verified": False,
            }
            for item, _ in ordered
        ],
    }
    return validate_postgres_backup_document("list", document), records


async def preview(binding: ManagedBackupBinding) -> dict[str, object]:
    """调用方持实例锁，列出保留分区而不宣称真正恢复过每个制品。"""
    return _snapshot(binding)[0]


async def prune(binding: ManagedBackupBinding, *, expected_digest: str) -> dict[str, object]:
    """同锁重验catalog，认证最新保留制品并核对完整回执后，才按原身份删除旧密文；绝不递归删目录。"""
    from scripts.postgres_backup.service import verified_artifact

    before, records = _snapshot(binding)
    if before["catalog_digest"] != expected_digest:
        raise PostgresBackupError("postgres_backup_catalog_conflict")
    retained, deleted = before["retain_refs"], before["delete_refs"]
    if before["anomaly_count"] != 0 or not isinstance(retained, list) or not retained or not isinstance(deleted, list):
        raise PostgresBackupError("postgres_backup_catalog_incomplete")
    reference = str(retained[0])
    if await verified_artifact(binding, reference) != records[reference][0]:
        raise PostgresBackupError("postgres_backup_catalog_verified_artifact_mismatch")
    if _snapshot(binding)[0] != before:
        raise PostgresBackupError("postgres_backup_catalog_changed_during_verification")
    # 先验证全部删除对象，再开始第一个unlink；已有异常不能留下部分本轮删除。
    for reference in deleted:
        artifact, snapshot = records[str(reference)]
        if digest_file(artifact.path)[0] != artifact.ciphertext_sha256:
            raise PostgresBackupError("postgres_backup_prune_ciphertext_changed")
        current = artifact.path.lstat()
        if (
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
            current.st_mode,
            current.st_nlink,
        ) != snapshot:
            raise PostgresBackupError("postgres_backup_prune_identity_changed")
    for reference in deleted:
        records[str(reference)][0].path.unlink()
    if deleted:
        fsync_directory(binding.destination.root)
    result = {
        "schema": POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
        "catalog_digest": expected_digest,
        "deleted_count": len(deleted),
        "deleted_refs": deleted,
    }
    return validate_postgres_backup_document("prune", result, expected_catalog_digest=expected_digest)
