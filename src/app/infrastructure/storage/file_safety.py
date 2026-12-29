"""提供存储输入文件身份校验和调用方自有文件的尽力清理原语。

受管清理器另通过稳定描述符和私有 quarantine 完成身份绑定删除，避免误删同名 replacement。
"""

from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from app.filesystem.atomic_publish import (
    AtomicFileMoveCollisionError,
    AtomicFileMoveError,
    move_file_no_replace,
)
from app.infrastructure.storage.errors import StorageBackupConfigurationError
from host_filesystem.path_safety import has_redirect_path_component, normalize_absolute_path


class IdentityBoundDeleteDecision(StrEnum):
    """表示稳定文件快照应删除、保留或按不安全候选阻断。"""

    DELETE = "delete"
    RETAIN = "retain"
    BLOCK = "block"


@dataclass(frozen=True, slots=True)
class IdentityBoundFileSnapshot:
    """向受管清理器提供同一已打开文件的名称与元数据。"""

    name: str
    metadata: os.stat_result


@dataclass(frozen=True, slots=True)
class IdentityBoundPurgeReport:
    """记录一轮身份绑定清理的实际删除数与失败关闭状态。"""

    purged_count: int
    blocked: bool


type _DirectoryIdentity = tuple[int, int]
type _OwnedQuarantine = tuple[Path, _DirectoryIdentity]
type _QuarantinedFile = tuple[_OwnedQuarantine, Path, os.stat_result]


def validated_regular_file(path: Path, *, purpose: str) -> Path:
    """校验输入是无重定向组件的单链接普通文件。

    参数:
        path（Path）表示调用方提供的输入文件路径。
        purpose（str）表示稳定的错误定位名称，不得包含文件内容或凭据。

    返回:
        Path: 已规范为绝对路径且通过链接、类型和链接数校验的输入文件。

    异常:
        StorageBackupConfigurationError: 路径不存在、不可读、包含重定向组件或不是单链接普通文件时抛出。
    """

    absolute = normalize_absolute_path(path, field_name=purpose)
    try:
        if has_redirect_path_component(absolute) or absolute.is_symlink():
            raise StorageBackupConfigurationError(f"{purpose}路径不得包含符号链接或目录联接")
        file_stat = absolute.stat(follow_symlinks=False)
    except StorageBackupConfigurationError:
        raise
    except OSError as exc:
        raise StorageBackupConfigurationError(f"{purpose}不存在或不可读取") from exc
    if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_nlink != 1:
        raise StorageBackupConfigurationError(f"{purpose}必须是单链接普通文件")
    return absolute


def delete_identity_bound_file(
    candidate: Path,
    *,
    inspect: Callable[[IdentityBoundFileSnapshot], IdentityBoundDeleteDecision],
) -> IdentityBoundPurgeReport:
    """仅删除与打开后稳定裁决身份一致的当前目录项。

    参数:
        candidate（Path）表示受管目录第一层、已由调用方按文件名或廉价时间条件预筛的候选。
        inspect（Callable[[IdentityBoundFileSnapshot], IdentityBoundDeleteDecision]）表示同步裁决函数，依据同一稳定文件
            的名称与元数据决定删除、保留或阻断；同一身份在隔离后再次裁决。

    返回:
        IdentityBoundPurgeReport: 实际删除数，以及身份漂移、隔离或恢复失败产生的阻断状态。

    安全边界:
        候选经稳定描述符裁决后，以禁止覆盖移动进入独占的 ``0700`` 高熵 quarantine 并再次裁决。
        unlink 只发生在该私有目录；同一服务 OS 身份是既有信任边界，身份漂移或恢复失败均保留现场。
    """

    absolute = normalize_absolute_path(candidate, field_name="identity_bound_delete_candidate")
    directory = absolute.parent
    directory_identity = _directory_identity(directory)
    if directory_identity is None or has_redirect_path_component(directory):
        return IdentityBoundPurgeReport(purged_count=0, blocked=True)

    initial = _inspect_stable_file(absolute, inspect=inspect)
    if initial is None:
        return IdentityBoundPurgeReport(purged_count=0, blocked=True)
    initial_decision, initial_identity = initial
    if initial_decision is not IdentityBoundDeleteDecision.DELETE:
        return IdentityBoundPurgeReport(0, initial_decision is IdentityBoundDeleteDecision.BLOCK)

    with _quarantined_file(absolute, expected_directory=directory_identity) as isolated_file:
        if isolated_file is None:
            return IdentityBoundPurgeReport(purged_count=0, blocked=True)
        quarantine, isolation_path, isolation_identity = isolated_file
        if not _same_file_identity(initial_identity, isolation_identity):
            return IdentityBoundPurgeReport(purged_count=0, blocked=True)

        isolated = _inspect_stable_file(
            isolation_path, inspect=inspect, expected_identity=initial_identity, exposed_name=absolute.name
        )
        if isolated is None or isolated[0] is not IdentityBoundDeleteDecision.DELETE:
            return IdentityBoundPurgeReport(purged_count=0, blocked=True)
        inspected_identity = isolated[1]

        deleted = _unlink_quarantined_identity(isolation_path, inspected_identity, quarantine=quarantine)
        return IdentityBoundPurgeReport(purged_count=int(deleted), blocked=not deleted)


def identity_bound_quarantine_exists(directory: Path) -> bool:
    """判断受管目录是否仍有待人工调和的身份隔离现场。

    参数:
        directory（Path）表示共享清理原语曾经处理的受管目录。

    返回:
        bool: 存在 quarantine，或目录枚举失败而必须失败关闭时返回 ``True``。
    """

    try:
        return next(directory.glob(".artifact-purge-*.quarantine"), None) is not None
    except OSError:
        return True


def _inspect_stable_file(
    path: Path,
    *,
    inspect: Callable[[IdentityBoundFileSnapshot], IdentityBoundDeleteDecision],
    expected_identity: os.stat_result | None = None,
    exposed_name: str | None = None,
) -> tuple[IdentityBoundDeleteDecision, os.stat_result] | None:
    """从同一描述符裁决并复核稳定元数据；POSIX 打开不等待 FIFO 写端。"""

    descriptor = -1
    try:
        named_before = _regular_file_stat(path)
        if named_before is None or (
            expected_identity is not None and not _same_file_identity(expected_identity, named_before)
        ):
            return None
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path, flags)
        opened_before = os.fstat(descriptor)
        if not _same_stable_file_metadata(named_before, opened_before):
            return None
        snapshot = IdentityBoundFileSnapshot(
            name=path.name if exposed_name is None else exposed_name,
            metadata=opened_before,
        )
        decision = inspect(snapshot)
        if not isinstance(decision, IdentityBoundDeleteDecision):
            raise TypeError("受管文件身份检查必须返回 IdentityBoundDeleteDecision")
        opened_after = os.fstat(descriptor)
        named_after = _regular_file_stat(path)
        if (
            named_after is None
            or not _same_stable_file_metadata(opened_before, opened_after)
            or not _same_stable_file_metadata(opened_after, named_after)
        ):
            return None
        return decision, opened_after
    except OSError:
        return None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


@contextmanager
def _quarantined_file(candidate: Path, *, expected_directory: _DirectoryIdentity) -> Iterator[_QuarantinedFile | None]:
    """从移动生效起持续持有隔离项，退出时无覆盖恢复尚未删除的目录项。"""

    quarantine = _create_owned_quarantine(candidate.parent, expected_directory=expected_directory)
    if quarantine is None:
        yield None
        return
    quarantine_path, _quarantine_identity = quarantine
    isolation_path = quarantine_path / "isolated"
    collision = False
    try:
        try:
            move_file_no_replace(candidate, isolation_path)
        except AtomicFileMoveError as exc:
            collision = isinstance(exc, AtomicFileMoveCollisionError)
            yield None
            return
        isolated_identity = _regular_file_stat(isolation_path)
        if isolated_identity is None:
            yield None
            return
        yield quarantine, isolation_path, isolated_identity
    finally:
        if (
            not collision
            and os.path.lexists(isolation_path)
            and _directory_identity(quarantine_path) == _quarantine_identity
            and _directory_identity(candidate.parent) == expected_directory
        ):
            with suppress(AtomicFileMoveError):
                move_file_no_replace(isolation_path, candidate)
        _remove_owned_empty_directory(quarantine_path, _quarantine_identity)


def _create_owned_quarantine(directory: Path, *, expected_directory: _DirectoryIdentity) -> _OwnedQuarantine | None:
    """在稳定受管目录内独占创建并验证一个私有随机 quarantine。"""

    if _directory_identity(directory) != expected_directory:
        return None
    try:
        path = Path(tempfile.mkdtemp(prefix=".artifact-purge-", suffix=".quarantine", dir=directory))
    except OSError:
        return None
    created_identity = _directory_identity(path)
    if created_identity is None:
        return None
    try:
        path.chmod(0o700)
        metadata = path.stat(follow_symlinks=False)
    except BaseException as exc:
        _remove_owned_empty_directory(path, created_identity)
        if isinstance(exc, OSError):
            return None
        raise
    private = os.name == "nt" or (
        stat.S_IMODE(metadata.st_mode) == 0o700 and metadata.st_uid == os.geteuid()
    )
    if (
        stat.S_ISDIR(metadata.st_mode)
        and private
        and (metadata.st_dev, metadata.st_ino) == created_identity
        and _directory_identity(directory) == expected_directory
    ):
        return path, (metadata.st_dev, metadata.st_ino)
    _remove_owned_empty_directory(path, created_identity)
    return None


def _remove_owned_empty_directory(path: Path, expected: _DirectoryIdentity) -> None:
    """仅在目录仍为空且身份匹配时清理本次独占创建的 quarantine。"""

    if _directory_identity(path) == expected:
        with suppress(OSError):
            path.rmdir()


def _unlink_quarantined_identity(isolation: Path, expected: os.stat_result, *, quarantine: _OwnedQuarantine) -> bool:
    """只在本轮私有 quarantine 内删除仍指向预期身份的普通文件。"""

    quarantine_path, quarantine_identity = quarantine
    if isolation.parent != quarantine_path or _directory_identity(quarantine_path) != quarantine_identity:
        return False
    current = _regular_file_stat(isolation)
    if current is None or not _same_file_identity(expected, current):
        return False
    try:
        isolation.unlink()
    except OSError:
        return False
    return True


def _directory_identity(directory: Path) -> _DirectoryIdentity | None:
    """读取不跟随链接的普通目录身份；缺失、重定向或异常时返回空。"""

    try:
        metadata = directory.stat(follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISDIR(metadata.st_mode):
        return None
    return metadata.st_dev, metadata.st_ino


def _regular_file_stat(path: Path) -> os.stat_result | None:
    """读取单链接普通文件元数据，链接、目录、缺失或异常时返回空。"""

    try:
        metadata = path.stat(follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        return None
    return metadata


def _same_file_identity(expected: os.stat_result, actual: os.stat_result) -> bool:
    """比较设备、inode、普通文件类型与单链接身份。"""

    return os.path.samestat(expected, actual) and stat.S_ISREG(actual.st_mode) and actual.st_nlink == 1


def _same_stable_file_metadata(expected: os.stat_result, actual: os.stat_result) -> bool:
    """比较读取阶段必须稳定的文件身份、mode、大小与修改时间。"""

    return (
        _same_file_identity(expected, actual)
        and (stat.S_IMODE(expected.st_mode), expected.st_size, expected.st_mtime_ns)
        == (stat.S_IMODE(actual.st_mode), actual.st_size, actual.st_mtime_ns)
    )


def unlink_owned_file_best_effort(path: Path) -> None:
    """尽力删除调用方已证明由当前操作拥有的未提交文件。

    参数:
        path（Path）表示调用方通过独占创建或本次不覆盖发布取得所有权的文件路径。

    前置条件:
        本函数不复核路径身份或所有权，只避免清理失败覆盖主操作异常；不得传入用户提供的既有文件、
        未经身份复核的路径或其他事务已经接管的目录项。
    """

    try:
        path.unlink(missing_ok=True)
    except OSError:
        return
