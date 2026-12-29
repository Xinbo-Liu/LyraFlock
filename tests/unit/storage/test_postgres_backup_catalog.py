"""PG备份catalog的身份闭集与删除CAS；工具可恢复性在独立真实PG测试证明。"""

import asyncio
import hashlib
import os
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from app.infrastructure.storage.postgres_backup import PostgresBackupArtifact, PostgresBackupError
from app.infrastructure.storage.postgres_backup.archive import canonical
from scripts.postgres_backup import service
from scripts.postgres_backup.catalog import preview, prune
from scripts.postgres_backup.config import ManagedBackupBinding

pytestmark = pytest.mark.usefixtures("prevalidated_windows_private_acl")


def _catalog(tmp_path: Path) -> tuple[ManagedBackupBinding, list[PostgresBackupArtifact]]:
    """仅为文件删除合同构造合成制品回执，不把这些字节解释为可恢复PG备份。"""
    destination, receipts = tmp_path / "destination", tmp_path / "receipts"
    destination.mkdir(mode=0o700)
    receipts.mkdir(mode=0o700)
    source = SimpleNamespace(
        instance_id="fixture_source", database_id="fixture_database", storage_generation="fixture_generation"
    )
    # 故障注入替身：只提供目录与来源身份以验证删除 CAS，不模拟可恢复数据库或真实连接。
    binding = cast(
        ManagedBackupBinding,
        SimpleNamespace(destination=SimpleNamespace(root=destination), receipts_root=receipts, source=lambda: source),
    )
    artifacts = []
    for number in range(11):
        reference = f"backup_{number:02d}"
        path = destination / (reference + ".pgfull.aesgcm")
        payload = ("synthetic-cipher-" + reference).encode()
        path.write_bytes(payload)
        path.chmod(0o600)
        artifact = PostgresBackupArtifact(
            path,
            reference,
            source.instance_id,
            source.database_id,
            source.storage_generation,
            18,
            "123",
            hashlib.sha256(payload).hexdigest(),
            "b" * 64,
            1,
            "a" * 64,
            number,
        )
        receipt = receipts / (reference + ".json")
        receipt.write_bytes(
            canonical(
                {"schema": "lyraflockPostgresBackupArtifact/v1", "artifact": {**asdict(artifact), "path": str(path)}}
            )
        )
        receipt.chmod(0o600)
        artifacts.append(artifact)
    return binding, artifacts


@pytest.mark.parametrize("anomaly", ["partial", "directory", "hardlink", "symlink"])
def test_catalog_anomaly_preserves_every_artifact(tmp_path: Path, anomaly: str) -> None:
    """未提交暂存、外部目录和链接均阻止删除，不能以不认识名字为由忽略。"""
    binding, artifacts = _catalog(tmp_path)
    path = binding.destination.root / "unexpected"
    if anomaly == "directory":
        path.mkdir()
    elif anomaly == "hardlink":
        os.link(artifacts[0].path, path)
    elif anomaly == "symlink":
        if os.name == "nt":
            # 无需管理员符号链接特权；真实目录junction同样不能进入待删制品闭集。
            import _winapi

            outside = tmp_path / "outside"
            outside.mkdir()
            create_junction = getattr(_winapi, "CreateJunction", None)
            assert callable(create_junction)
            create_junction(str(outside), str(path))
        else:
            path.symlink_to(artifacts[0].path)
    else:
        path.with_suffix(".partial").write_bytes(b"unfinished")

    async def scenario() -> None:
        snapshot = await preview(binding)
        assert isinstance(snapshot["anomaly_count"], int) and snapshot["anomaly_count"] >= 1
        with pytest.raises(PostgresBackupError, match="incomplete"):
            await prune(binding, expected_digest=str(snapshot["catalog_digest"]))
        assert all(item.path.exists() for item in artifacts)

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [
    "stale_preview", "retained_unrecoverable", "retained_reference_mismatch",
    "retained_receipt_mismatch", "changed_during_verify",
])
def test_catalog_cas_and_retained_verification_fail_before_any_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    binding, artifacts = _catalog(tmp_path)

    async def verifier(_binding: ManagedBackupBinding, reference: str) -> PostgresBackupArtifact:
        assert reference == artifacts[-1].backup_ref
        if failure == "retained_unrecoverable":
            raise PostgresBackupError("controlled_verification_rejected")
        if failure == "retained_reference_mismatch":
            return artifacts[-2]
        if failure == "retained_receipt_mismatch":
            return replace(artifacts[-1], created_at_us=artifacts[-1].created_at_us + 1)
        artifacts[0].path.write_bytes(b"changed")
        return artifacts[-1]

    monkeypatch.setattr("scripts.postgres_backup.service.verified_artifact", verifier)

    async def scenario() -> None:
        snapshot = await preview(binding)
        digest = "0" * 64 if failure == "stale_preview" else str(snapshot["catalog_digest"])
        with pytest.raises(PostgresBackupError):
            await prune(binding, expected_digest=digest)
        assert all(item.path.exists() for item in artifacts)

    asyncio.run(scenario())


def test_create_rejects_empty_explicit_reference() -> None:
    """显式空引用不能转成新的备份任务，并且应在读取来源配置前拒绝。"""
    with pytest.raises(PostgresBackupError, match="postgres_backup_reference_invalid"):
        asyncio.run(service.create(Mock(spec=ManagedBackupBinding), backup_ref=""))


@pytest.mark.parametrize("renamed", [False, True])
def test_verified_artifact_requires_authenticated_reference_to_match_request(
    monkeypatch: pytest.MonkeyPatch, renamed: bool,
) -> None:
    """路径名称不能替代认证内容中的引用，正常引用仍返回同一制品。"""
    artifact = PostgresBackupArtifact(
        path=Path("backups/verified.pgfull.aesgcm"), backup_ref="verified",
        instance_id="fixture_source", database_id="fixture_database", storage_generation="fixture_generation",
        server_major=18, system_identifier="123", ciphertext_sha256="a" * 64,
        plaintext_sha256="b" * 64, plaintext_bytes=1, manifest_sha256="c" * 64, created_at_us=1,
    )
    # 故障注入替身：只补齐认证核验实际读取的绑定字段，工具合同不执行真实备份命令。
    binding = cast(ManagedBackupBinding, SimpleNamespace(
        source=lambda: artifact, destination=SimpleNamespace(root=artifact.path.parent),
        key_file=Path("backup.key"), workspace_root=Path("workspace"),
        tools=SimpleNamespace(contract=lambda: object()), maximum_plaintext_bytes=1024 * 1024,
        command_timeout_seconds=30,
    ))
    reference = "renamed" if renamed else artifact.backup_ref

    # 认证端口替身只提供制品身份；密文和 WAL 的真实性由独立物理备份测试验证。
    async def inspect(path: Path, _key: bytes, **_kwargs: object) -> PostgresBackupArtifact:
        assert path == artifact.path.with_name(reference + ".pgfull.aesgcm")
        return artifact

    monkeypatch.setattr(service, "inspect_postgres_full_backup", inspect)
    monkeypatch.setattr(service, "load_backup_key", lambda _path: b"k" * 32)

    async def scenario() -> None:
        if renamed:
            with pytest.raises(PostgresBackupError, match="^postgres_backup_reference_mismatch$"):
                await service.verified_artifact(binding, reference)
        else:
            assert await service.verified_artifact(binding, reference) is artifact

    asyncio.run(scenario())


def test_catalog_deletes_only_previewed_old_artifact_after_retained_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binding, artifacts = _catalog(tmp_path)
    verified: list[str] = []

    async def verifier(_binding: ManagedBackupBinding, reference: str) -> PostgresBackupArtifact:
        verified.append(reference)
        assert all(item.path.exists() for item in artifacts)
        return artifacts[-1]

    monkeypatch.setattr("scripts.postgres_backup.service.verified_artifact", verifier)

    async def scenario() -> None:
        snapshot = await preview(binding)
        assert snapshot["delete_refs"] == [artifacts[0].backup_ref]
        entries = snapshot["sets"]
        assert isinstance(entries, list) and all(item["verified"] is False for item in entries)
        result = await prune(binding, expected_digest=str(snapshot["catalog_digest"]))
        assert result["deleted_refs"] == [artifacts[0].backup_ref] and result["deleted_count"] == 1
        assert verified == [artifacts[-1].backup_ref]
        assert not artifacts[0].path.exists() and all(item.path.exists() for item in artifacts[1:])

    asyncio.run(scenario())
