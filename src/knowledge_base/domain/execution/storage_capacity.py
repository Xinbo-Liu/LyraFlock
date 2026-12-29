"""按冻结的字节与 inode 阈值裁决新导入和普通持久写，不改变空间生命周期。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum, StrEnum
from typing import Final

_GIB: Final[int] = 1_073_741_824


class ImportWaitReason(StrEnum):
    """宿主暂缓启动新导入的资源原因。"""

    STORAGE = "knowledge_storage_new_import_paused"
    GPU_MEMORY = "knowledge_import_gpu_capacity_pending"
    GPU_UNAVAILABLE = "knowledge_import_gpu_observation_unavailable"
    EXECUTOR_UNAVAILABLE = "knowledge_import_executor_unavailable"


class StorageCapacityProfileV1(StrEnum):
    """由安装配置显式选择的容量策略；不根据地址、目录或调用请求推断环境。"""

    PRODUCTION = "production"
    DEVELOPMENT_WORKBENCH = "development_workbench"

    @classmethod
    def from_installation_value(cls, value: object) -> StorageCapacityProfileV1:
        """安装配置只接受当前策略身份。"""
        if not isinstance(value, str):
            raise ValueError("storage_capacity_profile_invalid")
        try:
            return cls(value)
        except ValueError as exc:
            raise ValueError("storage_capacity_profile_invalid") from exc

    @property
    def thresholds_gib(self) -> tuple[int, int, int]:
        """依次返回暂停导入、阻止普通写、紧急状态的字节阈值，单位 GiB。"""

        if self is StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH:
            return 60, 40, 30
        return 90, 60, 45


class StorageCapacityTierV1(IntEnum):
    """数值越大限制越严；紧急状态仅提供给查询装配，不产生删除或关闭命令。"""

    NORMAL = 0
    IMPORTS_PAUSED = 1
    WRITES_BLOCKED = 2
    EMERGENCY = 3


class StorageCapacityUnavailable(RuntimeError):
    """当前实际数据文件系统不允许启动新导入或新增普通持久数据。"""


@dataclass(frozen=True, slots=True)
class StorageCapacitySnapshotV1:
    """一次即时观测；未知值按最严档处理，不承担并发磁盘预留。"""

    available_bytes: int | None
    available_inodes: int | None
    profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION

    def __post_init__(self) -> None:
        """只允许安装器登记的两套策略，避免未知策略被默认为较宽松的阈值。"""

        if not isinstance(self.profile, StorageCapacityProfileV1):
            raise ValueError("storage_capacity_profile_invalid")

    @property
    def tier(self) -> StorageCapacityTierV1:
        """同时评价两种资源并取较严档，阈值相等时仍属于上一档。

        返回:
            StorageCapacityTierV1: 一次观测的限制档位；任一资源未知或无效均为紧急档。
        """

        values = (self.available_bytes, self.available_inodes)
        if any(type(value) is not int or value < 0 for value in values):
            return StorageCapacityTierV1.EMERGENCY
        assert self.available_bytes is not None and self.available_inodes is not None
        imports, writes, emergency = self.profile.thresholds_gib
        for tier, bytes_threshold, inode_threshold in (
            (StorageCapacityTierV1.EMERGENCY, emergency * _GIB, 1_000_000),
            (StorageCapacityTierV1.WRITES_BLOCKED, writes * _GIB, 2_000_000),
            (StorageCapacityTierV1.IMPORTS_PAUSED, imports * _GIB, 3_000_000),
        ):
            if self.available_bytes < bytes_threshold or self.available_inodes < inode_threshold:
                return tier
        return StorageCapacityTierV1.NORMAL

    def require_new_import(self) -> None:
        """只用于创建新导入父资源之前；已运行任务的续租、取消和清理不调用它。"""

        if self.tier >= StorageCapacityTierV1.IMPORTS_PAUSED:
            raise StorageCapacityUnavailable(ImportWaitReason.STORAGE.value)

    def require_persistent_write(self) -> None:
        """阻止普通新增持久数据；失败登记、撤权和清理必须保留各自原有写通路。"""

        if self.tier >= StorageCapacityTierV1.WRITES_BLOCKED:
            raise StorageCapacityUnavailable("knowledge_storage_persistent_writes_blocked")
