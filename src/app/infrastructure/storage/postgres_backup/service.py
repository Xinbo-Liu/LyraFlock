"""冻结写方时采集并加密备份，释放冻结窗口后独立回读；恢复写入独立未发布候选，再按最新治理发布。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from agent_contracts.deployment.storage.backup import is_backup_reference
from agent_contracts.release_identity import APPLICATION_RELEASE_IDENTITY_DIGEST, APPLICATION_VERSION
from app.infrastructure.postgres import PostgresDatabase, PostgresProfile, utc_microseconds
from app.infrastructure.postgres.connection import open_installation_transaction
from app.infrastructure.storage.postgres_backup.archive import (
    MAXIMUM_GCM_PLAINTEXT_BYTES,
    canonical,
    copy_tree,
    create_archive,
    decrypt_archive,
    digest_file,
    encrypt_archive,
    exclusive_file,
    extract_archive,
    open_regular_file,
    private_directory,
    read_archive_manifest,
    tree_manifest,
    write_private,
)
from app.infrastructure.storage.postgres_backup.contracts import (
    BackupFreezeReceipt,
    CandidatePublisher,
    CandidateStarter,
    FreezeContext,
    GovernanceContext,
    PostgresBackupArtifact,
    PostgresBackupCleanupUnconfirmed,
    PostgresBackupError,
    PostgresBackupSpec,
    PostgresBackupTools,
    PostgresRestoreReceipt,
    PostgresRestoreSpec,
)
from app.infrastructure.storage.postgres_backup.destination import registered_destination

_SHA = re.compile(r"(?:sha256:)?[0-9a-f]{64}\Z")
_RESERVE = 64 * 1024 * 1024


@contextmanager
def _tool_workspace(root: Path, *, prefix: str) -> Iterator[Path]:
    """拥有单次私有工作目录；客户端清理未确认时保留输入，包括被外层关闭错误覆盖的情形。"""
    work = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
    remove = True
    try:
        work.chmod(0o700)
        yield work
    except BaseException as error:
        pending = [error]
        visited: set[int] = set()
        while pending:
            current = pending.pop()
            if id(current) in visited:
                continue
            visited.add(id(current))
            if isinstance(current, PostgresBackupCleanupUnconfirmed):
                remove = False
                break
            pending.extend(item for item in (current.__cause__, current.__context__) if item is not None)
            if isinstance(current, BaseExceptionGroup):
                pending.extend(current.exceptions)
        raise
    finally:
        if remove:
            shutil.rmtree(work)


def _reference(value: str) -> None:
    """所有资源引用必须是显式安全标识，不能充当自由文件名或命令参数。"""
    if not is_backup_reference(value):
        raise PostgresBackupError("postgres_backup_reference_invalid")


def _capacity(root: Path, needed: int) -> None:
    """在实际目标卷核验峰值预算，不能用另一个文件系统的剩余空间代替。"""
    if shutil.disk_usage(root).free < needed + _RESERVE:
        raise PostgresBackupError("postgres_backup_capacity_insufficient")


def _spec(spec: PostgresBackupSpec) -> None:
    """数据库或文件副作用之前验证身份、落点、职责和容量，未登记的目的拒绝使用。"""
    for value in (spec.source_host_id, spec.backup_ref, spec.destination.host_id, spec.destination.registration_ref):
        _reference(value)
    if spec.source.purpose != "backup" or spec.source.domain != "app_ops":
        raise PostgresBackupError("postgres_backup_role_required")
    if spec.source.instance_id.endswith("-evaluation"):
        raise PostgresBackupError("postgres_evaluation_staging_backup_forbidden")
    registered_destination(spec)
    if (
        type(spec.maximum_plaintext_bytes) is not int
        or not 1024 * 1024 <= spec.maximum_plaintext_bytes <= MAXIMUM_GCM_PLAINTEXT_BYTES
        or not 30 <= spec.command_timeout_seconds <= 7200
    ):
        raise PostgresBackupError("postgres_backup_budget_invalid")
    private_directory(spec.workspace_root)
    private_directory(spec.destination.root)
    roots = [spec.workspace_root, spec.destination.root, *(item.path for item in spec.files)]
    if len({item.role for item in spec.files}) != len(spec.files) or not {"governance", "revocations"} <= {
        item.role for item in spec.files
    }:
        raise PostgresBackupError("postgres_backup_current_governance_files_required")
    for left in roots:
        for right in roots:
            if left != right and (left.is_relative_to(right) or right.is_relative_to(left)):
                raise PostgresBackupError("postgres_backup_resource_roots_overlap")
    if len(set(roots)) != len(roots):
        raise PostgresBackupError("postgres_backup_resource_roots_overlap")
    _capacity(spec.workspace_root, spec.maximum_plaintext_bytes * 4)
    _capacity(spec.destination.root, spec.maximum_plaintext_bytes)


def _freeze(spec: PostgresBackupSpec, receipt: BackupFreezeReceipt) -> None:
    """回执必须属于当前数据库谱系且拥有最新双账本检查点，旧备份内容不能充当冻结事实。"""
    if (receipt.instance_id, receipt.database_id, receipt.storage_generation) != (
        spec.source.instance_id,
        spec.source.database_id,
        spec.source.storage_generation,
    ):
        raise PostgresBackupError("postgres_backup_freeze_identity_mismatch")
    _reference(receipt.operation_ref)
    if (
        type(receipt.governance_high_water) is not int
        or type(receipt.revocation_high_water) is not int
        or min(receipt.governance_high_water, receipt.revocation_high_water) < 0
        or not _SHA.fullmatch(receipt.governance_sha256)
        or not _SHA.fullmatch(receipt.revocation_sha256)
    ):
        raise PostgresBackupError("postgres_backup_freeze_governance_invalid")


async def _source_identity(spec: PostgresBackupSpec) -> dict[str, object]:
    """核专用应用cluster闭集、真实系统ID和逻辑身份；不读取业务正文或凭据。"""
    async with PostgresDatabase(spec.source) as database, database.transaction() as connection:
        identity = await connection.fetch_one("SELECT * FROM app_ops.database_identity WHERE singleton=1")
        if identity is None or identity["state"] != "ready":
            raise PostgresBackupError("postgres_backup_source_not_ready")
        version = await connection.fetch_one("SELECT current_setting('server_version_num') AS version")
        system = await connection.fetch_one(
            "SELECT system_identifier::text AS system_identifier FROM pg_control_system()"
        )
        databases = await connection.fetch_all("SELECT datname FROM pg_database WHERE NOT datistemplate")
        spaces = await connection.fetch_all("SELECT spcname FROM pg_tablespace")
        if {row["datname"] for row in databases} != {"postgres", spec.source.dbname}:
            raise PostgresBackupError("postgres_backup_cluster_contains_unbound_database")
        if {row["spcname"] for row in spaces} != {"pg_default", "pg_global"}:
            raise PostgresBackupError("postgres_backup_external_tablespace_forbidden")
        if version is None or system is None:
            raise PostgresBackupError("postgres_backup_source_identity_unavailable")
        schemas = await connection.fetch_all(
            "SELECT domain,schema_version,schema_fingerprint,storage_generation "
            "FROM app_ops.schema_versions ORDER BY domain"
        )
        return {
            "instance_id": spec.source.instance_id,
            "database_id": spec.source.database_id,
            "storage_generation": spec.source.storage_generation,
            "deployment_kind": identity["deployment_kind"],
            "server_major": int(str(version["version"])) // 10000,
            "system_identifier": str(system["system_identifier"]),
            "schemas": schemas,
        }


async def _tool_version(
    tools: PostgresBackupTools, tool: Literal["pg_basebackup", "pg_verifybackup"], workspace: Path, expected: int,
) -> None:
    """核验实际使用的工具主版本，确保物理备份与 WAL 解析匹配来源服务器。"""
    output = await tools.run(tool, ("--version",), workspace=workspace, source=None, timeout_seconds=30)
    if re.fullmatch(rf"{tool} \(PostgreSQL\) {expected}\.\d+(?:[^\r\n]*)\n?", output) is None:
        raise PostgresBackupError("postgres_backup_tool_major_mismatch")


def _materialize_pg_tar(raw: Path, postgres: Path, maximum: int, system_identifier: str) -> None:
    """tar输出永不沿源表空间绝对路径写入；转为plain后仍执行完整WAL解析。"""
    if {item.name for item in raw.iterdir()} != {"base.tar", "pg_wal.tar", "backup_manifest"}:
        raise PostgresBackupError("postgres_backup_unexpected_cluster_archives")
    extract_archive(raw / "base.tar", postgres, maximum)
    wal = postgres / "pg_wal"
    if wal.exists():
        # base.tar保留WAL空目录骨架；真正WAL只来自独立流归档，禁止混入任何已有文件。
        skeleton = tree_manifest(wal)
        if any(item["kind"] != "directory" or item["path"] not in {"archive_status", "summaries"} for item in skeleton):
            raise PostgresBackupError("postgres_backup_wal_skeleton_invalid")
        for item in skeleton:
            (wal / str(item["path"])).rmdir()
        wal.rmdir()
    extract_archive(raw / "pg_wal.tar", wal, maximum)
    manifest = json.loads((raw / "backup_manifest").read_text(encoding="utf-8"))
    if str(manifest.get("System-Identifier")) != system_identifier:
        raise PostgresBackupError("postgres_backup_physical_system_mismatch")
    write_private(postgres / "backup_manifest", (raw / "backup_manifest").read_bytes())


def _copy_bound_path(source: Path, target: Path, maximum: int) -> list[dict[str, object]]:
    """文件和目录使用同一隔离角色根，恢复绝不写回原来源路径。"""
    if source.is_dir():
        return copy_tree(source, target)
    before = digest_file(source)
    if before[1] > maximum:
        raise PostgresBackupError("postgres_backup_bound_file_budget_exceeded")
    target.mkdir(mode=0o700)
    target.chmod(0o700)
    with open_regular_file(source) as incoming, exclusive_file(target / "content") as outgoing:
        while chunk := incoming.read(1024 * 1024):
            outgoing.write(chunk)
        outgoing.flush()
        os.fsync(outgoing.fileno())
    if digest_file(source) != before or digest_file(target / "content") != before:
        raise PostgresBackupError("postgres_backup_bound_file_changed")
    return tree_manifest(target)


_MAX_MANIFEST_BYTES = 16 * 1024 * 1024


def _release() -> dict[str, str]:
    """绑定当前发行版本，同一 PostgreSQL 主版本不能替代应用发行身份。"""
    return {"version": APPLICATION_VERSION, "identity": APPLICATION_RELEASE_IDENTITY_DIGEST}


def _read_manifest(root: Path) -> dict[str, object]:
    """只读取恢复目录内的普通清单文件。"""
    with open_regular_file(root / "manifest.json") as stream:
        return _parse_manifest(stream.read(_MAX_MANIFEST_BYTES + 1))


def _parse_manifest(content: bytes) -> dict[str, object]:
    """仅接受本发行版本的规范化清单。"""
    from agent_contracts.foundation.strict_json import loads_strict_json

    if len(content) > _MAX_MANIFEST_BYTES:
        raise PostgresBackupError("postgres_backup_manifest_size_invalid")
    value = loads_strict_json(content.decode("utf-8"))
    if (
        not isinstance(value, dict)
        or value.get("schema") != "lyraflockPostgresFullBackup/v1"
        or canonical(value) != content
    ):
        raise PostgresBackupError("postgres_backup_manifest_invalid")
    if value.get("release") != _release():
        raise PostgresBackupError("postgres_backup_release_mismatch")
    return value


def _verify_payload(
    root: Path,
    artifact: PostgresBackupArtifact,
    manifest: dict[str, object],
    *,
    allow_restore_marker: bool = False,
) -> None:
    """逐文件闭集和manifest必须与制品receipt完全一致，不仅核PG内置manifest。"""
    if hashlib.sha256(canonical(manifest)).hexdigest() != artifact.manifest_sha256:
        raise PostgresBackupError("postgres_backup_manifest_receipt_mismatch")
    if (manifest.get("backup_ref"), manifest.get("created_at_us")) != (artifact.backup_ref, artifact.created_at_us):
        raise PostgresBackupError("postgres_backup_manifest_identity_mismatch")
    source = manifest.get("source")
    if not isinstance(source, dict) or tuple(
        source.get(name)
        for name in (
            "instance_id",
            "database_id",
            "storage_generation",
            "server_major",
            "system_identifier",
        )
    ) != (
        artifact.instance_id,
        artifact.database_id,
        artifact.storage_generation,
        artifact.server_major,
        artifact.system_identifier,
    ):
        raise PostgresBackupError("postgres_backup_source_receipt_mismatch")
    excluded = {"manifest.json", "unpublished.json"} if allow_restore_marker else {"manifest.json"}
    actual = [item for item in tree_manifest(root) if item["path"] not in excluded]
    if manifest.get("files") != actual:
        raise PostgresBackupError("postgres_backup_file_manifest_mismatch")


def _artifact_from_manifest(
    path: Path,
    manifest: dict[str, object],
    expected_lineage: tuple[str, str, str],
    ciphertext_sha256: str,
    plaintext: tuple[str, int, int],
) -> PostgresBackupArtifact:
    """从本次认证的清单与归档摘要构造制品身份，来源必须与预登记谱系一致。"""
    source = manifest.get("source")
    if not isinstance(source, dict) or (
        source.get("instance_id"), source.get("database_id"), source.get("storage_generation"),
    ) != expected_lineage:
        raise PostgresBackupError("postgres_backup_expected_lineage_mismatch")
    backup_ref = manifest.get("backup_ref")
    if not isinstance(backup_ref, str):
        raise PostgresBackupError("postgres_backup_manifest_invalid")
    _reference(backup_ref)
    if type(source.get("server_major")) is not int or not isinstance(source.get("system_identifier"), str):
        raise PostgresBackupError("postgres_backup_manifest_invalid")
    digest, size, created = plaintext
    return PostgresBackupArtifact(
        path, backup_ref, *expected_lineage, source["server_major"], source["system_identifier"],
        ciphertext_sha256, digest, size, hashlib.sha256(canonical(manifest)).hexdigest(), created,
    )


async def inspect_postgres_full_backup(
    path: Path,
    key: bytes,
    *,
    expected_instance_id: str,
    expected_database_id: str,
    expected_storage_generation: str,
    workspace_root: Path,
    tools: PostgresBackupTools,
    maximum_plaintext_bytes: int,
    timeout_seconds: int = 3600,
) -> PostgresBackupArtifact:
    """重新认证已发布密文及其来源谱系，返回完整制品身份供调用方核对。"""
    private_directory(workspace_root)
    _capacity(workspace_root, maximum_plaintext_bytes * 2)
    before = digest_file(path)
    with _tool_workspace(workspace_root, prefix="pg-inspect-") as work:
        archive = work / "backup.tar"
        plaintext = decrypt_archive(path, archive, key, maximum_plaintext_bytes)
        root = work / "payload"
        extract_archive(archive, root, maximum_plaintext_bytes)
        manifest = _read_manifest(root)
        artifact = _artifact_from_manifest(
            path, manifest, (expected_instance_id, expected_database_id, expected_storage_generation),
            before[0], plaintext,
        )
        _verify_payload(root, artifact, manifest)
        await _tool_version(tools, "pg_verifybackup", work, artifact.server_major)
        await tools.run(
            "pg_verifybackup",
            ("--exit-on-error", str(root / "postgres")),
            workspace=work,
            source=None,
            timeout_seconds=timeout_seconds,
        )
        if digest_file(path) != before:
            raise PostgresBackupError("postgres_backup_archive_changed")
        return artifact


async def verify_postgres_full_backup(
    artifact: PostgresBackupArtifact,
    key: bytes,
    *,
    workspace_root: Path,
    tools: PostgresBackupTools,
    maximum_plaintext_bytes: int,
    timeout_seconds: int = 3600,
) -> dict[str, object]:
    """真实解密、逐文件闭集验证与pg_verifybackup/WAL验证全部完成后返回脱敏manifest。"""
    private_directory(workspace_root)
    _capacity(workspace_root, maximum_plaintext_bytes * 2)
    if not artifact.ciphertext_sha256:
        raise PostgresBackupError("postgres_backup_ciphertext_receipt_mismatch")
    with _tool_workspace(workspace_root, prefix="pg-verify-") as work:
        archive = work / "backup.tar"
        plain_digest, size, created = decrypt_archive(
            artifact.path, archive, key, maximum_plaintext_bytes, expected_sha256=artifact.ciphertext_sha256,
        )
        if (plain_digest, size, created) != (
            artifact.plaintext_sha256,
            artifact.plaintext_bytes,
            artifact.created_at_us,
        ):
            raise PostgresBackupError("postgres_backup_plaintext_receipt_mismatch")
        root = work / "payload"
        extract_archive(archive, root, maximum_plaintext_bytes)
        manifest = _read_manifest(root)
        _verify_payload(root, artifact, manifest)
        await _tool_version(tools, "pg_verifybackup", work, artifact.server_major)
        await tools.run(
            "pg_verifybackup",
            ("--exit-on-error", str(root / "postgres")),
            workspace=work,
            source=None,
            timeout_seconds=timeout_seconds,
        )
        return manifest


async def create_postgres_full_backup(
    spec: PostgresBackupSpec,
    key: bytes,
    *,
    tools: PostgresBackupTools,
    freeze: FreezeContext,
) -> PostgresBackupArtifact:
    """在调用方冻结窗口内向已登记备份目的发布密文，释放窗口及工作目录后独立回读。"""
    _spec(spec)
    target = spec.destination.root / (spec.backup_ref + ".pgfull.aesgcm")
    if target.exists() or target.is_symlink():
        raise PostgresBackupError("postgres_backup_destination_exists")
    with _tool_workspace(spec.workspace_root, prefix="pg-backup-") as work:
        async with freeze() as frozen:
            _freeze(spec, frozen)
            source = await _source_identity(spec)
            if source["deployment_kind"] == "workbench" and "uploads" not in {item.role for item in spec.files}:
                raise PostgresBackupError("postgres_backup_workbench_uploads_required")
            major = int(str(source["server_major"]))
            await _tool_version(tools, "pg_basebackup", work, major)
            await _tool_version(tools, "pg_verifybackup", work, major)
            root = work / "payload"
            root.mkdir(mode=0o700)
            root.chmod(0o700)
            raw = work / "raw"
            await tools.run(
                "pg_basebackup",
                (
                    "--format=tar",
                    "--wal-method=stream",
                    "--checkpoint=fast",
                    "--manifest-checksums=SHA256",
                    "--no-password",
                    "--pgdata=" + str(raw),
                ),
                workspace=work,
                source=spec.source,
                timeout_seconds=spec.command_timeout_seconds,
            )
            _materialize_pg_tar(raw, root / "postgres", spec.maximum_plaintext_bytes, str(source["system_identifier"]))
            await tools.run(
                "pg_verifybackup",
                ("--exit-on-error", str(root / "postgres")),
                workspace=work,
                source=None,
                timeout_seconds=spec.command_timeout_seconds,
            )
            roots = root / "bound_files"
            roots.mkdir(mode=0o700)
            roots.chmod(0o700)
            inventories = {
                item.role: _copy_bound_path(item.path, roots / item.role, spec.maximum_plaintext_bytes)
                for item in spec.files
            }
            if await _source_identity(spec) != source:
                raise PostgresBackupError("postgres_backup_source_changed")
            for item in spec.files:
                if item.path.is_dir():
                    current = tree_manifest(item.path)
                else:
                    digest, size = digest_file(item.path)
                    current = [{"path": "content", "kind": "file", "sha256": digest, "bytes": size}]
                if current != inventories[item.role]:
                    raise PostgresBackupError("postgres_backup_source_files_changed")
            created_at_us = utc_microseconds(datetime.now(UTC))
            manifest = {
                "schema": "lyraflockPostgresFullBackup/v1",
                "release": _release(),
                "backup_ref": spec.backup_ref,
                "source": source,
                "source_host_id": spec.source_host_id,
                "destination_host_id": spec.destination.host_id,
                "destination_registration_ref": spec.destination.registration_ref,
                "maintenance_only": spec.destination.transport == "maintenance_local",
                "freeze": asdict(frozen),
                "created_at_us": created_at_us,
                "files": tree_manifest(root),
            }
            write_private(root / "manifest.json", canonical(manifest))
            archive = work / "backup.tar"
            plain_digest, plain_size = create_archive(root, archive, spec.maximum_plaintext_bytes)
            encrypt_archive(archive, target, key, created_at_us=created_at_us)
        artifact = PostgresBackupArtifact(
            target,
            spec.backup_ref,
            spec.source.instance_id,
            spec.source.database_id,
            spec.source.storage_generation,
            major,
            str(source["system_identifier"]),
            digest_file(target)[0],
            plain_digest,
            plain_size,
            hashlib.sha256(canonical(manifest)).hexdigest(),
            created_at_us,
        )
    await verify_postgres_full_backup(
        artifact,
        key,
        workspace_root=spec.workspace_root,
        tools=tools,
        maximum_plaintext_bytes=spec.maximum_plaintext_bytes,
        timeout_seconds=spec.command_timeout_seconds,
    )
    return artifact


async def restore_postgres_full_backup(
    path: Path,
    key: bytes,
    *,
    expected_backup_ref: str,
    expected_instance_id: str,
    expected_database_id: str,
    expected_storage_generation: str,
    target_instance_id: str,
    target_root: Path,
    workspace_root: Path,
    tools: PostgresBackupTools,
    maximum_plaintext_bytes: int,
    timeout_seconds: int = 3600,
) -> tuple[PostgresBackupArtifact, PostgresRestoreReceipt]:
    """当次认证密文并验证独立候选，返回真实制品与未发布回执。

    不依赖旧制品回执，不覆盖原数据，不重放备份内旧账本，也不自动启动或开放。
    """
    _reference(expected_backup_ref)
    _reference(target_instance_id)
    if target_instance_id == expected_instance_id:
        raise PostgresBackupError("postgres_restore_independent_instance_required")
    private_directory(target_root.parent)
    private_directory(workspace_root)
    if (
        target_root.exists()
        or target_root.is_symlink()
        or not target_root.is_absolute()
        or target_root.is_relative_to(workspace_root)
        or workspace_root.is_relative_to(target_root)
    ):
        raise PostgresBackupError("postgres_restore_fresh_candidate_required")
    _capacity(workspace_root, maximum_plaintext_bytes * 2)
    _capacity(target_root.parent, maximum_plaintext_bytes)
    before = digest_file(path)
    with tempfile.TemporaryDirectory(prefix="pg-restore-", dir=workspace_root) as directory:
        work = Path(directory)
        work.chmod(0o700)
        archive = work / "backup.tar"
        plaintext = decrypt_archive(path, archive, key, maximum_plaintext_bytes)
        manifest = _parse_manifest(read_archive_manifest(archive, _MAX_MANIFEST_BYTES))
        artifact = _artifact_from_manifest(
            path, manifest, (expected_instance_id, expected_database_id, expected_storage_generation),
            before[0], plaintext,
        )
        if artifact.backup_ref != expected_backup_ref:
            raise PostgresBackupError("postgres_backup_reference_mismatch")
        # 只向新目标展开；失败时保持隔离，避免重试覆盖不确定的半成品。
        extract_archive(archive, target_root, maximum_plaintext_bytes)
        if _read_manifest(target_root) != manifest:
            raise PostgresBackupError("postgres_backup_archive_changed")
        _verify_payload(target_root, artifact, manifest)
        await _tool_version(tools, "pg_verifybackup", target_root, artifact.server_major)
        await tools.run(
            "pg_verifybackup",
            ("--exit-on-error", str(target_root / "postgres")),
            workspace=target_root,
            source=None,
            timeout_seconds=timeout_seconds,
        )
        if digest_file(path) != before:
            raise PostgresBackupError("postgres_backup_archive_changed")
        write_private(
            target_root / "unpublished.json",
            canonical(
                {
                    "schema": "lyraflockPostgresRestoreCandidate/v1",
                    "instance_id": target_instance_id,
                    "database_id": artifact.database_id,
                    "storage_generation": artifact.storage_generation,
                    "source_backup_ref": artifact.backup_ref,
                    "state": "unpublished",
                }
            ),
        )
    return artifact, PostgresRestoreReceipt(
        artifact.backup_ref,
        target_instance_id,
        artifact.database_id,
        artifact.storage_generation,
        artifact.manifest_sha256,
        "unpublished",
    )


async def publish_restored_postgres_candidate(
    spec: PostgresRestoreSpec,
    receipt: PostgresRestoreReceipt,
    *,
    start_candidate: CandidateStarter,
    latest_governance: GovernanceContext,
    publish: CandidatePublisher,
    published_state: Literal["ready", "unpublished"] = "ready",
) -> PostgresRestoreReceipt:
    """最新外部双账本锁覆盖恢复验证；接纳用途保持未发布，由代次管理器另行开放。"""
    if receipt != PostgresRestoreReceipt(
        spec.artifact.backup_ref,
        spec.target_instance_id,
        spec.artifact.database_id,
        spec.artifact.storage_generation,
        spec.artifact.manifest_sha256,
        "unpublished",
    ):
        raise PostgresBackupError("postgres_restore_receipt_invalid")
    _candidate_marker(spec)
    manifest = _read_manifest(spec.target_root)
    _verify_payload(spec.target_root, spec.artifact, manifest, allow_restore_marker=True)
    frozen = manifest.get("freeze")
    if not isinstance(frozen, dict):
        raise PostgresBackupError("postgres_restore_governance_evidence_missing")
    highwaters: dict[str, int] = {}

    def validate_checkpoint(current: Mapping[str, object]) -> None:
        """备份冻结后的治理事实须在任何候选重放之前通过核验。"""
        pairs = (
            ("deletion_revision", "deletion_digest", "governance_high_water", "governance_sha256"),
            ("revocation_revision", "revocation_digest", "revocation_high_water", "revocation_sha256"),
        )
        for revision, digest, old_revision, old_digest in pairs:
            current_revision, previous_revision = current.get(revision), frozen.get(old_revision)
            if (
                type(current_revision) is not int
                or type(previous_revision) is not int
                or not isinstance(current.get(digest), str)
                or _SHA.fullmatch(str(current[digest])) is None
                or current_revision < previous_revision
                or current[revision] == frozen[old_revision]
                and current.get(digest) != frozen.get(old_digest)
            ):
                raise PostgresBackupError("postgres_restore_current_governance_behind_backup")
            highwaters[revision] = current_revision

    async with start_candidate(spec) as candidate:
        await _candidate_identity(candidate, spec, "unpublished")
        async with latest_governance(validate_checkpoint) as current:
            deletion_revision = highwaters.get("deletion_revision")
            revocation_revision = highwaters.get("revocation_revision")
            if deletion_revision is None or revocation_revision is None:
                raise PostgresBackupError("postgres_restore_governance_checkpoint_unverified")
            # 回调必须兑现凭据撤销、实际 Schema、业务及上传校验；候选状态随后独立回读。
            await publish(candidate, current)
            await _candidate_identity(candidate, spec, published_state)
            return replace(
                receipt,
                state=published_state,
                governance_high_water=deletion_revision,
                revocation_high_water=revocation_revision,
            )


def _candidate_marker(spec: PostgresRestoreSpec) -> None:
    """固定物理候选标识必须完整匹配当前恢复合同，不能用另一候选的状态文件续接。"""
    marker = json.loads((spec.target_root / "unpublished.json").read_text(encoding="utf-8"))
    if marker != {
        "schema": "lyraflockPostgresRestoreCandidate/v1",
        "instance_id": spec.target_instance_id,
        "database_id": spec.artifact.database_id,
        "storage_generation": spec.artifact.storage_generation,
        "source_backup_ref": spec.artifact.backup_ref,
        "state": "unpublished",
    }:
        raise PostgresBackupError("postgres_restore_candidate_marker_mismatch")


async def _candidate_identity(database: PostgresDatabase, spec: PostgresRestoreSpec, state: str) -> None:
    """独立回读数据库发布状态，不能把回调完成或内存回执当作已原子发布。"""
    profile = database.profile
    if (
        profile.purpose != "migration"
        or profile.domain != "app_ops"
        or (profile.instance_id, profile.database_id, profile.storage_generation)
        != (spec.target_instance_id, spec.artifact.database_id, spec.artifact.storage_generation)
    ):
        raise PostgresBackupError("postgres_restore_target_profile_mismatch")
    async with database.transaction() as connection:
        row = await connection.fetch_one(
            "SELECT instance_id,database_id,storage_generation,state FROM app_ops.database_identity WHERE singleton=1"
        )
        if row is None or tuple(row[key] for key in ("instance_id", "database_id", "storage_generation", "state")) != (
            spec.target_instance_id,
            spec.artifact.database_id,
            spec.artifact.storage_generation,
            state,
        ):
            raise PostgresBackupError("postgres_restore_candidate_state_unconfirmed")


async def bind_restored_database(spec: PostgresRestoreSpec, target: PostgresProfile) -> None:
    """隔离启动后核验物理来源和原逻辑谱系，再原子换实例身份并保持unpublished。"""
    if (
        target.purpose != "migration"
        or target.domain != "app_ops"
        or (target.instance_id, target.database_id, target.storage_generation)
        != (spec.target_instance_id, spec.artifact.database_id, spec.artifact.storage_generation)
    ):
        raise PostgresBackupError("postgres_restore_target_profile_mismatch")
    _candidate_marker(spec)
    async with open_installation_transaction(target) as connection:
        await connection.lock("app_ops_restore_binding", target.database_id)
        system = await connection.fetch_one("SELECT system_identifier::text AS identity FROM pg_control_system()")
        identity = await connection.fetch_one("SELECT * FROM app_ops.database_identity WHERE singleton=1 FOR UPDATE")
        if (
            system is None
            or system["identity"] != spec.artifact.system_identifier
            or identity is None
            or (identity["database_id"], identity["storage_generation"])
            != (spec.artifact.database_id, spec.artifact.storage_generation)
        ):
            raise PostgresBackupError("postgres_restore_database_lineage_mismatch")
        if (identity["instance_id"], identity["state"]) == (target.instance_id, "unpublished"):
            return
        if (identity["instance_id"], identity["state"]) != (spec.artifact.instance_id, "ready"):
            raise PostgresBackupError("postgres_restore_existing_instance_rejected")
        await connection.execute(
            "UPDATE app_ops.database_identity SET instance_id=%s,state='unpublished' WHERE singleton=1",
            (target.instance_id,),
        )
