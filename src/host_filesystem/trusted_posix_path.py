"""从根目录逐层绑定固定 Linux 路径，并核对文件读取前后的名字与元数据。"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from host_filesystem.file_identity import same_file_snapshot_v1

_READ_CHUNK_BYTES: Final[int] = 65_536


@dataclass(frozen=True, slots=True)
class _DirectoryBindingV1:
    """一层目录句柄及其在已打开父目录中的稳定名字绑定。"""

    parent_fd: int | None
    name: str
    descriptor: int
    snapshot: os.stat_result


@dataclass(frozen=True, slots=True)
class _ApprovedTmpParentBindingV1(_DirectoryBindingV1):
    """仅由批准隔离根入口绑定的精确 /tmp 父目录，不供普通目录打开复用。"""


@dataclass(slots=True)
class _ApprovedRootLifetimeV1:
    """跟随批准根上下文关闭而失效，避免已关闭句柄编号被复用后恢复旧能力。"""

    active: bool = True


@dataclass(frozen=True, slots=True)
class TrustedRootDirectoryV1:
    """保持 root 祖先打开；除显式批准根的 /tmp 外禁止组和其他用户写入，不持有文件系统锁。"""

    descriptor: int
    bindings: tuple[_DirectoryBindingV1, ...]
    _approved_root_lifetime: _ApprovedRootLifetimeV1 | None = None


@dataclass(frozen=True, slots=True)
class ApprovedIsolatedRootV1:
    """部署持有的批准隔离根及全部稳定祖先句柄，仅在打开它的上下文存续时可用。"""

    path: Path
    directory: TrustedRootDirectoryV1


@contextmanager
def open_approved_isolated_root_v1(path: Path) -> Iterator[ApprovedIsolatedRootV1]:
    """保持批准根及可信祖先打开；临时验证另允许精确 root:root 1777 的 /tmp。

    参数:
        path（Path）表示部署预先批准的持久目录，或 /tmp 直接子目录；批准根须为 root:root 且无组或其他用户写权限。

    产出:
        ApprovedIsolatedRootV1: 供隔离部署在整个使用期间持有的可信根能力。
    """

    _require_posix_path_v1(path)
    components = PurePosixPath(path.as_posix()).parts
    temporary_root = components[:2] == ("/", "tmp")
    if len(components) < 2 or temporary_root and len(components) != 3:
        raise OSError("批准隔离根必须是可信持久目录或 /tmp 的直接子目录")
    bindings: list[_DirectoryBindingV1] = []
    lifetime = _ApprovedRootLifetimeV1()
    try:
        root = _open_directory_v1(None, "/")
        bindings.append(root)
        parent = root
        for index, name in enumerate(components[1:], start=1):
            parent = (_open_approved_tmp_parent_v1(parent.descriptor) if temporary_root and index == 1
                      else _open_directory_v1(parent.descriptor, name))
            bindings.append(parent)
        capability = ApprovedIsolatedRootV1(
            path, TrustedRootDirectoryV1(parent.descriptor, tuple(bindings), lifetime)
        )
        yield capability
        verify_approved_isolated_root_v1(capability)
    finally:
        lifetime.active = False
        for binding in reversed(bindings):
            with suppress(OSError):
                os.close(binding.descriptor)


def verify_approved_isolated_root_v1(root: ApprovedIsolatedRootV1) -> None:
    """复核仍处于打开上下文中的批准根，以及 /tmp 和根目录的身份、名字与权限。

    参数:
        root（ApprovedIsolatedRootV1）表示部署持有的批准根能力，不能用路径字符串替代。
    """

    if not isinstance(root, ApprovedIsolatedRootV1):
        raise OSError("批准隔离根句柄无效")
    verify_trusted_root_directory_v1(root.directory)


def read_trusted_root_regular_v1(
    path: Path,
    *,
    mode: int,
    maximum_bytes: int,
    approved_root: ApprovedIsolatedRootV1 | None = None,
    allow_empty: bool = False,
) -> bytes:
    """从无链接 root 祖先链稳定读取 root:root、精确 mode、单链接普通文件。

    参数:
        path（Path）表示需要逐级绑定到根目录的词法规范 POSIX 绝对路径。
        mode（int）表示叶文件必须逐位匹配的 POSIX 权限模式。
        maximum_bytes（int）表示允许稳定读取的严格正字节上限。
        approved_root（ApprovedIsolatedRootV1 | None）表示隔离部署保持打开的批准根；省略时保留生产祖先规则。
        allow_empty（bool）表示调用方已核实该固定文件允许为空，文件身份检查不变。

    返回:
        bytes: 从同一稳定文件描述符有界读取的完整原始字节。
    """

    with open_trusted_root_parent_v1(path, approved_root=approved_root) as (parent, leaf):
        return read_trusted_root_regular_at_v1(
            parent,
            leaf,
            mode=mode,
            maximum_bytes=maximum_bytes,
            allow_empty=allow_empty,
        )


def read_trusted_root_regular_at_v1(
    parent: TrustedRootDirectoryV1,
    leaf: str,
    *,
    mode: int,
    maximum_bytes: int,
    allow_empty: bool = False,
) -> bytes:
    """在已固定的可信父目录下稳定读取精确权限的 root 普通文件。

    参数:
        parent（TrustedRootDirectoryV1）表示保持全部 root 祖先目录打开的可信父链。
        leaf（str）表示父目录下不含路径分隔符的精确叶文件名。
        mode（int）表示叶文件必须逐位匹配的 POSIX 权限模式。
        maximum_bytes（int）表示允许稳定读取的严格正字节上限。
        allow_empty（bool）表示调用方已经核实该固定文件允许为空。

    返回:
        bytes: 读取前后名字、句柄与元数据均未变化的完整文件字节。
    """

    _require_trusted_parent_and_leaf_v1(parent, leaf)
    verify_trusted_root_directory_v1(parent)
    descriptor, before = _open_regular_at_v1(
        parent.descriptor,
        leaf,
        mode=mode,
        maximum_bytes=maximum_bytes,
        exact_mode=True,
        allow_empty=allow_empty,
    )
    try:
        payload = _read_exact_v1(descriptor, before.st_size)
        _verify_open_regular_v1(
            parent.descriptor,
            leaf,
            descriptor,
            before,
            mode=mode,
            maximum_bytes=maximum_bytes,
            exact_mode=True,
            allow_empty=allow_empty,
        )
        verify_trusted_root_directory_v1(parent)
        return payload
    finally:
        os.close(descriptor)


def digest_trusted_root_executable_v1(
    path: Path,
    *,
    maximum_bytes: int,
    approved_root: ApprovedIsolatedRootV1 | None = None,
) -> str:
    """稳定流式摘要 root:root、不可组/全局写且至少一位可执行的真实普通文件。

    参数:
        path（Path）表示解析真实路径后需要逐级绑定的可执行文件绝对路径。
        maximum_bytes（int）表示允许流式摘要的严格正字节上限。
        approved_root（ApprovedIsolatedRootV1 | None）表示隔离部署的批准根；此时不消解路径中的符号链接。

    返回:
        str: 读取前后身份未变化时计算出的带 ``sha256:`` 前缀摘要。
    """

    resolved = Path(os.path.realpath(path)) if approved_root is None else path
    with open_trusted_root_parent_v1(resolved, approved_root=approved_root) as (parent, leaf):
        descriptor, before = _open_regular_at_v1(
            parent.descriptor,
            leaf,
            mode=0,
            maximum_bytes=maximum_bytes,
            exact_mode=False,
        )
        try:
            permissions = stat.S_IMODE(before.st_mode)
            if permissions & 0o022 or not permissions & 0o111:
                raise OSError("固定 executable 权限无效")
            digest = hashlib.sha256()
            remaining = before.st_size
            while remaining:
                chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, remaining))
                if not chunk:
                    raise OSError("固定 executable 提前结束")
                digest.update(chunk)
                remaining -= len(chunk)
            if os.read(descriptor, 1):
                raise OSError("固定 executable 在读取期间增长")
            _verify_open_regular_v1(
                parent.descriptor,
                leaf,
                descriptor,
                before,
                mode=0,
                maximum_bytes=maximum_bytes,
                exact_mode=False,
            )
            return "sha256:" + digest.hexdigest()
        finally:
            os.close(descriptor)


@contextmanager
def open_trusted_root_parent_v1(
    path: Path,
    *,
    approved_root: ApprovedIsolatedRootV1 | None = None,
) -> Iterator[tuple[TrustedRootDirectoryV1, str]]:
    """从根到父目录逐层打开并保持句柄；正常退出时按该顺序复核，最后反序关闭。

    参数:
        path（Path）表示需要拆分为可信父链和单层叶名的词法规范 POSIX 绝对路径。
        approved_root（ApprovedIsolatedRootV1 | None）表示允许复用的已打开隔离根；目标必须严格位于该根之下。

    产出:
        tuple[TrustedRootDirectoryV1, str]: 保持祖先句柄打开的父链与未打开叶文件名。
    """

    _require_posix_path_v1(path)
    components = PurePosixPath(path.as_posix()).parts
    if len(components) < 2:
        raise OSError("固定路径不得指向根目录")
    inherited: tuple[_DirectoryBindingV1, ...] = ()
    lifetime: _ApprovedRootLifetimeV1 | None = None
    bindings: list[_DirectoryBindingV1] = []
    try:
        if approved_root is None:
            root = _open_directory_v1(None, "/")
            bindings.append(root)
            parent_fd = root.descriptor
            descendants = components[1:-1]
        else:
            verify_approved_isolated_root_v1(approved_root)
            try:
                relative = PurePosixPath(path.as_posix()).relative_to(PurePosixPath(approved_root.path.as_posix()))
            except ValueError:
                raise OSError("固定路径不在批准隔离根内") from None
            if not relative.parts:
                raise OSError("固定路径不得指向批准隔离根")
            parent_fd = approved_root.directory.descriptor
            inherited = approved_root.directory.bindings
            lifetime = approved_root.directory._approved_root_lifetime
            descendants = relative.parts[:-1]
        for index, component in enumerate(descendants):
            binding = _open_directory_v1(parent_fd, component, traverse_only=index + 1 < len(descendants))
            bindings.append(binding)
            parent_fd = binding.descriptor
        parent = TrustedRootDirectoryV1(parent_fd, inherited + tuple(bindings), lifetime)
        yield parent, components[-1]
        verify_trusted_root_directory_v1(parent)
    finally:
        for binding in reversed(bindings):
            with suppress(OSError):
                os.close(binding.descriptor)


def verify_trusted_root_directory_v1(parent: TrustedRootDirectoryV1) -> None:
    """按根到父目录的顺序复核名字绑定、root 所有权及禁止组和其他用户写入的权限。

    参数:
        parent（TrustedRootDirectoryV1）表示按根目录到叶父目录排列、需要逐项复核的打开句柄链。
    """

    if not isinstance(parent, TrustedRootDirectoryV1):
        raise OSError("固定父目录句柄无效")
    if parent._approved_root_lifetime is not None and not parent._approved_root_lifetime.active:
        raise OSError("批准隔离根上下文已经关闭")
    _verify_directory_bindings_v1(parent.bindings)


def _require_posix_path_v1(path: Path) -> None:
    """检查 POSIX 打开标志及绝对 Path 表示；拒绝上级目录片段，不恢复 Path 构造前的原始拼写。"""

    required = ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK")
    if os.name != "posix" or any(not hasattr(os, name) for name in required):
        raise OSError("固定路径校验只支持 POSIX")
    if (
        not isinstance(path, Path)
        or not PurePosixPath(path.as_posix()).is_absolute()
        or any(item in {"", ".", ".."} for item in PurePosixPath(path.as_posix()).parts[1:])
    ):
        raise OSError("固定路径不是词法规范绝对路径")


def directory_open_flags_v1(*, traverse_only: bool) -> int:
    """仅定位中间层时无需列举目录，直接父目录保留读取与同步能力。"""
    access = getattr(os, "O_PATH", os.O_RDONLY) if traverse_only else os.O_RDONLY
    return access | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _open_directory_v1(parent_fd: int | None, name: str, *, traverse_only: bool = False) -> _DirectoryBindingV1:
    """用名字与 O_NOFOLLOW 句柄绑定一层 root:root、禁止组和其他用户写入的目录。"""

    named = (
        os.stat(name, follow_symlinks=False)
        if parent_fd is None
        else os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    )
    flags = directory_open_flags_v1(traverse_only=traverse_only)
    descriptor = os.open(name, flags) if parent_fd is None else os.open(name, flags, dir_fd=parent_fd)
    try:
        opened = os.fstat(descriptor)
        _validate_directory_metadata_v1(opened)
        if not os.path.samestat(named, opened):
            raise OSError("固定祖先目录身份无效")
        return _DirectoryBindingV1(parent_fd, name, descriptor, opened)
    except BaseException:
        os.close(descriptor)
        raise


def _open_approved_tmp_parent_v1(root_fd: int) -> _ApprovedTmpParentBindingV1:
    """只从已打开的 / 绑定精确 /tmp，例外不传入普通目录打开或调用方开关。"""

    named = os.stat("tmp", dir_fd=root_fd, follow_symlinks=False)
    descriptor = os.open("tmp", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root_fd)
    try:
        opened = os.fstat(descriptor)
        _validate_approved_tmp_parent_metadata_v1(opened)
        if not os.path.samestat(named, opened):
            raise OSError("批准隔离根的 /tmp 身份无效")
        return _ApprovedTmpParentBindingV1(root_fd, "tmp", descriptor, opened)
    except BaseException:
        os.close(descriptor)
        raise


def _validate_approved_tmp_parent_metadata_v1(value: os.stat_result) -> None:
    """批准隔离根的共享父目录只接受 root:root、精确 1777 的真实目录。"""

    if (
        not stat.S_ISDIR(value.st_mode)
        or value.st_uid != 0
        or value.st_gid != 0
        or stat.S_IMODE(value.st_mode) != 0o1777
    ):
        raise OSError("批准隔离根的 /tmp 身份无效")


def _open_regular_at_v1(
    parent_fd: int,
    leaf: str,
    *,
    mode: int,
    maximum_bytes: int,
    exact_mode: bool,
    allow_empty: bool = False,
) -> tuple[int, os.stat_result]:
    """在可信父句柄下打开普通文件并绑定打开前的名字身份。"""

    if maximum_bytes <= 0 or type(allow_empty) is not bool:
        raise OSError("固定文件容量上限无效")
    named = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    # 叶文件尚未完成类型验证；非阻塞打开避免被 FIFO 写端永久拖住。
    descriptor = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent_fd)
    try:
        opened = os.fstat(descriptor)
        _validate_regular_v1(
            opened,
            mode=mode,
            maximum_bytes=maximum_bytes,
            exact_mode=exact_mode,
            allow_empty=allow_empty,
        )
        if not os.path.samestat(named, opened):
            raise OSError("固定文件名字与句柄不一致")
        return descriptor, opened
    except BaseException:
        os.close(descriptor)
        raise


def _verify_open_regular_v1(
    parent_fd: int,
    leaf: str,
    descriptor: int,
    before: os.stat_result,
    *,
    mode: int,
    maximum_bytes: int,
    exact_mode: bool,
    allow_empty: bool = False,
) -> None:
    """复核读取后句柄与名字的稳定元数据字段；比较范围由共享文件快照原语定义。"""

    opened_after = os.fstat(descriptor)
    named_after = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    _validate_regular_v1(
        opened_after,
        mode=mode,
        maximum_bytes=maximum_bytes,
        exact_mode=exact_mode,
        allow_empty=allow_empty,
    )
    if (
        not same_file_snapshot_v1(before, opened_after)
        or not same_file_snapshot_v1(opened_after, named_after)
    ):
        raise OSError("固定文件在读取期间变化")


def _validate_regular_v1(
    value: os.stat_result,
    *,
    mode: int,
    maximum_bytes: int,
    exact_mode: bool,
    allow_empty: bool = False,
) -> None:
    """要求 root:root 单链接有界普通文件；默认非空，权限按精确模式或禁止组和其他用户写入核对。"""

    permissions = stat.S_IMODE(value.st_mode)
    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_nlink != 1
        or value.st_uid != 0
        or value.st_gid != 0
        or not (0 if allow_empty else 1) <= value.st_size <= maximum_bytes
        or exact_mode
        and permissions != mode
        or not exact_mode
        and permissions & 0o022
    ):
        raise OSError("固定 root 文件身份无效")


def _read_exact_v1(descriptor: int, expected_size: int) -> bytes:
    """按打开时长度有界读取，并用额外一字节拒绝增长。"""

    chunks: list[bytes] = []
    remaining = expected_size
    while remaining:
        chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, remaining))
        if not chunk:
            raise OSError("固定文件提前结束")
        chunks.append(chunk)
        remaining -= len(chunk)
    if os.read(descriptor, 1):
        raise OSError("固定文件在读取期间增长")
    return b"".join(chunks)


def _verify_directory_bindings_v1(bindings: tuple[_DirectoryBindingV1, ...]) -> None:
    """按保存顺序核对祖先名字绑定、设备、inode、权限和所有权；不比较目录时间或持有互斥锁。"""

    for binding in bindings:
        opened = os.fstat(binding.descriptor)
        named = (
            os.stat("/", follow_symlinks=False)
            if binding.parent_fd is None
            else os.stat(binding.name, dir_fd=binding.parent_fd, follow_symlinks=False)
        )
        if isinstance(binding, _ApprovedTmpParentBindingV1):
            _validate_approved_tmp_parent_metadata_v1(opened)
        else:
            _validate_directory_metadata_v1(opened)
        if any(
            getattr(binding.snapshot, field) != getattr(opened, field)
            for field in ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid")
        ) or not os.path.samestat(opened, named):
            raise OSError("固定祖先目录在操作期间变化")


def _validate_directory_metadata_v1(value: os.stat_result) -> None:
    """要求祖先目录为 root:root，且组和其他用户均不可写。"""

    if not stat.S_ISDIR(value.st_mode) or value.st_uid != 0 or value.st_gid != 0 or stat.S_IMODE(value.st_mode) & 0o022:
        raise OSError("固定祖先目录身份无效")


def _require_trusted_parent_and_leaf_v1(parent: TrustedRootDirectoryV1, leaf: str) -> None:
    """拒绝脱离可信父句柄的空名字、路径片段和特殊目录名字。"""

    if (
        not isinstance(parent, TrustedRootDirectoryV1)
        or not isinstance(leaf, str)
        or not leaf
        or leaf in {".", ".."}
        or "/" in leaf
        or "\x00" in leaf
    ):
        raise OSError("固定叶文件名字无效")


__all__ = [
    "ApprovedIsolatedRootV1",
    "TrustedRootDirectoryV1",
    "digest_trusted_root_executable_v1",
    "open_approved_isolated_root_v1",
    "open_trusted_root_parent_v1",
    "read_trusted_root_regular_at_v1",
    "read_trusted_root_regular_v1",
    "verify_approved_isolated_root_v1",
    "verify_trusted_root_directory_v1",
]
