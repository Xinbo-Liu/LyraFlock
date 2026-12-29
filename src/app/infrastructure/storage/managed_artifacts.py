"""按冻结目录身份和文件命名合同清理到期 partial 与登记的时间戳制品。

本模块实现运行时备份根顶层遗留 partial 和系统生成报告两类同步清理器。调用方
提供受管目录、命名规则、统一保留上限和 UTC 时间；本模块不读取 Settings、环境或当前工作
目录，也不处理 storage-generation 备份组、Compose 控制制品、操作者验证输入样本及应用边界外导出。
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from agent_contracts.deployment.runtime_layout import STORAGE_TOMBSTONE_LEDGER_FILE_NAME
from app.infrastructure.storage.errors import StorageBackupConfigurationError
from app.infrastructure.storage.file_safety import (
    IdentityBoundDeleteDecision,
    IdentityBoundFileSnapshot,
    IdentityBoundPurgeReport,
    delete_identity_bound_file,
    identity_bound_quarantine_exists,
)
from app.infrastructure.storage.governance import SystemArtifactPurgePlan, SystemArtifactPurgeReport
from host_filesystem.path_safety import has_redirect_path_component, normalize_absolute_path

# 此运行目录只拥有当前外部删除账本的候选；PG 全量备份由独立 catalog 治理。
_PARTIAL_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"\.{re.escape(STORAGE_TOMBSTONE_LEDGER_FILE_NAME)}\.[0-9a-f]{{16}}\.partial\Z"
)


@dataclass(frozen=True, slots=True)
class _DirectoryIdentity:
    """一次删除轮次冻结的目录设备、inode 与类型身份。"""

    device: int
    inode: int


class ManagedTemporaryArtifactPurger:
    """只治理运行时备份根顶层由本进程命名的遗留 ``.partial`` 文件。"""

    def __init__(self, backup_dir: str | Path, *, retention_days: int) -> None:
        """保存固定备份目录和受管制品保留上限，不立即访问文件系统。

        参数:
            backup_dir（str | Path）表示运行时墓碑账本所在的备份根；不递归进入正式备份组。
            retention_days（int）表示 partial 保留完整天数，范围为 1..7。
        """

        self._retention_days = _validate_retention_days(retention_days)
        self._backup_dir = normalize_absolute_path(backup_dir, field_name="managed_backup_root")

    def preview_expired(self, *, current_time: datetime) -> SystemArtifactPurgePlan:
        """只读预览自有到期 partial，并阻断过期未知或不安全候选。

        参数:
            current_time（datetime）表示统一 UTC 时间。

        返回:
            SystemArtifactPurgePlan: 可安全删除的候选数与命名空间阻断标记。
        """

        return _inspect_temporary_artifacts(
            self._backup_dir,
            retention_days=self._retention_days,
            current_time=_normalize_utc(current_time),
        )

    def purge_expired(self, *, current_time: datetime) -> SystemArtifactPurgeReport:
        """删除自有到期 partial，并报告清理后残留或阻断状态。

        参数:
            current_time（datetime）表示统一 UTC 时间。

        返回:
            SystemArtifactPurgeReport: 实际删除数量，以及到期残留或无法安全确认清理完成的状态。
        """

        active_time = _normalize_utc(current_time)
        frozen_identity = _directory_identity(self._backup_dir)
        initial = self.preview_expired(current_time=active_time)
        if initial.blocked:
            return SystemArtifactPurgeReport(purged_count=0, overdue_remaining=True)
        if frozen_identity is None:
            return SystemArtifactPurgeReport(purged_count=0, overdue_remaining=initial.selected_count > 0)
        cutoff = active_time.timestamp() - self._retention_days * 24 * 60 * 60
        deletion = _delete_owned_candidates(
            self._backup_dir,
            frozen_identity=frozen_identity,
            candidate_may_delete=lambda candidate: (
                _PARTIAL_NAME_PATTERN.fullmatch(candidate.name) is not None
                and candidate.stat(follow_symlinks=False).st_mtime <= cutoff
            ),
            inspect_candidate=lambda snapshot: (
                IdentityBoundDeleteDecision.DELETE
                if _PARTIAL_NAME_PATTERN.fullmatch(snapshot.name) is not None and snapshot.metadata.st_mtime <= cutoff
                else IdentityBoundDeleteDecision.RETAIN
            ),
        )
        remaining = self.preview_expired(current_time=active_time)
        return SystemArtifactPurgeReport(
            purged_count=deletion.purged_count,
            overdue_remaining=deletion.blocked or remaining.blocked or remaining.selected_count > 0,
        )


class ManagedTimestampedArtifactPurger:
    """按照组合根注入的目录和命名规则治理系统制品。"""

    def __init__(self, directories: Sequence[Path], *, name_pattern: re.Pattern[str],
                 timestamp_format: str, retention_days: int) -> None:
        """冻结受管目录、时间戳命名规则和统一保留上限。

        参数:
            directories（Sequence[Path]）表示组合根登记的绝对受管目录。
            name_pattern（re.Pattern[str]）表示首个捕获组为 UTC 时间戳的完整文件名模式。
            timestamp_format（str）表示首个捕获组的时间格式。
            retention_days（int）表示所有系统生成验证报告共享的保留天数，范围为 1..7。
        """

        self._retention_days = _validate_retention_days(retention_days)
        self._directories = tuple(normalize_absolute_path(path, field_name="managed_artifact_directory")
                                  for path in directories)
        if not self._directories or len(set(self._directories)) != len(self._directories):
            raise StorageBackupConfigurationError("受管制品目录必须非空且不得重复")
        if not isinstance(name_pattern, re.Pattern) or name_pattern.groups < 1 or not timestamp_format:
            raise StorageBackupConfigurationError("受管制品时间戳规则无效")
        self._name_pattern = name_pattern
        self._timestamp_format = timestamp_format

    def preview_expired(self, *, current_time: datetime) -> SystemArtifactPurgePlan:
        """聚合所有系统报告目录的只读到期计划。

        参数:
            current_time（datetime）表示统一保留期计算使用的 UTC 时间。

        返回:
            SystemArtifactPurgePlan: 报告候选总数和任一目录不安全时的阻断状态。
        """

        active_time = _normalize_utc(current_time)
        plans = tuple(
            _inspect_timestamped_artifacts(
                directory,
                retention_days=self._retention_days,
                current_time=active_time,
                name_pattern=self._name_pattern,
                timestamp_format=self._timestamp_format,
            )
            for directory in self._directories
        )
        return SystemArtifactPurgePlan(
            selected_count=sum(plan.selected_count for plan in plans),
            blocked=any(plan.blocked for plan in plans),
        )

    def purge_expired(self, *, current_time: datetime) -> SystemArtifactPurgeReport:
        """删除登记报告目录内到期且安全归属的系统报告。

        参数:
            current_time（datetime）表示统一保留期计算使用的 UTC 时间。

        返回:
            SystemArtifactPurgeReport: 全部报告实际删除总数和到期或不安全残留状态。

        安全不变量:
            任一报告目录的计划被阻断时全部报告目录都不删除，避免部分治理掩盖归属异常。
        """

        active_time = _normalize_utc(current_time)
        initial = self.preview_expired(current_time=active_time)
        if initial.blocked:
            return SystemArtifactPurgeReport(purged_count=0, overdue_remaining=True)
        reports = tuple(
            _purge_timestamped_artifacts(
                directory,
                retention_days=self._retention_days,
                current_time=active_time,
                name_pattern=self._name_pattern,
                timestamp_format=self._timestamp_format,
            )
            for directory in self._directories
        )
        return SystemArtifactPurgeReport(
            purged_count=sum(report.purged_count for report in reports),
            overdue_remaining=any(report.overdue_remaining for report in reports),
        )


def _validate_retention_days(retention_days: int) -> int:
    """校验系统受管制品保留上限位于 1..7 天。

    参数:
        retention_days（int）表示准备应用到文件制品的完整保留天数。

    返回:
        int: 位于 1..7 的原值。

    异常:
        StorageBackupConfigurationError: 输入为布尔值、非整数或超出允许范围时抛出。
    """

    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or not 1 <= retention_days <= 7:
        raise StorageBackupConfigurationError("系统受管制品保留天数必须介于 1 和 7")
    return retention_days


def _inspect_timestamped_artifacts(
    directory: Path,
    *,
    retention_days: int,
    current_time: datetime,
    name_pattern: re.Pattern[str],
    timestamp_format: str,
) -> SystemArtifactPurgePlan:
    """只读统计固定目录第一层带 UTC 时间戳的安全受管文件。

    参数:
        directory（Path）表示应用根内固定的受管目录。
        retention_days（int）表示外层已校验的 1..7 天保留上限。
        current_time（datetime）表示已规范化 UTC 时间。
        name_pattern（re.Pattern[str]）表示第一捕获组为 UTC 日期或时间戳的完整文件名模式。
        timestamp_format（str）表示第一捕获组的日期时间格式。

    返回:
        SystemArtifactPurgePlan: 到期安全候选数，以及到期未知、链接、目录、未来时间或属性错误的阻断状态。
    """

    managed_directory = normalize_absolute_path(directory, field_name="managed_artifact_directory")
    if has_redirect_path_component(managed_directory):
        return SystemArtifactPurgePlan(selected_count=0, blocked=True)
    try:
        if not managed_directory.exists():
            return SystemArtifactPurgePlan(selected_count=0)
        if not managed_directory.is_dir():
            return SystemArtifactPurgePlan(selected_count=0, blocked=True)
        candidates = tuple(managed_directory.iterdir())
    except OSError:
        return SystemArtifactPurgePlan(selected_count=0, blocked=True)
    selected_count = 0
    blocked = identity_bound_quarantine_exists(managed_directory)
    for candidate in candidates:
        match = name_pattern.fullmatch(candidate.name)
        if match is None:
            if _artifact_mtime_requires_block(candidate, retention_days=retention_days, current_time=current_time):
                blocked = True
            continue
        try:
            artifact_time = datetime.strptime(match.group(1), timestamp_format).replace(tzinfo=UTC)
        except (IndexError, ValueError):
            blocked = True
            continue
        if artifact_time > current_time:
            blocked = True
            continue
        if not _timestamp_is_expired(
            artifact_time,
            retention_days=retention_days,
            current_time=current_time,
        ):
            continue
        if not _is_safe_single_link_file(candidate, managed_directory):
            blocked = True
            continue
        selected_count += 1
    return SystemArtifactPurgePlan(selected_count=selected_count, blocked=blocked)


def _purge_timestamped_artifacts(
    directory: Path,
    *,
    retention_days: int,
    current_time: datetime,
    name_pattern: re.Pattern[str],
    timestamp_format: str,
) -> SystemArtifactPurgeReport:
    """冻结目录身份，在零写入计划无阻断后删除带时间戳的安全文件。

    参数:
        directory（Path）表示应用根内固定的受管目录。
        retention_days（int）表示外层已校验的 1..7 天保留上限。
        current_time（datetime）表示已规范化 UTC 时间。
        name_pattern（re.Pattern[str]）表示系统文件名及 UTC 时间戳捕获规则。
        timestamp_format（str）表示第一捕获组的日期时间格式。

    返回:
        SystemArtifactPurgeReport: 实际删除数和复查后的到期或不安全残留状态。

    并发边界:
        删除轮次在计划前冻结目录设备/inode，每个候选再经稳定描述符裁决和禁止覆盖 quarantine 移动；
        目录或末级文件身份漂移、恢复失败及遗留隔离现场均停止可信完成并报告 overdue。
    """

    frozen_identity = _directory_identity(directory)
    initial = _inspect_timestamped_artifacts(
        directory,
        retention_days=retention_days,
        current_time=current_time,
        name_pattern=name_pattern,
        timestamp_format=timestamp_format,
    )
    if initial.blocked:
        return SystemArtifactPurgeReport(purged_count=0, overdue_remaining=True)
    if frozen_identity is None:
        return SystemArtifactPurgeReport(purged_count=0, overdue_remaining=initial.selected_count > 0)

    def name_is_expired(name: str) -> bool:
        """解析固定文件名中的 UTC 时间戳并裁决保留期。"""

        match = name_pattern.fullmatch(name)
        if match is None:
            return False
        try:
            artifact_time = datetime.strptime(match.group(1), timestamp_format).replace(tzinfo=UTC)
        except (IndexError, ValueError):
            return False
        return _timestamp_is_expired(
            artifact_time,
            retention_days=retention_days,
            current_time=current_time,
        )

    def candidate_may_delete(candidate: Path) -> bool:
        """按文件名廉价预筛可能到期的当前候选。"""

        return name_is_expired(candidate.name)

    def inspect_candidate(snapshot: IdentityBoundFileSnapshot) -> IdentityBoundDeleteDecision:
        """在隔离前后按稳定快照名称复核报告保留期。"""

        return (
            IdentityBoundDeleteDecision.DELETE if name_is_expired(snapshot.name) else IdentityBoundDeleteDecision.RETAIN
        )

    deletion = _delete_owned_candidates(
        directory,
        frozen_identity=frozen_identity,
        candidate_may_delete=candidate_may_delete,
        inspect_candidate=inspect_candidate,
    )
    remaining = _inspect_timestamped_artifacts(
        directory,
        retention_days=retention_days,
        current_time=current_time,
        name_pattern=name_pattern,
        timestamp_format=timestamp_format,
    )
    return SystemArtifactPurgeReport(
        purged_count=deletion.purged_count,
        overdue_remaining=deletion.blocked or remaining.blocked or remaining.selected_count > 0,
    )


def _delete_owned_candidates(
    directory: Path,
    *,
    frozen_identity: _DirectoryIdentity,
    candidate_may_delete: Callable[[Path], bool],
    inspect_candidate: Callable[[IdentityBoundFileSnapshot], IdentityBoundDeleteDecision],
) -> IdentityBoundPurgeReport:
    """在冻结目录身份内隔离并删除身份与稳定裁决一致的候选。

    参数:
        directory（Path）表示已冻结身份的受管目录。
        frozen_identity（_DirectoryIdentity）表示删除计划开始前取得的目录设备与 inode。
        candidate_may_delete（Callable[[Path], bool]）表示只为减少文件打开次数的廉价预筛；不得作为最终
            删除裁决。
        inspect_candidate（Callable[[IdentityBoundFileSnapshot], IdentityBoundDeleteDecision]）表示在首次
            描述符与隔离身份上重复执行的最终裁决。

    返回:
        IdentityBoundPurgeReport: 成功删除数，以及目录/末级身份漂移或隔离失败产生的阻断状态。
    """

    if _directory_identity(directory) != frozen_identity:
        return IdentityBoundPurgeReport(purged_count=0, blocked=True)
    try:
        candidates = tuple(directory.iterdir())
    except OSError:
        return IdentityBoundPurgeReport(purged_count=0, blocked=True)
    purged_count = 0
    blocked = identity_bound_quarantine_exists(directory)
    for candidate in candidates:
        if _directory_identity(directory) != frozen_identity:
            blocked = True
            break
        try:
            selected = bool(candidate_may_delete(candidate))
        except (OSError, OverflowError, ValueError):
            blocked = True
            continue
        if not selected:
            continue
        result = delete_identity_bound_file(candidate, inspect=inspect_candidate)
        purged_count += result.purged_count
        blocked = blocked or result.blocked
    return IdentityBoundPurgeReport(purged_count=purged_count, blocked=blocked)


def _directory_identity(directory: Path) -> _DirectoryIdentity | None:
    """读取不跟随链接的目录身份。

    参数:
        directory（Path）表示准备冻结或复核的受管目录。

    返回:
        _DirectoryIdentity | None: 普通目录的设备与 inode；缺失、链接、异常或非目录返回 ``None``。
    """

    try:
        metadata = directory.stat(follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISDIR(metadata.st_mode):
        return None
    return _identity_from_stat(metadata)


def _identity_from_stat(metadata: os.stat_result) -> _DirectoryIdentity:
    """把操作系统元数据压缩为删除轮次使用的稳定目录身份。

    参数:
        metadata（os.stat_result）表示通过不跟随链接的路径或已打开描述符取得的目录元数据。

    返回:
        _DirectoryIdentity: 只保留设备号和 inode、供删除前后复核的目录身份。
    """

    return _DirectoryIdentity(device=metadata.st_dev, inode=metadata.st_ino)


def _timestamp_is_expired(
    artifact_time: datetime,
    *,
    retention_days: int,
    current_time: datetime,
) -> bool:
    """按精确生成时间判断受管制品是否到期。

    参数:
        artifact_time（datetime）表示从已登记文件名解析出的 UTC 日期或生成时间。
        retention_days（int）表示允许保留的完整天数。
        current_time（datetime）表示本轮维护共用的 UTC 时间。

    返回:
        bool: 报告生成时间已满 N×24 小时时返回 ``True``。
    """

    return artifact_time <= current_time - timedelta(days=retention_days)


def _artifact_mtime_requires_block(candidate: Path, *, retention_days: int, current_time: datetime) -> bool:
    """判断未知命名项的 mtime 是否要求失败关闭。

    参数:
        candidate（Path）表示专用受管目录内未命中文件名规格的目录项。
        retention_days（int）表示统一保留上限天数。
        current_time（datetime）表示本轮维护共用的 UTC 时间。

    返回:
        bool: mtime 已到期、位于未来或无法安全读取时返回 ``True``；仍在窗口内返回 ``False``。
    """

    try:
        modified_at = datetime.fromtimestamp(candidate.stat(follow_symlinks=False).st_mtime, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return True
    return modified_at > current_time or modified_at <= current_time - timedelta(days=retention_days)


def _inspect_temporary_artifacts(
    backup_dir: Path,
    *,
    retention_days: int,
    current_time: datetime,
) -> SystemArtifactPurgePlan:
    """只读统计到期 partial，并把未知或不安全候选标记为阻断。

    参数:
        backup_dir（Path）表示系统管理的备份目录。
        retention_days（int）表示 partial 允许保留的完整天数。
        current_time（datetime）表示本轮维护共用的 UTC 时间。

    返回:
        SystemArtifactPurgePlan: 安全到期候选数量和未知命名、未来 mtime、链接或属性异常阻断状态。
    """

    directory = normalize_absolute_path(backup_dir, field_name="managed_backup_root")
    if has_redirect_path_component(directory):
        return SystemArtifactPurgePlan(selected_count=0, blocked=True)
    try:
        if not directory.exists():
            return SystemArtifactPurgePlan(selected_count=0)
        if not directory.is_dir():
            return SystemArtifactPurgePlan(selected_count=0, blocked=True)
        candidates = tuple(directory.glob("*.partial"))
    except OSError:
        return SystemArtifactPurgePlan(selected_count=0, blocked=True)
    cutoff = current_time.timestamp() - retention_days * 24 * 60 * 60
    selected_count = 0
    blocked = identity_bound_quarantine_exists(directory)
    for candidate in candidates:
        try:
            metadata = candidate.stat(follow_symlinks=False)
            expired = metadata.st_mtime <= cutoff
            future = metadata.st_mtime > current_time.timestamp()
        except OSError:
            blocked = True
            continue
        if future:
            blocked = True
            continue
        if not expired:
            continue
        if _PARTIAL_NAME_PATTERN.fullmatch(candidate.name) is None or not _is_safe_single_link_file(
            candidate, directory
        ):
            blocked = True
            continue
        selected_count += 1
    return SystemArtifactPurgePlan(selected_count=selected_count, blocked=blocked)


def _is_safe_single_link_file(path: Path, root: Path) -> bool:
    """确认候选是安全根内无重定向组件的单链接普通文件。

    参数:
        path（Path）表示准备删除的固定目录第一层候选。
        root（Path）表示该候选必须直接归属的受管目录。

    返回:
        bool: 候选为单链接普通文件、父目录无重定向且解析后仍直接归属 ``root`` 时返回 ``True``。
    """

    try:
        if has_redirect_path_component(root) or has_redirect_path_component(path.parent):
            return False
        metadata = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            return False
        return path.resolve(strict=True).parent == root.resolve(strict=True)
    except (OSError, RuntimeError):
        return False


def _normalize_utc(value: datetime) -> datetime:
    """要求带时区且可表示的时间并转换到 UTC。

    参数:
        value（datetime）表示清理器调用方提供的本轮统一时间。

    返回:
        datetime: 表示同一时刻的 UTC 时间。

    异常:
        StorageBackupConfigurationError: 输入无时区或超出平台时间戳支持范围时抛出。
    """

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise StorageBackupConfigurationError("受管制品清理时间必须包含时区")
    normalized = value.astimezone(UTC)
    if not _timestamp_is_finite(normalized):
        raise StorageBackupConfigurationError("受管制品清理时间超出支持范围")
    return normalized


def _timestamp_is_finite(value: datetime) -> bool:
    """判断 UTC datetime 能否转换为有限平台时间戳。

    参数:
        value（datetime）表示已经规范为 UTC 的时间。

    返回:
        bool: 时间戳可计算且既非 NaN 也非正负无穷时返回 ``True``。
    """

    try:
        timestamp = value.timestamp()
    except (OSError, OverflowError, ValueError):
        return False
    return timestamp not in {float("inf"), float("-inf")} and timestamp == timestamp
