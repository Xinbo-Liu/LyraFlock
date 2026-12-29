"""宿主按原容器身份采集两路日志，内容由各应用读取方逐行独立核验。"""

from __future__ import annotations

from tempfile import TemporaryFile
from typing import BinaryIO

from agent_contracts.observability.retained_streams import (
    MAX_RETAINED_BYTES,
    RetainedLogInventory,
    measure_retained_streams,
)
from knowledge_base.adapters.governance.application_lifecycle import ApplicationContainerIdentityV1
from runtime_control.docker import PosixBoundedDockerExecutorV1


def read_application_log_inventory_v1(
    container: ApplicationContainerIdentityV1, *, docker: PosixBoundedDockerExecutorV1, destination: BinaryIO,
) -> tuple[RetainedLogInventory, dict[str, int]]:
    """从原 full ID 读取全部记录；无名临时文件分隔两个通道，传输按 stderr、stdout 排列。"""
    if container.status != "running" or container.process_id <= 0 or container.log_driver != "local":
        raise ValueError("application_logs_container_not_running")
    with TemporaryFile() as out, TemporaryFile() as err:
        docker.copy_container_logs(container.container_id, stdout=out, stderr=err,
                                   maximum_bytes=MAX_RETAINED_BYTES - destination.tell(), timeout_seconds=300)
        sizes = {"stdout": out.tell(), "stderr": err.tell()}
        out.seek(0)
        err.seek(0)
        inventory = measure_retained_streams(err, sizes["stderr"], out, sizes["stdout"], copy_to=destination)
    return inventory, sizes
