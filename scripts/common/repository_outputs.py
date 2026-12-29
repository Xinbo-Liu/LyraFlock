"""安全读取并以可恢复事务发布仓库内生成器输出。

调用方只提供仓库根、仓库相对路径和完整文本。本模块逐级拒绝符号链接、junction、其他 Windows
reparse point、越界解析和非普通目标；写入与受控删除在提交前保留同目录回滚材料，并在提交前后
复核目录与文件身份。
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol

from scripts.common.descriptor_io import write_all_bytes
from scripts.common.file_identity import is_filesystem_link_or_reparse_point


class RepositoryOutputPathError(ValueError):
    """表示生成输出无法证明保持可信路径与稳定文件状态。"""


_WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _WINDOWS_FILE_LIST_DIRECTORY = 0x00000001
    _WINDOWS_FILE_READ_ATTRIBUTES = 0x00000080
    _WINDOWS_FILE_SHARE_READ = 0x00000001
    _WINDOWS_FILE_SHARE_WRITE = 0x00000002
    _WINDOWS_OPEN_EXISTING = 3
    _WINDOWS_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _WINDOWS_INVALID_HANDLE_VALUE = int(ctypes.c_void_p(-1).value)

    _windows_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _windows_create_file = _windows_kernel32.CreateFileW
    _windows_create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    _windows_create_file.restype = wintypes.HANDLE
    _windows_close_handle = _windows_kernel32.CloseHandle
    _windows_close_handle.argtypes = (wintypes.HANDLE,)
    _windows_close_handle.restype = wintypes.BOOL

    def _open_windows_repository_directory(path: Path) -> int:
        """以禁止共享删除的原生句柄固定一个 Windows 真实目录。"""

        handle = _windows_create_file(
            str(path),
            _WINDOWS_FILE_LIST_DIRECTORY | _WINDOWS_FILE_READ_ATTRIBUTES,
            _WINDOWS_FILE_SHARE_READ | _WINDOWS_FILE_SHARE_WRITE,
            None,
            _WINDOWS_OPEN_EXISTING,
            _WINDOWS_FILE_FLAG_BACKUP_SEMANTICS | _WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if int(handle) == _WINDOWS_INVALID_HANDLE_VALUE:
            raise RepositoryOutputPathError(
                f"Windows 无法固定生成输出目录: {path}"
            ) from ctypes.WinError(ctypes.get_last_error())
        try:
            return msvcrt.open_osfhandle(int(handle), os.O_RDONLY)
        except BaseException as error:
            _windows_close_handle(handle)
            raise RepositoryOutputPathError(
                f"Windows 生成输出目录句柄无法绑定描述符: {path}"
            ) from error

else:

    def _open_windows_repository_directory(path: Path) -> int:
        """拒绝在非 Windows 平台误用 Windows 目录固定入口。"""

        raise RepositoryOutputPathError(f"当前平台不支持 Windows 目录句柄: {path}")


@dataclass(slots=True)
class _RepositoryMutationParent:
    """保持仓库根到目标父目录的已验证句柄链并承载路径变更。"""

    relative_path: Path
    directory_paths: tuple[Path, ...]
    directory_identities: tuple[os.stat_result, ...]
    descriptors: tuple[int, ...]
    directory_fd: int | None

    @property
    def parent_path(self) -> Path:
        """返回最终父目录的词法绝对路径。"""

        return self.directory_paths[-1]

    def require_current(self) -> None:
        """复核句柄对象及其当前词法路径仍为绑定时的完整目录链。"""

        for path, expected, descriptor in zip(
            self.directory_paths,
            self.directory_identities,
            self.descriptors,
            strict=True,
        ):
            opened = os.fstat(descriptor)
            if not stat.S_ISDIR(opened.st_mode) or not os.path.samestat(expected, opened):
                raise RepositoryOutputPathError(
                    f"生成输出目录句柄身份变化: {self.relative_path.as_posix()}"
                )
            if os.name == "nt" and (
                getattr(opened, "st_file_attributes", 0)
                & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise RepositoryOutputPathError(
                    f"生成输出目录句柄不得是 reparse point: {self.relative_path.as_posix()}"
                )
            try:
                current = os.lstat(path)
            except OSError as error:
                raise RepositoryOutputPathError(
                    f"生成输出目录路径无法复核: {self.relative_path.as_posix()}"
                ) from error
            if (
                not stat.S_ISDIR(current.st_mode)
                or is_filesystem_link_or_reparse_point(path)
                or not os.path.samestat(opened, current)
            ):
                raise RepositoryOutputPathError(
                    f"生成输出目录路径已被替换: {self.relative_path.as_posix()}"
                )

    def stat_entry(self, name: str) -> os.stat_result:
        """经固定父目录观察一个不跟随链接的直接子项。"""

        self._require_child_name(name)
        self.require_current()
        if self.directory_fd is not None:
            current = os.stat(name, dir_fd=self.directory_fd, follow_symlinks=False)
        else:
            current = os.lstat(self.parent_path / name)
        self.require_current()
        return current

    def open_entry(self, name: str, flags: int, mode: int) -> int:
        """经固定父目录打开或独占创建一个直接子项。"""

        self._require_child_name(name)
        self.require_current()
        if self.directory_fd is not None:
            return os.open(name, flags, mode, dir_fd=self.directory_fd)
        return os.open(self.parent_path / name, flags, mode)

    def replace_entry(self, source_name: str, destination_name: str) -> None:
        """在同一固定父目录内原子替换一个直接子项。"""

        self._require_child_name(source_name)
        self._require_child_name(destination_name)
        self.require_current()
        if self.directory_fd is not None:
            os.rename(
                source_name,
                destination_name,
                src_dir_fd=self.directory_fd,
                dst_dir_fd=self.directory_fd,
            )
        else:
            os.replace(
                self.parent_path / source_name,
                self.parent_path / destination_name,
            )
        self.require_current()

    def unlink_entry(self, name: str) -> None:
        """经固定父目录删除一个直接子项。"""

        self._require_child_name(name)
        self.require_current()
        if self.directory_fd is not None:
            os.unlink(name, dir_fd=self.directory_fd)
        else:
            os.unlink(self.parent_path / name)
        self.require_current()

    @staticmethod
    def _require_child_name(name: str) -> None:
        """要求 mutation 只能接收不含目录层级的单一名称。"""

        candidate = Path(name)
        if candidate.name != name or name in {"", ".", ".."}:
            raise RepositoryOutputPathError(f"生成输出 mutation 子项名称非法: {name}")


def _require_posix_repository_mutation_support() -> None:
    """确认 POSIX 平台完整提供目录描述符变更所需能力。"""

    supports_dir_fd: Collection[object] = getattr(os, "supports_dir_fd", frozenset())
    supports_follow_symlinks: Collection[object] = getattr(
        os,
        "supports_follow_symlinks",
        frozenset(),
    )
    if (
        not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or any(
            function not in supports_dir_fd
            for function in (os.open, os.stat, os.rename, os.unlink)
        )
        or os.stat not in supports_follow_symlinks
    ):
        raise RepositoryOutputPathError("当前平台缺少仓库输出所需的 POSIX 目录描述符能力")


@contextmanager
def _bind_repository_mutation_parent(
    root: Path,
    relative_path: Path,
    *,
    expected_parent_identity: os.stat_result | None = None,
) -> Iterator[_RepositoryMutationParent]:
    """从可信仓库根逐级固定目标父目录，供一次 mutation 生命周期独占使用。"""

    target = validate_repository_output_path(root, relative_path)
    lexical_root = Path(os.path.abspath(root))
    directory_paths = [lexical_root]
    current = lexical_root
    for part in relative_path.parts[:-1]:
        current /= part
        directory_paths.append(current)
    directory_identities = tuple(os.lstat(path) for path in directory_paths)
    if expected_parent_identity is not None and not os.path.samestat(
        expected_parent_identity,
        directory_identities[-1],
    ):
        raise RepositoryOutputPathError(
            f"生成输出父目录在 mutation 前被替换: {relative_path.as_posix()}"
        )
    if target.parent != directory_paths[-1]:
        raise RepositoryOutputPathError(
            f"生成输出 mutation 父目录锚定异常: {relative_path.as_posix()}"
        )

    descriptors: list[int] = []
    try:
        if os.name == "nt":
            for path in directory_paths:
                descriptors.append(_open_windows_repository_directory(path))
            directory_fd: int | None = None
        else:
            _require_posix_repository_mutation_support()
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
            descriptors.append(os.open(directory_paths[0], flags))
            for part in relative_path.parts[:-1]:
                descriptors.append(os.open(part, flags, dir_fd=descriptors[-1]))
            directory_fd = descriptors[-1]
        parent = _RepositoryMutationParent(
            relative_path=relative_path,
            directory_paths=tuple(directory_paths),
            directory_identities=directory_identities,
            descriptors=tuple(descriptors),
            directory_fd=directory_fd,
        )
        parent.require_current()
        yield parent
    finally:
        for descriptor in reversed(descriptors):
            with suppress(OSError):
                os.close(descriptor)


class _BoundedReader(Protocol):
    """声明文件消费依赖的有界顺序读取能力。"""

    def read(self, size: int) -> bytes:
        """读取一段有界输入。

        参数:
            size（int）表示本次允许读取的最大字节数。

        返回:
            bytes: 不超过上限的下一段字节；到达 EOF 时为空。
        """
        ...


def validate_repository_output_path(
    root: Path,
    relative_path: Path,
    *,
    create_parents: bool = False,
    require_existing: bool = False,
) -> Path:
    """验证一个生成输出路径及其仓库内父链。

    参数:
        root（Path）表示可信仓库根。
        relative_path（Path）表示不含点段的仓库相对输出路径。
        create_parents（bool）表示是否逐级创建缺失父目录并立即复核。
        require_existing（bool）表示目标缺失时是否抛出 ``FileNotFoundError``。

    返回:
        Path: 保持词法仓库根锚定且已经验证的目标路径。

    异常:
        RepositoryOutputPathError: 根、父链或目标含链接、reparse point、越界解析或错误文件类型。
        FileNotFoundError: 不创建父目录时父链缺失，或要求目标存在但目标缺失。
        OSError: 元数据读取或目录创建失败时原样传播。
    """

    lexical_root = Path(os.path.abspath(root))
    if (
        not os.path.lexists(lexical_root)
        or is_filesystem_link_or_reparse_point(lexical_root)
        or not lexical_root.is_dir()
    ):
        raise RepositoryOutputPathError("仓库输出根必须是无链接真实目录")
    resolved_root = lexical_root.resolve(strict=True)
    if (
        relative_path.is_absolute()
        or not relative_path.parts
        or any(part in {"", ".", ".."} for part in relative_path.parts)
    ):
        raise RepositoryOutputPathError(f"生成输出不是安全仓库相对路径: {relative_path}")

    current = lexical_root
    for part in relative_path.parts[:-1]:
        current /= part
        if not os.path.lexists(current):
            if not create_parents:
                raise FileNotFoundError(current)
            current.mkdir()
        if is_filesystem_link_or_reparse_point(current) or not current.is_dir():
            raise RepositoryOutputPathError(f"生成输出父链不是无链接真实目录: {relative_path.as_posix()}")
        _require_resolved_below(current, resolved_root, relative_path)

    target = lexical_root / relative_path
    if not os.path.lexists(target):
        if require_existing:
            raise FileNotFoundError(target)
        return target
    if is_filesystem_link_or_reparse_point(target):
        raise RepositoryOutputPathError(f"生成输出目标不得是链接或 reparse point: {relative_path.as_posix()}")
    status = os.lstat(target)
    if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
        raise RepositoryOutputPathError(f"生成输出目标必须是单链接普通文件: {relative_path.as_posix()}")
    _require_resolved_below(target, resolved_root, relative_path)
    return target


def read_repository_text_file(
    root: Path,
    relative_path: Path,
    *,
    encoding: str = "utf-8",
) -> str | None:
    """稳定读取一个生成输出，保留原始文本换行；目标缺失时返回空值。

    参数:
        root（Path）表示生成输出所属的可信仓库根。
        relative_path（Path）表示不含点段的仓库相对输出路径。
        encoding（str）表示严格解码文件内容所用的字符集。

    返回:
        str | None: 目标存在时返回内容状态与身份复核后的完整文本，目标缺失时返回 ``None``。

    异常:
        RepositoryOutputPathError: 根、父链、目标或读取期间状态不安全。
        OSError: 文件元数据查询、打开或读取失败时原样传播。
        UnicodeError: 文件内容无法按 ``encoding`` 严格解码。
    """

    from scripts.common.stable_file_input import StableFileInputError, StableFileReader, consume_stable_regular_file

    try:
        target = validate_repository_output_path(
            root,
            relative_path,
            require_existing=True,
        )
    except FileNotFoundError:
        return None

    try:
        content = consume_stable_regular_file(
            target,
            max_bytes=max(1, os.lstat(target).st_size),
            allow_empty=True,
            consumer=StableFileReader.read_all,
        )
    except StableFileInputError as exc:
        if isinstance(exc.__cause__, OSError):
            raise exc.__cause__ from None
        raise RepositoryOutputPathError(
            f"生成输出无法稳定读取 {relative_path.as_posix()!r}: {exc}"
        ) from exc
    return content.decode(encoding)


def read_required_repository_text_file(
    root: Path,
    relative_path: Path,
    *,
    encoding: str = "utf-8",
) -> str:
    """读取一个必须存在的仓库内无链接普通文本文件。

    参数:
        root（Path）表示可信仓库根。
        relative_path（Path）表示不含点段的仓库相对文件路径。
        encoding（str）表示文本编码。

    返回:
        str: 已经完成父链、目标身份和单链接普通文件复核的文本。

    异常:
        FileNotFoundError: 目标文件不存在。
        RepositoryOutputPathError: 父链或目标无法证明安全。
        OSError: 文件系统读取失败时原样传播。
        UnicodeError: 文件内容不符合指定编码时原样传播。
    """

    content = read_repository_text_file(
        root,
        relative_path,
        encoding=encoding,
    )
    if content is None:
        raise FileNotFoundError(root / relative_path)
    return content


def write_repository_text_file(
    root: Path,
    relative_path: Path,
    content: str,
    *,
    encoding: str = "utf-8",
) -> None:
    """经安全父链把完整文本原子发布到一个生成输出路径。

    参数:
        root（Path）表示生成输出所属的可信仓库根。
        relative_path（Path）表示不含点段的仓库相对输出路径。
        content（str）表示需要完整替换目标的生成文本。
        encoding（str）表示将生成文本编码为字节时使用的字符集。

    副作用:
        在目标同目录创建独占临时文件，刷盘后经身份复核原子替换目标；失败时清理可确定未提交的
        本次材料，effect 无法唯一判定时保留恢复现场。

    异常:
        RepositoryOutputPathError: 输出路径不安全，或父目录、临时文件、原目标在发布期间发生身份变化。
        OSError: 父目录创建、元数据查询、临时文件写入刷盘或原子替换失败时原样传播。
        UnicodeError: ``content`` 无法按 ``encoding`` 编码时原样传播。
    """

    write_repository_text_files(
        root,
        ((relative_path, content),),
        encoding=encoding,
    )


@dataclass(slots=True)
class _PreparedRepositoryOutput:
    """保存一次多输出发布在提交前拥有的目标、可选新内容与回滚副本。"""

    relative_path: Path
    target: Path
    parent_identity: os.stat_result
    original_identity: os.stat_result | None
    temporary_relative_path: Path | None
    temporary_identity: os.stat_result | None
    rollback_relative_path: Path | None
    rollback_identity: os.stat_result | None
    original_content_digest: str | None = None
    enforce_expected_current_bytes: bool = False
    expected_current_bytes: bytes | None = None
    published_bytes: bytes | None = None
    remove_target: bool = False
    published: bool = False
    # effect 身份无法闭合或回滚失败时必须留下恢复材料，不能由通用 finally 擦除现场。
    preserve_recovery_materials: bool = False


def write_repository_text_files(
    root: Path,
    outputs: Sequence[tuple[Path, str]],
    *,
    remove_paths: Sequence[Path] = (),
    expected_current_bytes: Mapping[Path, bytes | None] | None = None,
    input_guard: Callable[[], None] | None = None,
    encoding: str = "utf-8",
) -> None:
    """以预物化、顺序提交和身份受控回滚发布一组生成文本与删除项。

    参数:
        root（Path）表示全部生成输出所属的可信仓库根。
        outputs（Sequence[tuple[Path, str]]）表示不得重复的相对路径及完整文本；无写入时可为空。
        remove_paths（Sequence[Path]）表示必须存在且与写入路径互斥的受控删除目标；无删除时可为空。
        expected_current_bytes（Mapping[Path, bytes | None] | None）表示可选的乐观完整字节 CAS 预期值；
            提供时键集合必须与全部写入和删除目标完全一致，字节表示目标必须仍为该内容，空值表示
            目标必须仍不存在。映射会在发布前冻结，既有调用方省略时保持原身份事务语义。该检查会
            闭合稳定读取、内容状态和写后复核，但不宣称底层文件系统为非协作写者提供原子
            compare-and-replace。
        input_guard（Callable[[], None] | None）表示可选的外部输入稳定性复核；事务会在物化前、
            全部材料物化后且首次提交前、全部提交后分别调用。最后一次复核失败属于提交失败，已发布
            输出会进入同一受控回滚。
        encoding（str）表示全部文本共同使用的严格编码。

    副作用:
        全部新字节与既有目标回滚副本先写入并刷盘，随后先逐项替换写入目标、再删除受控目标；
        任一提交失败会按预先复制且身份闭合的回滚副本恢复已确认替换或删除的目标。effect 无法
        唯一判定或回滚失败时保留恢复材料并失败关闭。该协议提供进程内可恢复的全有或全无语义，
        不宣称多目录变更是单个文件系统原子操作。

    异常:
        ValueError: 写入与删除集合同时为空，任意路径重复，或 CAS 映射与事务目标不闭合时抛出。
        RepositoryOutputPathError: 路径、身份、提交或回滚无法证明安全时抛出。
        OSError: 临时物化、文件刷盘、替换或回滚失败时原样传播。
        UnicodeError: 任一文本无法按 ``encoding`` 编码时原样传播。
        BaseExceptionGroup: 提交失败后又无法安全回滚时，同时保留原失败与全部回滚失败。
    """

    frozen_outputs = tuple(outputs)
    frozen_remove_paths = tuple(remove_paths)
    if not frozen_outputs and not frozen_remove_paths:
        raise ValueError("生成输出事务不得为空")
    paths = tuple(relative_path for relative_path, _content in frozen_outputs) + frozen_remove_paths
    path_keys = tuple(os.path.normcase(os.fspath(relative_path)) for relative_path in paths)
    if len(set(path_keys)) != len(path_keys):
        raise ValueError("生成输出事务不得包含重复路径")
    frozen_expected_current_bytes = (
        None if expected_current_bytes is None else dict(expected_current_bytes)
    )
    if frozen_expected_current_bytes is not None:
        if frozenset(frozen_expected_current_bytes) != frozenset(paths):
            raise ValueError("生成输出 CAS 字节键集合必须与事务目标完全一致")
        if any(
            expected is not None and not isinstance(expected, bytes)
            for expected in frozen_expected_current_bytes.values()
        ):
            raise ValueError("生成输出 CAS 当前内容必须是 bytes 或 None")

    prepared: list[_PreparedRepositoryOutput] = []
    try:
        if input_guard is not None:
            input_guard()
        for relative_path, content in frozen_outputs:
            prepared.append(
                _prepare_repository_output(
                    root,
                    relative_path,
                    content,
                    enforce_expected_current_bytes=frozen_expected_current_bytes is not None,
                    expected_current_bytes=(
                        None
                        if frozen_expected_current_bytes is None
                        else frozen_expected_current_bytes[relative_path]
                    ),
                    encoding=encoding,
                )
            )
        for relative_path in frozen_remove_paths:
            prepared.append(
                _prepare_repository_removal(
                    root,
                    relative_path,
                    enforce_expected_current_bytes=frozen_expected_current_bytes is not None,
                    expected_current_bytes=(
                        None
                        if frozen_expected_current_bytes is None
                        else frozen_expected_current_bytes[relative_path]
                    ),
                )
            )
        if input_guard is not None:
            input_guard()
        for item in prepared:
            _commit_prepared_repository_output(root, item)
        if input_guard is not None:
            input_guard()
    except BaseException as error:
        rollback_errors: list[BaseException] = []
        for item in reversed(prepared):
            if not item.published:
                continue
            try:
                _rollback_prepared_repository_output(root, item)
            except BaseException as rollback_error:
                item.preserve_recovery_materials = True
                rollback_errors.append(rollback_error)
        if rollback_errors:
            raise BaseExceptionGroup(
                "生成输出事务提交与回滚均失败",
                [error, *rollback_errors],
            ) from None
        raise
    finally:
        for item in prepared:
            _cleanup_prepared_repository_output(root, item)


def _require_expected_existence(
    relative_path: Path,
    current_identity: os.stat_result | None,
    *,
    enforce_expected_current_bytes: bool,
    expected_current_bytes: bytes | None,
) -> None:
    """在物化事务材料前核对 CAS 要求的存在状态与可证明字节长度。

    参数:
        relative_path（Path）表示等待发布或删除的仓库相对目标。
        current_identity（os.stat_result | None）表示当前目标的可选身份快照。
        enforce_expected_current_bytes（bool）表示调用方是否启用了当前字节 CAS。
        expected_current_bytes（bytes | None）表示目标必须匹配的字节或缺失状态。

    异常:
        RepositoryOutputPathError: 当前存在状态或现存文件长度已经不符合 CAS 预期时抛出。
    """

    if not enforce_expected_current_bytes:
        return
    if expected_current_bytes is None:
        if current_identity is not None:
            raise RepositoryOutputPathError(
                f"生成输出当前存在状态与 CAS 预期不一致: {relative_path.as_posix()}"
            )
        return
    if current_identity is None or current_identity.st_size != len(expected_current_bytes):
        raise RepositoryOutputPathError(
            f"生成输出当前字节与 CAS 预期不一致: {relative_path.as_posix()}"
        )


def _prepare_repository_output(
    root: Path,
    relative_path: Path,
    content: str,
    *,
    enforce_expected_current_bytes: bool,
    expected_current_bytes: bytes | None,
    encoding: str,
) -> _PreparedRepositoryOutput:
    """验证目标并在同目录物化新字节与可选回滚副本。

    参数:
        root（Path）表示可信仓库根。
        relative_path（Path）表示当前输出的仓库相对路径。
        content（str）表示准备替换目标的完整文本。
        enforce_expected_current_bytes（bool）表示是否要求目标保持调用方冻结的 CAS 字节。
        expected_current_bytes（bytes | None）表示要求保留的当前字节或缺失状态。
        encoding（str）表示文本编码。

    返回:
        _PreparedRepositoryOutput: 尚未发布且拥有新临时文件与可选回滚副本的事务项。
    """

    target = validate_repository_output_path(root, relative_path, create_parents=True)
    original_identity = os.lstat(target) if os.path.lexists(target) else None
    _require_expected_existence(
        relative_path,
        original_identity,
        enforce_expected_current_bytes=enforce_expected_current_bytes,
        expected_current_bytes=expected_current_bytes,
    )
    parent_identity = os.lstat(target.parent)
    token = uuid.uuid4().hex
    temporary_relative_path = relative_path.with_name(f".{relative_path.name}.generated-{token}.tmp")
    published_bytes = content.encode(encoding)
    temporary_identity = _write_owned_temporary(
        root,
        temporary_relative_path,
        published_bytes,
        expected_parent_identity=parent_identity,
    )
    rollback_relative_path: Path | None = None
    rollback_identity: os.stat_result | None = None
    original_content_digest: str | None = None
    if original_identity is not None:
        try:
            rollback_relative_path, rollback_identity, original_content_digest = _prepare_repository_rollback(
                root,
                relative_path,
                target,
                original_identity,
                token=token,
                expected_parent_identity=parent_identity,
                enforce_expected_current_bytes=enforce_expected_current_bytes,
                expected_current_bytes=expected_current_bytes,
            )
        except BaseException:
            _remove_owned_temporary_file(
                root,
                temporary_relative_path,
                temporary_identity,
                expected_parent_identity=parent_identity,
            )
            raise
    return _PreparedRepositoryOutput(
        relative_path=relative_path,
        target=target,
        parent_identity=parent_identity,
        original_identity=original_identity,
        temporary_relative_path=temporary_relative_path,
        temporary_identity=temporary_identity,
        rollback_relative_path=rollback_relative_path,
        rollback_identity=rollback_identity,
        original_content_digest=original_content_digest,
        enforce_expected_current_bytes=enforce_expected_current_bytes,
        expected_current_bytes=expected_current_bytes,
        published_bytes=published_bytes,
    )


def _prepare_repository_removal(
    root: Path,
    relative_path: Path,
    *,
    enforce_expected_current_bytes: bool,
    expected_current_bytes: bytes | None,
) -> _PreparedRepositoryOutput:
    """冻结一个必须存在的删除目标，并在正式删除前物化可恢复副本。

    参数:
        root（Path）表示可信仓库根。
        relative_path（Path）表示本事务拥有且必须删除的现存仓库相对路径。
        enforce_expected_current_bytes（bool）表示是否要求目标保持调用方冻结的 CAS 字节。
        expected_current_bytes（bytes | None）表示要求保留的当前字节；删除目标不能期望缺失。

    返回:
        _PreparedRepositoryOutput: 没有新内容临时文件、但已经持有原目标回滚副本的删除事务项。
    """

    target = validate_repository_output_path(
        root,
        relative_path,
        require_existing=True,
    )
    original_identity = os.lstat(target)
    _require_expected_existence(
        relative_path,
        original_identity,
        enforce_expected_current_bytes=enforce_expected_current_bytes,
        expected_current_bytes=expected_current_bytes,
    )
    parent_identity = os.lstat(target.parent)
    rollback_relative_path, rollback_identity, original_content_digest = _prepare_repository_rollback(
        root,
        relative_path,
        target,
        original_identity,
        token=uuid.uuid4().hex,
        expected_parent_identity=parent_identity,
        enforce_expected_current_bytes=enforce_expected_current_bytes,
        expected_current_bytes=expected_current_bytes,
    )
    return _PreparedRepositoryOutput(
        relative_path=relative_path,
        target=target,
        parent_identity=parent_identity,
        original_identity=original_identity,
        temporary_relative_path=None,
        temporary_identity=None,
        rollback_relative_path=rollback_relative_path,
        rollback_identity=rollback_identity,
        original_content_digest=original_content_digest,
        enforce_expected_current_bytes=enforce_expected_current_bytes,
        expected_current_bytes=expected_current_bytes,
        remove_target=True,
    )


def _prepare_repository_rollback(
    root: Path,
    relative_path: Path,
    target: Path,
    original_identity: os.stat_result,
    *,
    token: str,
    expected_parent_identity: os.stat_result,
    enforce_expected_current_bytes: bool,
    expected_current_bytes: bytes | None,
) -> tuple[Path, os.stat_result, str]:
    """把稳定原目标复制到本事务唯一拥有的同目录回滚文件。

    参数:
        root（Path）表示可信仓库根。
        relative_path（Path）表示原目标及回滚文件共同所属的仓库相对目录。
        target（Path）表示已经通过父链与普通文件校验的原目标。
        original_identity（os.stat_result）表示准备阶段观察到的原目标身份和权限。
        token（str）表示本事务用于隔离临时文件名的高熵标识。
        expected_parent_identity（os.stat_result）表示本事务准备阶段绑定的最终父目录。
        enforce_expected_current_bytes（bool）表示是否同时核对调用方冻结的 CAS 字节。
        expected_current_bytes（bytes | None）表示现存目标必须匹配的当前字节。

    返回:
        tuple[Path, os.stat_result, str]: 回滚文件相对路径、创建后绑定的文件身份，以及从同一次
        稳定读取形成的原目标内容摘要。
    """

    rollback_relative_path = relative_path.with_name(f".{relative_path.name}.generated-{token}.rollback")
    from scripts.common.stable_file_input import consume_stable_regular_file

    original_content_digest = ""

    def write_rollback(rollback_descriptor: int) -> None:
        """把稳定原目标逐块写入当前事务唯一拥有的回滚描述符。

        参数:
            rollback_descriptor（int）表示已绑定回滚路径的独占写描述符。
        """

        def copy_original(reader: _BoundedReader) -> str:
            """从稳定输入读取器逐块复制原目标。

            参数:
                reader（_BoundedReader）表示已闭合原目标身份和大小的顺序读取器。
            """

            return _consume_repository_bytes(
                reader,
                destination_descriptor=rollback_descriptor,
                relative_path=relative_path,
                expected_current_bytes=(
                    expected_current_bytes if enforce_expected_current_bytes else None
                ),
                compare_expected_current_bytes=enforce_expected_current_bytes,
            )

        nonlocal original_content_digest
        original_content_digest = consume_stable_regular_file(
            target,
            max_bytes=max(1, original_identity.st_size),
            allow_empty=True,
            consumer=copy_original,
        )

    rollback_identity = _create_owned_temporary(
        root,
        rollback_relative_path,
        mode=stat.S_IMODE(original_identity.st_mode),
        writer=write_rollback,
        expected_parent_identity=expected_parent_identity,
    )
    if not original_content_digest:
        _remove_owned_temporary_file(
            root,
            rollback_relative_path,
            rollback_identity,
            expected_parent_identity=expected_parent_identity,
        )
        raise RepositoryOutputPathError(
            f"生成输出回滚副本缺少原目标内容摘要: {relative_path.as_posix()}"
        )
    return rollback_relative_path, rollback_identity, original_content_digest


def _write_owned_temporary(
    root: Path,
    relative_path: Path,
    payload: bytes,
    *,
    expected_parent_identity: os.stat_result,
) -> os.stat_result:
    """创建、完整写入并刷盘一个受当前事务唯一拥有的临时文件。

    参数:
        root（Path）表示可信仓库根。
        relative_path（Path）表示本事务随机生成的仓库相对临时路径。
        payload（bytes）表示准备完整写入并刷盘的字节。
        expected_parent_identity（os.stat_result）表示准备阶段绑定的最终父目录。

    返回:
        os.stat_result: 创建后由当前事务绑定的临时文件身份。
    """

    return _create_owned_temporary(
        root,
        relative_path,
        mode=0o644,
        writer=partial(write_all_bytes, content=payload, no_progress_error="生成输出临时文件写入没有取得进展"),
        expected_parent_identity=expected_parent_identity,
    )


def _create_owned_temporary(
    root: Path,
    relative_path: Path,
    *,
    mode: int,
    writer: Callable[[int], None],
    expected_parent_identity: os.stat_result,
) -> os.stat_result:
    """统一管理独占临时文件的描述符、刷盘和失败清理生命周期。

    参数:
        root（Path）表示可信仓库根。
        relative_path（Path）表示本事务随机生成的仓库相对临时路径。
        mode（int）表示创建文件时使用的权限位。
        writer（Callable[[int], None]）表示只向所给独占描述符写入完整内容的同步回调。
        expected_parent_identity（os.stat_result）表示准备阶段绑定的最终父目录。

    返回:
        os.stat_result: 创建后由当前事务绑定的临时文件身份。
    """

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    with _bind_repository_mutation_parent(
        root,
        relative_path,
        expected_parent_identity=expected_parent_identity,
    ) as mutation_parent:
        descriptor = mutation_parent.open_entry(relative_path.name, flags, mode)
        created_identity = os.fstat(descriptor)
        try:
            writer(descriptor)
            os.fsync(descriptor)
            final_identity = os.fstat(descriptor)
            mutation_parent.require_current()
        except BaseException:
            os.close(descriptor)
            descriptor = -1
            # Windows 必须先关闭文件描述符；目录句柄链继续存活，清理不会重新解析父目录。
            _remove_owned_entry_from_bound_parent(
                mutation_parent,
                relative_path.name,
                created_identity,
            )
            raise
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        return final_identity


def _consume_repository_bytes(
    reader: _BoundedReader,
    *,
    destination_descriptor: int | None,
    relative_path: Path,
    expected_current_bytes: bytes | None,
    compare_expected_current_bytes: bool,
) -> str:
    """完整消费有界读取器，可同步复制到描述符并核对 CAS 预期字节。

    参数:
        reader（_BoundedReader）表示已限制总量的顺序字节读取器。
        destination_descriptor（int | None）表示可选的目标独占写描述符；空值表示只比较。
        relative_path（Path）表示诊断使用的正式仓库相对目标。
        expected_current_bytes（bytes | None）表示启用 CAS 时要求匹配的完整字节。
        compare_expected_current_bytes（bool）表示是否在复制过程中逐块核对预期字节。

    异常:
        RepositoryOutputPathError: 稳定读取的现有目标与 CAS 预期字节不一致时抛出。
        OSError: 回滚副本无法完整写入时原样传播。

    返回:
        str: 本次完整消费字节流的 SHA-256 十六进制摘要。
    """

    digest = hashlib.sha256()
    current_offset = 0
    while chunk := reader.read(1024 * 1024):
        if compare_expected_current_bytes and (
            expected_current_bytes is None
            or chunk != expected_current_bytes[current_offset : current_offset + len(chunk)]
        ):
            raise RepositoryOutputPathError(
                f"生成输出当前字节与 CAS 预期不一致: {relative_path.as_posix()}"
            )
        current_offset += len(chunk)
        digest.update(chunk)
        if destination_descriptor is not None:
            write_all_bytes(destination_descriptor, chunk, no_progress_error="生成输出回滚副本写入没有取得进展")
    if compare_expected_current_bytes and (
        expected_current_bytes is None or current_offset != len(expected_current_bytes)
    ):
        raise RepositoryOutputPathError(
            f"生成输出当前字节与 CAS 预期不一致: {relative_path.as_posix()}"
        )
    return digest.hexdigest()


def _require_repository_current_bytes(
    target: Path,
    relative_path: Path,
    expected_current_bytes: bytes,
    *,
    expected_identity: os.stat_result | None = None,
) -> os.stat_result:
    """通过稳定输入入口逐块核对一个现存输出的完整 CAS 字节。

    参数:
        target（Path）表示已经通过输出父链校验的现存目标。
        relative_path（Path）表示诊断使用的仓库相对目标。
        expected_current_bytes（bytes）表示提交前必须仍然匹配的完整字节。
        expected_identity（os.stat_result | None）表示可选的对象与内容状态快照；提供时即使字节被改回
            相同值，也会拒绝 size/mtime/ctime 已变化的对象。

    返回:
        os.stat_result: 稳定字节消费结束后再次从正式路径取得的内容状态。

    异常:
        RepositoryOutputPathError: 目标字节或内容状态与 CAS 预期不一致时抛出。
        StableFileInputError: 稳定输入身份、父链或读取期内容无法闭合；读取期间的系统错误作为 cause 保留。
        OSError: 稳定消费结束后的目标元数据查询失败时原样传播。
    """

    from scripts.common.stable_file_input import consume_stable_regular_file

    def compare_current(reader: _BoundedReader) -> None:
        """消费完整当前字节并拒绝任何偏移处的不一致。"""

        _consume_repository_bytes(
            reader,
            destination_descriptor=None,
            relative_path=relative_path,
            expected_current_bytes=expected_current_bytes,
            compare_expected_current_bytes=True,
        )

    consume_stable_regular_file(
        target,
        max_bytes=max(1, len(expected_current_bytes)),
        allow_empty=True,
        consumer=compare_current,
    )
    current = os.lstat(target)
    if expected_identity is not None and not _same_file_content_state(expected_identity, current):
        raise RepositoryOutputPathError(
            f"生成输出当前内容状态与 CAS 预期不一致: {relative_path.as_posix()}"
        )
    return current


def _require_repository_current_digest(
    target: Path,
    relative_path: Path,
    expected_digest: str,
    *,
    expected_identity: os.stat_result,
) -> os.stat_result:
    """稳定读取现存输出并核对准备阶段形成的内容摘要和内容状态。

    参数:
        target（Path）表示已经通过输出父链校验的现存目标。
        relative_path（Path）表示诊断使用的仓库相对目标。
        expected_digest（str）表示复制回滚材料时从同一字节流形成的 SHA-256。
        expected_identity（os.stat_result）表示准备阶段绑定的对象与内容状态。

    返回:
        os.stat_result: 摘要、身份、大小和平台可靠时间戳均保持一致的当前状态。
    """

    from scripts.common.stable_file_input import consume_stable_regular_file

    observed_digest = consume_stable_regular_file(
        target,
        max_bytes=max(1, expected_identity.st_size),
        allow_empty=True,
        consumer=lambda reader: _consume_repository_bytes(
            reader,
            destination_descriptor=None,
            relative_path=relative_path,
            expected_current_bytes=None,
            compare_expected_current_bytes=False,
        ),
    )
    current = os.lstat(target)
    if observed_digest != expected_digest or not _same_file_content_state(expected_identity, current):
        raise RepositoryOutputPathError(
            f"生成输出当前内容与事务准备快照不一致: {relative_path.as_posix()}"
        )
    return current


def _same_file_content_state(left: os.stat_result, right: os.stat_result) -> bool:
    """比较对象身份、大小与平台可靠的写入时间戳。"""

    same = (
        os.path.samestat(left, right)
        and left.st_size == right.st_size
        and left.st_mtime_ns == right.st_mtime_ns
    )
    if not same or os.name == "nt":
        return same
    return left.st_ctime_ns == right.st_ctime_ns


def _same_file_content_state_after_rename(
    left: os.stat_result,
    right: os.stat_result,
) -> bool:
    """确认候选经已知原子重命名后仍是同一内容状态。

    POSIX 会因 ``rename`` 更新同一 inode 的 ctime；该变化只在正式发布紧邻的身份重绑定点合法。
    一般 CAS 与后续回滚仍使用 :func:`_same_file_content_state`，继续拒绝 ctime 变化。
    """

    return (
        os.path.samestat(left, right)
        and left.st_size == right.st_size
        and left.st_mtime_ns == right.st_mtime_ns
    )


def _bind_published_repository_output(
    root: Path,
    item: _PreparedRepositoryOutput,
) -> None:
    """在已知 ``replace`` 后验证候选字节并冻结其正式路径内容状态。

    参数:
        root（Path）表示可信仓库根。
        item（_PreparedRepositoryOutput）表示已经替换到正式路径、仍持有重命名前身份的事务项。

    副作用:
        仅允许原子重命名造成的 ctime 变化；稳定读取正式目标后，把候选身份更新为重命名后的完整
        内容状态，供后续回滚继续拒绝外部原地编辑。
    """

    if item.temporary_identity is None or item.published_bytes is None:
        raise RepositoryOutputPathError(
            f"生成输出发布后缺少候选身份或预期字节: {item.relative_path.as_posix()}"
        )
    final_target = validate_repository_output_path(
        root,
        item.relative_path,
        require_existing=True,
    )
    renamed_identity = os.lstat(final_target)
    if not _same_file_content_state_after_rename(
        item.temporary_identity,
        renamed_identity,
    ):
        raise RepositoryOutputPathError(
            f"生成输出候选在正式发布时发生身份或内容状态变化: {item.relative_path.as_posix()}"
        )
    item.temporary_identity = _require_repository_current_bytes(
        final_target,
        item.relative_path,
        item.published_bytes,
        expected_identity=renamed_identity,
    )


def _commit_prepared_repository_output(root: Path, item: _PreparedRepositoryOutput) -> None:
    """复核提交前身份并发布一个已准备的写入或删除事务项。

    参数:
        root（Path）表示可信仓库根。
        item（_PreparedRepositoryOutput）表示已完成预物化、尚未发布的事务项。

    安全:
        replace/unlink 与 ``published`` 记账之间发生异常时，通过冻结的目标、候选和回滚身份调和
        effect。只有确认已生效才进入既有逆序回滚；状态不闭合时保留恢复材料并原样传播异常。
    """

    with _bind_repository_mutation_parent(
        root,
        item.relative_path,
        expected_parent_identity=item.parent_identity,
    ) as mutation_parent:
        current_target = validate_repository_output_path(root, item.relative_path)
        current = os.lstat(current_target) if os.path.lexists(current_target) else None
        if not _same_optional_content_state(item.original_identity, current):
            raise RepositoryOutputPathError(
                f"生成输出目标在发布前发生身份或内容状态变化: {item.relative_path.as_posix()}"
            )
        temporary: Path | None = None
        if not item.remove_target:
            if (
                item.temporary_relative_path is None
                or item.temporary_identity is None
                or item.published_bytes is None
            ):
                raise RepositoryOutputPathError(
                    f"生成输出写入事务缺少临时文件: {item.relative_path.as_posix()}"
                )
            temporary = validate_repository_output_path(
                root,
                item.temporary_relative_path,
                require_existing=True,
            )
            _require_repository_current_bytes(
                temporary,
                item.temporary_relative_path,
                item.published_bytes,
                expected_identity=item.temporary_identity,
            )
        if item.enforce_expected_current_bytes:
            _require_expected_existence(
                item.relative_path,
                current,
                enforce_expected_current_bytes=True,
                expected_current_bytes=item.expected_current_bytes,
            )
            if item.expected_current_bytes is not None:
                current = _require_repository_current_bytes(
                    current_target,
                    item.relative_path,
                    item.expected_current_bytes,
                    expected_identity=item.original_identity,
                )
        elif item.original_identity is not None:
            if item.original_content_digest is None:
                raise RepositoryOutputPathError(
                    f"生成输出事务缺少原目标内容摘要: {item.relative_path.as_posix()}"
                )
            current = _require_repository_current_digest(
                current_target,
                item.relative_path,
                item.original_content_digest,
                expected_identity=item.original_identity,
            )

        # 最后一次内容读取后统一复核目标和已固定父目录，默认事务与显式 CAS 走同一提交边界。
        current_target = validate_repository_output_path(root, item.relative_path)
        current = os.lstat(current_target) if os.path.lexists(current_target) else None
        if not _same_optional_content_state(item.original_identity, current):
            raise RepositoryOutputPathError(
                f"生成输出目标在内容复核后发生身份或内容状态变化: {item.relative_path.as_posix()}"
            )
        mutation_parent.require_current()
        if item.remove_target:
            try:
                mutation_parent.unlink_entry(item.relative_path.name)
                item.published = True
            except BaseException:
                _reconcile_interrupted_repository_commit(root, item)
                raise
            if os.path.lexists(current_target):
                raise RepositoryOutputPathError(
                    f"生成输出删除后仍然存在: {item.relative_path.as_posix()}"
                )
            return
        if temporary is None or item.temporary_relative_path is None:
            raise RepositoryOutputPathError(
                f"生成输出写入事务缺少临时文件: {item.relative_path.as_posix()}"
            )
        try:
            mutation_parent.replace_entry(
                item.temporary_relative_path.name,
                item.relative_path.name,
            )
            item.published = True
        except BaseException:
            _reconcile_interrupted_repository_commit(root, item)
            raise
        _bind_published_repository_output(root, item)
        mutation_parent.require_current()


def _reconcile_interrupted_repository_commit(
    root: Path,
    item: _PreparedRepositoryOutput,
) -> None:
    """调和提交异常发生前文件系统 effect 是否已经生效。

    参数:
        root（Path）表示可信仓库根。
        item（_PreparedRepositoryOutput）表示 mutation 抛错但尚不能信任 ``published`` 的事务项。

    副作用:
        目标、候选、回滚副本和父目录形成唯一已提交状态时，把当前项纳入逆序回滚；形成唯一未提交
        状态时允许 finally 清理预物化材料；其余状态保持恢复材料，供人工判定且禁止破坏性猜测。
    """

    # 异常也可能落在 ``published = True`` 之后；先同时撤销不可信记账并冻结清理。
    item.preserve_recovery_materials = True
    item.published = False
    try:
        committed = _interrupted_repository_commit_effect(root, item)
    except BaseException:
        # 调和自身也可能被控制流再次打断；保留现场并让外层继续传播最初的 mutation 异常。
        return
    if committed is None:
        return
    item.published = committed
    item.preserve_recovery_materials = False


def _interrupted_repository_commit_effect(
    root: Path,
    item: _PreparedRepositoryOutput,
) -> bool | None:
    """以冻结身份区分 mutation 已提交、未提交或无法安全判定。

    参数:
        root（Path）表示可信仓库根。
        item（_PreparedRepositoryOutput）表示提交调用抛错后的当前事务项。

    返回:
        bool | None: ``True`` 表示 effect 已提交，``False`` 表示仍为提交前状态，``None`` 表示父目录、
        目标、候选或回滚材料无法组成任一唯一状态。
    """

    if not _prepared_repository_parent_is_current(root, item):
        return None
    target_observed, target_identity = _observe_optional_repository_output_identity(
        root,
        item.relative_path,
    )
    if not target_observed or not _prepared_repository_rollback_is_intact(root, item):
        return None

    if item.remove_target:
        if item.original_identity is None:
            return None
        if target_identity is None:
            committed: bool | None = True
        elif os.path.samestat(item.original_identity, target_identity):
            committed = False
        else:
            committed = None
    else:
        if item.temporary_relative_path is None or item.temporary_identity is None:
            return None
        temporary_observed, temporary_identity = _observe_optional_repository_output_identity(
            root,
            item.temporary_relative_path,
        )
        if not temporary_observed:
            return None
        target_is_candidate = target_identity is not None and os.path.samestat(
            item.temporary_identity,
            target_identity,
        )
        temporary_is_candidate = temporary_identity is not None and os.path.samestat(
            item.temporary_identity,
            temporary_identity,
        )
        if target_is_candidate and temporary_identity is None:
            committed = True
        elif _same_optional_identity(item.original_identity, target_identity) and temporary_is_candidate:
            committed = False
        else:
            committed = None

        if committed is True:
            _bind_published_repository_output(root, item)

    if not _prepared_repository_parent_is_current(root, item):
        return None
    return committed


def _prepared_repository_parent_is_current(
    root: Path,
    item: _PreparedRepositoryOutput,
) -> bool:
    """确认事务项父目录仍是准备阶段冻结的同一文件系统对象。

    参数:
        root（Path）表示可信仓库根。
        item（_PreparedRepositoryOutput）表示带父目录身份快照的事务项。

    返回:
        bool: 父链安全且最终父目录身份未变时为真；任何读取或安全校验失败时为假。
    """

    try:
        target = validate_repository_output_path(root, item.relative_path)
        return os.path.samestat(item.parent_identity, os.lstat(target.parent))
    except (OSError, RepositoryOutputPathError):
        return False


def _prepared_repository_rollback_is_intact(
    root: Path,
    item: _PreparedRepositoryOutput,
) -> bool:
    """确认可选回滚副本仍与准备阶段的存在状态和身份一致。

    参数:
        root（Path）表示可信仓库根。
        item（_PreparedRepositoryOutput）表示持有可选回滚路径和身份的事务项。

    返回:
        bool: 原目标本就缺失且无回滚材料，或回滚路径仍指向冻结副本时为真。
    """

    if item.rollback_relative_path is None or item.rollback_identity is None:
        return item.rollback_relative_path is None and item.rollback_identity is None
    observed, identity = _observe_optional_repository_output_identity(
        root,
        item.rollback_relative_path,
    )
    return observed and identity is not None and os.path.samestat(item.rollback_identity, identity)


def _observe_optional_repository_output_identity(
    root: Path,
    relative_path: Path,
) -> tuple[bool, os.stat_result | None]:
    """观察一个安全输出路径的稳定存在状态与可选文件身份。

    参数:
        root（Path）表示可信仓库根。
        relative_path（Path）表示目标、候选或回滚材料的仓库相对路径。

    返回:
        tuple[bool, os.stat_result | None]: 第一项表示路径状态能否安全观察；第二项为现存普通文件身份，
        安全缺失时为空。读取竞态、链接或父链异常返回 ``(False, None)``，不得解释为缺失。
    """

    try:
        target = validate_repository_output_path(root, relative_path)
        if not os.path.lexists(target):
            return True, None
        return True, os.lstat(target)
    except (OSError, RepositoryOutputPathError):
        return False, None


def _rollback_prepared_repository_output(root: Path, item: _PreparedRepositoryOutput) -> None:
    """仅在正式路径仍保持本事务结果时恢复原字节或删除新增目标。

    参数:
        root（Path）表示可信仓库根。
        item（_PreparedRepositoryOutput）表示已经发布且必须恢复到事务前状态的事务项。
    """

    if item.remove_target:
        _rollback_prepared_repository_removal(root, item)
        return
    if item.temporary_identity is None or item.published_bytes is None:
        raise RepositoryOutputPathError(f"生成输出写入回滚缺少发布身份或字节: {item.relative_path.as_posix()}")
    with _bind_repository_mutation_parent(
        root,
        item.relative_path,
        expected_parent_identity=item.parent_identity,
    ) as mutation_parent:
        current = validate_repository_output_path(root, item.relative_path, require_existing=True)
        _require_repository_current_bytes(
            current,
            item.relative_path,
            item.published_bytes,
            expected_identity=item.temporary_identity,
        )
        if item.rollback_relative_path is None or item.rollback_identity is None:
            mutation_parent.unlink_entry(item.relative_path.name)
        else:
            rollback = validate_repository_output_path(
                root,
                item.rollback_relative_path,
                require_existing=True,
            )
            if item.enforce_expected_current_bytes and item.expected_current_bytes is not None:
                _require_repository_current_bytes(
                    rollback,
                    item.rollback_relative_path,
                    item.expected_current_bytes,
                    expected_identity=item.rollback_identity,
                )
            elif item.original_content_digest is not None:
                _require_repository_current_digest(
                    rollback,
                    item.rollback_relative_path,
                    item.original_content_digest,
                    expected_identity=item.rollback_identity,
                )
            else:
                raise RepositoryOutputPathError(
                    f"生成输出回滚副本摘要缺失: {item.relative_path.as_posix()}"
                )
            mutation_parent.replace_entry(
                item.rollback_relative_path.name,
                item.relative_path.name,
            )
            item.rollback_identity = None
        item.published = False


def _rollback_prepared_repository_removal(root: Path, item: _PreparedRepositoryOutput) -> None:
    """在删除目标仍缺失且父目录未变时恢复其回滚副本。

    参数:
        root（Path）表示可信仓库根。
        item（_PreparedRepositoryOutput）表示已经删除且持有回滚副本的事务项。
    """

    with _bind_repository_mutation_parent(
        root,
        item.relative_path,
        expected_parent_identity=item.parent_identity,
    ) as mutation_parent:
        current = validate_repository_output_path(root, item.relative_path)
        if os.path.lexists(current):
            raise RepositoryOutputPathError(
                f"生成输出删除回滚目标已被占用: {item.relative_path.as_posix()}"
            )
        if item.rollback_relative_path is None or item.rollback_identity is None:
            raise RepositoryOutputPathError(
                f"生成输出删除回滚副本缺失: {item.relative_path.as_posix()}"
            )
        rollback = validate_repository_output_path(
            root,
            item.rollback_relative_path,
            require_existing=True,
        )
        rollback_identity = item.rollback_identity
        if item.enforce_expected_current_bytes and item.expected_current_bytes is not None:
            _require_repository_current_bytes(
                rollback,
                item.rollback_relative_path,
                item.expected_current_bytes,
                expected_identity=rollback_identity,
            )
        elif item.original_content_digest is not None:
            _require_repository_current_digest(
                rollback,
                item.rollback_relative_path,
                item.original_content_digest,
                expected_identity=rollback_identity,
            )
        else:
            raise RepositoryOutputPathError(
                f"生成输出删除回滚副本摘要缺失: {item.relative_path.as_posix()}"
            )
        mutation_parent.replace_entry(
            item.rollback_relative_path.name,
            item.relative_path.name,
        )
        restored = validate_repository_output_path(root, item.relative_path, require_existing=True)
        if not os.path.samestat(rollback_identity, os.lstat(restored)):
            raise RepositoryOutputPathError(
                f"生成输出删除回滚后身份异常: {item.relative_path.as_posix()}"
            )
        item.rollback_identity = None
        item.published = False


def _cleanup_prepared_repository_output(root: Path, item: _PreparedRepositoryOutput) -> None:
    """按创建时身份清理事务临时文件和未消费的回滚副本。

    参数:
        root（Path）表示可信仓库根。
        item（_PreparedRepositoryOutput）表示清理阶段仍可能拥有临时或回滚文件的事务项。

    安全:
        提交 effect 无法调和或逆序回滚失败时保持全部仍归本事务的恢复材料，不以 finally 清理扩大
        不可逆状态。
    """

    if item.preserve_recovery_materials:
        return
    if (
        not item.remove_target
        and not item.published
        and item.temporary_relative_path is not None
        and item.temporary_identity is not None
    ):
        _remove_owned_temporary_file(
            root,
            item.temporary_relative_path,
            item.temporary_identity,
            expected_parent_identity=item.parent_identity,
        )
    if item.rollback_relative_path is not None and item.rollback_identity is not None:
        _remove_owned_temporary_file(
            root,
            item.rollback_relative_path,
            item.rollback_identity,
            expected_parent_identity=item.parent_identity,
        )


def _require_resolved_below(
    path: Path,
    resolved_root: Path,
    relative_path: Path,
) -> None:
    """要求现存路径解析后仍位于仓库根内。

    参数:
        path（Path）表示已经存在且需要严格解析的输出路径或父目录。
        resolved_root（Path）表示预先严格解析的可信仓库根。
        relative_path（Path）表示错误消息使用的仓库相对输出路径。

    异常:
        RepositoryOutputPathError: ``path`` 严格解析后不在 ``resolved_root`` 内。
        OSError: 现存路径无法严格解析时原样传播。
    """

    if not path.resolve(strict=True).is_relative_to(resolved_root):
        raise RepositoryOutputPathError(f"生成输出解析后逃逸仓库根: {relative_path.as_posix()}")


def _same_optional_identity(
    left: os.stat_result | None,
    right: os.stat_result | None,
) -> bool:
    """比较两个可缺失目标是否保持同一存在状态和文件身份。

    参数:
        left（os.stat_result | None）表示发布开始时可能缺失的目标身份。
        right（os.stat_result | None）表示替换前可能缺失的目标身份。

    返回:
        bool: 两者均缺失，或两份元数据指向同一文件系统对象时为真。
    """

    if left is None or right is None:
        return left is right
    return os.path.samestat(left, right)


def _same_optional_content_state(
    left: os.stat_result | None,
    right: os.stat_result | None,
) -> bool:
    """比较两个可缺失目标是否保持同一存在状态、对象身份和内容时间戳。"""

    if left is None or right is None:
        return left is right
    return _same_file_content_state(left, right)


def _remove_owned_entry_from_bound_parent(
    mutation_parent: _RepositoryMutationParent,
    name: str,
    expected_identity: os.stat_result,
) -> None:
    """在既有父目录锚内按身份尽力清理当前事务拥有的直接子项。"""

    try:
        if os.path.samestat(expected_identity, mutation_parent.stat_entry(name)):
            mutation_parent.unlink_entry(name)
    except (OSError, RepositoryOutputPathError):
        return


def _remove_owned_temporary_file(
    root: Path,
    relative_path: Path,
    expected_identity: os.stat_result,
    *,
    expected_parent_identity: os.stat_result,
) -> None:
    """只清理仍位于安全父链且身份未变的本次临时文件。

    参数:
        root（Path）表示临时输出所属的可信仓库根。
        relative_path（Path）表示本次写入创建的仓库相对临时路径。
        expected_identity（os.stat_result）表示创建临时文件后立即取得的身份快照。
        expected_parent_identity（os.stat_result）表示准备阶段绑定的最终父目录。

    副作用:
        安全父链与文件身份仍匹配时删除本次临时文件；目标消失、身份变化或清理失败时保留现场并吞掉
        清理异常，不覆盖原始发布失败。
    """

    try:
        with _bind_repository_mutation_parent(
            root,
            relative_path,
            expected_parent_identity=expected_parent_identity,
        ) as mutation_parent:
            _remove_owned_entry_from_bound_parent(
                mutation_parent,
                relative_path.name,
                expected_identity,
            )
    except (OSError, RepositoryOutputPathError):
        return
