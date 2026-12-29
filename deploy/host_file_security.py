"""提供部署宿主稳定文件读取、root 独占父链与存储状态投影。"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from agent_contracts.deployment.runtime_layout import CONTROL_GID, CONTROL_UID, STORAGE_GENERATION_CONTROL_PATH
from agent_contracts.deployment.storage.generation import (
    STORAGE_GENERATION_LOCK_FILE_NAME,
    STORAGE_GENERATION_STATE_FILE_NAME,
    STORAGE_GENERATION_STATE_MAX_BYTES,
    StorageGenerationStateProjection,
    StoragePhase,
    parse_storage_generation_state_bytes,
)
from scripts.common.stable_file_input import StableFileInputError, open_stable_regular_file_descriptor


def same_stable_file_identity(
    left: os.stat_result,
    right: os.stat_result,
) -> bool:
    """比较前后元数据是否仍属于同一单链接普通文件。

    核对设备、inode、大小和修改时间；POSIX 上还核对模式、所有者、组和状态变更时间。
    """

    common = (
        stat.S_ISREG(right.st_mode)
        and right.st_nlink == 1
        and (left.st_dev, left.st_ino, left.st_nlink) == (right.st_dev, right.st_ino, right.st_nlink)
        and left.st_size == right.st_size
        and left.st_mtime_ns == right.st_mtime_ns
    )
    if not common or os.name != "posix":
        return common
    return (
        left.st_mode == right.st_mode
        and left.st_ctime_ns == right.st_ctime_ns
        and left.st_uid == right.st_uid
        and left.st_gid == right.st_gid
    )


def canonical_directory_metadata(path: Path) -> os.stat_result:
    """读取规范绝对目录自身的 no-follow 元数据；缺失、非目录、链接或父链别名均抛出 OSError。"""

    metadata = path.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode) or path.resolve(strict=True) != path:
        raise OSError
    return metadata


def is_root_exclusive_entry(metadata: os.stat_result) -> bool:
    """在 POSIX 上要求 root 持有且组和其他用户不可写；其他宿主不判断 Unix 所有权。"""

    return os.name != "posix" or (metadata.st_uid == 0 and not metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH))


def is_root_protected_directory_entry(metadata: os.stat_result) -> bool:
    """判断目录能否阻止非 root 替换下一层由 root 拥有的路径。

    POSIX 上允许 root 独占目录或 root-owned sticky 共享目录；后者使标准 ``/tmp`` 可作为源码
    快照的外部父级。其他宿主不判断 Unix 权限。
    """

    return os.name != "posix" or (
        stat.S_ISDIR(metadata.st_mode)
        and metadata.st_uid == 0
        and (not metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or bool(metadata.st_mode & stat.S_ISVTX))
    )


def validate_root_exclusive_directory_chain(
    directory: Path,
    validated_directories: set[Path],
) -> None:
    """复核规范绝对目录及全部祖先，复用当前操作已经核验的目录集合。

    链接、别名或非目录均抛出 OSError；POSIX 上还要求 root 持有且组和其他用户不可写。
    """

    if not directory.is_absolute():
        raise OSError
    for current in reversed((directory, *directory.parents)):
        if current in validated_directories:
            continue
        metadata = canonical_directory_metadata(current)
        if not is_root_exclusive_entry(metadata):
            raise OSError
        validated_directories.add(current)


def validate_root_protected_directory_chain(
    directory: Path,
    validated_directories: set[Path],
) -> None:
    """复核源码外部父链，复用当前操作已经核验的目录集合。

    POSIX 上只接受 root 独占目录或 root-owned sticky 共享目录；链接、别名及其他目录均失败。
    源码根及其内部目录仍须由 root 独占写入。存储、凭据和部署控制目录使用更严格的
    :func:`validate_root_exclusive_directory_chain`。
    """

    if not directory.is_absolute():
        raise OSError
    for current in reversed((directory, *directory.parents)):
        if current in validated_directories:
            continue
        metadata = canonical_directory_metadata(current)
        if not is_root_protected_directory_entry(metadata):
            raise OSError
        validated_directories.add(current)


def read_stable_bytes(path: Path, *, maximum_bytes: int) -> bytes:
    """通过同一文件描述符有界读取单链接普通文件，类型换绑不能阻塞打开。

    大小上限须为非负整数；链接、非普通文件、超限或读取前后身份漂移均抛出 OSError。
    成功时返回完整字节，所有退出路径均关闭描述符。
    """

    if type(maximum_bytes) is not int or maximum_bytes < 0:
        raise OSError
    before = path.lstat()
    if (
        stat.S_ISLNK(before.st_mode)
        or not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or before.st_size > maximum_bytes
    ):
        raise OSError
    try:
        descriptor = open_stable_regular_file_descriptor(path)
    except StableFileInputError as exc:
        raise OSError("无法取得稳定普通文件句柄") from exc
    try:
        opened = os.fstat(descriptor)
        if not same_stable_file_identity(before, opened) or opened.st_size > maximum_bytes:
            raise OSError
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(maximum_bytes + 1)
        after = os.fstat(descriptor)
        path_after = path.lstat()
        if (
            len(raw) != opened.st_size
            or len(raw) > maximum_bytes
            or not same_stable_file_identity(opened, after)
            or not same_stable_file_identity(after, path_after)
        ):
            raise OSError
        return raw
    finally:
        os.close(descriptor)


def read_storage_generation_state_projection(
    instance_root: Path,
) -> StorageGenerationStateProjection:
    """从 Profile 登记的绝对实例根稳定读取并校验应用存储状态。

    实例根或控制目录尚未建立、或控制目录内没有状态材料时返回 revision 0 的 empty 投影。已有状态必须通过
    文件身份、生产权限、版本摘要、证据闭集和阶段不变量核验。
    路径或权限不符抛出 OSError，持久内容或状态机不变量不符抛出 ValueError。
    """

    if not instance_root.is_absolute():
        raise OSError
    try:
        instance_root.lstat()
    except FileNotFoundError:
        validate_root_exclusive_directory_chain(instance_root.parent, set())
        return StorageGenerationStateProjection(
            revision=0,
            phase=StoragePhase.EMPTY,
            prepared=None,
            active=None,
        )
    validated_directories: set[Path] = set()
    validate_root_exclusive_directory_chain(
        instance_root,
        validated_directories,
    )
    instance_metadata = canonical_directory_metadata(instance_root)
    if os.name == "posix" and (
        instance_metadata.st_uid != CONTROL_UID
        or instance_metadata.st_gid != CONTROL_GID
        or stat.S_IMODE(instance_metadata.st_mode) != 0o700
    ):
        raise OSError
    control_root = instance_root / STORAGE_GENERATION_CONTROL_PATH
    try:
        root_metadata = control_root.lstat()
    except FileNotFoundError:
        return StorageGenerationStateProjection(
            revision=0,
            phase=StoragePhase.EMPTY,
            prepared=None,
            active=None,
        )
    validate_root_exclusive_directory_chain(
        control_root,
        validated_directories,
    )
    if (
        not stat.S_ISDIR(root_metadata.st_mode)
        or stat.S_ISLNK(root_metadata.st_mode)
        or (
            os.name == "posix"
            and (
                root_metadata.st_uid != CONTROL_UID
                or root_metadata.st_gid != CONTROL_GID
                or stat.S_IMODE(root_metadata.st_mode) != 0o700
            )
        )
    ):
        raise OSError
    state_path = control_root / STORAGE_GENERATION_STATE_FILE_NAME
    try:
        state_metadata = state_path.lstat()
    except FileNotFoundError:
        if any(item.name != STORAGE_GENERATION_LOCK_FILE_NAME for item in control_root.iterdir()):
            raise ValueError("当前 PostgreSQL 状态文件缺失，但控制目录含有其他状态材料") from None
        return StorageGenerationStateProjection(
            revision=0,
            phase=StoragePhase.EMPTY,
            prepared=None,
            active=None,
        )
    if (
        not stat.S_ISREG(state_metadata.st_mode)
        or stat.S_ISLNK(state_metadata.st_mode)
        or state_metadata.st_nlink != 1
        or (
            os.name == "posix"
            and (
                state_metadata.st_uid != CONTROL_UID
                or state_metadata.st_gid != CONTROL_GID
                or stat.S_IMODE(state_metadata.st_mode) != 0o600
            )
        )
    ):
        raise OSError
    raw = read_stable_bytes(
        state_path,
        maximum_bytes=STORAGE_GENERATION_STATE_MAX_BYTES,
    )
    return parse_storage_generation_state_bytes(raw)


__all__ = [
    "canonical_directory_metadata",
    "is_root_exclusive_entry",
    "is_root_protected_directory_entry",
    "read_stable_bytes",
    "read_storage_generation_state_projection",
    "same_stable_file_identity",
    "validate_root_exclusive_directory_chain",
    "validate_root_protected_directory_chain",
]
