"""为不依赖宿主剩余磁盘的行为测试提供可显式切换的容量观察。"""

from dataclasses import dataclass

from knowledge_base.domain.execution.storage_capacity import StorageCapacitySnapshotV1


@dataclass
class MutableStorageCapacityV1:
    """测试默认有足够容量；用替换 snapshot 模拟一次长任务期间的容量下降。"""

    snapshot: StorageCapacitySnapshotV1 = StorageCapacitySnapshotV1(100 * 1_073_741_824, 4_000_000)

    def observe_capacity(self) -> StorageCapacitySnapshotV1:
        """直接返回测试场景显式设置的下一次观测值。"""

        return self.snapshot
