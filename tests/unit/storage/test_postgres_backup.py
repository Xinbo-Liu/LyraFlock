"""验证真实加密/归档边界与隔离PostgreSQL全量备份，不用SQL或工具结果替身冒充数据库。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, cast

import pytest

from agent_contracts.release_identity import APPLICATION_RELEASE_IDENTITY_DIGEST, APPLICATION_VERSION
from app.filesystem.private_files import read_private_text
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, PostgresProfile, utc_microseconds
from app.infrastructure.storage.postgres_backup import (
    BackupDestination,
    BackupFreezeReceipt,
    BoundBackupPath,
    ContainerPostgresBackupTools,
    PostgresBackupArtifact,
    PostgresBackupError,
    PostgresBackupSpec,
    PostgresRestoreReceipt,
    PostgresRestoreSpec,
    backup_governance_checkpoint,
    create_postgres_full_backup,
    inspect_postgres_full_backup,
    restore_postgres_full_backup,
    verify_postgres_full_backup,
)
from app.infrastructure.storage.postgres_backup.archive import (
    canonical,
    create_archive,
    decrypt_archive,
    encrypt_archive,
    extract_archive,
    private_directory,
    tree_manifest,
)
from app.infrastructure.storage.recovery.contracts import TombstoneLedgerData
from app.infrastructure.storage.recovery.revocation_ledger import RevocationFacts, write_revocation_facts
from app.infrastructure.storage.recovery.tombstone_ledger import write_tombstone_ledger
from host_filesystem.durability import fsync_directory
from tests.postgres_resources import PostgresTestResource


@pytest.mark.skipif(os.name != "posix", reason="需要真实 POSIX FIFO")
@pytest.mark.parametrize("operation", ("digest", "encrypt", "decrypt", "bound-copy"))
def test_backup_readers_reject_fifo_without_waiting(tmp_path: Path, operation: str) -> None:
    """摘要入口及摘要后重开均立即拒绝 FIFO；不启动写端、不等待真实数据库。"""
    source = tmp_path / "source"
    if operation == "digest":
        os.mkfifo(source, 0o600)
    else:
        source.write_bytes(b"unchanged regular input")
    worker = '''
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from app.infrastructure.storage.postgres_backup import archive, service
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupError
source = Path(sys.argv[2])
target = source.with_name("output")
operation = sys.argv[3]
if operation != "digest":
    original_digest = archive.digest_file
    def replace_after_digest(path):
        result = original_digest(path)
        if path == source:
            source.unlink()
            os.mkfifo(source, 0o600)
        return result
    archive.digest_file = service.digest_file = replace_after_digest
try:
    if operation == "digest":
        archive.digest_file(source)
    elif operation == "encrypt":
        archive.encrypt_archive(source, target, b"k" * 32, created_at_us=1)
    elif operation == "decrypt":
        archive.decrypt_archive(source, target, b"k" * 32, 4096)
    else:
        service._copy_bound_path(source, target, 4096)
except PostgresBackupError as error:
    assert str(error) == "postgres_backup_file_invalid", str(error)
else:
    raise AssertionError("FIFO accepted as a backup file")
assert not target.is_file()
assert not target.with_name(target.name + ".partial").exists()
'''
    subprocess.run(
        [sys.executable, "-c", worker, str(Path(__file__).resolve().parents[3] / "src"), str(source), operation],
        check=True, capture_output=True, timeout=5,
    )


@pytest.mark.parametrize("mask", [
    0o077,
    pytest.param(0o777, marks=pytest.mark.skipif(os.name != "posix", reason="需要真实 POSIX umask")),
])
def test_encrypted_archive_roundtrip_preserves_exact_tree(tmp_path: Path, mask: int) -> None:
    """空目录、Unicode文件名和原始字节精确恢复，产物保留属主读取权限。"""
    source = tmp_path / "source"
    source.mkdir()
    (source / "empty").mkdir()
    (source / "数据.bin").write_bytes(bytes(range(256)) * 10000)
    archive = tmp_path / "source.tar"
    encrypted = tmp_path / "backup.pgfull.aesgcm"
    plaintext = tmp_path / "decoded.tar"
    restored = tmp_path / "restored"
    previous = os.umask(mask)
    try:
        digest, size = create_archive(source, archive, 4 * 1024 * 1024)
        assert encrypt_archive(archive, encrypted, b"k" * 32, created_at_us=123456789) == (digest, size)
        assert decrypt_archive(encrypted, plaintext, b"k" * 32, 4 * 1024 * 1024) == (digest, size, 123456789)
        extract_archive(plaintext, restored, 4 * 1024 * 1024)
    finally:
        os.umask(previous)
    if os.name == "posix":
        for path in (archive, encrypted, plaintext, restored / "数据.bin"):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        private_directory(restored)
        private_directory(restored / "empty")
    assert tree_manifest(restored) == tree_manifest(source)


def test_ciphertext_receipt_is_checked_before_decryption(tmp_path: Path) -> None:
    """即使密钥正确，也只接受与独立留存的密文摘要一致的备份。"""
    source, encrypted, output = (tmp_path / name for name in ("source", "backup", "output"))
    source.write_bytes(b"snapshot")
    key = b"k" * 32
    digest, size = encrypt_archive(source, encrypted, key, created_at_us=123)
    with pytest.raises(PostgresBackupError, match="postgres_backup_ciphertext_receipt_mismatch"):
        decrypt_archive(encrypted, output, key, 4096, expected_sha256=digest)
    assert not output.exists()
    receipt = hashlib.sha256(encrypted.read_bytes()).hexdigest()
    assert decrypt_archive(encrypted, output, key, 4096, expected_sha256=receipt) == (digest, size, 123)
    assert output.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("damage", ["key", "header", "content", "tag", "truncated", "extra"])
def test_crypto_rejects_damage_without_leaving_plaintext(tmp_path: Path, damage: str) -> None:
    """任何认证字段或密文损坏均不能留下可继续消费的解密文件。"""
    source = tmp_path / "source"
    source.write_bytes(b"private data" * 100)
    encrypted = tmp_path / "backup"
    encrypt_archive(source, encrypted, b"k" * 32, created_at_us=123)
    raw = bytearray(encrypted.read_bytes())
    if damage in {"header", "content", "tag"}:
        position = {"header": 20, "content": 80, "tag": len(raw) - 1}[damage]
        raw[position] ^= 1
    elif damage == "truncated":
        raw = raw[:-10]
    elif damage == "extra":
        raw += b"extra"
    encrypted.write_bytes(raw)
    plaintext = tmp_path / "decoded"
    with pytest.raises(PostgresBackupError):
        decrypt_archive(encrypted, plaintext, (b"x" if damage == "key" else b"k") * 32, 4096)
    assert not plaintext.exists()


@pytest.mark.parametrize("kind", ["escape", "absolute", "symlink", "hardlink", "duplicate", "budget"])
def test_tar_extraction_refuses_non_closed_members(tmp_path: Path, kind: str) -> None:
    """路径穿越、链接和重复成员都必须在触及候选外部文件之前拒绝。"""
    archive = tmp_path / "input.tar"
    outside = tmp_path / "outside"
    outside.write_bytes(b"must remain")
    with tarfile.open(archive, "w") as output:
        name = {"escape": "../outside", "absolute": "/outside"}.get(kind, "entry")
        info = tarfile.TarInfo(name)
        info.size = 1
        if kind in {"symlink", "hardlink"}:
            info.type = tarfile.SYMTYPE if kind == "symlink" else tarfile.LNKTYPE
            info.linkname = str(outside)
            info.size = 0
        output.addfile(info, io.BytesIO(b"x") if info.isfile() else None)
        if kind == "duplicate":
            output.addfile(info, io.BytesIO(b"y"))
    with pytest.raises(PostgresBackupError):
        extract_archive(archive, tmp_path / "target", 0 if kind == "budget" else 4096)
    assert outside.read_bytes() == b"must remain"


@pytest.mark.skipif(os.name != "posix", reason="恢复候选使用 POSIX 私有目录")
@pytest.mark.parametrize(("failure", "purpose"), [
    (None, "rehearsal"), (None, "candidate"),
    *((failure, "rehearsal") for failure in (
        "tag", "manifest", "lineage", "reference", "version", "verify", "archive_changed", "occupied", "publication",
        "receipt_sync", "other_release", "missing_release", "other_identity",
    )),
])
def test_restore_rehearsal_prepares_the_selected_archive_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None, purpose: Literal["rehearsal", "candidate"],
) -> None:
    """宿主演练真实认证并展开一次；容器与数据库发布替身不证明 PostgreSQL 可恢复。"""
    from app.infrastructure.storage.postgres_backup import service
    from app.infrastructure.storage.postgres_backup import tools as backup_tools
    from scripts.postgres_backup import host
    from scripts.postgres_backup import service as host_service
    from scripts.postgres_backup.config import ManagedBackupBinding, Restore

    payload, workspace, restores, destination, receipts = (
        tmp_path / name for name in ("payload", "workspace", "restores", "destination", "receipts")
    )
    for directory in (payload, workspace, restores, destination, receipts):
        directory.mkdir(mode=0o700)
    (payload / "postgres").mkdir(mode=0o700)
    (payload / "postgres/PG_VERSION").write_text("18\n", encoding="ascii")
    source = PostgresProfile(
        instance_id="fixture-source", database_id="fixture-database", storage_generation="fixture-generation",
        domain="app_ops", purpose="backup", host="localhost", hostaddr="127.0.0.1", port=5432,
        dbname="fixture_test", user="fixture_backup", password="synthetic-password", sslmode="disable",
    )
    manifest = {
        "schema": "lyraflockPostgresFullBackup/v1",
        "release": {"version": APPLICATION_VERSION, "identity": APPLICATION_RELEASE_IDENTITY_DIGEST},
        "created_at_us": 1,
        "backup_ref": "renamed-backup" if failure == "reference" else "fixture-backup",
        "source": {"instance_id": source.instance_id, "database_id": source.database_id,
                   "storage_generation": "wrong-generation" if failure == "lineage" else source.storage_generation,
                   "server_major": 18, "system_identifier": "123"},
        "files": [] if failure == "manifest" else tree_manifest(payload),
    }
    if failure == "missing_release":
        del manifest["release"]
    elif failure == "other_release":
        manifest["release"] = {"version": "other", "identity": APPLICATION_RELEASE_IDENTITY_DIGEST}
    elif failure == "other_identity":
        manifest["release"] = {"version": APPLICATION_VERSION, "identity": "0" * 64}
    (payload / "manifest.json").write_bytes(canonical(manifest))
    archive, encrypted = tmp_path / "backup.tar", destination / "fixture-backup.pgfull.aesgcm"
    maximum = 1024 * 1024
    digest, size = create_archive(payload, archive, maximum)
    encrypt_archive(archive, encrypted, b"k" * 32, created_at_us=1)
    if failure == "tag":
        damaged = bytearray(encrypted.read_bytes())
        damaged[-1] ^= 1
        encrypted.write_bytes(damaged)
    original_ciphertext = encrypted.read_bytes()
    target = restores / "fixture-candidate"
    if failure == "occupied":
        target.mkdir(mode=0o700)
        (target / "keep").write_bytes(b"existing candidate")
    key_file, resources = tmp_path / "backup.key", tmp_path / "resources.json"
    key_file.write_bytes(b"k" * 32)
    key_file.chmod(0o600)
    resources.write_bytes(canonical({"instance_id": source.instance_id}))
    latest = receipts / "latest.json"
    latest_ref = "newer-backup" if purpose == "candidate" else "fixture-backup"
    latest.write_bytes(canonical({"schema": "lyraflockPostgresLatestBackup/v1", "backup_ref": latest_ref}))
    latest.chmod(0o600)
    counts = {"decrypt": 0, "extract": 0, "verify": 0}
    tool_roots: list[Path] = []
    version_checks: list[str] = []

    def decrypt(path: Path, destination: Path, key: bytes, limit: int) -> tuple[str, int, int]:
        counts["decrypt"] += 1
        return decrypt_archive(path, destination, key, limit)

    def extract(path: Path, destination: Path, limit: int) -> None:
        counts["extract"] += 1
        extract_archive(path, destination, limit)

    monkeypatch.setattr(service, "decrypt_archive", decrypt)
    monkeypatch.setattr(service, "extract_archive", extract)
    # 容量和端口可用性不属于本用例的认证与执行次数断言。
    monkeypatch.setattr(service, "_capacity", lambda *_args: None)

    created_command: tuple[str, ...] = ()

    async def command(arguments: tuple[str, ...], environment: dict[str, str], timeout: float) -> str:
        nonlocal created_command
        if arguments[1] == "create":
            created_command = arguments
            return "a" * 64 + "\n"
        if arguments[1] == "rm":
            return ""
        assert arguments[1:] == ("start", "--attach", "a" * 64)
        arguments = created_command
        mount = arguments[arguments.index("--mount") + 1]
        tool_roots.append(Path(mount.removeprefix("type=bind,src=").removesuffix(",dst=/work")))
        if arguments[-1] == "--version":
            tool = Path(arguments[-2]).name
            version_checks.append(tool)
            return f"{tool} (PostgreSQL) {17 if failure == 'version' else 18}.6\n"
        assert arguments[-2] == "--exit-on-error"
        assert (tool_roots[-1] / arguments[-1].removeprefix("/work/") / "PG_VERSION").is_file()
        counts["verify"] += 1
        if failure == "verify":
            raise PostgresBackupError("injected_verify_failure")
        if failure == "archive_changed":
            encrypted.write_bytes(original_ciphertext + b"changed during verification")
        return ""

    monkeypatch.setattr(backup_tools, "_command", command)
    tools = ContainerPostgresBackupTools(
        Path("/usr/bin/docker"), "postgres@sha256:" + "a" * 64, "fixture-network",
        "localhost", "127.0.0.1", 5432, "fixture-backup-",
    )
    # 配置替身只绑定已知隔离资源；登记、引用读取、密钥读取和物料校验使用实际实现。
    binding = cast(ManagedBackupBinding, SimpleNamespace(
        source=lambda: source, destination=SimpleNamespace(root=destination), receipts_root=receipts,
        workspace_root=workspace, resources_manifest=resources, key_file=key_file,
        tools=SimpleNamespace(contract=lambda: tools), maximum_plaintext_bytes=maximum, command_timeout_seconds=30,
        restore=Restore(root=restores, instance_prefix=target.name, port=5433,
                        container_prefix="fixture-container", image=tools.image),
    ))
    monkeypatch.setattr(host_service, "_new_reference", lambda prefix: prefix)
    monkeypatch.setattr(host, "assert_tcp_endpoint_bindable", lambda *_args: None)
    publications: list[PostgresBackupArtifact] = []

    async def publish(
        spec: PostgresRestoreSpec, receipt: PostgresRestoreReceipt, *,
        published_state: Literal["unpublished", "ready"], **_callbacks: object,
    ) -> PostgresRestoreReceipt:
        assert spec.artifact == PostgresBackupArtifact(
            encrypted, "fixture-backup", source.instance_id, source.database_id, source.storage_generation, 18, "123",
            hashlib.sha256(original_ciphertext).hexdigest(), digest, size,
            hashlib.sha256(canonical(manifest)).hexdigest(), 1,
        )
        assert receipt.state == "unpublished" and (target / "unpublished.json").is_file()
        publications.append(spec.artifact)
        if failure == "publication":
            raise PostgresBackupError("injected_publication_failure")
        return replace(receipt, state=published_state, governance_high_water=1, revocation_high_water=1)

    monkeypatch.setattr(host_service, "publish_restored_postgres_candidate", publish)
    receipt_syncs: list[Path] = []

    def sync_receipts(directory: Path) -> None:
        assert directory == receipts and len(publications) == 1
        document = json.loads((directory / (target.name + ".json")).read_bytes())
        assert document["state"] == ("verified_stopped" if purpose == "rehearsal" else "prepared_stopped")
        receipt_syncs.append(directory)
        if failure == "receipt_sync":
            raise OSError("fixture_receipt_sync_failure")
        fsync_directory(directory)

    monkeypatch.setattr(host_service, "fsync_directory", sync_receipts)

    if failure is None:
        result = asyncio.run(host_service.restore(
            binding, purpose=purpose, backup_ref="fixture-backup" if purpose == "candidate" else None,
        ))
        assert result["state"] == ("verified_stopped" if purpose == "rehearsal" else "prepared_stopped")
        assert (target / "postgres/PG_VERSION").read_text(encoding="ascii") == "18\n"
    else:
        with pytest.raises(OSError if failure == "receipt_sync" else PostgresBackupError):
            asyncio.run(host_service.restore(binding, purpose=purpose))
    verified = failure in {None, "publication", "receipt_sync"}
    verification_attempted = verified or failure in {"verify", "archive_changed"}
    receipt_written = failure in {None, "receipt_sync"}
    before_extract = {"occupied", "tag", "lineage", "reference", "other_release", "missing_release", "other_identity"}
    assert counts == {
        "decrypt": 0 if failure == "occupied" else 1,
        "extract": int(failure not in before_extract),
        "verify": int(verification_attempted),
    }
    assert len(publications) == int(verified)
    assert version_checks == (["pg_verifybackup"] if verification_attempted or failure == "version" else [])
    assert tool_roots == [target] * (
        1 if failure == "version" else 2 if verification_attempted else 0
    )
    assert (target / "unpublished.json").exists() is verified
    assert (receipts / (target.name + ".json")).exists() is receipt_written
    assert receipt_syncs == ([receipts] if receipt_written else [])
    assert not (receipts / "fixture-backup.json").exists()
    assert json.loads(latest.read_bytes())["backup_ref"] == latest_ref
    record, = json.loads(resources.read_bytes())["postgres_restore_rehearsals"]
    assert (record["instance_id"], record["database_id"], record["storage_generation"], record["state"]) == (
        target.name, source.database_id, source.storage_generation, "registered_unpublished",
    )
    assert list(workspace.iterdir()) == []
    if failure != "archive_changed":
        assert encrypted.read_bytes() == original_ciphertext
    if failure == "occupied":
        assert (target / "keep").read_bytes() == b"existing candidate"
    elif failure in before_extract:
        assert not target.exists()
    else:
        assert target.is_dir()
    if failure is None:
        verification = asyncio.run(host_service.verify(binding, backup_ref="fixture-backup"))
        assert verification["backup_set_ref"] == "fixture-backup"
        assert verification["manifest_sha256"] == publications[0].manifest_sha256
        assert counts == {"decrypt": 2, "extract": 2, "verify": 2}
        assert list(workspace.iterdir()) == []


@pytest.mark.parametrize(("cleanup_scope", "failure"), [
    ("runner", "cancel"), ("runner", "nested_group"),
    ("governance", "nested_group"), ("governance", "exit_failure"),
])
def test_restore_rehearsal_preserves_control_flow_during_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup_scope: str, failure: str,
) -> None:
    """物料及数据库端口使用替身；真实恢复所有者等待关闭，保留原控制或真实退出失败。"""
    from app.infrastructure.storage.postgres_backup.contracts import CandidateStarter, GovernanceContext
    from app.infrastructure.storage.recovery.postgres_governance import RecoveryGovernanceReceipt
    from scripts.postgres_backup import service as host_service
    from scripts.postgres_backup.config import ManagedBackupBinding

    original: BaseException = asyncio.CancelledError("original_publication_cancel")
    if failure != "cancel":
        original = BaseExceptionGroup("publication_failed", [
            ValueError("ordinary_failure"), BaseExceptionGroup("nested", [original]),
        ])
    cause = ValueError("publication_cause")
    close_failure = KeyboardInterrupt("governance_close_control")
    close_cause = ValueError("governance_close_cause")
    source = SimpleNamespace(instance_id="source", database_id="database", storage_generation="generation")
    binding = cast(ManagedBackupBinding, SimpleNamespace(
        source=lambda: source, destination=SimpleNamespace(root=tmp_path / "backups"), deployment_kind="production",
        restore=SimpleNamespace(instance_prefix="candidate", container_prefix="container", root=tmp_path / "restores"),
        key_file=tmp_path / "backup.key", workspace_root=tmp_path / "workspace",
        ledger_path=tmp_path / "deletions", revocation_path=tmp_path / "revocations",
        tools=SimpleNamespace(contract=lambda: object()), maximum_plaintext_bytes=1024,
        command_timeout_seconds=30,
    ))
    events: list[str] = []
    runners: list[BoundedBlockingIoRunner] = []
    owners: list[asyncio.Task[object]] = []
    candidates: list[PostgresDatabase] = []

    class Pool:
        async def close(self) -> None:
            events.append("database_close_started")
            owners[0].cancel("later_database_close_cancel")
            await asyncio.sleep(0)
            events.append("database_closed")
            if failure == "exit_failure":
                raise close_failure from close_cause

    async def start_database(database: PostgresDatabase) -> None:
        events.append("database_started")
        monkeypatch.setattr(database, "_pool", Pool())

    @asynccontextmanager
    async def candidate(*_args: object) -> AsyncIterator[PostgresDatabase]:
        events.append("candidate_enter")
        try:
            async with PostgresDatabase(PostgresProfile(
                instance_id="candidate", database_id="database", storage_generation="generation",
                domain="app_ops", purpose="migration", host="localhost", hostaddr="127.0.0.1", port=5432,
                dbname="fixture_test", user="fixture", password="synthetic", sslmode="disable",
            )) as database:
                candidates.append(database)
                yield database
        finally:
            events.append("candidate_exit")

    @asynccontextmanager
    async def checkpoint(database: PostgresDatabase, **_kwargs: object) -> AsyncIterator[RecoveryGovernanceReceipt]:
        assert "schemas_validated" in events and "records_validated" in events
        assert database is candidates[-1]
        events.append("governance_enter")
        try:
            yield RecoveryGovernanceReceipt("sha256:" + "a" * 64, 1, "sha256:" + "b" * 64, 1, 0, 0)
        finally:
            events.append("governance_exit")

    async def materialize(*_args: object, **_kwargs: object) -> tuple[PostgresBackupArtifact, PostgresRestoreReceipt]:
        return (cast(PostgresBackupArtifact, SimpleNamespace(manifest_sha256="a" * 64)),
                cast(PostgresRestoreReceipt, object()))

    async def publish(*args: object, **callbacks: object) -> PostgresRestoreReceipt:
        if cleanup_scope == "governance":
            async with (
                cast(CandidateStarter, callbacks["start_candidate"])(cast(PostgresRestoreSpec, args[0])),
                cast(GovernanceContext, callbacks["latest_governance"])(lambda _current: None),
            ):
                events.append("publication_failed")
                raise original from cause
        events.append("publication_failed")
        raise original from cause

    def runner_factory(*, max_workers: int) -> BoundedBlockingIoRunner:
        runner = BoundedBlockingIoRunner(max_workers=max_workers)
        runners.append(runner)
        owner = asyncio.current_task()
        assert owner is not None
        owners.append(owner)
        shutdown = runner._executor.shutdown

        def cancel_after_shutdown(wait: bool = True, *, cancel_futures: bool = False) -> None:
            shutdown(wait=wait, cancel_futures=cancel_futures)
            events.append("executor_shutdown")
            if cleanup_scope == "runner":
                owner.cancel("later_close_cancel")

        monkeypatch.setattr(runner._executor, "shutdown", cancel_after_shutdown)
        return runner

    monkeypatch.setattr(host_service, "_latest_reference", lambda _binding: "backup")
    monkeypatch.setattr(host_service, "register_restore", lambda *_args, **_kwargs: events.append("registered"))
    monkeypatch.setattr(host_service, "load_backup_key", lambda _path: b"k" * 32)
    monkeypatch.setattr(host_service, "restore_postgres_full_backup", materialize)
    monkeypatch.setattr(host_service, "publish_restored_postgres_candidate", publish)
    monkeypatch.setattr(host_service, "BoundedBlockingIoRunner", runner_factory)
    monkeypatch.setattr(host_service, "start_restore_candidate", candidate)
    monkeypatch.setattr(host_service, "recovery_governance_checkpoint", checkpoint)
    monkeypatch.setattr(PostgresDatabase, "astart", start_database)

    async def validate(*_args: object, **_kwargs: object) -> None:
        events.append("schemas_validated")

    @asynccontextmanager
    async def transaction(*_args: object, **_kwargs: object) -> AsyncIterator[object]:
        yield object()

    async def records(*_args: object) -> None:
        events.append("records_validated")

    monkeypatch.setattr(host_service, "collect_generation_binding", validate)
    monkeypatch.setattr(host_service, "validate_current_records", records)
    monkeypatch.setattr(PostgresDatabase, "transaction", transaction)

    async def observe() -> BaseException:
        try:
            await host_service.restore(binding, purpose="rehearsal")
        except BaseException as error:
            return error
        raise AssertionError("failed publication returned success")

    async def run() -> BaseException:
        return await asyncio.create_task(observe())

    delivered = asyncio.run(run())
    runner, = runners
    assert runner._close_task is not None and runner._close_task.done()
    assert events == (
        ["registered", "publication_failed", "executor_shutdown"] if cleanup_scope == "runner" else [
            "registered", "candidate_enter", "database_started", "schemas_validated", "records_validated",
            "governance_enter", "publication_failed",
            "governance_exit", "database_close_started", "database_closed", "candidate_exit", "executor_shutdown",
        ]
    )
    assert delivered is (close_failure if failure == "exit_failure" else original)
    assert delivered.__cause__ is (close_cause if failure == "exit_failure" else cause)


def _backup_tools(resource: PostgresTestResource) -> ContainerPostgresBackupTools:
    """真实工具测试只接受显式私密测试资源清单，不发现活动实例或跳过依赖。"""
    if resource.scope != "exclusive_cluster" or resource.backup_tools_file is None:
        pytest.fail("物理备份测试必须绑定当前 worker 独占集群的备份客户端")
    value = json.loads(read_private_text(resource.backup_tools_file, purpose="PostgreSQL备份测试工具"))
    if not isinstance(value, dict) or value.pop("schema", None) != "lyraflockPostgresBackupTestTools/v1":
        pytest.fail("PostgreSQL backup test tool binding invalid")
    value["docker_executable"] = Path(value["docker_executable"])
    return ContainerPostgresBackupTools(**value)


@pytest.fixture
def physical_backup_root(tmp_path: Path) -> Iterator[Path]:
    """物理备份与恢复材料只保留到当前测试结束。"""
    with tempfile.TemporaryDirectory(prefix="physical-backup-", dir=tmp_path) as directory:
        yield Path(directory)


# 真实物理链包含全库备份、密文回读与独立恢复，采用本用例显式的120秒维护预算。
@pytest.mark.integration
@pytest.mark.platform_linux
@pytest.mark.skipif(os.name != "posix", reason="物理备份使用 POSIX 私有目录与容器客户端，在 Linux 真实执行")
@pytest.mark.timeout(120)
def test_real_postgres_full_backup_verifies_wal_and_restores_unpublished_files(
    physical_backup_root: Path,
    postgres_exclusive_cluster_databases: dict[str, PostgresDatabase],
    postgres_exclusive_cluster_binding: PostgresTestResource,
) -> None:
    """真实18.6工具从专用REPLICATION角色备份，解密回读后只准备独立未发布候选。"""
    tools = _backup_tools(postgres_exclusive_cluster_binding)
    profile = postgres_exclusive_cluster_databases["backup"].profile
    tmp_path = physical_backup_root
    workspace = tmp_path / "workspace"
    destination = tmp_path / "destination"
    restore_parent = tmp_path / "restores"
    uploads = tmp_path / "uploads"
    for root in (workspace, destination, restore_parent, uploads):
        root.mkdir(mode=0o700)
    governance = tmp_path / "governance"
    revocations = tmp_path / "revocations"
    key_file = tmp_path / "backup.key"
    key_file.write_bytes(b"k" * 32)
    key_file.chmod(0o600)
    now = datetime.now(UTC)
    write_tombstone_ledger(governance, b"k" * 32, TombstoneLedgerData(
        now, now, (), database_id=profile.database_id, storage_generation=profile.storage_generation,
    ), replace_existing=False)
    write_revocation_facts(
        revocations,
        b"k" * 32,
        RevocationFacts(profile.database_id, profile.storage_generation, 0, ()),
        initialize=True,
    )
    registration = tmp_path / "destination.json"
    registration.write_text(
        json.dumps(
            {
                "schema": "lyraflockPostgresBackupDestination/v1",
                "registration_ref": "fixture-registered-mount",
                "source_host_id": "fixture-source-host",
                "destination_host_id": "fixture-source-host",
                "root": str(destination),
                "transport": "maintenance_local",
                "filesystem_type": None,
                "mount_source": None,
            }
        )
    )
    registration.chmod(0o600)
    effects: list[str] = []

    @asynccontextmanager
    async def freeze() -> AsyncIterator[BackupFreezeReceipt]:
        """测试独占pytest锁且无运行写方，并真实持有独立加密治理账本锁至备份完成。"""
        effects.append("frozen")
        runner = BoundedBlockingIoRunner(max_workers=1)
        try:
            async with backup_governance_checkpoint(
                ledger_path=governance,
                key_file=key_file,
                revocation_path=revocations,
                database_id=profile.database_id,
                storage_generation=profile.storage_generation,
                runner=runner,
            ) as current:
                yield BackupFreezeReceipt(
                    profile.instance_id,
                    profile.database_id,
                    profile.storage_generation,
                    "fixture_freeze",
                    int(str(current["deletion_revision"])),
                    str(current["deletion_digest"]),
                    int(str(current["revocation_revision"])),
                    str(current["revocation_digest"]),
                )
        finally:
            await runner.aclose()
            effects.append("released")

    async def scenario() -> None:
        spec = PostgresBackupSpec(
            profile,
            "fixture-source-host",
            "fixture_full_backup",
            workspace,
            BackupDestination(
                "fixture-source-host", "fixture-registered-mount", destination, registration, "maintenance_local"
            ),
            (
                BoundBackupPath("governance", governance),
                BoundBackupPath("revocations", revocations),
                BoundBackupPath("uploads", uploads),
            ),
            256 * 1024 * 1024,
            120,
        )
        artifact = await create_postgres_full_backup(spec, b"k" * 32, tools=tools, freeze=freeze)
        assert artifact.system_identifier == postgres_exclusive_cluster_binding.system_identifier
        assert effects == ["frozen", "released"]
        assert artifact.ciphertext_sha256 == hashlib.sha256(artifact.path.read_bytes()).hexdigest()
        for invalid in ("", "0" * 64):
            with pytest.raises(PostgresBackupError, match="postgres_backup_ciphertext_receipt_mismatch"):
                await verify_postgres_full_backup(
                    replace(artifact, ciphertext_sha256=invalid), b"k" * 32, workspace_root=workspace,
                    tools=tools, maximum_plaintext_bytes=spec.maximum_plaintext_bytes, timeout_seconds=120,
                )
        recovered_receipt = await inspect_postgres_full_backup(
            artifact.path,
            b"k" * 32,
            expected_instance_id=profile.instance_id,
            expected_database_id=profile.database_id,
            expected_storage_generation=profile.storage_generation,
            workspace_root=workspace,
            tools=tools,
            maximum_plaintext_bytes=spec.maximum_plaintext_bytes,
            timeout_seconds=120,
        )
        assert recovered_receipt == artifact
        target = restore_parent / "fixture-restored-instance"
        restored_artifact, restored = await restore_postgres_full_backup(
            artifact.path,
            b"k" * 32,
            expected_backup_ref=artifact.backup_ref,
            expected_instance_id=profile.instance_id,
            expected_database_id=profile.database_id,
            expected_storage_generation=profile.storage_generation,
            target_instance_id=target.name,
            target_root=target,
            workspace_root=workspace,
            tools=tools,
            maximum_plaintext_bytes=spec.maximum_plaintext_bytes,
            timeout_seconds=120,
        )
        assert restored_artifact == artifact and restored.state == "unpublished"
        manifest = json.loads((target / "manifest.json").read_text())
        assert manifest["freeze"]["governance_high_water"] == utc_microseconds(now)
        assert manifest["maintenance_only"] is True
        assert manifest["release"] == {"version": APPLICATION_VERSION, "identity": APPLICATION_RELEASE_IDENTITY_DIGEST}
        assert (target / "postgres/PG_VERSION").read_text().strip() == "18"
        assert (target / "bound_files/governance/content").read_bytes() == governance.read_bytes()
        assert json.loads((target / "unpublished.json").read_text())["state"] == "unpublished"
        with pytest.raises(PostgresBackupError, match="destination_exists"):
            await create_postgres_full_backup(spec, b"k" * 32, tools=tools, freeze=freeze)

    asyncio.run(scenario())


@pytest.mark.skipif(os.name != "posix", reason="发布后的私有文件清理使用 POSIX 权限")
@pytest.mark.parametrize("cleanup_unconfirmed", (False, True))
def test_post_publication_verification_failure_keeps_ciphertext_and_cleans_only_released_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup_unconfirmed: bool,
) -> None:
    """合成工具只替换物理 PG 输入；真实密文保留，工作目录仅在客户端清理确认后释放。"""
    from app.infrastructure.storage.postgres_backup import service
    from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupCleanupUnconfirmed

    workspace, destination, uploads = (tmp_path / name for name in ("workspace", "destination", "uploads"))
    for directory in (workspace, destination, uploads):
        directory.mkdir(mode=0o700)
    governance, revocations = tmp_path / "governance", tmp_path / "revocations"
    governance.write_bytes(b"synthetic-governance")
    revocations.write_bytes(b"synthetic-revocations")
    registration = tmp_path / "destination.json"
    registration.write_text(json.dumps({
        "schema": "lyraflockPostgresBackupDestination/v1", "registration_ref": "fixture-registration",
        "source_host_id": "fixture-source", "destination_host_id": "fixture-source",
        "root": str(destination), "transport": "maintenance_local", "filesystem_type": None, "mount_source": None,
    }), encoding="utf-8")
    registration.chmod(0o600)
    profile = PostgresProfile(
        instance_id="isolated-postgres-main", database_id="fixture_database",
        storage_generation="fixture_generation", domain="app_ops", purpose="backup",
        host="localhost", hostaddr="127.0.0.1", port=5432, dbname="fixture_test",
        user="fixture_backup", password="synthetic-password", sslmode="disable",
    )
    source_identity: dict[str, object] = {
        "instance_id": profile.instance_id, "database_id": profile.database_id,
        "storage_generation": profile.storage_generation, "deployment_kind": "workbench",
        "server_major": 18, "system_identifier": "123", "schemas": [],
    }

    async def source(_spec: PostgresBackupSpec) -> dict[str, object]:
        return source_identity

    def materialize(_raw: Path, postgres: Path, _maximum: int, _system_identifier: str) -> None:
        postgres.mkdir(mode=0o700)
        postgres.chmod(0o700)
        (postgres / "PG_VERSION").write_text("18\n", encoding="ascii")
        (postgres / "PG_VERSION").chmod(0o600)

    monkeypatch.setattr(service, "_source_identity", source)
    monkeypatch.setattr(service, "_materialize_pg_tar", materialize)
    spec = PostgresBackupSpec(
        profile, "fixture-source", "fixture_full_backup", workspace,
        BackupDestination("fixture-source", "fixture-registration", destination, registration, "maintenance_local"),
        (BoundBackupPath("governance", governance), BoundBackupPath("revocations", revocations),
         BoundBackupPath("uploads", uploads)),
        1024 * 1024, 30,
    )
    effects: list[str] = []
    published = destination / "fixture_full_backup.pgfull.aesgcm"
    verified_digests: list[str] = []
    retained_workspaces: list[Path] = []
    version_checks: list[str] = []

    @asynccontextmanager
    async def freeze() -> AsyncIterator[BackupFreezeReceipt]:
        effects.append("frozen")
        try:
            yield BackupFreezeReceipt(
                profile.instance_id, profile.database_id, profile.storage_generation,
                "fixture_freeze", 1, "a" * 64, 1, "b" * 64,
            )
        finally:
            effects.append("released")

    class SyntheticTools:
        """只模拟客户端输出和物理输入，不把合成字节作为可恢复数据库证据。"""

        async def run(
            self, tool: Literal["pg_basebackup", "pg_verifybackup"], arguments: tuple[str, ...], *,
            workspace: Path, source: PostgresProfile | None, timeout_seconds: int,
        ) -> str:
            private_directory(workspace)
            if arguments == ("--version",):
                version_checks.append(tool)
                return f"{tool} (PostgreSQL) 18.6\n"
            if tool == "pg_verifybackup" and workspace.name.startswith("pg-verify-"):
                assert list(workspace.parent.iterdir()) == [workspace]
                assert (workspace / "backup.tar").is_file()
                assert (workspace / "payload/postgres/PG_VERSION").is_file()
                verified_digests.append(hashlib.sha256(published.read_bytes()).hexdigest())
                if cleanup_unconfirmed:
                    retained_workspaces.append(workspace)
                    raise PostgresBackupCleanupUnconfirmed("postgres_backup_client_cleanup_unconfirmed")
                raise PostgresBackupError("injected_post_publication_verify_failure")
            return ""

    previous = os.umask(0o777)
    try:
        error = "postgres_backup_client_cleanup_unconfirmed" if cleanup_unconfirmed else (
            "injected_post_publication_verify_failure"
        )
        with pytest.raises(PostgresBackupError, match=error):
            asyncio.run(create_postgres_full_backup(spec, b"k" * 32, tools=SyntheticTools(), freeze=freeze))
    finally:
        os.umask(previous)
    assert effects == ["frozen", "released"]
    assert version_checks == ["pg_basebackup", "pg_verifybackup", "pg_verifybackup"]
    assert verified_digests == [hashlib.sha256(published.read_bytes()).hexdigest()]
    assert list(destination.iterdir()) == [published]
    assert list(workspace.iterdir()) == retained_workspaces


@pytest.mark.parametrize("kind", ["valid", "missing", "duplicate", "link", "oversize"])
def test_read_bound_manifest_before_creating_restore_target(tmp_path: Path, kind: str) -> None:
    """只接受归档中唯一、完整、未链接且大小受限的清单。"""
    from app.infrastructure.storage.postgres_backup.archive import read_archive_manifest

    path = tmp_path / "private.tar"
    with tarfile.open(path, "w") as archive:
        for name in (["manifest.json", "./manifest.json"] if kind == "duplicate" else ["manifest.json"]):
            member = tarfile.TarInfo("unrelated" if kind == "missing" else name)
            if kind == "link":
                member.type = tarfile.SYMTYPE
                member.linkname = "outside"
                archive.addfile(member)
            else:
                member.size = 2
                archive.addfile(member, io.BytesIO(b"{}"))
    path.chmod(0o600)
    if kind == "valid":
        assert read_archive_manifest(path, 2) == b"{}"
    else:
        with pytest.raises(PostgresBackupError, match="postgres_backup_manifest_invalid"):
            read_archive_manifest(path, 1 if kind == "oversize" else 2)
