"""读取实际持久数据文件系统的即时剩余容量，不创建资源或发出空间变更。"""

from typing import Protocol

from knowledge_base.domain.execution.storage_capacity import StorageCapacitySnapshotV1


class StorageCapacityObservationPort(Protocol):
    """每次操作前重新观测；无法证明目标文件系统或读取失败时返回未知容量。"""

    def observe_capacity(self) -> StorageCapacitySnapshotV1:
        """读取稳定数据目录句柄上的可用字节与 inode，失败必须按紧急档解释。

        返回:
            StorageCapacitySnapshotV1: 本次可用容量；无法观测时携带未知值，不沿用旧的健康结果。
        """

        ...
