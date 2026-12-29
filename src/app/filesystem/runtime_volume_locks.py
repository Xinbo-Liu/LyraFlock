"""验证既有 Linux 运行卷锁文件并持有共享或排他进程租约。

本模块供应用运行、存储命令和原生工作台复用，只读取、复核并锁定既有文件。宿主目录、锁文件和
owner/mode 由对应部署安装器创建；调用方使用安装声明中的实际账户与原锁路径。
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol, runtime_checkable

from agent_contracts.deployment.runtime_layout import (
    CONTROL_GID,
    CONTROL_UID,
    LOCAL_CONTROL_PATH,
    OPERATION_LOCK_FILE_NAME,
    RUNTIME_DIRECTORY_MODE,
    RUNTIME_GID,
    RUNTIME_LOCK_FILE_MODE,
    RUNTIME_UID,
)
from app.filesystem.posix_directories import (
    RuntimeVolumeLayoutError,
    effective_uid,
    open_absolute_directory_chain,
    open_child_directory,
    open_instance_root,
    require_posix_directory_fd_support,
    validate_absolute_directory_path,
    validate_directory_fd,
    validate_parent_directory_chain,
)

_fcntl_module: object | None
try:
    import fcntl as _fcntl_module
except ImportError:
    _fcntl_module = None


@runtime_checkable
class _FcntlProtocol(Protocol):
    """描述运行锁实际使用的最小 POSIX ``flock`` 接口。"""

    LOCK_EX: int
    LOCK_NB: int
    LOCK_SH: int

    def flock(self, descriptor: int, operation: int) -> None:
        """在开放描述符上获取或复核一次 advisory lock。"""


def _validated_fcntl(candidate: object | None) -> _FcntlProtocol | None:
    """把平台可选模块收窄为运行锁实际需要的协议。"""

    if not isinstance(candidate, _FcntlProtocol):
        return None
    return candidate


_FCNTL: Final[_FcntlProtocol | None] = _validated_fcntl(_fcntl_module)


class OperationLockMode(StrEnum):
    """声明常驻运行与离线维护使用的两种互斥语义。"""

    SHARED_RUNTIME = "shared_runtime"
    EXCLUSIVE_MAINTENANCE = "exclusive_maintenance"


def validate_operation_lock_file(
    instance_root: Path,
    *,
    control_owner_uid: int = CONTROL_UID,
    control_owner_gid: int = CONTROL_GID,
    lock_owner_uid: int = CONTROL_UID,
    lock_owner_gid: int = RUNTIME_GID,
) -> None:
    """验证稳定实例中的全局运维锁文件。

    参数:
        instance_root（Path）表示包含既有 root-only 控制目录的稳定实例根。
        control_owner_uid（int）表示实例根与控制目录必须匹配的数值 UID。
        control_owner_gid（int）表示实例根与控制目录必须匹配的数值 GID。
        lock_owner_uid（int）表示锁文件必须匹配的数值 UID。
        lock_owner_gid（int）表示锁文件必须匹配的数值 GID。

    异常:
        RuntimeVolumeLayoutError: 目录链、文件身份、owner、mode 或空内容合同不成立时抛出。
    """

    descriptor = _open_existing_runtime_lock_file(
        instance_root,
        control_owner_uid=control_owner_uid,
        control_owner_gid=control_owner_gid,
    )
    try:
        validate_runtime_lock_descriptor(
            descriptor,
            owner_uid=lock_owner_uid,
            owner_gid=lock_owner_gid,
        )
    finally:
        os.close(descriptor)


def _validate_instance_operation_lock_descriptor(
    instance_root: Path,
    descriptor: int,
    *,
    mode: OperationLockMode = OperationLockMode.EXCLUSIVE_MAINTENANCE,
    control_owner_uid: int = CONTROL_UID,
    control_owner_gid: int = CONTROL_GID,
    lock_owner_uid: int = CONTROL_UID,
    lock_owner_gid: int = RUNTIME_GID,
    expected_effective_uid: int = CONTROL_UID,
) -> None:
    """复核传入描述符绑定当前实例的登记锁并重新取得指定租约。

    参数:
        instance_root（Path）表示锁文件所属的稳定实例根。
        descriptor（int）表示调用方持续持有的既有锁文件描述符。
        mode（OperationLockMode）表示共享运行或排他维护租约。
        expected_effective_uid（int）表示允许遍历控制目录的精确调用身份。

    安全:
        平台、身份、模式和描述符类型均在触碰实例路径前验证；随后从实例根重开预期文件并比较 inode。
    """

    _validate_lock_request(mode=mode, expected_effective_uid=expected_effective_uid)
    if isinstance(descriptor, bool) or not isinstance(descriptor, int) or descriptor < 0:
        raise RuntimeVolumeLayoutError("实例运维锁描述符非法")
    try:
        held_metadata = os.fstat(descriptor)
    except OSError as exc:
        raise RuntimeVolumeLayoutError("实例运维锁描述符不可用") from exc
    expected_descriptor = -1
    try:
        validate_runtime_lock_descriptor(
            descriptor,
            owner_uid=lock_owner_uid,
            owner_gid=lock_owner_gid,
        )
        expected_descriptor = _open_existing_runtime_lock_file(
            instance_root,
            control_owner_uid=control_owner_uid,
            control_owner_gid=control_owner_gid,
        )
        validate_runtime_lock_descriptor(
            expected_descriptor,
            owner_uid=lock_owner_uid,
            owner_gid=lock_owner_gid,
        )
        expected_metadata = os.fstat(expected_descriptor)
        if held_metadata.st_dev != expected_metadata.st_dev or held_metadata.st_ino != expected_metadata.st_ino:
            raise RuntimeVolumeLayoutError("实例运维锁未绑定当前稳定实例")
        _acquire_operation_lock_fd(descriptor, mode)
        validate_runtime_lock_descriptor(
            descriptor,
            owner_uid=lock_owner_uid,
            owner_gid=lock_owner_gid,
        )
    finally:
        if expected_descriptor >= 0:
            os.close(expected_descriptor)


@contextmanager
def hold_instance_operation_lock(
    instance_root: Path,
    *,
    mode: OperationLockMode,
    control_owner_uid: int = CONTROL_UID,
    control_owner_gid: int = CONTROL_GID,
    lock_owner_uid: int = CONTROL_UID,
    lock_owner_gid: int = RUNTIME_GID,
    expected_effective_uid: int = CONTROL_UID,
) -> Iterator[int]:
    """在完整操作期间持有与稳定实例绑定的共享或排他租约。

    参数:
        instance_root（Path）表示锁文件所属的稳定实例根。
        mode（OperationLockMode）表示共享运行或排他维护租约。
        control_owner_uid（int）表示实例根与控制目录必须匹配的数值 UID。
        control_owner_gid（int）表示实例根与控制目录必须匹配的数值 GID。
        lock_owner_uid（int）表示锁文件必须匹配的数值 UID。
        lock_owner_gid（int）表示锁文件必须匹配的数值 GID。
        expected_effective_uid（int）表示允许遍历控制目录的精确调用身份。

    产出:
        int: 租约有效期间产出只读锁文件描述符；退出时关闭并释放租约。

    安全:
        先验证平台、模式和调用身份，再触碰实例路径；业务操作完成后再次复核文件绑定与锁状态。
    """

    _validate_lock_request(mode=mode, expected_effective_uid=expected_effective_uid)
    descriptor = _open_existing_runtime_lock_file(
        instance_root,
        control_owner_uid=control_owner_uid,
        control_owner_gid=control_owner_gid,
    )
    try:
        _validate_instance_operation_lock_descriptor(
            instance_root,
            descriptor,
            mode=mode,
            control_owner_uid=control_owner_uid,
            control_owner_gid=control_owner_gid,
            lock_owner_uid=lock_owner_uid,
            lock_owner_gid=lock_owner_gid,
            expected_effective_uid=expected_effective_uid,
        )
        yield descriptor
        _validate_instance_operation_lock_descriptor(
            instance_root,
            descriptor,
            mode=mode,
            control_owner_uid=control_owner_uid,
            control_owner_gid=control_owner_gid,
            lock_owner_uid=lock_owner_uid,
            lock_owner_gid=lock_owner_gid,
            expected_effective_uid=expected_effective_uid,
        )
    finally:
        os.close(descriptor)


@contextmanager
def hold_bound_operation_lock(
    lock_file: Path,
    *,
    mode: OperationLockMode,
    owner_uid: int = CONTROL_UID,
    owner_gid: int = RUNTIME_GID,
    expected_effective_uid: int = RUNTIME_UID,
) -> Iterator[None]:
    """通过已安装的精确锁文件或其容器只读挂载持有运行租约。

    参数:
        lock_file（Path）表示安装绑定的绝对锁路径；容器内使用同一 inode 的只读挂载。
        mode（OperationLockMode）表示共享运行或排他维护模式；正式 backend 固定使用共享模式。
        owner_uid（int）表示源锁文件必须匹配的数值 UID。
        owner_gid（int）表示源锁文件必须匹配的数值 GID。
        expected_effective_uid（int）表示当前进程必须匹配的已安装运行身份。

    产出:
        锁文件和父目录链持续开放期间向服务循环让出执行权。
    """

    _validate_lock_request(mode=mode, expected_effective_uid=expected_effective_uid)
    canonical_parent = validate_absolute_directory_path(lock_file.parent, field="运行锁父目录")
    if lock_file != canonical_parent / lock_file.name or lock_file.name in {"", ".", ".."}:
        raise RuntimeVolumeLayoutError("运行锁文件必须是绝对规范路径")
    parent_chain = open_absolute_directory_chain(canonical_parent, public_ref="运行锁父目录")
    descriptor = -1
    body_failed = False
    try:
        validate_parent_directory_chain(parent_chain, trusted_owner_uid=expected_effective_uid)
        _validate_lock_mount_parent(parent_chain.target_fd, trusted_owner_uid=expected_effective_uid)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        descriptor = os.open(lock_file.name, flags, dir_fd=parent_chain.target_fd)
        _validate_bound_operation_lock(
            descriptor,
            parent_descriptor=parent_chain.target_fd,
            entry_name=lock_file.name,
            owner_uid=owner_uid,
            owner_gid=owner_gid,
        )
        _acquire_operation_lock_fd(descriptor, mode)
        try:
            yield
        except BaseException:
            body_failed = True
            raise
        parent_chain.revalidate()
        validate_parent_directory_chain(parent_chain, trusted_owner_uid=expected_effective_uid)
        _validate_lock_mount_parent(parent_chain.target_fd, trusted_owner_uid=expected_effective_uid)
        _validate_bound_operation_lock(
            descriptor,
            parent_descriptor=parent_chain.target_fd,
            entry_name=lock_file.name,
            owner_uid=owner_uid,
            owner_gid=owner_gid,
        )
        _acquire_operation_lock_fd(descriptor, mode)
    except RuntimeVolumeLayoutError:
        raise
    except OSError as exc:
        if body_failed:
            raise
        raise RuntimeVolumeLayoutError("运行互斥锁文件不可用或发生身份漂移") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        parent_chain.close()


def _validate_lock_request(*, mode: OperationLockMode, expected_effective_uid: int) -> None:
    """在任何路径访问前验证平台、调用身份、模式与锁模块。"""

    require_posix_directory_fd_support()
    if effective_uid() != expected_effective_uid:
        raise RuntimeVolumeLayoutError("实例运维锁调用身份不符合合同")
    if not isinstance(mode, OperationLockMode):
        raise RuntimeVolumeLayoutError("运维锁模式非法")
    if _FCNTL is None:
        raise RuntimeVolumeLayoutError("当前 POSIX 运行时缺少文件锁模块")


def _open_existing_runtime_lock_file(
    instance_root: Path,
    *,
    control_owner_uid: int,
    control_owner_gid: int,
) -> int:
    """通过既有 root-only 控制目录只读打开全局运维锁。

    返回:
        int: 不跟随链接且 close-on-exec 的只读描述符，由调用方关闭。
    """

    root_chain = None
    control_fd = -1
    try:
        root_chain = open_instance_root(
            instance_root,
            owner_uid=control_owner_uid,
            owner_gid=control_owner_gid,
        )
        control_fd = open_child_directory(root_chain.target_fd, LOCAL_CONTROL_PATH)
        validate_directory_fd(
            control_fd,
            public_ref=f"运行目录 {LOCAL_CONTROL_PATH}",
            owner_uid=control_owner_uid,
            owner_gid=control_owner_gid,
            mode=RUNTIME_DIRECTORY_MODE,
        )
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        return os.open(OPERATION_LOCK_FILE_NAME, flags, dir_fd=control_fd)
    except RuntimeVolumeLayoutError:
        raise
    except OSError as exc:
        raise RuntimeVolumeLayoutError("全局运维锁文件缺失或无法安全打开") from exc
    finally:
        if control_fd >= 0:
            with suppress(OSError):
                os.close(control_fd)
        if root_chain is not None:
            root_chain.close()


def validate_runtime_lock_descriptor(descriptor: int, *, owner_uid: int, owner_gid: int) -> None:
    """验证开放锁描述符的类型、单链接、owner、mode 与空内容。

    参数:
        descriptor（int）表示保持开放且不得被本函数关闭的锁文件描述符。
        owner_uid（int）表示锁文件必须匹配的数值 UID。
        owner_gid（int）表示锁文件必须匹配的数值 GID。

    本函数不改变描述符或文件属性；operations 初始化器可在完成自身特权写入后调用同一验证真源。
    """

    _validate_operation_lock_attributes_fd(descriptor, owner_uid=owner_uid, owner_gid=owner_gid)
    _require_operation_lock_empty(descriptor)


def _validate_operation_lock_attributes_fd(
    descriptor: int,
    *,
    owner_uid: int,
    owner_gid: int,
) -> None:
    """只验证锁描述符的物理属性，不读取或解释业务状态。"""

    metadata = os.fstat(descriptor)
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise RuntimeVolumeLayoutError("全局运维锁必须是单硬链接普通文件")
    if metadata.st_uid != owner_uid or metadata.st_gid != owner_gid:
        raise RuntimeVolumeLayoutError("全局运维锁所有权不符合合同")
    if stat.S_IMODE(metadata.st_mode) != RUNTIME_LOCK_FILE_MODE:
        raise RuntimeVolumeLayoutError(f"全局运维锁权限必须为 {RUNTIME_LOCK_FILE_MODE:04o}")


def _require_operation_lock_empty(descriptor: int) -> None:
    """要求锁文件严格为空，使其只承担 ``flock``。"""

    try:
        os.lseek(descriptor, 0, os.SEEK_SET)
        if os.read(descriptor, 1) != b"":
            raise RuntimeVolumeLayoutError("全局运维锁内容必须为空")
    except RuntimeVolumeLayoutError:
        raise
    except OSError as exc:
        raise RuntimeVolumeLayoutError("全局运维锁内容无法验证") from exc


def _acquire_operation_lock_fd(descriptor: int, mode: OperationLockMode) -> None:
    """在已验证描述符上非阻塞取得指定共享或排他租约。"""

    if not isinstance(mode, OperationLockMode):
        raise RuntimeVolumeLayoutError("运维锁模式非法")
    if _FCNTL is None:
        raise RuntimeVolumeLayoutError("当前 POSIX 运行时缺少文件锁模块")
    operation = _FCNTL.LOCK_SH if mode is OperationLockMode.SHARED_RUNTIME else _FCNTL.LOCK_EX
    try:
        _FCNTL.flock(descriptor, operation | _FCNTL.LOCK_NB)
    except OSError as exc:
        label = "共享运行" if mode is OperationLockMode.SHARED_RUNTIME else "排他维护"
        raise RuntimeVolumeLayoutError(f"全局运维锁未实际取得{label}租约") from exc


def _validate_lock_mount_parent(descriptor: int, *, trusted_owner_uid: int) -> None:
    """验证容器内锁挂载父目录不能被非可信身份改写。"""

    metadata = os.fstat(descriptor)
    if not stat.S_ISDIR(metadata.st_mode):
        raise RuntimeVolumeLayoutError("运行锁挂载父级不是目录")
    if metadata.st_uid not in {CONTROL_UID, trusted_owner_uid}:
        raise RuntimeVolumeLayoutError("运行锁挂载父级所有者不受信任")
    if stat.S_IMODE(metadata.st_mode) & 0o7022:
        raise RuntimeVolumeLayoutError("运行锁挂载父级不得允许替换或设置特殊权限位")


def _validate_bound_operation_lock(
    descriptor: int,
    *,
    parent_descriptor: int,
    entry_name: str,
    owner_uid: int,
    owner_gid: int,
) -> None:
    """复核容器挂载名称与开放锁描述符仍绑定同一普通文件。"""

    validate_runtime_lock_descriptor(descriptor, owner_uid=owner_uid, owner_gid=owner_gid)
    try:
        descriptor_metadata = os.fstat(descriptor)
        path_metadata = os.stat(
            entry_name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
    except OSError as exc:
        raise RuntimeVolumeLayoutError("运行互斥锁在检查期间被删除或替换") from exc
    if (
        not stat.S_ISREG(path_metadata.st_mode)
        or descriptor_metadata.st_dev != path_metadata.st_dev
        or descriptor_metadata.st_ino != path_metadata.st_ino
    ):
        raise RuntimeVolumeLayoutError("运行互斥锁在检查期间被替换或改为链接")


__all__ = [
    "OperationLockMode",
    "hold_bound_operation_lock",
    "hold_instance_operation_lock",
    "validate_operation_lock_file",
    "validate_runtime_lock_descriptor",
]
