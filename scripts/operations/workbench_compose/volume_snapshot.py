"""单机维护作业的权限校验和空卷写入。归档不能指定恢复时的属主或权限。"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.infrastructure.storage.postgres_backup.archive import exclusive_file, open_regular_file, tree_manifest
from host_filesystem.durability import fsync_directory
from scripts.operations.workbench.files import private_file
from scripts.operations.workbench_compose.volumes import (
    GUARD,
    PG_UID,
    VOLUMES,
    WEB_UID,
    exclusive,
    publish,
    stopped,
)


def require_empty(volumes: dict[str, Path]) -> None:
    """目标卷必须全部为空，不对中断现场做隐式清空或合并。"""
    if any(any(path.iterdir()) for path in volumes.values()):
        raise ValueError("standalone_recovery_target_not_empty")


@contextmanager
def empty_target() -> Iterator[None]:
    """先串行化空卷检查，全部来源和归档检查完成前不创建任何锁文件。"""
    with exclusive(VOLUMES["locks"], directory=True):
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
        return PG_UID, PG_UID, private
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
        if volume == "state":
            items = [root, root / ".lyfk-instance"]
        elif volume == "pgdata":
            # 与恢复共用路径规则。PG 维护 18/ 下的动态文件，capacity 仅投影实例标记。
            capacity = root / "capacity"
            if (not stat.S_ISDIR(capacity.lstat().st_mode)
                    or not stat.S_ISREG((capacity / "instance").lstat().st_mode)):
                raise ValueError("standalone_snapshot_permissions_invalid")
            items = [root, *root.iterdir(), *capacity.iterdir()]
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
