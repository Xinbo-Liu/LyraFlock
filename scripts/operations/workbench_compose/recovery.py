"""断网停机备份与同构建空卷恢复。原卷必须仍能证明当前数据和两本治理账本没有推进。"""

from __future__ import annotations

import hashlib
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from agent_contracts.deployment.postgres_roles import application_runtime_domains
from agent_contracts.deployment.storage.generation import StoragePhase
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.observability.failure_location import write_failure_location_v1
from agent_contracts.release_identity import APPLICATION_RELEASE_IDENTITY_DIGEST, APPLICATION_VERSION
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.infrastructure.postgres import parse_postgres_profile
from app.infrastructure.storage.postgres_backup.archive import (
    MAXIMUM_GCM_PLAINTEXT_BYTES,
    canonical,
    copy_tree,
    create_archive,
    decrypt_archive,
    digest_file,
    encrypt_archive,
    extract_archive,
    open_regular_file,
    private_directory,
    read_archive_manifest,
    tree_manifest,
    write_private,
)
from app.infrastructure.storage.recovery.revocation_ledger import read_revocation_facts
from app.infrastructure.storage.recovery.tombstone_ledger import (
    deletion_ledger_digest,
    instance_tombstone_ledger_path,
    read_tombstone_ledger,
)
from lyraflock_server.standalone_config import InstallationReceipt, inspect_installation
from scripts.operations.storage_generation.persistence import StorageStateRepository
from scripts.operations.workbench.pg_offline import require_stopped_postgres
from scripts.operations.workbench_compose.cluster import ClusterIntent, publish, read_secret, role_plan
from scripts.operations.workbench_compose.volume_snapshot import (
    GUARD,
    SOURCE,
    VOLUMES,
    check_permissions,
    empty_target,
    require_mounts,
    restore_volumes,
    stopped,
)

_BACKUP = Path("/backup")
_KEYS = Path("/keys")
_RELEASE = Path("/release")
_RELEASE_FILES = ("compose.yaml", "release-manifest.json", "IMAGES", "SOURCE")
_FORMAT = "lyraflock-standalone-stopped-v1"
_LIMIT = MAXIMUM_GCM_PLAINTEXT_BYTES


def _read(path: Path, maximum: int = 65536) -> bytes:
    """有界读取单链接普通文件，凭据和发行元数据不允许为空。"""
    with open_regular_file(path) as stream:
        content = stream.read(maximum + 1)
        if not 0 < len(content) <= maximum:
            raise ValueError("standalone_snapshot_size_invalid")
        return content


def _release() -> dict[str, bytes]:
    """只取发行目录中部署所需的原件，避免打包同目录中的其他宿主文件。"""
    files = {name: _read(_RELEASE / name, 4 * 1024**2) for name in _RELEASE_FILES
             if name == "compose.yaml" or (_RELEASE / name).exists()}
    if ("IMAGES" in files) != ("SOURCE" in files):
        raise ValueError("standalone_snapshot_release_incomplete")
    commit = os.environ["LYRAFLOCK_AI_BUILD_COMMIT"]
    if "SOURCE" in files and files["SOURCE"].splitlines()[0] != b"snapshot " + commit.encode("ascii"):
        raise ValueError("standalone_snapshot_release_mismatch")
    if "release-manifest.json" in files:
        manifest = loads_strict_json(files["release-manifest.json"].decode("utf-8"))
        if (not isinstance(manifest, dict) or manifest.get("schema") != "lyraflockWorkbenchRelease/v1"
                or manifest.get("commit") != commit or manifest.get("release_version") != APPLICATION_VERSION
                or manifest.get("tag") != "v" + APPLICATION_VERSION or manifest.get("platform") != "linux/amd64"
                or not isinstance(assets := manifest.get("files"), dict)
                or assets.get("compose.yaml") != hashlib.sha256(files["compose.yaml"]).hexdigest()):
            raise ValueError("standalone_snapshot_release_mismatch")
    return files


def _postgres(volumes: dict[str, Path], system_id: str) -> None:
    """物理身份和关库检查点须由随镜像交付的 PG18 工具独立复核。"""
    pg = volumes["pgdata"] / "18/docker"
    if (_read(pg / "PG_VERSION") != b"18\n" or _read(volumes["locks"] / "cluster") != (system_id + "\n").encode()
            or (volumes["locks"] / "maintenance.pending").exists()):
        raise ValueError("standalone_snapshot_postgres_invalid")
    require_stopped_postgres(pg, system_id)


def _governance(volumes: dict[str, Path], receipt: InstallationReceipt) -> dict[str, object]:
    """验证活动代次、删除账本与独立撤权事实，不能把丢失账本解释为空。"""
    control = volumes["control"]
    state = StorageStateRepository(control / "generation").read()
    active = state.active
    if (state.phase is not StoragePhase.ACTIVE or active is None or active.deployment_kind != "workbench"
            or (active.instance_ref, active.database_id, active.generation_ref)
            != (receipt.instance_id, receipt.database_id, receipt.storage_generation)):
        raise ValueError("standalone_snapshot_generation_mismatch")
    key = read_secret(control / "storage_backup_key")
    if len(key) != 32 or not secrets.compare_digest(key, _read(volumes["runtime"] / "secrets/storage_backup_key")):
        raise ValueError("standalone_snapshot_ledger_key_mismatch")
    deleted = read_tombstone_ledger(
        instance_tombstone_ledger_path(volumes["state"]), key,
        database_id=receipt.database_id, storage_generation=receipt.storage_generation,
    )
    revoked = read_revocation_facts(
        control / "governance/revocations.aesgcm", key,
        database_id=receipt.database_id, storage_generation=receipt.storage_generation,
    )
    return {"generation_revision": state.revision, "deletions": deletion_ledger_digest(deleted),
            "revocations": revoked.digest, "revocation_revision": revoked.revision}


def _installation(volumes: dict[str, Path]) -> InstallationReceipt:
    """逐项核验安装回执、原始角色计划、证书及六卷上的实例标识。不解析 DNS 或连接数据库。"""
    runtime, control, access = volumes["runtime"], volumes["control"], volumes["db-access"]
    config = OciWorkbenchConfiguration.model_validate_json(_read(runtime / "workbench.json"))
    raw = read_secret(control / "installed.json")
    receipt = inspect_installation(
        config, receipt=raw, certificate=_read(runtime / "site.crt"),
        commit=os.environ["LYRAFLOCK_AI_BUILD_COMMIT"], port=int(os.environ["LYFK_PORT"]),
    )
    intent = ClusterIntent.model_validate(loads_strict_json(read_secret(control / "roles.json").decode()))
    plan = role_plan(config, intent.initial_address, intent)
    for domain in application_runtime_domains("workbench"):
        if parse_postgres_profile(_read(runtime / "secrets" / (domain + "_postgres"))) != plan.profiles[domain]:
            raise ValueError("standalone_snapshot_profile_mismatch")
    for pair in (runtime / "site", access / "server"):
        private = load_pem_private_key(_read(pair.with_suffix(".key")), password=None)
        certificate = x509.load_pem_x509_certificate(_read(pair.with_suffix(".crt")))
        if private.public_key() != certificate.public_key():
            raise ValueError("standalone_snapshot_private_key_mismatch")
    instance = receipt.commit.encode() + b"\n" + config.model_dump_json().encode()
    if (intent.system_id != receipt.system_identifier or _read(runtime / "installed.json") != raw
            or read_secret(control / "instance.json") != instance
            or read_secret(control / "cluster.json") != intent.proof("cluster")
            or read_secret(control / "database.json") != intent.proof("database")
            or _read(access / "installed") != receipt.system_identifier.encode() or (access / "owner").exists()
            or _read(access / "guard.sh") != _read(GUARD)
            or _read(runtime / "db-ca.crt") != _read(access / "server.crt")
            or _read(access / "pg_hba.conf") != b"local all all peer\nhostssl all all samenet scram-sha-256\n"):
        raise ValueError("standalone_snapshot_installation_mismatch")
    for path in (access / "instance", volumes["locks"] / "instance", volumes["pgdata"] / "capacity/instance",
                 volumes["state"] / ".lyfk-instance"):
        if _read(path) != receipt.instance_id.encode():
            raise ValueError("standalone_snapshot_volume_mismatch")
    _postgres(volumes, receipt.system_identifier)
    return receipt


def _digest(rows: list[dict[str, object]]) -> str:
    return hashlib.sha256(canonical(rows)).hexdigest()


def _manifest(volumes: dict[str, Path], hashes: dict[str, str]) -> bytes:
    """身份、构建、治理高水位和各卷内容摘要一起进入 GCM 认证范围。"""
    receipt = _installation(volumes)
    return canonical({
        "format": _FORMAT, "version": APPLICATION_VERSION, "release": APPLICATION_RELEASE_IDENTITY_DIGEST,
        "installation": receipt.model_dump(), "governance": _governance(volumes, receipt), "trees": hashes,
    })


def _checksum() -> tuple[bytes, str]:
    """明文校验单只含密文长度和摘要，实例元数据仅在加密包内。"""
    digest, size = digest_file(_BACKUP / "snapshot.enc")
    return canonical({"format": _FORMAT, "sha256": digest, "bytes": size}), digest


def _backup(work: Path) -> str:
    """在双锁内复制一致的六卷，单独保管随机密钥，最后发布校验单作为完成标志。"""
    if any(path.exists() for path in (_BACKUP / "snapshot.enc", _BACKUP / "manifest.json", _KEYS / "snapshot.key")):
        raise ValueError("standalone_snapshot_exists")
    data, plain = work / "data", work / "snapshot.tar"
    data.mkdir(mode=0o700)
    (data / "release").mkdir(mode=0o700)
    for name, content in _release().items():
        write_private(data / "release" / name, content)
    receipt = _installation(VOLUMES)
    check_permissions(VOLUMES)
    _governance(VOLUMES, receipt)
    hashes = {name: _digest(copy_tree(root, data / name)) for name, root in VOLUMES.items()}
    hashes["release"] = _digest(tree_manifest(data / "release"))
    write_private(data / "manifest.json", _manifest({name: data / name for name in VOLUMES}, hashes))
    create_archive(data, plain, _LIMIT)
    key = secrets.token_bytes(32)
    publish(_KEYS / "snapshot.key", key)
    encrypt_archive(plain, _BACKUP / "snapshot.enc", key, created_at_us=time.time_ns() // 1000)
    checksum, digest = _checksum()
    publish(_BACKUP / "manifest.json", checksum)
    return digest


def _unpack(work: Path) -> tuple[Path, str]:
    """只在私有临时目录解密，校验单、GCM 标签和归档清单都必须成立。"""
    data, plain = work / "data", work / "snapshot.tar"
    checksum, digest = _checksum()
    if read_secret(_BACKUP / "manifest.json") != checksum:
        raise ValueError("standalone_snapshot_checksum_mismatch")
    decrypt_archive(_BACKUP / "snapshot.enc", plain, read_secret(_KEYS / "snapshot.key"), _LIMIT,
                    expected_sha256=digest)
    manifest = read_archive_manifest(plain, 65536)
    extract_archive(plain, data, _LIMIT)
    if ({item.name for item in data.iterdir()} != {*VOLUMES, "manifest.json", "release"}
            or _read(data / "manifest.json") != manifest
            or {item.name: _read(item, 4 * 1024**2) for item in (data / "release").iterdir()} != _release()):
        raise ValueError("standalone_snapshot_release_mismatch")
    return data, digest


def _require_current(source: dict[str, Path], hashes: dict[str, str]) -> None:
    """比较仍在双锁下的原卷，包含 PG 检查点、应用数据和两本账本。拒绝任何后续写入。"""
    for name, root in source.items():
        if _digest(tree_manifest(root)) != hashes[name]:
            raise ValueError("standalone_snapshot_source_changed")


def _restore(work: Path) -> str:
    """同构建迁移到全空目标，源卷不写入，恢复后由操作者显式切换运行实例。"""
    data, digest = _unpack(work)
    snapshot = {name: data / name for name in VOLUMES}
    hashes = {name: _digest(tree_manifest(data / name)) for name in (*VOLUMES, "release")}
    if _read(data / "manifest.json") != _manifest(snapshot, hashes):
        raise ValueError("standalone_snapshot_manifest_mismatch")
    system_id = _read(snapshot["locks"] / "cluster").decode("ascii").strip()
    _postgres(SOURCE, system_id)
    _require_current(SOURCE, hashes)
    check_permissions(SOURCE)
    with restore_volumes(data):
        _postgres(VOLUMES, system_id)
    return digest


def main(argv: list[str]) -> int:
    """仅受理停机备份和空卷恢复，错误只提供脱敏定位，不输出密钥或归档内容。"""
    if argv not in (["backup"], ["restore"]) or os.geteuid() != 0:
        return 2
    try:
        restore = argv == ["restore"]
        require_mounts([*VOLUMES.values(), _BACKUP, _KEYS], readonly=list(SOURCE.values()) if restore else [])
        private_directory(_KEYS)
        with tempfile.TemporaryDirectory(dir=private_directory(_BACKUP), prefix=".snapshot-") as temporary:
            if restore:
                with stopped(SOURCE["locks"]), empty_target():
                    digest = _restore(Path(temporary))
            else:
                with stopped(VOLUMES["locks"]):
                    digest = _backup(Path(temporary))
        print(canonical({"state": "verified_stopped" if restore else "encrypted", "sha256": digest}).decode())
    except Exception as exc:
        write_failure_location_v1(exc)
        print("维护未完成。请检查停机状态、同版发行文件、原卷与空目标、密钥和备份目录，请保留现场。", file=sys.stderr)
        return 1
    return 0
