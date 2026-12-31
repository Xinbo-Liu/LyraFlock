"""单机安装与维护共用的卷布局、实例绑定、文件发布和互斥锁。"""

import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from agent_contracts.deployment.runtime_layout import RUNTIME_UID, WORKBENCH_OCI_CONFIG_PATH
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.filesystem.atomic_publish import publish_file_no_replace
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from host_filesystem.durability import fsync_directory
from host_filesystem.file_identity import read_exact_regular_file_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from lyraflock_server.standalone_config import (
    InstallationReceipt,
    build_commit,
    installation_port,
    validate_installation,
)
from scripts.operations.workbench.files import private_file

WEB_UID = RUNTIME_UID
PG_UID = 999
CONTROL = Path("/control")
RUNTIME = Path(WORKBENCH_OCI_CONFIG_PATH).parent
SECRETS = RUNTIME / "secrets"
LOCKS = Path("/run/lyfk-locks")
STATE = OciWorkbenchConfiguration.data_root
PGDATA = Path("/var/lib/postgresql")
DB_ACCESS = Path("/db-access")
VOLUMES = {
    "pgdata": PGDATA, "control": CONTROL, "state": STATE,
    "locks": LOCKS, "runtime": RUNTIME, "db-access": DB_ACCESS,
}
APPLICATION_LOCK = LOCKS / "application.lock"
GUARD = Path("/app/guard.sh")
PG_HBA = b"local all all peer\nhostssl all all samenet scram-sha-256\n"


def read_secret(path: Path, *, owner: int = 0) -> bytes:
    """从已核验的控制目录或运行目录读取指定身份独占的普通文件。"""
    return read_exact_regular_file_v1(path, owner_uid=owner, owner_gid=owner, mode=0o600, maximum_bytes=65536)


def publish(
    path: Path, data: bytes, *, owner: int = 0, mode: int = 0o600, replace: bool = False,
) -> None:
    """预先固定权限并持久化。默认只许新建，持锁的维护操作才能显式替换。"""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(12)}.partial")
    try:
        private_file(temporary, data, owner=owner, mode=mode)
        if replace:
            os.replace(temporary, path)
            fsync_directory(path.parent)
        else:
            publish_file_no_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def instance_record(config: OciWorkbenchConfiguration, commit: str) -> bytes:
    """将完整提交与本实例的配置绑定，作为首装和停机变更的控制记录。"""
    return commit.encode("ascii") + b"\n" + config.model_dump_json().encode()


def instance_markers(roots: dict[str, Path], *, postgres: bool) -> tuple[Path, ...]:
    """安装工具共享三个标记，挂载数据库卷时还须核对第四个标记。"""
    paths = (roots["state"] / ".lyfk-instance", roots["db-access"] / "instance", roots["locks"] / "instance")
    return (*paths, roots["pgdata"] / "capacity/instance") if postgres else paths


def load_config() -> OciWorkbenchConfiguration:
    """核验安装工具可见的卷及镜像身份。仅 prepare 和停机任务额外挂载数据库卷。"""
    if (LOCKS / "maintenance.pending").exists():
        raise ValueError("standalone_maintenance_pending")
    config = OciWorkbenchConfiguration.load()
    if (config.public_origin != f"https://127.0.0.1:{installation_port()}"
            or read_secret(CONTROL / "instance.json") != instance_record(config, build_commit())):
        raise ValueError("standalone_release_or_port_changed")
    for path in instance_markers(VOLUMES, postgres=False):
        if path.is_symlink() or path.read_bytes() != config.storage_instance_id.encode():
            raise ValueError("standalone_volume_set_mismatch")
    if (DB_ACCESS / "guard.sh").read_bytes() != GUARD.read_bytes():
        raise ValueError("standalone_guard_changed")
    return config


def installed_receipt(
    config: OciWorkbenchConfiguration, port: int, *, allow_expired: bool = False,
) -> InstallationReceipt:
    """管理命令在同一把应用锁内比对控制、运行及数据库的安装凭据。"""
    raw = read_trusted_root_regular_v1(RUNTIME / "installed.json", mode=0o444, maximum_bytes=4096)
    receipt = validate_installation(
        config, receipt=raw, commit=build_commit(), port=port, allow_expired=allow_expired,
        certificate=read_trusted_root_regular_v1(RUNTIME / "site.crt", mode=0o444, maximum_bytes=16384),
    )
    marker = read_exact_regular_file_v1(
        STATE / ".lyfk-instance", owner_uid=0, owner_gid=0, mode=0o444, maximum_bytes=64,
    )
    if (raw != read_secret(CONTROL / "installed.json") or marker != receipt.instance_id.encode()
            or receipt.system_identifier != (DB_ACCESS / "installed").read_text()
            or receipt.system_identifier != (LOCKS / "cluster").read_text().strip()):
        raise ValueError("standalone_installation_mismatch")
    return receipt


@contextmanager
def exclusive(path: Path, *, directory: bool) -> Iterator[None]:
    """沿用 prepare 的目录锁或数据库 guard 持有的文件锁，拒绝等待运行中的实例。"""
    import fcntl

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_DIRECTORY if directory else 0)
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 0
                              or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (0, 0, 0o600)):
            raise ValueError("standalone_database_lock_invalid")
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(info, path.lstat()):
            raise ValueError("standalone_recovery_lock_changed")
        yield
        if not os.path.samestat(info, path.lstat()):
            raise ValueError("standalone_recovery_lock_changed")
    finally:
        os.close(descriptor)


@contextmanager
def stopped(locks: Path) -> Iterator[None]:
    """应用和数据库的进程锁必须同时独占，支持只读挂载的原卷。"""
    with hold_bound_operation_lock(
        locks / "application.lock", mode=OperationLockMode.EXCLUSIVE_MAINTENANCE, expected_effective_uid=0,
    ), exclusive(locks / "database.lock", directory=False):
        yield
