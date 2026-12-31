"""单机停机备份与空卷迁移。离线验证真实加密归档、证书、角色投影及两类治理账本。"""

import hashlib
import json
import os
import stat
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes

from agent_contracts.deployment.storage.generation import StoragePhase
from agent_contracts.release_identity import APPLICATION_VERSION
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.infrastructure.storage.postgres_backup.archive import tree_manifest, write_private
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupError
from app.infrastructure.storage.recovery.contracts import TombstoneLedgerData
from app.infrastructure.storage.recovery.revocation_ledger import RevocationFacts, write_revocation_facts
from app.infrastructure.storage.recovery.tombstone_ledger import instance_tombstone_ledger_path, write_tombstone_ledger
from lyraflock_server.standalone_config import InstallationReceipt, require_mounts
from scripts.operations.workbench import pg_offline
from scripts.operations.workbench.initial_access import service_certificate
from scripts.operations.workbench_compose import cluster, recovery, volume_snapshot
from scripts.operations.workbench_compose.volumes import VOLUMES


@pytest.fixture
def volumes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """模拟六卷和已提交的安装。仅替换 POSIX 身份、磁盘状态存储及外部 PG 二进制接口。"""
    roots = {name: tmp_path / name for name in VOLUMES}
    for root in (*roots.values(), tmp_path / "backup", tmp_path / "keys", tmp_path / "release"):
        root.mkdir()
    monkeypatch.setattr(recovery, "_BACKUP", tmp_path / "backup")
    monkeypatch.setattr(recovery, "_KEYS", tmp_path / "keys")
    monkeypatch.setattr(recovery, "_RELEASE", tmp_path / "release")
    monkeypatch.setattr(recovery, "VOLUMES", roots)
    monkeypatch.setattr(recovery, "SOURCE", roots)
    monkeypatch.setattr(recovery, "GUARD", tmp_path / "guard.sh")
    monkeypatch.setattr(recovery, "read_secret", Path.read_bytes)
    monkeypatch.setattr(recovery, "publish", write_private)
    monkeypatch.setattr(recovery, "check_permissions", MagicMock())
    monkeypatch.setattr(recovery, "require_stopped_postgres", MagicMock())
    monkeypatch.setenv("LYFK_PORT", "8443")
    monkeypatch.setenv("LYRAFLOCK_AI_BUILD_COMMIT", "a" * 40)
    (tmp_path / "guard.sh").write_bytes(b"guard")
    (tmp_path / "release/compose.yaml").write_bytes(b"services: {}")
    (tmp_path / "release/IMAGES").write_bytes(b"pinned")
    (tmp_path / "release/SOURCE").write_bytes(b"snapshot " + b"a" * 40 + b"\ntree b\nbase c\n")
    (tmp_path / "release/release-manifest.json").write_bytes(json.dumps({
        "schema": "lyraflockWorkbenchRelease/v1", "commit": "a" * 40, "tag": "v" + APPLICATION_VERSION,
        "release_version": APPLICATION_VERSION, "platform": "linux/amd64",
        "files": {"compose.yaml": hashlib.sha256(b"services: {}").hexdigest()},
    }).encode())
    config = OciWorkbenchConfiguration(
        schema_version=1, storage_instance_id="lf-example", database_id="db_example",
        storage_generation="generation_example", public_origin="https://127.0.0.1:8443", knowledge_network=None,
    )
    plan = cluster.role_plan(config, "172.19.0.2", None)
    intent = cluster.ClusterIntent(
        instance_id=config.storage_instance_id, database_id=config.database_id,
        storage_generation=config.storage_generation, system_id="23456", reference="a" * 64,
        initial_address="172.19.0.2", passwords={name: p.password for name, p in plan.profiles.items()},
    )
    control, runtime, access = roots["control"], roots["runtime"], roots["db-access"]
    (runtime / "secrets").mkdir()
    monkeypatch.setattr(cluster, "SECRETS", runtime / "secrets")
    monkeypatch.setattr(cluster, "read_secret", lambda path, **kwargs: path.read_bytes())
    monkeypatch.setattr(cluster, "publish", lambda path, data, **kwargs: write_private(path, data))
    cluster.runtime_profiles(plan, intent, initializing=True)
    (runtime / "secrets/model.json").write_bytes(b"private-model-secret")
    (runtime / "workbench.json").write_bytes(config.model_dump_json().encode())
    (control / "instance.json").write_bytes(b"a" * 40 + b"\n" + config.model_dump_json().encode())
    (control / "roles.json").write_bytes(intent.model_dump_json().encode())
    for name in ("cluster", "database"):
        (control / (name + ".json")).write_bytes(intent.proof(name))
    for location, db in ((access / "server", True), (runtime / "site", False)):
        key, cert = service_certificate(database=db)
        location.with_suffix(".key").write_bytes(key)
        location.with_suffix(".crt").write_bytes(cert)
    (runtime / "db-ca.crt").write_bytes((access / "server.crt").read_bytes())
    (access / "guard.sh").write_bytes(b"guard")
    (access / "pg_hba.conf").write_bytes(b"local all all peer\nhostssl all all samenet scram-sha-256\n")
    site = x509.load_pem_x509_certificate((runtime / "site.crt").read_bytes())
    receipt = InstallationReceipt(
        commit="a" * 40, port=8443, instance_id=intent.instance_id, database_id=intent.database_id,
        storage_generation=intent.storage_generation, system_identifier=intent.system_id,
        certificate_sha256=site.fingerprint(hashes.SHA256()).hex(),
    )
    for root in (runtime, control):
        (root / "installed.json").write_bytes(receipt.model_dump_json().encode())
    (access / "installed").write_bytes(b"23456")
    (roots["locks"] / "cluster").write_bytes(b"23456\n")
    (roots["pgdata"] / "18/docker").mkdir(parents=True)
    (roots["pgdata"] / "18/docker/PG_VERSION").write_bytes(b"18\n")
    (roots["pgdata"] / "capacity").mkdir()
    for marker in ("locks/instance", "db-access/instance", "state/.lyfk-instance", "pgdata/capacity/instance"):
        (tmp_path / marker).write_bytes(intent.instance_id.encode())
    key = b"z" * 32
    (control / "storage_backup_key").write_bytes(key)
    (runtime / "secrets/storage_backup_key").write_bytes(key)
    now = datetime.now(UTC)
    deleted = TombstoneLedgerData(now, now, (), database_id=intent.database_id,
                                  storage_generation=intent.storage_generation)
    write_tombstone_ledger(instance_tombstone_ledger_path(roots["state"]), key, deleted, replace_existing=False)
    revoked = RevocationFacts(intent.database_id, intent.storage_generation, 0, ())
    write_revocation_facts(control / "governance/revocations.aesgcm", key, revoked, initialize=True)
    repository = MagicMock()
    repository.return_value.read.return_value = SimpleNamespace(
        phase=StoragePhase.ACTIVE, revision=4, active=SimpleNamespace(
            instance_ref=intent.instance_id, database_id=intent.database_id,
            generation_ref=intent.storage_generation, deployment_kind="workbench",
        ),
    )
    monkeypatch.setattr(recovery, "StorageStateRepository", repository)
    return roots


def test_encrypted_roundtrip_and_final_preflight(
    volumes: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跨过物理复制边界前逐卷比较，校验单不泄露模型、账户或实例私密内容。"""
    digest = recovery._backup(tmp_path)
    assert (tmp_path / "keys/snapshot.key").stat().st_size == 32
    assert {path.name for path in (tmp_path / "backup").iterdir()} == {"manifest.json", "snapshot.enc"}
    for item in (tmp_path / "backup").iterdir():
        assert b"private-model-secret" not in item.read_bytes()
    with pytest.raises(ValueError, match="snapshot_exists"):
        recovery._backup(tmp_path)
    target = tmp_path / "verification"
    target.mkdir()
    restore = MagicMock(return_value=nullcontext())
    monkeypatch.setattr(recovery, "restore_volumes", restore)
    assert recovery._restore(target) == digest
    restore.assert_called_once_with(target / "data")
    for name, root in volumes.items():
        assert tree_manifest(root) == tree_manifest(target / "data" / name)


@pytest.mark.parametrize("change", ["key", "ciphertext", "compose.yaml", "IMAGES", "SOURCE", "release-manifest.json"])
def test_invalid_artifacts_rejected_before_target_write(
    change: str, volumes: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """密钥、归档和任一发行原件发生变化时，不得向目标卷写入文件。"""
    recovery._backup(tmp_path)
    if change == "key":
        (tmp_path / "keys/snapshot.key").write_bytes(b"x" * 32)
    elif change == "ciphertext":
        (tmp_path / "backup/snapshot.enc").write_bytes(b"corrupt")
    else:
        (tmp_path / "release" / change).write_bytes(b"changed")
    restore = MagicMock()
    monkeypatch.setattr(recovery, "restore_volumes", restore)
    target = tmp_path / "verification"
    target.mkdir()
    with pytest.raises((ValueError, PostgresBackupError)):
        recovery._restore(target)
    restore.assert_not_called()


def test_stale_snapshot_rejected_for_each_original_volume(volumes: dict[str, Path]) -> None:
    """删除、撤权、数据库再启动和仅修改待验证模型均使原备份失去恢复资格。"""
    hashes_by_volume = {name: recovery._digest(tree_manifest(root)) for name, root in volumes.items()}
    recovery._require_current(volumes, hashes_by_volume)
    for path in (instance_tombstone_ledger_path(volumes["state"]),
                 volumes["control"] / "governance/revocations.aesgcm", volumes["pgdata"] / "18/docker/PG_VERSION",
                 volumes["runtime"] / "secrets/model.json", volumes["locks"] / "cluster",
                 volumes["db-access"] / "server.crt"):
        original = path.read_bytes()
        path.write_bytes(original + b"drift")
        with pytest.raises(ValueError, match="source_changed"):
            recovery._require_current(volumes, hashes_by_volume)
        path.write_bytes(original)


def test_wrong_identity_or_pending_maintenance_rejected(
    volumes: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不同构建和不同卷组不得混用，中断的端口或证书维护必须先完成。"""
    recovery._installation(volumes)
    with monkeypatch.context() as other:
        other.setenv("LYRAFLOCK_AI_BUILD_COMMIT", "f" * 40)
        with pytest.raises(ValueError, match="installation_binding_invalid"):
            recovery._installation(volumes)
    (volumes["locks"] / "maintenance.pending").touch()
    with pytest.raises(ValueError, match="postgres_invalid"):
        recovery._installation(volumes)
    (volumes["state"] / ".lyfk-instance").write_bytes(b"other-instance")
    with pytest.raises(ValueError, match="volume_mismatch"):
        recovery._installation(volumes)


def test_controldata_requires_clean_checkpoint_and_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """只认明确的正常关库状态和同一物理集群，损坏告警、残留 pid 都须拒绝。"""
    result = SimpleNamespace(returncode=0, stderr="", stdout="")
    run = MagicMock(return_value=result)
    monkeypatch.setattr("subprocess.run", run)
    result.stdout = "Database system identifier: 23456\nDatabase cluster state: shut down\n"
    pg_offline.require_stopped_postgres(tmp_path, "23456")
    with pytest.raises(ValueError):
        pg_offline.require_stopped_postgres(tmp_path, "12345")
    result.stderr = "invalid CRC"
    with pytest.raises(ValueError):
        pg_offline.require_stopped_postgres(tmp_path, "23456")
    result.stderr = ""
    result.stdout = result.stdout.replace("shut down", "in production")
    with pytest.raises(ValueError):
        pg_offline.require_stopped_postgres(tmp_path, "23456")
    (tmp_path / "postmaster.pid").touch()
    with pytest.raises(ValueError):
        pg_offline.require_stopped_postgres(tmp_path, "23456")
    assert run.call_count == 4


def test_only_empty_volumes_and_fixed_key_owners(tmp_path: Path) -> None:
    """禁止覆盖既有文件，私钥和锁文件权限由安装策略固定。"""
    roots = {"control": tmp_path}
    volume_snapshot.require_empty(roots)
    (tmp_path / ".residue").touch()
    with pytest.raises(ValueError, match="target_not_empty"):
        volume_snapshot.require_empty(roots)
    policy = volume_snapshot._permissions
    assert policy("db-access", "server.key", directory=False) == (999, 999, 0o600)
    assert policy("runtime", "secrets/model.json", directory=False) == (10001, 10001, 0o600)
    assert policy("state", ".lyfk-instance", directory=False) == (0, 0, 0o444)
    assert policy("locks", "application.lock", directory=False) == (0, 10001, 0o640)
    assert policy("control", "roles.json", directory=False) == (0, 0, 0o600)
    with pytest.raises(ValueError, match="unexpected_file"):
        policy("db-access", "owner", directory=False)


def test_pgdata_preflight_matches_restore_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """动态 PG 数据可正常备份，恢复路径策略无法接受的卷顶层与容量目录内容必须提前拒绝。"""
    wal = tmp_path / "18/docker/pg_wal"
    wal.mkdir(parents=True)
    (wal / "000000010000000000000001").touch()
    (tmp_path / "capacity").mkdir()
    (tmp_path / "capacity/instance").touch()
    policy = volume_snapshot._permissions

    def local_mode(volume: str, name: str, *, directory: bool) -> tuple[int, int, int]:
        """使用真实的路径策略，仅将容器数字属主和模式映射到当前测试文件系统。"""
        policy(volume, name, directory=directory)
        info = (tmp_path / name).lstat()
        return info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)

    monkeypatch.setattr(volume_snapshot, "_permissions", local_mode)
    volume_snapshot.check_permissions({"pgdata": tmp_path})
    for extra in (tmp_path / "unexpected", tmp_path / "capacity/unexpected"):
        extra.touch()
        with pytest.raises(ValueError, match="snapshot_unexpected_file"):
            volume_snapshot.check_permissions({"pgdata": tmp_path})
        extra.unlink()


def test_compose_only_fallback_and_release_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """允许只带 Compose 的同构建试用，但附带的发行清单或离线来源必须与当前构建一致。"""
    monkeypatch.setattr(recovery, "_RELEASE", tmp_path)
    monkeypatch.setenv("LYRAFLOCK_AI_BUILD_COMMIT", "a" * 40)
    (tmp_path / "compose.yaml").write_bytes(b"services: {}")
    assert recovery._release() == {"compose.yaml": b"services: {}"}
    (tmp_path / "SOURCE").write_bytes(b"snapshot " + b"a" * 40)
    with pytest.raises(ValueError, match="release_incomplete"):
        recovery._release()
    (tmp_path / "IMAGES").write_bytes(b"images")
    (tmp_path / "release-manifest.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="release_mismatch"):
        recovery._release()


def test_mounts_require_separate_source_and_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """源卷必须只读且不可借另一挂载路径指回源卷的子目录。"""
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    source_row = b"35 27 8:1 /volumes/old " + os.fsencode(source) + b" ro"
    target_row = b"36 27 8:1 /volumes/new " + os.fsencode(target) + b" rw"
    mounts = MagicMock(return_value=source_row + b"\n" + target_row)
    monkeypatch.setattr(Path, "read_bytes", mounts)
    require_mounts([target], readonly=[source])
    mounts.return_value = source_row.replace(b" ro", b" rw") + b"\n" + target_row
    with pytest.raises(ValueError, match="mount_invalid"):
        require_mounts([target], readonly=[source])
    mounts.return_value = source_row + b"\n" + target_row.replace(b"/volumes/new", b"/volumes/old/nested")
    with pytest.raises(ValueError, match="mount_overlap"):
        require_mounts([target], readonly=[source])
