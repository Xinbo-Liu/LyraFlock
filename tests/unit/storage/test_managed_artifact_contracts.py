"""受管文件制品目录、命名与写入/清理共享合同测试。"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.infrastructure.storage.errors import StorageBackupConfigurationError
from app.infrastructure.storage.managed_artifacts import ManagedTimestampedArtifactPurger
from tests.general_plugin_support import sample_report_purger


def test_generic_purger_uses_contributed_directories_without_business_knowledge(tmp_path: Path) -> None:
    """其他专项可登记自己的报告目录，同时保留未登记的操作者输入。"""
    directories = (tmp_path / "first" / "reports", tmp_path / "second" / "reports")
    for directory in directories:
        directory.mkdir(parents=True)
        (directory / "20260701-report.json").write_text("{}", encoding="utf-8")
    input_file = tmp_path / "second" / "inputs" / "20260701-report.json"
    input_file.parent.mkdir()
    input_file.write_text("{}", encoding="utf-8")
    purger = ManagedTimestampedArtifactPurger(
        directories, name_pattern=re.compile(r"(\d{8})-report\.json"),
        timestamp_format="%Y%m%d", retention_days=3,
    )

    result = purger.purge_expired(current_time=datetime(2026, 7, 12, tzinfo=UTC))

    assert result.purged_count == 2
    assert not result.overdue_remaining
    assert input_file.exists()


@pytest.mark.parametrize("retention_days", (True, 0, 8))
def test_managed_artifact_purger_rejects_invalid_shared_retention(
    tmp_path: Path,
    retention_days: int,
) -> None:
    """布尔值或超出 1..7 天的统一上限不得进入任何文件扫描。

    参数:
        tmp_path（Path）表示 pytest 注入的隔离根；非法配置应在访问该根前失败。
        retention_days（int）表示本轮零值、超上限或布尔非法输入。
    """

    with pytest.raises(StorageBackupConfigurationError, match="1 和 7"):
        sample_report_purger(tmp_path, retention_days=retention_days)
