"""发布无秘密内容的稳定资源锁文件；部署提供目录，更新只验证并复用原 inode。"""

import json
import os
import stat
from pathlib import Path

from host_filesystem.durability import fsync_directory
from runtime_control.capacity import (
    CapacitySelector,
    ResourceCapacityUnavailable,
    capacity_member_path,
    capacity_selector_path,
    read_capacity_selector,
    resource_capacity_files,
    resource_lock_path,
)


def _publish_member(path: Path, body: bytes) -> None:
    """只创建缺失的固定成员，已存在文件必须保留 inode、属主、权限和原内容。"""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        _require_existing_member(path, body)
        return
    # 部分写入保持失败状态，不能删除或替换另一部署可能已开始读取的同一叶子。
    with os.fdopen(fd, "wb") as output:
        output.write(body)
        output.flush()
        os.fchmod(output.fileno(), 0o444)
        os.fsync(output.fileno())
    fsync_directory(path.parent)


def _require_existing_member(path: Path, body: bytes) -> None:
    """已有清单的槽位缺失即拒绝，不能重建仍可能被旧调用持有的 inode。"""
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info, current = os.fstat(fd), path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o444
                or info.st_nlink != 1 or (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino)
                or os.pread(fd, len(body) + 1, 0) != body):
            raise ResourceCapacityUnavailable("resource_capacity_existing_binding_invalid")
    finally:
        os.close(fd)


def require_capacity_directory(directory: Path) -> None:
    for parent in (directory, *directory.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ResourceCapacityUnavailable("resource_capacity_directory_identity_invalid")
    if directory.resolve() != directory:
        raise ResourceCapacityUnavailable("resource_capacity_directory_redirected")


def prepare_capacity(directory: Path, resource: str, slots: int) -> tuple[Path, CapacitySelector]:
    """预置未启用的槽位组。已登记清单必须完整，禁止在线重建仍可能持锁的文件。"""
    require_capacity_directory(directory)
    gate = resource_lock_path(directory, resource)
    manifest = capacity_member_path(gate, slots)
    members = resource_capacity_files(manifest, resource, slots)
    if os.path.lexists(gate) or os.path.lexists(capacity_selector_path(gate)):
        verify_capacity(directory, resource, read_capacity_selector(gate)["slots"])
    if os.path.lexists(manifest):
        for member, raw in members:
            _require_existing_member(member, raw)
    else:
        for member, raw in (*members[1:], members[0]):
            _publish_member(member, raw)
    return gate, {"slots": slots}


def enable_capacity(directory: Path, resource: str, slots: int) -> None:
    """首次启用时最后发布门锁。重复调用只允许核验已启用的同一配置。"""
    if os.name != "posix" or os.geteuid() != 0:
        raise ResourceCapacityUnavailable("resource_capacity_publisher_identity_invalid")
    require_capacity_directory(directory)
    gate = resource_lock_path(directory, resource)
    if not os.path.lexists(gate) and not os.path.lexists(capacity_selector_path(gate)):
        _, selector = prepare_capacity(directory, resource, slots)
        raw = json.dumps(selector, separators=(",", ":")).encode("ascii") + b"\n"
        _publish_member(capacity_selector_path(gate), raw)
        _publish_member(gate, (resource + "\n").encode("ascii"))
    verify_capacity(directory, resource, slots)


def verify_capacity(directory: Path, resource: str, slots: int | None) -> None:
    """只读核验门锁、启用的容量值和每个槽位文件。"""
    require_capacity_directory(directory)
    gate = resource_lock_path(directory, resource)
    _require_existing_member(gate, (resource + "\n").encode("ascii"))
    active = read_capacity_selector(gate)["slots"]
    if slots is not None and active != slots:
        raise ResourceCapacityUnavailable("resource_capacity_selected_count_mismatch")
    manifest = capacity_member_path(gate, active)
    for member, raw in resource_capacity_files(manifest, resource, active):
        _require_existing_member(member, raw)
