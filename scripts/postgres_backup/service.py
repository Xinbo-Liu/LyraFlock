"""协调全量备份和隔离恢复。原实例按冻结窗口停写，演练与待接纳候选均在独立数据库验证。"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import Literal

from agent_contracts.deployment.storage.backup import (
    POSTGRES_BACKUP_VERIFICATION_SCHEMA,
    is_backup_reference,
    validate_postgres_backup_document,
)
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, utc_microseconds
from app.infrastructure.storage.keys import load_backup_key
from app.infrastructure.storage.postgres_backup import (
    BoundBackupPath,
    PostgresBackupArtifact,
    PostgresBackupSpec,
    PostgresRestoreSpec,
    create_postgres_full_backup,
    inspect_postgres_full_backup,
    publish_restored_postgres_candidate,
    restore_postgres_full_backup,
)
from app.infrastructure.storage.postgres_backup.archive import canonical, write_private
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupError
from app.infrastructure.storage.recovery.postgres_governance import (
    recovery_governance_checkpoint,
)
from app.infrastructure.task_store.web import seal_restored
from business_workbench.ocr.governance import replay_ocr_records
from business_workbench.storage_validation import prepare_restored_uploads, sanitize_workbench_restore_in_transaction
from business_workbench.uploads import UploadStore
from host_filesystem.durability import fsync_directory
from scripts.operations.application_schema import application_schema_bundles
from scripts.operations.storage_generation.models import GenerationBinding
from scripts.operations.storage_generation.restore_validation import RestoreValidationEvidence, validate_current_records
from scripts.operations.storage_generation.schema import collect_generation_binding
from scripts.postgres_backup.config import ManagedBackupBinding
from scripts.postgres_backup.host import freeze_writers, register_restore, start_restore_candidate


def _new_reference(prefix: str) -> str:
    """同一秒内重复调度也不会覆盖已发布制品或已登记恢复候选。"""
    return prefix + "-" + datetime.now(UTC).strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3)


def _artifact_object(artifact: PostgresBackupArtifact) -> dict[str, object]:
    return {**asdict(artifact), "path": str(artifact.path)}


def _save_receipt(binding: ManagedBackupBinding, artifact: PostgresBackupArtifact) -> None:
    """写入已认证制品的回执，替换 latest 指针，并同步回执目录。"""
    value = {"schema": "lyraflockPostgresBackupArtifact/v1", "artifact": _artifact_object(artifact)}
    target = binding.receipts_root / (artifact.backup_ref + ".json")
    write_private(target, canonical(value))
    temporary = binding.receipts_root / (".latest-" + secrets.token_hex(8))
    write_private(
        temporary, canonical({"schema": "lyraflockPostgresLatestBackup/v1", "backup_ref": artifact.backup_ref})
    )
    os.replace(temporary, binding.receipts_root / "latest.json")
    fsync_directory(binding.receipts_root)


async def create(binding: ManagedBackupBinding, *, backup_ref: str | None = None) -> dict[str, object]:
    """所有运维调用方先取得固定实例锁；真正异机登记在停止任何服务前已验证。"""
    from app.infrastructure.storage.postgres_backup.destination import registered_destination

    reference = _new_reference("full") if backup_ref is None else backup_ref
    if not is_backup_reference(reference):
        raise PostgresBackupError("postgres_backup_reference_invalid")
    source = binding.source()
    files = [
        BoundBackupPath("governance", binding.ledger_path),
        BoundBackupPath("revocations", binding.revocation_path),
    ]
    files.append(BoundBackupPath("uploads", binding.uploads_root))
    spec = PostgresBackupSpec(
        source,
        binding.source_host_id,
        reference,
        binding.workspace_root,
        binding.destination.contract(),
        tuple(files),
        binding.maximum_plaintext_bytes,
        binding.command_timeout_seconds,
    )
    registered_destination(spec)
    artifact = await create_postgres_full_backup(
        spec,
        load_backup_key(binding.key_file),
        tools=binding.tools.contract(),
        freeze=lambda: freeze_writers(binding, reference),
    )
    _save_receipt(binding, artifact)
    return _verification_document(artifact, "create")


def _latest_reference(binding: ManagedBackupBinding) -> str:
    """指针只给出受控引用，制品内容须由调用方在本次操作中认证。"""
    from app.filesystem.private_files import read_private_bytes

    value = json.loads(read_private_bytes(binding.receipts_root / "latest.json", purpose="最近完整备份引用"))
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "backup_ref"}
        or value["schema"] != "lyraflockPostgresLatestBackup/v1"
    ):
        raise PostgresBackupError("postgres_backup_latest_reference_invalid")
    reference = value["backup_ref"]
    if not is_backup_reference(reference):
        raise PostgresBackupError("postgres_backup_latest_reference_invalid")
    return reference


async def verified_artifact(binding: ManagedBackupBinding, reference: str) -> PostgresBackupArtifact:
    """重新认证密文、来源谱系与PG WAL，并核对指定引用，不借用旧回执的verified位。"""
    if not is_backup_reference(reference):
        raise PostgresBackupError("postgres_backup_reference_invalid")
    source = binding.source()
    artifact = await inspect_postgres_full_backup(
        binding.destination.root / (reference + ".pgfull.aesgcm"),
        load_backup_key(binding.key_file),
        expected_instance_id=source.instance_id,
        expected_database_id=source.database_id,
        expected_storage_generation=source.storage_generation,
        workspace_root=binding.workspace_root,
        tools=binding.tools.contract(),
        maximum_plaintext_bytes=binding.maximum_plaintext_bytes,
        timeout_seconds=binding.command_timeout_seconds,
    )
    if artifact.backup_ref != reference:
        raise PostgresBackupError("postgres_backup_reference_mismatch")
    return artifact


def _verification_document(artifact: PostgresBackupArtifact, operation: str) -> dict[str, object]:
    value = {
        "schema": POSTGRES_BACKUP_VERIFICATION_SCHEMA,
        "operation": operation,
        "verified": True,
        "backup_set_ref": artifact.backup_ref,
        "instance_id": artifact.instance_id,
        "database_id": artifact.database_id,
        "storage_generation": artifact.storage_generation,
        "created_at_us": artifact.created_at_us,
        "manifest_sha256": artifact.manifest_sha256,
        "ciphertext_sha256": artifact.ciphertext_sha256,
        "plaintext_bytes": artifact.plaintext_bytes,
    }
    return validate_postgres_backup_document(operation, value, expected_backup_set_ref=artifact.backup_ref)


async def verify(binding: ManagedBackupBinding, *, backup_ref: str | None = None) -> dict[str, object]:
    """重新认证指定或最新备份并返回验证结果，不补写磁盘回执或 latest 指针。"""
    artifact = await verified_artifact(binding, _latest_reference(binding) if backup_ref is None else backup_ref)
    return _verification_document(artifact, "verify")


async def _publish_restore(
    database: PostgresDatabase,
    current: Mapping[str, object],
    spec: PostgresRestoreSpec,
    *, published_state: Literal["ready", "unpublished"], binding: GenerationBinding,
) -> None:
    """核验治理后的恢复数据并登记回执；用途决定候选保持未发布或完成隔离演练。"""
    kind = binding.deployment_kind
    now = datetime.now(UTC)
    async with database.transaction() as connection:
        workbench = await sanitize_workbench_restore_in_transaction(connection, now=now)
        await seal_restored(connection)
    async with PostgresDatabase(replace(database.profile, domain="wb_upload")) as upload_database:
        root = spec.target_root / "bound_files/uploads"
        store = UploadStore(root, upload_database)
        files = await prepare_restored_uploads(store, now=now)
    async with database.transaction() as connection:
        await validate_current_records(connection, kind)
        evidence = RestoreValidationEvidence.model_validate_json(canonical({
            "binding": binding.model_dump(mode="json"), "backup_ref": spec.artifact.backup_ref,
            "source_instance_ref": spec.artifact.instance_id, "manifest_sha256": spec.artifact.manifest_sha256,
            "governance": current,
            "workbench": asdict(workbench), "uploads_validated": files,
        }))
        await connection.execute(
            "INSERT INTO app_ops.recovery_runs(recovery_ref,backup_manifest_sha256,governance_high_watermark,"
            "started_at_us,verified_at_us,evidence_manifest) VALUES(%s,%s,%s,%s,%s,%s)",
            (
                spec.target_instance_id,
                spec.artifact.manifest_sha256,
                current["deletion_revision"],
                utc_microseconds(now),
                utc_microseconds(datetime.now(UTC)),
                canonical(evidence.model_dump(mode="json")),
            ),
        )
        changed = await connection.execute(
            "UPDATE app_ops.database_identity SET state=%s WHERE singleton=1 AND instance_id=%s "
            "AND database_id=%s AND storage_generation=%s AND state='unpublished'",
            (published_state, spec.target_instance_id,
             spec.artifact.database_id, spec.artifact.storage_generation),
        )
        if changed != 1:
            raise PostgresBackupError("postgres_restore_publication_cas_failed")


async def restore(
    binding: ManagedBackupBinding, *, purpose: Literal["rehearsal", "candidate"], backup_ref: str | None = None,
) -> dict[str, object]:
    """固定备份来源后验证同基线独立候选；接纳用途必须显式指定来源引用。"""
    if purpose not in {"rehearsal", "candidate"} or purpose == "candidate" and backup_ref is None:
        raise PostgresBackupError("postgres_restore_source_required")
    backup_ref = _latest_reference(binding) if backup_ref is None else backup_ref
    if not is_backup_reference(backup_ref):
        raise PostgresBackupError("postgres_backup_reference_invalid")
    source = binding.source()
    reference = _new_reference(binding.restore.instance_prefix)
    container = _new_reference(binding.restore.container_prefix)
    target_root = binding.restore.root / reference
    register_restore(binding, source, target_instance_id=reference, target_root=target_root, container=container)
    artifact, receipt = await restore_postgres_full_backup(
        binding.destination.root / (backup_ref + ".pgfull.aesgcm"),
        load_backup_key(binding.key_file),
        expected_backup_ref=backup_ref,
        expected_instance_id=source.instance_id,
        expected_database_id=source.database_id,
        expected_storage_generation=source.storage_generation,
        target_instance_id=reference,
        target_root=target_root,
        workspace_root=binding.workspace_root,
        tools=binding.tools.contract(),
        maximum_plaintext_bytes=binding.maximum_plaintext_bytes,
        timeout_seconds=binding.command_timeout_seconds,
    )
    spec = PostgresRestoreSpec(artifact, reference, target_root)
    published_state: Literal["ready", "unpublished"] = "ready" if purpose == "rehearsal" else "unpublished"
    started: list[PostgresDatabase] = []
    validated: list[GenerationBinding] = []

    @asynccontextmanager
    async def start(actual: PostgresRestoreSpec) -> AsyncIterator[PostgresDatabase]:
        async with start_restore_candidate(binding, actual, container) as database:
            candidate = await collect_generation_binding(
                database, deployment_kind=binding.deployment_kind,
                bundles=application_schema_bundles(binding.deployment_kind), source="restored",
                source_digest="sha256:" + actual.artifact.manifest_sha256, state="unpublished",
            )
            async with database.transaction(read_only=True) as connection:
                await validate_current_records(connection, binding.deployment_kind)
            validated.append(candidate)
            started.append(database)
            yield database

    @asynccontextmanager
    async def governance(
        validate_checkpoint: Callable[[Mapping[str, object]], None],
    ) -> AsyncIterator[Mapping[str, object]]:
        async with recovery_governance_checkpoint(
            started[-1], ledger_path=binding.ledger_path, key_file=binding.key_file,
            revocation_path=binding.revocation_path, runner=runner,
            replay_additional_deletions=replay_ocr_records, validate_checkpoint=validate_checkpoint,
        ) as current:
            yield asdict(current)

    async def publish(database: PostgresDatabase, current: Mapping[str, object]) -> None:
        await _publish_restore(database, current, spec, published_state=published_state, binding=validated[-1])

    async with BoundedBlockingIoRunner(max_workers=1) as runner:
        result = await publish_restored_postgres_candidate(
            spec, receipt, start_candidate=start, latest_governance=governance, publish=publish,
            published_state=published_state,
        )
    document: dict[str, object] = {
        "schema": "lyraflockPostgresRestoreRehearsal/v1" if purpose == "rehearsal"
        else "lyraflockPostgresRestoredCandidate/v1",
        "state": "verified_stopped" if result.state == "ready" else "prepared_stopped",
        "container": container,
        "receipt": asdict(result),
        "verified_at_us": utc_microseconds(datetime.now(UTC)),
    }
    write_private(binding.receipts_root / (reference + ".json"), canonical(document))
    fsync_directory(binding.receipts_root)
    return document
