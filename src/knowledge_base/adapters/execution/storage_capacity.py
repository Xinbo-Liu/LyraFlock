"""按知识实例登记的资源观测数据卷和同机共享设备的余量。"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_DATA_ROOT_PATH, KNOWLEDGE_STORAGE_CAPACITY_PATH
from agent_contracts.foundation.strict_json import loads_strict_json
from host_filesystem.trusted_posix_path import open_trusted_root_parent_v1, read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import (
    PRODUCTION_DEPLOYMENT_PATHS_V1,
    DeploymentPathsV1,
)
from knowledge_base.domain.execution.local_launcher import ImportCapacityUnavailable
from knowledge_base.domain.execution.storage_capacity import (
    ImportWaitReason,
    StorageCapacityProfileV1,
    StorageCapacitySnapshotV1,
    StorageCapacityUnavailable,
)


def _installed_resources(deployment_paths: DeploymentPathsV1) -> dict[str, object]:
    payload = read_trusted_root_regular_v1(
        deployment_paths.host_path(Path(KNOWLEDGE_STORAGE_CAPACITY_PATH)),
        mode=0o444, maximum_bytes=1024, approved_root=deployment_paths.approved_root,
    )
    value = loads_strict_json(payload.decode("utf-8"))
    if not isinstance(value, dict) or set(value) != {"storage_capacity_profile", "colocated_embedding_gpu"}:
        raise ValueError("storage_capacity_profile_invalid")
    return value


def read_installed_capacity_profile_v1(
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> StorageCapacityProfileV1:
    """读取持久写入的磁盘策略。没有显式策略时使用正式容量阈值。"""
    try:
        value = _installed_resources(deployment_paths)
    except FileNotFoundError:
        return StorageCapacityProfileV1.PRODUCTION
    return StorageCapacityProfileV1.from_installation_value(value["storage_capacity_profile"])


def _local_gpu_sample(uuid: str) -> bytes:
    """在设备所在节点取一份指定卡的实时读数。"""
    return subprocess.run(
        ("/usr/bin/nvidia-smi", "-i", uuid, "--query-gpu=uuid,memory.total,memory.free",
         "--format=csv,noheader,nounits"),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=3, env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
    ).stdout


def _require_colocated_gpu(gpu: object) -> None:
    """同机单卡布局按候选合同核对与嵌入服务共享的设备。"""
    try:
        if not isinstance(gpu, dict) or set(gpu) != {"uuid", "minimum_total_mib", "minimum_free_mib"}:
            raise ValueError
        uuid, minimum_total, minimum_free = gpu["uuid"], gpu["minimum_total_mib"], gpu["minimum_free_mib"]
        if (not isinstance(uuid, str) or re.fullmatch(
            r"GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", uuid,
        ) is None or type(minimum_total) is not int or type(minimum_free) is not int
                or not 0 < minimum_free <= minimum_total):
            raise ValueError
        sample = _local_gpu_sample(uuid)
        values = re.fullmatch(rb"(GPU-[0-9a-f-]+), *([0-9]{1,9}), *([0-9]{1,9})\n?", sample)
        if values is None or values[1] != uuid.encode("ascii"):
            raise ValueError
        total, free = int(values[2]), int(values[3])
        if not 0 <= free <= total:
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ImportCapacityUnavailable(ImportWaitReason.GPU_UNAVAILABLE.value) from None
    if total < minimum_total or free < minimum_free:
        raise ImportCapacityUnavailable(ImportWaitReason.GPU_MEMORY.value)


def require_online_import_capacity_v1(deployment_paths: DeploymentPathsV1) -> None:
    """唤醒和领取均观测知识库的数据卷，仅在同机共享嵌入设备时复核显存。"""
    try:
        resources = _installed_resources(deployment_paths)
        profile = StorageCapacityProfileV1.from_installation_value(resources["storage_capacity_profile"])
    except (OSError, ValueError) as error:
        raise ImportCapacityUnavailable(ImportWaitReason.STORAGE.value) from error
    disk = PosixHostDataStorageCapacityV1(deployment_paths=deployment_paths, profile=profile)
    try:
        disk.observe_capacity().require_new_import()
    except StorageCapacityUnavailable as error:
        raise ImportCapacityUnavailable(str(error)) from error
    if resources["colocated_embedding_gpu"] is not None:
        _require_colocated_gpu(resources["colocated_embedding_gpu"])


def observe_directory_capacity_v1(
    descriptor: int, *, profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION,
) -> StorageCapacitySnapshotV1:
    """在调用方保持打开并复核身份的数据目录上观测；不缓存健康结果。

    参数:
        descriptor（int）表示实际持久目录的稳定句柄，生命周期由调用方管理。
        profile（StorageCapacityProfileV1）表示由安装器选定并随任务密封的容量策略。

    返回:
        StorageCapacitySnapshotV1: 普通进程实际可分配的块与 inode；系统调用失败或字段无效时均为未知。
    """

    try:
        value = os.fstatvfs(descriptor)
        if (
            type(value.f_frsize) is not int
            or value.f_frsize <= 0
            or type(value.f_bavail) is not int
            or value.f_bavail < 0
            or type(value.f_favail) is not int
            or value.f_favail < 0
        ):
            return StorageCapacitySnapshotV1(None, None, profile)
        return StorageCapacitySnapshotV1(value.f_frsize * value.f_bavail, value.f_favail, profile)
    except (OSError, AttributeError):
        return StorageCapacitySnapshotV1(None, None, profile)


class PosixHostDataStorageCapacityV1:
    """仅供 root 宿主装配；容器应观测自己的已挂载 CAS 根，避免读到镜像层。"""

    def __init__(
        self, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
        profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION,
    ) -> None:
        """绑定预先批准的生产或隔离路径映射，不接受任务传入自由目录。

        参数:
            deployment_paths（DeploymentPathsV1）表示部署持有的稳定路径能力；默认使用固定生产 data 根。
            profile（StorageCapacityProfileV1）表示 root 安装器选定的策略，默认保持正式阈值。
        """

        self._deployment_paths = deployment_paths
        self._profile = profile

    def observe_capacity(self) -> StorageCapacitySnapshotV1:
        """保持实际 data 根及祖先 FD 打开，路径或容量复核失败均返回紧急档。

        返回:
            StorageCapacitySnapshotV1: 完成路径复核后的即时容量；无法证明同一目录时携带未知值。
        """

        try:
            path = self._deployment_paths.host_path(Path(KNOWLEDGE_DATA_ROOT_PATH))
            with open_trusted_root_parent_v1(
                path / "capacity-observation",
                approved_root=self._deployment_paths.approved_root,
            ) as (directory, _):
                snapshot = observe_directory_capacity_v1(directory.descriptor, profile=self._profile)
            return snapshot
        except (OSError, ValueError, AttributeError):
            return StorageCapacitySnapshotV1(None, None, self._profile)
