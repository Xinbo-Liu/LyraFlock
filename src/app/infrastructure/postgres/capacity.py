"""合并数据库实际大小与可信主机采样，为容量准入和就绪检查提供裁决快照。"""

from __future__ import annotations

import asyncio
import shutil
from datetime import UTC, datetime
from pathlib import Path

from app.infrastructure.postgres.connection import PostgresTransaction
from app.infrastructure.postgres.contracts import PostgresUnavailableError, utc_microseconds
from app.infrastructure.storage.governance import (
    StorageCapacitySnapshot,
    StorageGovernancePolicy,
    _classify_capacity,
)


class PostgresCapacityMonitor:
    """只接受经宿主绑定的 PGDATA 卷。跨主机部署须使用数据库侧受信样本。"""

    def __init__(self, policy: StorageGovernancePolicy, *, local_volume: Path | None = None) -> None:
        self._local_volume = local_volume
        self._policy = policy

    async def inspect(self, connection: PostgresTransaction) -> StorageCapacitySnapshot:
        """容量样本缺失、超前超过五秒或陈旧超过六十秒时报告不可用。"""
        if self._local_volume is not None:
            # 只有同机安装器能挂载该只读卷。不可见时拒绝准入，不取应用所在磁盘代替。
            row = await connection.fetch_one("SELECT pg_database_size(current_database()) AS used_bytes")
            if row is None:
                raise PostgresUnavailableError("postgres_capacity_sample_invalid")
            try:
                volume = await asyncio.to_thread(shutil.disk_usage, self._local_volume)
            except OSError as exc:
                raise PostgresUnavailableError("postgres_capacity_sample_unavailable") from exc
            used, total, free = row["used_bytes"], volume.total, volume.free
        else:
            row = await connection.fetch_one(
                "SELECT pg_database_size(current_database()) AS used_bytes, s.disk_total_bytes, "
                "s.disk_free_bytes, s.observed_at_us FROM app_ops.capacity_sample s "
                "JOIN app_ops.database_identity d ON d.singleton=s.singleton AND d.instance_id=s.instance_id "
                "WHERE s.singleton=1"
            )
            now = utc_microseconds(datetime.now(UTC))
            if row is None or not -5_000_000 <= now - row["observed_at_us"] <= 60_000_000:
                raise PostgresUnavailableError("postgres_capacity_sample_stale")
            used, total, free = (row[name] for name in ("used_bytes", "disk_total_bytes", "disk_free_bytes"))
        if any(type(value) is not int for value in (used, total, free)) or not (
            used >= 0 and 0 <= free <= total and total > 0
        ):
            raise PostgresUnavailableError("postgres_capacity_sample_invalid")
        ratio, free_ratio = used / self._policy.max_logical_bytes, free / total
        level, reason_code = _classify_capacity(
            logical_ratio=ratio, disk_free_bytes=free, disk_free_ratio=free_ratio, policy=self._policy,
        )
        return StorageCapacitySnapshot(used, ratio, total, free, free_ratio, level, reason_code)
