"""用容器只读配置和各运行角色的套接字装配工作台 HTTP 服务。"""

from pathlib import Path

from agent_contracts.deployment.runtime_layout import OPERATION_LOCK_RUNTIME_TARGET
from agent_contracts.observability.failure_location import write_failure_location_v1
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from lyraflock_server.combined_application import serve_application
from lyraflock_server.oci.ports import oci_workbench_ports


def main() -> int:
    """运行租约覆盖启动、所有请求和正常退出，应用只监听 Compose 私网。"""
    try:
        config = OciWorkbenchConfiguration.load()
        with hold_bound_operation_lock(Path(OPERATION_LOCK_RUNTIME_TARGET), mode=OperationLockMode.SHARED_RUNTIME):
            ports = oci_workbench_ports(knowledge=config.knowledge_network is not None)
            serve_application(config, platform=ports, host="0.0.0.0", port=8000)
    except Exception as error:
        write_failure_location_v1(error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
