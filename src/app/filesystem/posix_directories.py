"""提供 Linux 目录描述符、父级名称绑定与权限复核等无副作用安全原语。

本模块只打开和验证既有目录，不创建对象、不修改 owner 或 mode。运行锁、部署布局与其他需要抵抗
符号链接及名称换绑的调用方共享这里的同一 ``openat``/``O_NOFOLLOW`` 实现。
"""

from __future__ import annotations

import os
import stat
from collections.abc import Collection, Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from host_filesystem.trusted_posix_path import directory_open_flags_v1


class RuntimeVolumeLayoutError(ValueError):
    """表示运行卷或锁依赖的 POSIX 物理安全合同不成立。"""


@dataclass(frozen=True)
class DirectoryBinding:
    """保存目录描述符及其在已打开父目录中的稳定名称绑定。

    字段:
        descriptor（int）表示不跟随链接打开的目录文件描述符。
        parent_descriptor（int | None）表示同一次安全遍历持有的父目录描述符；文件系统根为空。
        entry_name（str | None）表示目录在父级中的单层名称；文件系统根为空。
        public_ref（str）表示脱敏错误使用的逻辑引用，不包含宿主绝对路径。
    """

    descriptor: int
    parent_descriptor: int | None
    entry_name: str | None
    public_ref: str


@dataclass
class OpenedDirectoryChain:
    """持有从文件系统根到目标目录的开放描述符链。

    字段:
        bindings（list[DirectoryBinding]）表示父级优先排列且需要统一复核、关闭的目录绑定。
    """

    bindings: list[DirectoryBinding]

    @property
    def target_fd(self) -> int:
        """返回链末端目录在本对象存活期间有效的文件描述符。

        返回:
            int: 仍由当前目录链持有的目标目录描述符。
        """

        return self.bindings[-1].descriptor

    def revalidate(self) -> None:
        """复核链上每个开放描述符仍绑定原父级名称。"""

        for binding in self.bindings:
            validate_directory_binding(binding)

    def close(self) -> None:
        """按子级优先顺序尽力关闭本链拥有的全部唯一描述符。"""

        close_unique_fds(binding.descriptor for binding in reversed(self.bindings))


def require_posix_directory_fd_support() -> None:
    """确认当前平台具备只读目录身份校验所需的全部 POSIX 原语。

    异常:
        RuntimeVolumeLayoutError: 平台、禁止跟随链接、close-on-exec、有效 UID、``dir_fd`` 或
            ``follow_symlinks`` 支持任一缺失时抛出。

    安全:
        检查只覆盖无副作用验证能力。需要改变所有权、权限或创建目录的 operations 入口必须另行检查
        自己的特权原语，不能把那些能力带入本模块。
    """

    supports_dir_fd: Collection[object] = getattr(os, "supports_dir_fd", frozenset())
    supports_follow_symlinks: Collection[object] = getattr(os, "supports_follow_symlinks", frozenset())
    if (
        os.name != "posix"
        or not all(hasattr(os, name) for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC"))
        or not callable(getattr(os, "geteuid", None))
        or os.open not in supports_dir_fd
        or os.stat not in supports_dir_fd
        or os.stat not in supports_follow_symlinks
    ):
        raise RuntimeVolumeLayoutError("运行目录合同只支持具备安全目录文件描述符的 Linux/POSIX 平台")


def validate_absolute_directory_path(path: Path, *, field: str) -> Path:
    """校验绝对、规范且不等于文件系统根的目录输入。

    参数:
        path（Path）表示未经链接解析、需要保持物理路径语义的候选目录。
        field（str）表示脱敏错误使用的字段名。

    返回:
        Path: 保持原字节路径、未调用 ``resolve`` 的规范绝对目录。

    异常:
        RuntimeVolumeLayoutError: 类型、锚点、点段或规范形式不符合合同时抛出。
    """

    if not isinstance(path, Path):
        raise RuntimeVolumeLayoutError(f"{field}必须是绝对规范路径")
    raw_path = os.fspath(path)
    if (
        path.anchor != os.sep
        or not path.is_absolute()
        or path == Path(os.sep)
        or any(part in {"", ".", ".."} for part in path.parts[1:])
        or os.path.normpath(raw_path) != raw_path
    ):
        raise RuntimeVolumeLayoutError(f"{field}必须是绝对规范路径且不能是文件系统根")
    return path


def open_absolute_directory_chain(path: Path, *, public_ref: str) -> OpenedDirectoryChain:
    """从文件系统根逐层安全打开一个既有绝对目录。

    参数:
        path（Path）表示已经通过绝对规范路径校验的目标目录。
        public_ref（str）表示错误信息使用的脱敏逻辑目录名。

    返回:
        OpenedDirectoryChain: 持有根到目标全部描述符的目录链，由调用方关闭。

    异常:
        RuntimeVolumeLayoutError: 平台能力、路径类型、链接或名称绑定不符合合同时抛出。
    """

    require_posix_directory_fd_support()
    flags = directory_open_flags_v1(traverse_only=False)
    bindings: list[DirectoryBinding] = []
    try:
        root_fd = os.open(os.sep, flags)
        bindings.append(DirectoryBinding(root_fd, None, None, "文件系统根"))
        parent_fd = root_fd
        parts = path.parts[1:]
        for index, part in enumerate(parts, start=1):
            descriptor = os.open(part, directory_open_flags_v1(traverse_only=index < len(parts)), dir_fd=parent_fd)
            binding = DirectoryBinding(
                descriptor=descriptor,
                parent_descriptor=parent_fd,
                entry_name=part,
                public_ref=f"{public_ref}第 {index} 层",
            )
            bindings.append(binding)
            validate_directory_binding(binding)
            parent_fd = descriptor
    except RuntimeVolumeLayoutError:
        close_unique_fds(binding.descriptor for binding in reversed(bindings))
        raise
    except OSError as exc:
        close_unique_fds(binding.descriptor for binding in reversed(bindings))
        raise RuntimeVolumeLayoutError(f"{public_ref}不存在、不是目录、父级使用链接或发生身份漂移") from exc
    chain = OpenedDirectoryChain(bindings)
    try:
        chain.revalidate()
    except RuntimeVolumeLayoutError:
        chain.close()
        raise
    return chain


def open_instance_root(
    instance_root: Path,
    *,
    owner_uid: int,
    owner_gid: int,
) -> OpenedDirectoryChain:
    """安全打开并验证显式稳定实例根及其全部父级。

    参数:
        instance_root（Path）表示跨 release 保持稳定的绝对实例目录。
        owner_uid（int）表示实例根必须匹配的数值 UID。
        owner_gid（int）表示实例根必须匹配的数值 GID。

    返回:
        OpenedDirectoryChain: 由调用方在业务操作结束后关闭的实例根目录链。
    """

    canonical_root = validate_absolute_directory_path(instance_root, field="实例根")
    chain = open_absolute_directory_chain(canonical_root, public_ref="实例根")
    try:
        validate_parent_directory_chain(chain, trusted_owner_uid=owner_uid)
        validate_secure_directory_fd(
            chain.target_fd,
            public_ref="实例根",
            owner_uid=owner_uid,
            owner_gid=owner_gid,
        )
    except RuntimeVolumeLayoutError:
        chain.close()
        raise
    return chain


def open_child_directory(parent_fd: int, name: str) -> int:
    """通过父目录描述符打开一个不跟随链接的单层既有子目录。

    参数:
        parent_fd（int）表示已经验证且保持开放的父目录描述符。
        name（str）表示不含分隔符和点段的单层目录名。

    返回:
        int: 由调用方负责关闭的只读子目录描述符。

    异常:
        RuntimeVolumeLayoutError: 名称不是受控单层组件时抛出。
        OSError: 目标缺失、不是目录或操作系统拒绝打开时原样传播。
    """

    if not isinstance(name, str) or name in {"", ".", ".."} or "/" in name or "\\" in name:
        raise RuntimeVolumeLayoutError("子目录名称必须是规范单层组件")
    require_posix_directory_fd_support()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    return os.open(name, flags, dir_fd=parent_fd)


def effective_uid() -> int:
    """读取当前进程有效 UID，并在不支持的平台失败关闭。

    返回:
        int: 当前进程的数值有效 UID。
    """

    getter = getattr(os, "geteuid", None)
    if not callable(getter):
        raise RuntimeVolumeLayoutError("当前平台缺少有效 UID 查询能力")
    return int(getter())


def validate_directory_binding(binding: DirectoryBinding) -> None:
    """复核目录描述符及其父级名称仍指向同一物理对象。

    参数:
        binding（DirectoryBinding）表示待复核的开放目录、父描述符和单层名称。

    异常:
        RuntimeVolumeLayoutError: 描述符失效、类型漂移或父级名称被删除、替换、链接时抛出。
    """

    try:
        descriptor_stat = os.fstat(binding.descriptor)
    except OSError as exc:
        raise RuntimeVolumeLayoutError(f"{binding.public_ref}描述符已经失效") from exc
    if not stat.S_ISDIR(descriptor_stat.st_mode):
        raise RuntimeVolumeLayoutError(f"{binding.public_ref}不是目录")
    if binding.parent_descriptor is None or binding.entry_name is None:
        return
    try:
        path_stat = os.stat(
            binding.entry_name,
            dir_fd=binding.parent_descriptor,
            follow_symlinks=False,
        )
    except OSError as exc:
        raise RuntimeVolumeLayoutError(f"{binding.public_ref}在检查期间被删除或替换") from exc
    if (
        not stat.S_ISDIR(path_stat.st_mode)
        or descriptor_stat.st_dev != path_stat.st_dev
        or descriptor_stat.st_ino != path_stat.st_ino
    ):
        raise RuntimeVolumeLayoutError(f"{binding.public_ref}在检查期间被删除、替换或改为链接")


def validate_secure_directory_fd(
    descriptor: int,
    *,
    public_ref: str,
    owner_uid: int,
    owner_gid: int,
) -> None:
    """校验控制目录的类型、owner 与不可写边界。

    参数:
        descriptor（int）表示已经通过物理绑定校验的目录描述符。
        public_ref（str）表示错误信息使用的脱敏逻辑引用。
        owner_uid（int）表示必须精确匹配的数值 UID。
        owner_gid（int）表示必须精确匹配的数值 GID。
    """

    try:
        metadata = os.fstat(descriptor)
    except OSError as exc:
        raise RuntimeVolumeLayoutError(f"{public_ref}目录描述符已经失效") from exc
    if not stat.S_ISDIR(metadata.st_mode):
        raise RuntimeVolumeLayoutError(f"{public_ref}不是目录")
    if metadata.st_uid != owner_uid or metadata.st_gid != owner_gid:
        raise RuntimeVolumeLayoutError(f"{public_ref}所有权不符合合同")
    if stat.S_IMODE(metadata.st_mode) & 0o7022:
        raise RuntimeVolumeLayoutError(f"{public_ref}不得允许组或其他用户写入，也不得设置特殊权限位")


def validate_parent_directory_chain(
    chain: OpenedDirectoryChain,
    *,
    trusted_owner_uid: int,
) -> None:
    """校验目标全部父目录不能被非可信用户替换。

    参数:
        chain（OpenedDirectoryChain）表示从文件系统根开始的开放目录链。
        trusted_owner_uid（int）表示除 POSIX root 外唯一允许拥有父目录的身份。

    安全:
        仅 root 或可信身份拥有的 sticky 可写父级可通过；其他组或全局可写父级一律拒绝。
    """

    trusted_owners = {0, trusted_owner_uid}
    for binding in chain.bindings[:-1]:
        try:
            metadata = os.fstat(binding.descriptor)
        except OSError as exc:
            raise RuntimeVolumeLayoutError(f"{binding.public_ref}父级描述符已经失效") from exc
        mode = stat.S_IMODE(metadata.st_mode)
        if metadata.st_uid not in trusted_owners:
            raise RuntimeVolumeLayoutError(f"{binding.public_ref}父级所有者不受信任")
        if mode & 0o022 and not (mode & stat.S_ISVTX and metadata.st_uid in trusted_owners):
            raise RuntimeVolumeLayoutError(f"{binding.public_ref}父级不得允许非 sticky 的组或其他用户写入")


def validate_directory_fd(
    descriptor: int,
    *,
    public_ref: str,
    owner_uid: int,
    owner_gid: int,
    mode: int,
) -> None:
    """在开放描述符上校验目录类型、owner 与精确权限。

    参数:
        descriptor（int）表示不跟随链接打开的目录描述符。
        public_ref（str）表示稳定错误使用的逻辑相对目录引用。
        owner_uid（int）表示必须精确匹配的数值 UID。
        owner_gid（int）表示必须精确匹配的数值 GID。
        mode（int）表示必须精确匹配的 POSIX 权限位。
    """

    metadata = os.fstat(descriptor)
    if not stat.S_ISDIR(metadata.st_mode):
        raise RuntimeVolumeLayoutError(f"{public_ref}类型非法")
    if metadata.st_uid != owner_uid or metadata.st_gid != owner_gid:
        raise RuntimeVolumeLayoutError(f"{public_ref}所有权不符合合同")
    if stat.S_IMODE(metadata.st_mode) != mode:
        raise RuntimeVolumeLayoutError(f"{public_ref}权限不符合合同")


def close_unique_fds(descriptors: Iterable[int]) -> None:
    """尽力关闭调用方拥有的全部唯一文件描述符，不遮蔽主异常。

    参数:
        descriptors（Iterable[int]）表示允许去重后逐一关闭的描述符集合。
    """

    seen: set[int] = set()
    for descriptor in descriptors:
        if descriptor in seen:
            continue
        seen.add(descriptor)
        with suppress(OSError):
            os.close(descriptor)


__all__ = [
    "DirectoryBinding",
    "OpenedDirectoryChain",
    "RuntimeVolumeLayoutError",
    "close_unique_fds",
    "effective_uid",
    "open_absolute_directory_chain",
    "open_child_directory",
    "open_instance_root",
    "require_posix_directory_fd_support",
    "validate_absolute_directory_path",
    "validate_directory_binding",
    "validate_directory_fd",
    "validate_parent_directory_chain",
    "validate_secure_directory_fd",
]
