"""单机维护作业的卷边界、停机互斥和空卷写入。归档不能指定恢复时的属主或权限。"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.infrastructure.storage.postgres_backup.archive import exclusive_file, open_regular_file, tree_manifest
from host_filesystem.durability import fsync_directory
from scripts.operations.workbench.instance import private_file
from scripts.operations.workbench_compose.cluster import CONTROL, SECRETS, WEB_UID, publish

VOLUMES = {
    "pgdata": Path("/var/lib/postgresql"), "control": CONTROL,
    "state": Path("/app/.local_state"), "locks": Path("/run/lyfk-locks"),
    "runtime": SECRETS.parent, "db-access": Path("/db-access"),
}
SOURCE = {name: Path("/source") / name for name in VOLUMES}
GUARD = Path("/app/guard.sh")


def require_mounts(paths: list[Path], *, readonly: list[Path]) -> None:
    """拒绝漏挂、嵌套和重复使用的卷；恢复的原实例只接受只读挂载。"""
    mounts = [line.split() for line in Path("/proc/self/mountinfo").read_bytes().splitlines()]
    identities: set[tuple[int, int]] = set()
    roots: list[tuple[bytes, bytes]] = []
    for path in [*paths, *readonly]:
        raw = os.fsencode(path)
        matches = [row for row in mounts if row[4] == raw or row[4].startswith(raw + b"/")]
        info = path.lstat()
        if (len(matches) != 1 or matches[0][4] != raw or not stat.S_ISDIR(info.st_mode)
                or (path in readonly and b"ro" not in matches[0][5].split(b","))
                or (info.st_dev, info.st_ino) in identities):
            raise ValueError("standalone_recovery_mount_invalid")
        device, root = matches[0][2], matches[0][3].rstrip(b"/") + b"/"
        if any(device == dev and (root.startswith(parent) or parent.startswith(root)) for dev, parent in roots):
            raise ValueError("standalone_recovery_mount_overlap")
        roots.append((device, root))
        identities.add((info.st_dev, info.st_ino))


@contextmanager
def _exclusive(path: Path, *, directory: bool) -> Iterator[None]:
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
    ), _exclusive(locks / "database.lock", directory=False):
        yield


def require_empty(volumes: dict[str, Path]) -> None:
    """目标卷必须全部为空，不对中断现场做隐式清空或合并。"""
    if any(any(path.iterdir()) for path in volumes.values()):
        raise ValueError("standalone_recovery_target_not_empty")


@contextmanager
def empty_target() -> Iterator[None]:
    """先串行化空卷检查，全部来源和归档检查完成前不创建任何锁文件。"""
    with _exclusive(VOLUMES["locks"], directory=True):
        require_empty(VOLUMES)
        yield


def _permissions(volume: str, name: str, *, directory: bool) -> tuple[int, int, int]:
    """按安装器的服务身份重建最小权限，私钥和凭据绝不落为公开文件。"""
    private = 0o700 if directory else 0o600
    if volume == "state" and name != ".lyfk-instance":
        return WEB_UID, WEB_UID, private
    if volume == "runtime" and (name in ("site.key", "secrets") or name.startswith("secrets/")):
        return WEB_UID, WEB_UID, private
    if (volume == "pgdata" and (name == "18" or name.startswith("18/"))) or (
        volume == "db-access" and name == "server.key"
    ):
        return 999, 999, private
    if volume == "control" or (volume == "locks" and name in ("database.lock", "initializing")):
        return 0, 0, private
    if volume == "locks" and name == "application.lock":
        return 0, WEB_UID, 0o640
    if volume == "db-access" and name == "guard.sh":
        return 0, 0, 0o555
    if not name or (volume, name) == ("pgdata", "capacity"):
        return 0, 0, 0o755
    if (volume, name) in {
        ("pgdata", "capacity/instance"), ("state", ".lyfk-instance"),
        ("locks", "instance"), ("locks", "cluster"), ("db-access", "installed"), ("db-access", "instance"),
        ("db-access", "pg_hba.conf"), ("db-access", "server.crt"), ("runtime", "workbench.json"),
        ("runtime", "db-ca.crt"), ("runtime", "site.crt"), ("runtime", "installed.json"),
    }:
        return 0, 0, 0o444
    raise ValueError("standalone_snapshot_unexpected_file")


def check_permissions(volumes: dict[str, Path]) -> None:
    """检查服务根、密钥、控制证据及共享配置的属主和权限，拒绝从权限漂移的卷导出。"""
    for volume, root in volumes.items():
        if volume in ("state", "pgdata"):
            items = [root, root / (".lyfk-instance" if volume == "state" else "capacity/instance")]
        else:
            items = [root, *root.rglob("*")]
        for item in items:
            info = item.lstat()
            expected = _permissions(volume, "" if root == item else item.relative_to(root).as_posix(),
                                    directory=stat.S_ISDIR(info.st_mode))
            if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != expected:
                raise ValueError("standalone_snapshot_permissions_invalid")


def _set_directory(path: Path, volume: str, name: str) -> None:
    uid, gid, mode = _permissions(volume, name, directory=True)
    os.chown(path, uid, gid, follow_symlinks=False)
    path.chmod(mode)


def _populate(volume: str, source: Path, target: Path) -> None:
    """排他写入新文件，逐层同步目录。数据库入口留到全部写入并回读通过后再发布。"""
    folders = [target]
    _set_directory(target, volume, "")
    rows = tree_manifest(source)
    for row in rows:
        name = str(row["path"])
        if ((volume == "locks" and name in ("database.lock", "application.lock"))
                or (volume == "db-access" and name == "guard.sh")):
            continue
        destination = target / name
        if row["kind"] == "directory":
            destination.mkdir(mode=0o700)
            _set_directory(destination, volume, name)
            folders.append(destination)
            continue
        uid, gid, mode = _permissions(volume, name, directory=False)
        with open_regular_file(source / name) as incoming, exclusive_file(destination) as outgoing:
            shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
            outgoing.flush()
            os.fchown(outgoing.fileno(), uid, gid)
            os.fchmod(outgoing.fileno(), mode)
            os.fsync(outgoing.fileno())
    for folder in reversed(folders):
        fsync_directory(folder)
    expected = [row for row in rows if volume != "db-access" or row["path"] != "guard.sh"]
    if tree_manifest(target) != expected:
        raise ValueError("standalone_recovery_copy_mismatch")


@contextmanager
def restore_volumes(snapshot: Path) -> Iterator[None]:
    """重建独立锁并持有到调用方复核通过。失败时保留目标现场，缺少入口的数据库无法启动。"""
    require_empty(VOLUMES)
    locks = VOLUMES["locks"]
    _set_directory(locks, "locks", "")
    private_file(locks / "application.lock", b"", mode=0o640)
    os.chown(locks / "application.lock", 0, WEB_UID)
    private_file(locks / "database.lock", b"")
    with stopped(locks):
        for name, target in VOLUMES.items():
            _populate(name, snapshot / name, target)
        check_permissions(VOLUMES)
        yield
        publish(VOLUMES["db-access"] / "guard.sh", GUARD.read_bytes(), mode=0o555)
