"""将已同步并收紧权限的同目录临时普通文件原子发布到不存在的目标名，绝不覆盖或跟随链接。

该低层原语只处理已在同一受控目录内完成写入、``fsync`` 和权限收紧的临时普通文件；调用方负责目录、
所有权和业务内容校验，本模块负责把“目标不存在”从易竞态的预检查提升为文件系统动作本身的不变量。
POSIX 使用同目录硬链接建立不可覆盖的最终名称，再移除临时名称；Windows 使用不会覆盖既有目标的
``os.rename``。身份隔离移动另在 Linux 使用 ``renameat2``；不支持安全语义的平台失败关闭。
"""

from __future__ import annotations

import errno
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Protocol

from host_filesystem.file_identity import rename_noreplace_at_v1

_PUBLISH_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


class _RegularFileStat(Protocol):
    """原子发布身份复核实际读取的最小文件元数据。"""

    @property
    def st_dev(self) -> int: ...

    @property
    def st_ino(self) -> int: ...

    @property
    def st_mode(self) -> int: ...

    @property
    def st_nlink(self) -> int: ...

    @property
    def st_size(self) -> int: ...


class AtomicFilePublishError(RuntimeError):
    """表示临时文件无法在保持身份且不覆盖目标的前提下发布。"""


class AtomicFilePublishCollisionError(AtomicFilePublishError):
    """表示原子发布的最终名称已被既有或并发目录项占用。"""


class AtomicFileMoveError(RuntimeError):
    """表示目录项无法以原子且禁止覆盖的语义转移。"""


class AtomicFileMoveCollisionError(AtomicFileMoveError):
    """表示原子禁止覆盖转移的目标名称已被占用。"""


def move_file_no_replace(source: Path, target: Path) -> None:
    """原子移动当前源目录项，且目标存在时绝不覆盖。

    参数:
        source（Path）表示待转移目录项。
        target（Path）表示同一文件系统内必须不存在的目标。

    返回:
        None: 调用时刻的源目录项已完整移动到目标名称。

    异常:
        AtomicFileMoveError: 目标碰撞、平台不支持或文件系统拒绝移动时抛出；碰撞使用其专用子类。

    原子性与平台边界:
        Windows 使用禁止覆盖的 ``os.rename``，Linux 使用 ``renameat2(RENAME_NOREPLACE)``；其他 POSIX
        平台明确失败关闭，不退化为覆盖 rename 或可能误删 replacement 的 link/unlink 序列。
    """

    if source == target:
        raise AtomicFileMoveError("原子禁止覆盖移动的源与目标不得相同")
    try:
        if os.name == "nt":
            os.rename(source, target)
            return
        if sys.platform.startswith("linux"):
            _move_linux_no_replace(source, target)
            return
        raise AtomicFileMoveError("当前平台不支持原子禁止覆盖移动")
    except OSError as exc:
        if exc.errno in {errno.EEXIST, errno.ENOTEMPTY}:
            raise AtomicFileMoveCollisionError("原子禁止覆盖移动目标已存在") from exc
        raise AtomicFileMoveError("原子禁止覆盖移动失败") from exc


@contextmanager
def _open_move_directory(parent: Path) -> Iterator[int]:
    """持有 Linux 父目录的路径句柄，移动只需要遍历权限。"""
    descriptor = os.open(parent, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _move_linux_no_replace(source: Path, target: Path) -> None:
    """将两个文件名交给各自固定的父目录，同目录移动复用同一描述符。"""

    try:
        with _open_move_directory(source.parent) as source_fd:
            target_directory = (
                nullcontext(source_fd) if target.parent == source.parent else _open_move_directory(target.parent)
            )
            with target_directory as target_fd:
                rename_noreplace_at_v1(source_fd, source.name, target_fd, target.name)
    except ValueError as exc:
        raise AtomicFileMoveError("原子禁止覆盖移动的路径名称无效") from exc
    except OSError as exc:
        if exc.errno in {errno.EEXIST, errno.ENOTEMPTY}:
            raise AtomicFileMoveCollisionError("原子禁止覆盖移动目标已存在") from exc
        if exc.errno == errno.ENOSYS:
            raise AtomicFileMoveError("当前 Linux 架构或运行环境不支持原子禁止覆盖移动") from exc
        raise AtomicFileMoveError(f"Linux 原子禁止覆盖移动失败（errno={exc.errno}）") from exc


def publish_file_no_replace(partial: Path, target: Path) -> None:
    """把同目录临时普通文件原子发布到当前不存在的最终名称。

    参数:
        partial（Path）表示调用方独占创建、已经写入并完成文件 ``fsync`` 的单链接临时普通文件。
        target（Path）表示与 ``partial`` 位于同一受控目录且必须不存在的最终文件路径。

    返回:
        None: 发布成功后 ``target`` 是原临时文件的唯一名称，``partial`` 不再存在。

    异常:
        AtomicFilePublishCollisionError: 目标在预检查时已经存在，或提交动作发现并发碰撞时抛出。
        AtomicFilePublishError: 路径不在同一目录、临时文件身份非法、平台不支持安全发布，或链接、
            重命名、身份复核、目录持久化任一步骤失败时抛出。

    安全与原子性:
        本函数从不覆盖目标。POSIX 的链接创建与 Windows 的重命名都由文件系统在单一步骤内裁决目标
        是否存在；POSIX 在移除临时名称前后复核设备号、inode、类型和链接数。调用方必须先证明父目录
        不含链接、仅由当前运行主体写入，且同身份正式写者不会在调用期间替换本轮 source/target；禁止把
        任意用户可写目录或允许同身份目录项抢占的协议交给本函数。
    """

    if partial.parent != target.parent or partial.name == target.name:
        raise AtomicFilePublishError("原子发布的临时文件与目标必须位于同一目录且名称不同")
    try:
        source_before = partial.stat(follow_symlinks=False)
    except OSError as exc:
        raise AtomicFilePublishError("原子发布临时文件不存在或不可检查") from exc
    if not stat.S_ISREG(source_before.st_mode) or source_before.st_nlink != 1 or partial.is_symlink():
        raise AtomicFilePublishError("原子发布临时文件必须是单链接普通文件")
    if target.exists() or target.is_symlink():
        raise AtomicFilePublishCollisionError("原子发布目标已经存在")

    if os.name == "nt":
        _publish_windows_no_replace(partial, target, source_before)
        return
    _publish_posix_no_replace(partial, target, source_before)


def _publish_windows_no_replace(
    partial: Path,
    target: Path,
    source_before: _RegularFileStat,
) -> None:
    """在 Windows 以不覆盖语义重命名并复核文件身份。

    参数:
        partial（Path）表示已验证的单链接临时普通文件。
        target（Path）表示当前不存在的同目录最终名称。
        source_before（_RegularFileStat）表示重命名前由路径读取、且只暴露复核所需字段的临时文件身份。

    返回:
        None: 最终名称与重命名前文件身份一致时返回。

    异常:
        AtomicFilePublishCollisionError: Windows 重命名发现最终名称已经被占用时抛出。
        AtomicFilePublishError: Windows 拒绝重命名或发布后身份不一致时抛出。

    安全与副作用:
        Windows 的 ``os.rename`` 在目标已存在时失败，不使用具有替换语义的 ``os.replace``；发布成功后
        只读取最终路径元数据，不回退为覆盖式重试。
    """

    try:
        # 从可能改变目录项的系统调用前取得 effect 所有权；调用抛出并不能证明 rename 未生效。
        os.rename(partial, target)
        target_after = target.stat(follow_symlinks=False)
        if not _same_regular_file_identity(source_before, target_after, expected_links=1):
            raise AtomicFilePublishError("原子发布后的文件身份不一致")
    except BaseException as exc:
        _rollback_renamed_target(partial, target, source_before)
        if isinstance(exc, AtomicFilePublishError):
            raise
        if isinstance(exc, OSError):
            if exc.errno in {errno.EEXIST, errno.ENOTEMPTY}:
                raise AtomicFilePublishCollisionError("原子发布目标发生并发碰撞") from exc
            raise AtomicFilePublishError("原子发布失败或目标发生并发碰撞") from exc
        raise


def _rollback_renamed_target(
    partial: Path,
    target: Path,
    source_before: _RegularFileStat,
) -> None:
    """仅在 Windows rename 已取得最终名且身份匹配时尽力恢复临时名。

    参数:
        partial（Path）表示发布前的临时名称；其仍存在时不得触碰目标。
        target（Path）表示本轮尝试取得的最终名称。
        source_before（_RegularFileStat）表示 rename 前冻结的源文件身份。

    返回:
        None: 恢复成功、无法证明所有权或调和失败时均返回，禁止掩盖原始异常。

    安全边界:
        Python/Windows 没有可移植的原子 compare-and-rename；本调和依赖公开前置条件，即同身份正式写者
        不会在身份复核与反向 rename 间替换本轮名称。复核时已观察到目标不匹配或临时名称重新出现会
        保守保留现场；同 OS 身份主动越过父目录协议的后续换名不属于本原语承诺范围。
    """

    try:
        partial.stat(follow_symlinks=False)
    except FileNotFoundError:
        pass
    except BaseException:
        return
    else:
        return
    try:
        target_after = target.stat(follow_symlinks=False)
        if not _same_regular_file_identity(source_before, target_after, expected_links=1):
            return
        # Windows rename 禁止覆盖已出现的 partial；名称身份稳定性由公开的受控父目录协议提供。
        os.rename(target, partial)
    except BaseException:
        # 调和只能尽力而为；原始 OSError 必须脱敏，原始控制流必须保持对象和类型。
        return


def _publish_posix_no_replace(
    partial: Path,
    target: Path,
    source_before: _RegularFileStat,
) -> None:
    """在 POSIX 通过同目录硬链接实现原子禁止覆盖发布。

    参数:
        partial（Path）表示已验证的单链接临时普通文件。
        target（Path）表示当前不存在的同目录最终名称。
        source_before（_RegularFileStat）表示链接前由路径读取、且只暴露复核所需字段的临时文件身份。

    返回:
        None: 最终名称成为原文件唯一链接并完成目录 ``fsync`` 后返回。

    异常:
        AtomicFilePublishCollisionError: 建立最终名称时发现该名称已经被占用时抛出。
        AtomicFilePublishError: 目录打开、目标链接、身份复核、临时名称移除或目录持久化失败时抛出。

    事务与恢复:
        目标链接建立后若本进程内后续步骤失败，会在仍能证明目标指向原 inode 时尽力撤销目标名称；进程
        被强杀时可能同时留下目标与高熵临时名称，后续受控操作会因链接数不为一而失败关闭并要求调和。
    """

    directory_descriptor = -1
    target_may_be_owned = False
    try:
        directory_descriptor = os.open(partial.parent, _PUBLISH_DIRECTORY_FLAGS)
        # link 可能已经建立目标后才把控制流交还 Python，因此尝试前即登记待调和 effect。
        target_may_be_owned = True
        os.link(
            partial.name,
            target.name,
            src_dir_fd=directory_descriptor,
            dst_dir_fd=directory_descriptor,
            follow_symlinks=False,
        )
        linked = os.stat(target.name, dir_fd=directory_descriptor, follow_symlinks=False)
        if not _same_regular_file_identity(source_before, linked, expected_links=2):
            raise AtomicFilePublishError("原子发布目标没有绑定到预期临时文件")
        os.unlink(partial.name, dir_fd=directory_descriptor)
        final = os.stat(target.name, dir_fd=directory_descriptor, follow_symlinks=False)
        if not _same_regular_file_identity(source_before, final, expected_links=1):
            raise AtomicFilePublishError("原子发布后的文件身份不一致")
        os.fsync(directory_descriptor)
        # close 失败后描述符状态不确定；先转移整数所有权，异常路径会重新安全打开目录完成调和。
        descriptor_to_close = directory_descriptor
        directory_descriptor = -1
        os.close(descriptor_to_close)
    except BaseException as exc:
        _rollback_linked_target(
            directory_descriptor,
            partial.parent,
            partial.name,
            target.name,
            source_before,
            target_may_be_owned,
        )
        if directory_descriptor >= 0:
            with suppress(BaseException):
                os.close(directory_descriptor)
        if isinstance(exc, AtomicFilePublishError):
            raise
        if isinstance(exc, OSError):
            if exc.errno in {errno.EEXIST, errno.ENOTEMPTY}:
                raise AtomicFilePublishCollisionError("原子发布目标发生并发碰撞") from exc
            raise AtomicFilePublishError("原子发布失败或目标发生并发碰撞") from exc
        raise


def _rollback_linked_target(
    directory_descriptor: int,
    directory: Path,
    source_name: str,
    target_name: str,
    source_before: _RegularFileStat,
    target_may_be_owned: bool,
) -> None:
    """仅在目标仍指向本轮源 inode 时尽力撤销未完成发布。

    参数:
        directory_descriptor（int）表示仍可用的受控父目录描述符；负数表示需要重新打开目录。
        directory（Path）表示 close 失败后用于重新取得受控父目录描述符的路径。
        source_name（str）表示发布前临时文件名，用于在其已移除时无覆盖恢复唯一 inode 名称。
        target_name（str）表示本轮尝试创建的最终文件名，不包含目录分隔符。
        source_before（_RegularFileStat）表示发布前临时文件身份，用于证明待撤销目标确由本轮创建。
        target_may_be_owned（bool）表示本轮已经进入可能建立目标硬链接的系统调用。

    返回:
        None: 清理成功、目标已不存在或无法安全证明所有权时均返回，保留原始发布异常。

    安全与副作用:
        双链接阶段仅在源名和目标名仍绑定同一冻结 inode 时撤销目标；源名已移除时先以硬链接禁止覆盖语义
        恢复源名，再撤销目标。源名被竞争者占用或身份不明时保留自有目标，禁止丢失唯一数据名称。
        该函数不抛出异常，避免掩盖导致发布失败的根因。
    """

    if not target_may_be_owned:
        return
    rollback_descriptor = directory_descriptor
    owns_rollback_descriptor = False
    try:
        if rollback_descriptor < 0:
            rollback_descriptor = os.open(directory, _PUBLISH_DIRECTORY_FLAGS)
            owns_rollback_descriptor = True
        current_target = os.stat(target_name, dir_fd=rollback_descriptor, follow_symlinks=False)
        try:
            current_source = os.stat(source_name, dir_fd=rollback_descriptor, follow_symlinks=False)
        except FileNotFoundError:
            current_source = None
        if current_source is not None:
            if not (
                _same_regular_file_identity(source_before, current_source, expected_links=2)
                and _same_regular_file_identity(source_before, current_target, expected_links=2)
            ):
                return
            os.unlink(target_name, dir_fd=rollback_descriptor)
            os.fsync(rollback_descriptor)
            return
        if not _same_regular_file_identity(source_before, current_target, expected_links=1):
            return
        # 最终名是唯一链接时先原子恢复临时名；若竞争者抢占 source，link 失败并保留 target。
        os.link(
            target_name,
            source_name,
            src_dir_fd=rollback_descriptor,
            dst_dir_fd=rollback_descriptor,
            follow_symlinks=False,
        )
        restored_source = os.stat(source_name, dir_fd=rollback_descriptor, follow_symlinks=False)
        restored_target = os.stat(target_name, dir_fd=rollback_descriptor, follow_symlinks=False)
        if not (
            _same_regular_file_identity(source_before, restored_source, expected_links=2)
            and _same_regular_file_identity(source_before, restored_target, expected_links=2)
        ):
            return
        os.unlink(target_name, dir_fd=rollback_descriptor)
        os.fsync(rollback_descriptor)
    except BaseException:
        return
    finally:
        if owns_rollback_descriptor:
            with suppress(BaseException):
                os.close(rollback_descriptor)


def _same_regular_file_identity(
    expected: _RegularFileStat,
    actual: _RegularFileStat,
    *,
    expected_links: int,
) -> bool:
    """复核发布前后设备、inode、文件类型、大小、mode 和预期链接数。

    参数:
        expected（_RegularFileStat）表示发布前临时文件的最小元数据视图。
        actual（_RegularFileStat）表示目标名称或发布后名称的最小元数据视图。
        expected_links（int）表示当前发布阶段应观察到的硬链接数量。

    返回:
        bool: 身份、不可变内容元数据与链接数全部一致时返回 ``True``。
    """

    return (
        actual.st_dev == expected.st_dev
        and actual.st_ino == expected.st_ino
        and stat.S_ISREG(actual.st_mode)
        and actual.st_nlink == expected_links
        and actual.st_size == expected.st_size
        and stat.S_IMODE(actual.st_mode) == stat.S_IMODE(expected.st_mode)
    )
