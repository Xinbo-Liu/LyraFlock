"""任务恢复文件的稳定读写、原子发布和退休机制；资源生命周期由引擎裁决。"""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from host_filesystem.file_identity import (
    is_host_absolute_path_v1,
    same_file_snapshot_v1,
)
from host_filesystem.file_identity import (
    link_unnamed_inode_at_v1 as _link_unnamed_inode_at_v1,
)
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherFailure,
)

_O_CLOEXEC_V1: Final[int] = int(getattr(os, "O_CLOEXEC", 0))

_O_TMPFILE_V1: Final[int] = int(getattr(os, "O_TMPFILE", 0))


@dataclass(slots=True)
class OwnedFileDescriptorV1:
    """以可共享、幂等 owner 对象承接跨阶段 FD，避免裸整数转移窗口。"""

    value: int | None

    def close(self) -> None:
        """先清空共享持有值，再幂等关闭实际描述符。"""

        descriptor = self.value
        if descriptor is None:
            return
        self.value = None
        _close_descriptor_v1(descriptor)

    def __del__(self) -> None:
        """异常打断显式交接时仍释放持锁 FD；正常路径由 owner 主动关闭。"""

        # 解释器退出期间模块全局可能已清空；内核仍会回收进程 FD。
        with suppress(BaseException):
            self.close()


class TwoFileOwnerRetirementFailureV1(OSError):
    """记录 owner 名称是否已退休，供调用层稳定区分尾债。"""

    def __init__(self, *, owner_retired: bool) -> None:
        super().__init__("two-file owner retirement failed")
        self.owner_retired = owner_retired


def _read_owned_file_v1(
    path: Path,
    *,
    owner_uid: int,
    owner_gid: int,
    mode: int,
    maximum_bytes: int,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> bytes:
    """非阻塞打开并稳定读取固定 producer 创建的单链接普通文件。"""

    if deployment_paths.approved_root is not None:
        with deployment_paths.open_host_parent(
            path,
            parent_owner_pairs=frozenset({(0, 0), (owner_uid, owner_gid)}),
        ) as (parent, leaf):
            return _read_owned_file_at_v1(
                leaf, parent=parent, owner_uid=owner_uid, owner_gid=owner_gid, mode=mode, maximum_bytes=maximum_bytes
            )

    descriptor = os.open(
        path, os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0)) | _O_CLOEXEC_V1 | int(getattr(os, "O_NONBLOCK", 0))
    )
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_uid != owner_uid
            or before.st_gid != owner_gid
            or stat.S_IMODE(before.st_mode) != mode
            or not 0 < before.st_size <= maximum_bytes
        ):
            raise OSError("owned file identity")
        payload = os.read(descriptor, before.st_size + 1)
        if len(payload) != before.st_size or not same_file_snapshot_v1(before, os.fstat(descriptor)):
            raise OSError("owned file changed")
        return payload
    finally:
        os.close(descriptor)


def _read_owned_file_at_v1(
    leaf: str,
    *,
    parent: int,
    owner_uid: int,
    owner_gid: int,
    mode: int,
    maximum_bytes: int,
    allow_empty: bool = False,
) -> bytes:
    """从稳定父 FD 有界读同一精确 owner 的普通叶，读后比较打开 inode 与父目录名字。"""

    descriptor = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent)
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or (before.st_uid, before.st_gid) != (owner_uid, owner_gid)
            or stat.S_IMODE(before.st_mode) != mode
            or not (0 if allow_empty else 1) <= before.st_size <= maximum_bytes
        ):
            raise OSError("owned file identity")
        payload = os.read(descriptor, before.st_size + 1)
        named = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        if (
            len(payload) != before.st_size
            or not same_file_snapshot_v1(before, os.fstat(descriptor))
            or not same_file_snapshot_v1(before, named)
        ):
            raise OSError("owned file changed")
        return payload
    finally:
        os.close(descriptor)


def _mkdir_exact_v1(
    path: Path,
    mode: int,
    *,
    allow_existing: bool = False,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """在稳定父 dirfd 下创建并验真目录；异常只回滚同一 inode。"""

    parent_guard = ExitStack()
    parent_descriptor: int | None = None
    child_descriptor: int | None = None
    created = False
    snapshot: os.stat_result | None = None
    try:
        if deployment_paths.approved_root is not None:
            bound_parent, _leaf = parent_guard.enter_context(deployment_paths.open_host_parent(path))
            parent_descriptor = os.dup(bound_parent)
        else:
            parent_descriptor = os.open(
                path.parent,
                os.O_RDONLY | os.O_DIRECTORY | _O_CLOEXEC_V1 | int(getattr(os, "O_NOFOLLOW", 0)),
            )
        try:
            os.mkdir(path.name, mode, dir_fd=parent_descriptor)
            created = True
        except FileExistsError:
            if not allow_existing:
                raise LocalLauncherFailure("broker_runtime_path_exists") from None
        try:
            child_descriptor = os.open(
                path.name,
                os.O_RDONLY | os.O_DIRECTORY | _O_CLOEXEC_V1 | int(getattr(os, "O_NOFOLLOW", 0)),
                dir_fd=parent_descriptor,
            )
            snapshot = os.fstat(child_descriptor)
        except OSError as error:
            if created:
                raise LocalLauncherFailure("broker_runtime_cleanup_failed") from error
            raise LocalLauncherFailure("broker_runtime_file_identity_invalid") from error
        if (
            not stat.S_ISDIR(snapshot.st_mode)
            or snapshot.st_uid != 0
            or snapshot.st_gid != 0
            or stat.S_IMODE(snapshot.st_mode) != mode
        ):
            raise LocalLauncherFailure("broker_runtime_file_identity_invalid")
        parent_guard.close()
    except BaseException as error:
        if parent_descriptor is not None and created and (
            snapshot is None or not _remove_created_directory_at_v1(parent_descriptor, path.name, snapshot)
        ):
            raise LocalLauncherFailure("broker_runtime_cleanup_failed") from error
        raise
    finally:
        _close_descriptor_v1(child_descriptor)
        _close_descriptor_v1(parent_descriptor)
        parent_guard.close()


def _require_root_directory_v1(path: Path, *, mode: int) -> None:
    """核对 root:root、非链接且精确权限的宿主目录。"""

    value = os.lstat(path)
    if not stat.S_ISDIR(value.st_mode) or value.st_uid != 0 or value.st_gid != 0 or stat.S_IMODE(value.st_mode) != mode:
        raise OSError("root directory identity")


def _verify_root_anchored_mount_source_v1(
    path: Path, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> None:
    """实例来源沿运行根句柄核验；未映射的系统资产仍核完整 root 父链，不扩大写入路径能力。"""

    path = deployment_paths.host_path(path)
    root = deployment_paths.run_root
    if root is not None and path.is_relative_to(root):
        with deployment_paths.open_host_parent(path) as (parent, leaf):
            selected = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            if not (stat.S_ISREG(selected.st_mode) or stat.S_ISDIR(selected.st_mode)):
                raise OSError("mount source identity")
        return

    if not is_host_absolute_path_v1(path):
        raise OSError("mount source path")
    selected = os.lstat(path)
    if not (stat.S_ISREG(selected.st_mode) or stat.S_ISDIR(selected.st_mode)):
        raise OSError("mount source identity")
    current = path.parent
    while True:
        ancestor = os.lstat(current)
        if (
            not stat.S_ISDIR(ancestor.st_mode)
            or ancestor.st_uid != 0
            or ancestor.st_gid != 0
            or ancestor.st_mode & 0o022
        ):
            raise OSError("mount source ancestor")
        if current == current.parent:
            break
        current = current.parent


def _publish_locked_direct_recovery_record_v1(
    path: Path, payload: bytes, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> OwnedFileDescriptorV1:
    """先锁定完整 inode，再以 no-replace 原子发布 direct owner 记录。"""

    owner = _publish_create_new_inode_v1(
        path,
        payload,
        0o400,
        hold_lock=True,
        deployment_paths=deployment_paths,
    )
    if owner is None:
        raise OSError("direct recovery lock")
    return owner


def _publish_create_new_v1(
    path: Path, payload: bytes, mode: int, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    parent_descriptor: int | None = None,
) -> None:
    """完整写入临时 inode 后，以 no-replace 原子发布普通恢复 sidecar。"""

    owner = _publish_create_new_inode_v1(
        path,
        payload,
        mode,
        hold_lock=False,
        deployment_paths=deployment_paths,
        parent_descriptor=parent_descriptor,
    )
    if owner is not None:
        owner.close()
        raise OSError("unexpected retained descriptor")


def _publish_create_new_inode_v1(
    path: Path,
    payload: bytes,
    mode: int,
    *,
    hold_lock: bool,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    parent_descriptor: int | None = None,
) -> OwnedFileDescriptorV1 | None:
    """锁住未命名 inode，完整写入后以 linkat no-replace 发布；借入父 FD 只复制、不关闭原句柄。"""

    if _O_TMPFILE_V1 == 0:
        raise OSError(errno.ENOSYS, "O_TMPFILE unavailable")
    parent_guard = ExitStack()
    borrowed_parent = parent_descriptor
    parent_descriptor = None
    descriptor: int | None = None
    retained: OwnedFileDescriptorV1 | None = None
    try:
        if borrowed_parent is not None:
            parent_descriptor = os.dup(borrowed_parent)
        elif deployment_paths.approved_root is not None:
            bound_parent, _leaf = parent_guard.enter_context(deployment_paths.open_host_parent(path))
            parent_descriptor = os.dup(bound_parent)
        else:
            parent_descriptor = os.open(
                path.parent,
                os.O_RDONLY | os.O_DIRECTORY | _O_CLOEXEC_V1 | int(getattr(os, "O_NOFOLLOW", 0)),
            )
        parent = os.fstat(parent_descriptor)
        if (
            not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != 0
            or parent.st_gid != 0
            or stat.S_IMODE(parent.st_mode) != 0o700
        ):
            raise OSError("atomic publish directory identity")
        # O_TMPFILE 与最终 linkat 必须锚定同一个已验真的目录 FD。重新按
        # path 打开会在目录被换名/替换时把 inode 建到另一个目录，随后又
        # 链回旧 dirfd，形成路径上不可发现的恢复记录。
        descriptor = os.open(
            ".",
            os.O_RDWR | _O_TMPFILE_V1 | _O_CLOEXEC_V1,
            mode,
            dir_fd=parent_descriptor,
        )
        if not _try_lock_descriptor_v1(descriptor):
            raise OSError("atomic publish lock unavailable")
        _write_descriptor_payload_v1(descriptor, payload)
        os.fchmod(descriptor, mode)
        os.fsync(descriptor)
        before = os.fstat(descriptor)
        _require_published_file_descriptor_v1(
            before,
            mode=mode,
            payload_size=len(payload),
            expected_nlink=0,
        )
        live_parent = os.lstat(path.parent)
        if (live_parent.st_dev, live_parent.st_ino) != (parent.st_dev, parent.st_ino):
            raise OSError("atomic publish directory changed")
        try:
            _link_unnamed_inode_at_v1(descriptor, parent_descriptor, path.name)
            os.fsync(parent_descriptor)
            after = os.fstat(descriptor)
            _require_published_file_descriptor_v1(after, mode=mode, payload_size=len(payload))
            current = os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
            live_parent = os.lstat(path.parent)
            if (current.st_dev, current.st_ino) != (after.st_dev, after.st_ino) or (
                live_parent.st_dev,
                live_parent.st_ino,
            ) != (parent.st_dev, parent.st_ino):
                raise OSError("published file identity")
            parent_guard.close()
        except BaseException:
            # linkat 之后的任何失败都必须撤销本次精确 inode；否则调用者
            # 尚未取得 owner guard，却会在状态目录留下无人声明的账本。
            _remove_exact_published_inode_at_v1(
                parent_descriptor,
                path.name,
                before,
            )
            raise
        if hold_lock:
            retained = OwnedFileDescriptorV1(descriptor)
            descriptor = None
            return retained
        return None
    finally:
        if retained is None:
            _close_descriptor_v1(descriptor)
        _close_descriptor_v1(parent_descriptor)
        parent_guard.close()


def _remove_exact_published_inode_at_v1(
    parent_descriptor: int,
    name: str,
    expected: os.stat_result,
) -> bool:
    """只撤销刚由本调用发布的 inode，并同步目录删除事实。"""

    try:
        current = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
        return False
    os.unlink(name, dir_fd=parent_descriptor)
    os.fsync(parent_descriptor)
    return True


@contextmanager
def _open_runtime_cleanup_parent_v1(
    path: Path, *, deployment_paths: DeploymentPathsV1,
    parent_owner_pairs: frozenset[tuple[int, int]] | None = None,
) -> Iterator[tuple[int, str]]:
    """持有发生运行文件删除的父目录，供同一 FD 同步；不负责清理授权或账本退休。"""
    if deployment_paths.approved_root is not None:
        with deployment_paths.open_host_parent(path, parent_owner_pairs=parent_owner_pairs) as bound_parent:
            yield bound_parent
        return
    try:
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC_V1)
    except FileNotFoundError as error:
        raise OSError("运行清理父目录在操作前缺失") from error
    try:
        snapshot = os.fstat(descriptor)
        try:
            yield descriptor, path.name
        finally:
            current = os.fstat(descriptor)
            try:
                named = os.lstat(path.parent)
            except FileNotFoundError as error:
                raise OSError("运行清理父目录在操作期间缺失") from error
            if (
                not os.path.samestat(snapshot, current) or not os.path.samestat(current, named)
                or (current.st_uid, current.st_gid, current.st_mode)
                != (snapshot.st_uid, snapshot.st_gid, snapshot.st_mode)
                or (named.st_uid, named.st_gid, named.st_mode)
                != (snapshot.st_uid, snapshot.st_gid, snapshot.st_mode)
            ):
                raise OSError("运行清理父目录在操作期间变化")
    finally:
        os.close(descriptor)


def _read_runtime_directory_or_sync_absence_v1(
    path: Path, *, deployment_paths: DeploymentPathsV1,
) -> os.stat_result | None:
    """沿稳定父 FD 确认操作目录叶缺失并同步；上次 rmdir 成功但同步失败时可按原身份接续。"""
    with _open_runtime_cleanup_parent_v1(path, deployment_paths=deployment_paths) as (parent, leaf):
        try:
            details = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            os.fsync(parent)
            return None
        if not stat.S_ISDIR(details.st_mode):
            raise OSError("运行清理操作目录身份无效")
        return details


def _unlink_deployment_file_v1(
    path: Path,
    *,
    missing_ok: bool = False,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    parent_owner_pairs: frozenset[tuple[int, int]] | None = None,
    durable: bool = False,
) -> None:
    """删除精确叶；耐久删除沿稳定父 FD 执行，服务父目录只接受 profile 指定的 owner。"""

    if durable:
        with _open_runtime_cleanup_parent_v1(
            path, deployment_paths=deployment_paths, parent_owner_pairs=parent_owner_pairs,
        ) as (parent, leaf):
            try:
                os.unlink(leaf, dir_fd=parent)
            except FileNotFoundError:
                if not missing_ok:
                    raise
            os.fsync(parent)
        return
    if deployment_paths.approved_root is None:
        path.unlink(missing_ok=missing_ok)
        return
    with deployment_paths.open_host_parent(path, parent_owner_pairs=parent_owner_pairs) as (parent, leaf):
        try:
            os.unlink(leaf, dir_fd=parent)
        except FileNotFoundError:
            if not missing_ok:
                raise


def _rmdir_deployment_directory_v1(
    path: Path,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    durable: bool = False,
) -> None:
    """删除精确空目录；耐久退休沿稳定父 FD 删除并同步，复核原目录绑定。"""

    if durable:
        with _open_runtime_cleanup_parent_v1(path, deployment_paths=deployment_paths) as (parent, leaf):
            try:
                os.rmdir(leaf, dir_fd=parent)
            except FileNotFoundError:
                os.fsync(parent)
                raise
            os.fsync(parent)
        return
    if deployment_paths.approved_root is None:
        path.rmdir()
        return
    with deployment_paths.open_host_parent(path) as (parent, leaf):
        os.rmdir(leaf, dir_fd=parent)


def _retire_owner_then_sidecar_v1(
    owner_path: Path, sidecar_path: Path, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> None:
    """依次删除并同步 owner、sidecar；稳定父目录后验通过后才进入下一文件。

    owner 的名称退休事实在 unlink 返回或精确叶已缺失时记录。随后同步或部署复核失败仍传播，
    但不能把已发生的删除重新解释为 owner 存活；引擎据此释放原实例与持锁 FD。
    """
    owner_retired = False
    try:
        for path, is_owner in ((owner_path, True), (sidecar_path, False)):
            with _open_runtime_cleanup_parent_v1(path, deployment_paths=deployment_paths) as (parent, leaf):
                with suppress(FileNotFoundError):
                    os.unlink(leaf, dir_fd=parent)
                if is_owner:
                    owner_retired = True
                # 删除和同步锚定同一已核父 FD，退出复核失败不触碰下一叶。
                os.fsync(parent)
    except OSError as error:
        raise TwoFileOwnerRetirementFailureV1(owner_retired=owner_retired) from error


def _write_descriptor_payload_v1(descriptor: int, payload: bytes) -> None:
    """向已打开的描述符完整写入给定字节，零进展时立即失败。"""

    offset = 0
    while offset < len(payload):
        written = os.write(descriptor, payload[offset:])
        if written <= 0:
            raise OSError("short write")
        offset += written


def _try_lock_descriptor_v1(descriptor: int) -> bool:
    """非阻塞取得 Linux flock；锁竞争返回 False。"""

    import fcntl

    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError as error:
        if error.errno in {errno.EACCES, errno.EAGAIN}:
            return False
        raise
    return True


def _open_direct_recovery_record_v1(
    path: Path, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> tuple[bytes, OwnedFileDescriptorV1, bool]:
    """非阻塞打开最终记录，尝试接管锁，并始终从同一稳定 FD 读取身份。"""

    parent_guard = ExitStack()
    parent: int | None = None
    descriptor: int | None
    if deployment_paths.approved_root is None:
        descriptor = os.open(
            path, os.O_RDONLY | _O_CLOEXEC_V1 | int(getattr(os, "O_NOFOLLOW", 0)) | int(getattr(os, "O_NONBLOCK", 0))
        )
    else:
        parent, leaf = parent_guard.enter_context(deployment_paths.open_host_parent(path))
        try:
            descriptor = os.open(leaf, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except BaseException:
            parent_guard.close()
            raise
    retained: OwnedFileDescriptorV1 | None = None
    try:
        if descriptor is None:
            raise OSError("direct recovery record descriptor")
        before = os.fstat(descriptor)
        _require_published_file_descriptor_v1(before, mode=0o400, payload_size=None)
        lock_acquired = _try_lock_descriptor_v1(descriptor)
        payload = _read_exact_descriptor_v1(descriptor, before.st_size)
        after = os.fstat(descriptor)
        current = os.lstat(path) if parent is None else os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if not same_file_snapshot_v1(before, after) or (current.st_dev, current.st_ino) != (
            before.st_dev,
            before.st_ino,
        ):
            raise OSError("direct recovery record changed")
        parent_guard.close()
        retained = OwnedFileDescriptorV1(descriptor)
        descriptor = None
        return payload, retained, lock_acquired
    except BaseException:
        if retained is not None:
            retained.close()
        raise
    finally:
        if retained is None:
            _close_descriptor_v1(descriptor)
        parent_guard.close()


def _read_exact_descriptor_v1(descriptor: int, size: int) -> bytes:
    """从当前位置零开始精确读满不可变小文件，并拒绝增长或短读。"""

    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = os.read(descriptor, remaining)
        if not chunk:
            raise OSError("published file short read")
        chunks.append(chunk)
        remaining -= len(chunk)
    if os.read(descriptor, 1):
        raise OSError("published file grew")
    return b"".join(chunks)


def _require_published_file_descriptor_v1(
    value: os.stat_result,
    *,
    mode: int,
    payload_size: int | None,
    expected_nlink: int = 1,
) -> None:
    """核对原子发布 inode 的类型、链接数、权限、owner 和有界大小。"""

    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_nlink != expected_nlink
        or value.st_uid != 0
        or value.st_gid != 0
        or stat.S_IMODE(value.st_mode) != mode
        or payload_size is not None
        and value.st_size != payload_size
        or not 0 < value.st_size <= 65_536
    ):
        raise OSError("published file identity")


def _remove_created_directory_at_v1(
    parent_descriptor: int,
    name: str,
    snapshot: os.stat_result,
) -> bool:
    """仅当父目录名称仍指向本次 mkdir inode 时删除空目录。"""

    try:
        current = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (snapshot.st_dev, snapshot.st_ino):
            return False
        os.rmdir(name, dir_fd=parent_descriptor)
        return True
    except OSError:
        return False


def _close_descriptor_v1(descriptor: int | None) -> None:
    """关闭内部 owner FD；进程退出仍是最终锁释放后备。"""

    if descriptor is not None:
        with suppress(OSError):
            os.close(descriptor)


def _fsync_directory_path_v1(path: Path) -> None:
    """同步恢复目录的命名变更。"""

    descriptor = os.open(
        path,
        os.O_RDONLY | os.O_DIRECTORY | _O_CLOEXEC_V1 | int(getattr(os, "O_NOFOLLOW", 0)),
    )
    try:
        os.fsync(descriptor)
    finally:
        _close_descriptor_v1(descriptor)


def _write_create_new_v1(
    path: Path,
    payload: bytes,
    mode: int,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """在同一稳定父目录下创建文件；写入失败只按原父句柄清理原 inode。"""

    if deployment_paths.approved_root is not None:
        with ExitStack() as guard:
            parent, leaf = guard.enter_context(deployment_paths.open_host_parent(path))
            owned_parent = os.dup(parent)
            try:
                _write_create_new_at_v1(
                    leaf, payload, mode, parent_descriptor=owned_parent, verify_completed=guard.close
                )
            finally:
                os.close(owned_parent)
    else:
        _write_create_new_at_v1(path, payload, mode)


def _write_create_new_at_v1(
    path: Path | str,
    payload: bytes,
    mode: int,
    *,
    parent_descriptor: int | None = None,
    verify_completed: Callable[[], None] | None = None,
) -> None:
    """执行有界完整写入及同 inode 回滚；相对叶名只搭配已打开父目录。"""

    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_CLOEXEC_V1 | int(getattr(os, "O_NOFOLLOW", 0)),
        mode,
        dir_fd=parent_descriptor,
    )
    created: os.stat_result | None = None
    try:
        try:
            created = os.fstat(descriptor)
            _write_descriptor_payload_v1(descriptor, payload)
            os.fchmod(descriptor, mode)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if verify_completed is not None:
            verify_completed()
    except BaseException:
        if created is not None:
            try:
                named = os.stat(path, dir_fd=parent_descriptor, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if (named.st_dev, named.st_ino) == (created.st_dev, created.st_ino):
                    os.unlink(path, dir_fd=parent_descriptor)
        raise


def _read_root_file_v1(
    path: Path,
    mode: int,
    maximum_bytes: int,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    allow_empty: bool = False,
) -> bytes:
    """非阻塞打开并稳定读取 root:root 固定模式普通文件。"""

    if deployment_paths.approved_root is not None:
        with deployment_paths.open_host_parent(path) as (parent, leaf):
            return _read_owned_file_at_v1(
                leaf,
                parent=parent,
                owner_uid=0,
                owner_gid=0,
                mode=mode,
                maximum_bytes=maximum_bytes,
                allow_empty=allow_empty,
            )

    descriptor = os.open(
        path, os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0)) | _O_CLOEXEC_V1 | int(getattr(os, "O_NONBLOCK", 0))
    )
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_uid != 0
            or before.st_gid != 0
            or stat.S_IMODE(before.st_mode) != mode
            or not (0 if allow_empty else 1) <= before.st_size <= maximum_bytes
        ):
            raise OSError("file identity")
        payload = os.read(descriptor, before.st_size + 1)
        after = os.fstat(descriptor)
        if len(payload) != before.st_size or not same_file_snapshot_v1(before, after):
            raise OSError("file changed")
        return payload
    finally:
        os.close(descriptor)
