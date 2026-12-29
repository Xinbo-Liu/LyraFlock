"""运行时存储维护与系统受管文件清理的失败关闭测试。"""

from __future__ import annotations

import os
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import app.composition.services as composition
import app.infrastructure.storage.managed_artifacts as managed_artifacts
from app.composition.settings_plan import project_application_runtime_plan
from app.filesystem.atomic_publish import move_file_no_replace
from app.infrastructure.async_io import InlineBlockingIoRunner
from app.infrastructure.storage.errors import StorageBackupConfigurationError
from app.infrastructure.storage.governance import (
    BlockingArtifactPurgerAdapter,
    StorageGovernancePort,
    StorageMaintenanceService,
    SystemArtifactPurger,
)
from app.infrastructure.storage.managed_artifacts import ManagedTemporaryArtifactPurger
from tests.general_plugin_support import sample_report_purger
from tests.settings_test_support import build_test_settings

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("prevalidated_windows_private_acl"),
]

_STORAGE_GENERATION = "generation_storage_purge_current"
_NOW = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)


def test_temporary_artifact_expires_at_exact_retention_boundary(
    tmp_path: Path,
) -> None:
    """当前墓碑锁候选 partial 满完整保留天数时必须立即进入计划并被删除。

    参数:
        tmp_path（Path）表示隔离的运行时备份根父目录。
    """

    backup_dir = tmp_path / ".local_backups"
    backup_dir.mkdir()
    partial = backup_dir / ".deletion-tombstones.aesgcm.0123456789abcdef.partial"
    partial.write_bytes(b"owned-partial")
    boundary_timestamp = (_NOW - timedelta(days=7)).timestamp()
    os.utime(partial, (boundary_timestamp, boundary_timestamp))
    purger = ManagedTemporaryArtifactPurger(backup_dir, retention_days=7)

    plan = purger.preview_expired(current_time=_NOW)
    report = purger.purge_expired(current_time=_NOW)

    assert plan.selected_count == 1
    assert not plan.blocked
    assert report.purged_count == 1
    assert not report.overdue_remaining
    assert not partial.exists()




def test_temporary_artifact_purger_handles_missing_retained_future_and_unknown_files(tmp_path: Path) -> None:
    """partial 清理必须区分缺失目录、窗口内文件、未来时间与到期未知命名。"""

    missing_purger = ManagedTemporaryArtifactPurger(tmp_path / "missing", retention_days=7)
    assert missing_purger.preview_expired(current_time=_NOW).selected_count == 0
    assert not missing_purger.purge_expired(current_time=_NOW).overdue_remaining

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    retained = backup_dir / ".deletion-tombstones.aesgcm.0123456789abcdef.partial"
    retained.write_bytes(b"retained")
    retained_timestamp = (_NOW - timedelta(days=1)).timestamp()
    os.utime(retained, (retained_timestamp, retained_timestamp))
    purger = ManagedTemporaryArtifactPurger(backup_dir, retention_days=7)
    assert not purger.preview_expired(current_time=_NOW).blocked
    assert purger.purge_expired(current_time=_NOW).purged_count == 0
    assert retained.exists()

    future_timestamp = (_NOW + timedelta(days=1)).timestamp()
    os.utime(retained, (future_timestamp, future_timestamp))
    future_plan = purger.preview_expired(current_time=_NOW)
    future_report = purger.purge_expired(current_time=_NOW)
    assert future_plan.blocked
    assert future_report.overdue_remaining
    assert retained.exists()

    os.utime(retained, (retained_timestamp, retained_timestamp))
    unknown = backup_dir / "foreign.partial"
    unknown.write_bytes(b"unknown")
    expired_timestamp = (_NOW - timedelta(days=8)).timestamp()
    os.utime(unknown, (expired_timestamp, expired_timestamp))
    unknown_report = purger.purge_expired(current_time=_NOW)
    assert unknown_report.purged_count == 0
    assert unknown_report.overdue_remaining
    assert unknown.exists()


def test_temporary_artifact_purger_blocks_non_directory_backup_path(tmp_path: Path) -> None:
    """备份目录被普通文件占用时必须失败关闭。"""

    occupied = tmp_path / "backups"
    occupied.write_bytes(b"not-a-directory")

    plan = ManagedTemporaryArtifactPurger(occupied, retention_days=7).preview_expired(current_time=_NOW)

    assert plan.blocked
    assert plan.selected_count == 0


def test_runtime_storage_bundle_preserves_injected_artifact_purgers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """存储组合保留显式注入的清理器，并在备份临时产物之后交给统一维护。

    参数:
        tmp_path（Path）表示隔离 PostgreSQL Secret 引用和验证工件目录的应用根。
        monkeypatch（pytest.MonkeyPatch）表示记录维护服务收到的清理器并继续执行真实组合根。
    """

    settings = build_test_settings(
        conversation_postgres_secret_file=str(tmp_path / ".local_secrets" / "core-postgres.json"),
        wb_identity_postgres_secret_file=".local_secrets/identity-postgres.json",
        wb_upload_postgres_secret_file=".local_secrets/upload-postgres.json",
        wb_ocr_postgres_secret_file=".local_secrets/ocr-postgres.json",
        storage_generation=_STORAGE_GENERATION,
        storage_backup_key_file=str(tmp_path / "backup.key"),
        managed_artifact_retention_days=4,
    )
    captured: list[object] = []
    real_service = StorageMaintenanceService

    def capture_service(
        storage: StorageGovernancePort,
        *,
        artifact_purgers: Sequence[SystemArtifactPurger] = (),
    ) -> StorageMaintenanceService:
        """记录组合根交付的清理器，同时保持真实维护服务构造语义。"""

        captured.extend(artifact_purgers)
        return real_service(
            storage,
            artifact_purgers=artifact_purgers,
        )

    monkeypatch.setattr(composition, "StorageMaintenanceService", capture_service)

    plan = project_application_runtime_plan(settings, runtime_root=tmp_path)
    runner = InlineBlockingIoRunner()
    report_purger = BlockingArtifactPurgerAdapter(
        sample_report_purger(tmp_path, retention_days=4), runner,
    )
    composition.build_application_storage_bundle(
        plan.storage,
        runner,
        artifact_purgers=(report_purger,),
        application_root=tmp_path,
    )

    assert len(captured) == 2
    assert isinstance(captured[0], BlockingArtifactPurgerAdapter)
    assert isinstance(captured[0]._purger, ManagedTemporaryArtifactPurger)
    assert captured[1] is report_purger


def test_sample_report_purger_excludes_operator_smoke_cases(tmp_path: Path) -> None:
    """系统报告到期清理必须完整排除操作者维护的真实链路 smoke 输入样本。"""

    validation_root = tmp_path / ".tool_artifacts" / "sample_validation"
    smoke_report = validation_root / "smoke_reports" / "20260701T000000Z_rsmk_0123456789ab.json"
    smoke_case = validation_root / "smoke_cases" / "20260701T000000Z_rsmk_0123456789ab.json"
    for path in (smoke_report, smoke_case):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
    purger = sample_report_purger(tmp_path, retention_days=3)

    plan = purger.preview_expired(current_time=_NOW)
    report = purger.purge_expired(current_time=_NOW)

    assert plan.selected_count == 1
    assert not plan.blocked
    assert report.purged_count == 1
    assert not report.overdue_remaining
    assert not smoke_report.exists()
    assert smoke_case.exists()


@pytest.mark.parametrize("kind", ("unknown-name", "multiple-links"))
def test_timestamped_report_purger_blocks_unsafe_expired_candidate(tmp_path: Path, kind: str) -> None:
    """到期未知命名与多链接分别阻断清理，任一拒绝条件不能掩盖另一条件。"""

    reports_dir = tmp_path / ".tool_artifacts" / "sample_validation" / "smoke_reports"
    reports_dir.mkdir(parents=True)
    names = (("manual-report.json",) if kind == "unknown-name" else (
        "20260701T000000Z_rsmk_0123456789ab.json", "20260701T000000Z_rsmk_abcdef012345.json",
    ))
    candidate = reports_dir / names[0]
    candidate.write_text("{}\n", encoding="utf-8")
    for alias in names[1:]:
        os.link(candidate, reports_dir / alias)
    old_timestamp = (_NOW - timedelta(days=9)).timestamp()
    os.utime(candidate, (old_timestamp, old_timestamp))
    purger = sample_report_purger(tmp_path, retention_days=3)

    plan = purger.preview_expired(current_time=_NOW)
    report = purger.purge_expired(current_time=_NOW)

    assert plan.blocked
    assert plan.selected_count == 0
    assert report.purged_count == 0
    assert report.overdue_remaining
    assert {path.name for path in reports_dir.iterdir()} == set(names)


def test_timestamped_artifact_purger_blocks_future_managed_timestamp(tmp_path: Path) -> None:
    """合法命名但晚于统一当前时间的系统制品不得借未来时间戳永久绕过保留治理。"""

    reports_dir = tmp_path / ".tool_artifacts" / "sample_validation" / "smoke_reports"
    reports_dir.mkdir(parents=True)
    future = reports_dir / "20260711T000000Z_rsmk_future_0123456789abcdef.json"
    future.write_text("{}\n", encoding="utf-8")
    purger = sample_report_purger(tmp_path, retention_days=3)

    plan = purger.preview_expired(current_time=_NOW)
    report = purger.purge_expired(current_time=_NOW)

    assert plan.blocked
    assert plan.selected_count == 0
    assert report.purged_count == 0
    assert report.overdue_remaining
    assert future.exists()


def test_timestamped_artifact_purger_handles_missing_non_directory_and_recent_unknown(
    tmp_path: Path,
) -> None:
    """时间戳报告清理必须安全处理缺失目录、非目录占位及窗口内未知文件。"""

    missing_root = tmp_path / "missing-root"
    missing_purger = sample_report_purger(missing_root, retention_days=3)
    assert missing_purger.preview_expired(current_time=_NOW).selected_count == 0
    assert not missing_purger.purge_expired(current_time=_NOW).overdue_remaining

    occupied_root = tmp_path / "occupied-root"
    occupied_reports = occupied_root / ".tool_artifacts" / "sample_validation" / "smoke_reports"
    occupied_reports.parent.mkdir(parents=True)
    occupied_reports.write_bytes(b"not-a-directory")
    occupied_plan = sample_report_purger(
        occupied_root,
        retention_days=3,
    ).preview_expired(current_time=_NOW)
    assert occupied_plan.blocked

    recent_root = tmp_path / "recent-root"
    recent_reports = recent_root / ".tool_artifacts" / "sample_validation" / "smoke_reports"
    recent_reports.mkdir(parents=True)
    recent_unknown = recent_reports / "operator-note.txt"
    recent_unknown.write_text("note\n", encoding="utf-8")
    recent_timestamp = (_NOW - timedelta(days=1)).timestamp()
    os.utime(recent_unknown, (recent_timestamp, recent_timestamp))
    recent_purger = sample_report_purger(recent_root, retention_days=3)
    recent_plan = recent_purger.preview_expired(current_time=_NOW)
    recent_report = recent_purger.purge_expired(current_time=_NOW)
    assert not recent_plan.blocked
    assert recent_plan.selected_count == 0
    assert not recent_report.overdue_remaining
    assert recent_unknown.exists()


def test_timestamped_artifact_purger_blocks_invalid_calendar_date_and_matching_directory(
    tmp_path: Path,
) -> None:
    """命中文件名外形但日期非法或对象非普通文件时必须失败关闭。"""

    invalid_root = tmp_path / "invalid-root"
    invalid_reports = invalid_root / ".tool_artifacts" / "sample_validation" / "smoke_reports"
    invalid_reports.mkdir(parents=True)
    (invalid_reports / "20261340T000000Z_rsmk_invalid_0123456789abcdef.json").write_text(
        "{}\n",
        encoding="utf-8",
    )
    invalid_plan = sample_report_purger(
        invalid_root,
        retention_days=3,
    ).preview_expired(current_time=_NOW)
    assert invalid_plan.blocked

    directory_root = tmp_path / "directory-root"
    directory_reports = directory_root / ".tool_artifacts" / "sample_validation" / "smoke_reports"
    directory_reports.mkdir(parents=True)
    (directory_reports / "20260701T000000Z_rsmk_directory_0123456789abcdef.json").mkdir()
    directory_plan = sample_report_purger(
        directory_root,
        retention_days=3,
    ).preview_expired(current_time=_NOW)
    assert directory_plan.blocked


def test_managed_artifact_purger_rejects_naive_and_unrepresentable_times(tmp_path: Path) -> None:
    """清理时间必须带时区且能转换为有限平台时间戳。"""

    purger = sample_report_purger(tmp_path, retention_days=3)
    with pytest.raises(StorageBackupConfigurationError, match="必须包含时区"):
        purger.preview_expired(current_time=datetime(2026, 7, 10, 12, 0))

    class UnrepresentableDatetime(datetime):
        """模拟平台无法转换时间戳的带时区 datetime。"""

        def astimezone(self, tz: object = None) -> UnrepresentableDatetime:
            """保持测试子类，使后续 timestamp 故障可被观察。"""

            _ = tz
            return self

        def timestamp(self) -> float:
            """模拟平台边界的时间戳转换失败。"""

            raise OverflowError

    unrepresentable = UnrepresentableDatetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    with pytest.raises(StorageBackupConfigurationError, match="超出支持范围"):
        purger.preview_expired(current_time=unrepresentable)


def test_timestamped_artifact_purger_detects_directory_replacement_after_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """计划完成后受管目录被替换时必须保持原目录和替换目录文件并报告 overdue。

    参数:
        tmp_path（Path）表示隔离原目录、移动后目录与同名替换目录的应用根。
        monkeypatch（pytest.MonkeyPatch）表示在清理阶段只读计划返回前注入目录 rename 竞态。
    """

    reports_dir = tmp_path / ".tool_artifacts" / "sample_validation" / "smoke_reports"
    reports_dir.mkdir(parents=True)
    original_file = reports_dir / "20260701T000000Z_rsmk_original_0123456789abcdef.json"
    original_file.write_text("{}\n", encoding="utf-8")
    moved_dir = tmp_path / ".tool_artifacts" / "sample_validation" / "reports-before-replacement"
    replacement_file = reports_dir / original_file.name
    real_inspect = managed_artifacts._inspect_timestamped_artifacts
    inspected_count = 0

    def replace_after_purge_plan(*args: object, **kwargs: object) -> object:
        nonlocal inspected_count
        # 第一次调用属于报告集合预检；第二次调用位于目录身份冻结之后，正好覆盖检查与删除间竞态。
        # 故障注入替身：动态转发内部检查器参数，专门模拟目录身份在计划后漂移。
        plan = real_inspect(*args, **kwargs)  # type: ignore[arg-type]
        inspected_count += 1
        if inspected_count == 2:
            reports_dir.rename(moved_dir)
            reports_dir.mkdir()
            replacement_file.write_text('{"replacement":true}\n', encoding="utf-8")
        return plan

    monkeypatch.setattr(managed_artifacts, "_inspect_timestamped_artifacts", replace_after_purge_plan)
    purger = sample_report_purger(tmp_path, retention_days=3)

    report = purger.purge_expired(current_time=_NOW)

    assert report.purged_count == 0
    assert report.overdue_remaining
    assert (moved_dir / original_file.name).exists()
    assert replacement_file.exists()


def test_timestamped_artifact_purger_preserves_same_name_replacement_after_identity_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """末级文件在裁决后被替换时，清理器必须恢复 replacement 且不虚报已删除原身份。"""

    reports_dir = tmp_path / ".tool_artifacts" / "sample_validation" / "smoke_reports"
    reports_dir.mkdir(parents=True)
    candidate = reports_dir / "20260701T000000Z_rsmk_identity_0123456789abcdef.json"
    candidate.write_text('{"owned":true}\n', encoding="utf-8")
    displaced_owned = tmp_path / "validated-owned-report.json"
    replacement_payload = '{"replacement":true}\n'
    real_move = move_file_no_replace
    swapped = False

    def swap_candidate_before_isolation(source: Path, target: Path) -> None:
        """在共享原语移动候选时注入同名 replacement。"""

        nonlocal swapped
        source_path = Path(source)
        if source_path == candidate and not swapped:
            swapped = True
            source_path.rename(displaced_owned)
            source_path.write_text(replacement_payload, encoding="utf-8")
        real_move(source, target)

    monkeypatch.setattr(
        "app.infrastructure.storage.file_safety.move_file_no_replace",
        swap_candidate_before_isolation,
    )

    report = sample_report_purger(tmp_path, retention_days=3).purge_expired(current_time=_NOW)

    assert swapped
    assert report.purged_count == 0
    assert report.overdue_remaining
    assert displaced_owned.read_text(encoding="utf-8") == '{"owned":true}\n'
    assert candidate.read_text(encoding="utf-8") == replacement_payload
    assert not tuple(reports_dir.glob(".artifact-purge-*.quarantine"))


def test_timestamped_artifact_purger_never_overwrites_colliding_quarantine_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """隔离目标在移动系统调用前被占用时，竞争者与原候选都必须原样保留。"""

    reports_dir = tmp_path / ".tool_artifacts" / "sample_validation" / "smoke_reports"
    reports_dir.mkdir(parents=True)
    candidate = reports_dir / "20260701T000000Z_rsmk_collision_0123456789abcdef.json"
    candidate.write_text('{"owned":true}\n', encoding="utf-8")
    displaced_candidate = tmp_path / "collision-owned-report.json"
    collision_target: Path | None = None

    def collide_before_move(source: Path, target: Path) -> None:
        """在真实禁止覆盖移动前向本轮 quarantine 注入竞争目录项。"""

        nonlocal collision_target
        if source == candidate:
            collision_target = target
            target.write_bytes(b"competitor")
            try:
                move_file_no_replace(source, target)
            finally:
                source.rename(displaced_candidate)
        else:
            move_file_no_replace(source, target)

    monkeypatch.setattr(
        "app.infrastructure.storage.file_safety.move_file_no_replace",
        collide_before_move,
    )

    report = sample_report_purger(tmp_path, retention_days=3).purge_expired(current_time=_NOW)

    assert report.purged_count == 0
    assert report.overdue_remaining
    assert not candidate.exists()
    assert displaced_candidate.read_text(encoding="utf-8") == '{"owned":true}\n'
    assert collision_target is not None
    assert collision_target.read_bytes() == b"competitor"
    assert (
        sample_report_purger(tmp_path, retention_days=3).preview_expired(current_time=_NOW).blocked
    )


def test_timestamped_artifact_purger_removes_owned_empty_quarantine_after_validation_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """私有目录权限验证失败时应阻断候选，并清理仍为空且身份匹配的本轮 quarantine。"""

    reports_dir = tmp_path / ".tool_artifacts" / "sample_validation" / "smoke_reports"
    reports_dir.mkdir(parents=True)
    candidate = reports_dir / "20260701T000000Z_rsmk_chmod_0123456789abcdef.json"
    candidate.write_text('{"owned":true}\n', encoding="utf-8")
    real_chmod = Path.chmod

    def fail_quarantine_chmod(path: Path, mode: int, *, follow_symlinks: bool = True) -> None:
        """仅在本轮随机 quarantine 权限收紧阶段注入 OSError。"""

        if path.name.endswith(".quarantine"):
            raise OSError("injected chmod failure")
        real_chmod(path, mode, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "chmod", fail_quarantine_chmod)

    report = sample_report_purger(tmp_path, retention_days=3).purge_expired(current_time=_NOW)

    assert report.purged_count == 0
    assert report.overdue_remaining
    assert candidate.exists()
    assert not tuple(reports_dir.glob(".artifact-purge-*.quarantine"))


def test_timestamped_artifact_purger_restores_candidate_when_move_is_interrupted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """禁止覆盖移动生效后即使收到控制流异常，也必须先恢复候选再传播。"""

    reports_dir = tmp_path / ".tool_artifacts" / "sample_validation" / "smoke_reports"
    reports_dir.mkdir(parents=True)
    candidate = reports_dir / "20260701T000000Z_rsmk_interrupt_0123456789abcdef.json"
    candidate.write_text('{"owned":true}\n', encoding="utf-8")

    def move_then_interrupt(source: Path, target: Path) -> None:
        """完成真实所有权转移后模拟 KeyboardInterrupt。"""

        move_file_no_replace(source, target)
        if source == candidate:
            raise KeyboardInterrupt

    monkeypatch.setattr(
        "app.infrastructure.storage.file_safety.move_file_no_replace",
        move_then_interrupt,
    )

    with pytest.raises(KeyboardInterrupt):
        sample_report_purger(tmp_path, retention_days=3).purge_expired(current_time=_NOW)

    assert candidate.read_text(encoding="utf-8") == '{"owned":true}\n'
    assert not tuple(reports_dir.glob(".artifact-purge-*.quarantine"))
