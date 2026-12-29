"""工作台数据库回环通道的 systemd 生命周期；目标与 HBA 来源由统一端点配置持有。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    HOST_JOURNALCTL_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    SYSTEMD_UNIT_ROOT_PATH,
)
from agent_contracts.deployment.runtime_layout import (
    WORKBENCH_MANAGED_FILE_HEADER as _MANAGED,
)
from app.composition.workbench.application_resources import workbench_host_environment
from app.composition.workbench.installation import WorkbenchInstallation
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1

_PROXY = "/usr/lib/systemd/systemd-socket-proxyd"


def render_units(installation: WorkbenchInstallation) -> dict[str, str]:
    """只生成原回环入口到已登记 PostgreSQL 的直连，不占用控制容器地址。"""
    resources = installation.knowledge_resources
    endpoints = KnowledgeServiceEndpointsV1.from_instance(resources)
    application = installation.application_instance_resources
    database_socket, database_service = application.database_units
    host, port = endpoints.postgres_admin_listener
    return {
        database_socket: _MANAGED
        + (
            "[Unit]\nDescription=Workbench database SSH loopback endpoint\n"
            f"PartOf={resources.target_unit}\n\n[Socket]\nListenStream={host}:{port}\n"
            f"NoDelay=yes\nService={database_service}\n\n[Install]\nWantedBy=sockets.target\n"
        ),
        database_service: _MANAGED
        + (
            "[Unit]\nDescription=Workbench database host proxy\n"
            f"Requires={database_socket}\nAfter=network.target {database_socket}\n"
            f"PartOf={resources.target_unit}\n\n[Service]\nType=simple\n"
            f"ExecStart={_PROXY} --connections-max=8 --exit-idle-time=30s "
            f"{endpoints.postgres_hostaddr}:{endpoints.postgres_port}\n"
            "DynamicUser=yes\nNoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=strict\n"
            "ProtectHome=yes\nTimeoutStopSec=15\nUMask=0077\n"
            f"LogNamespace={application.journal_namespace}\n"
        ),
    }


def _require_owned_units(installation: WorkbenchInstallation, *, allow_absent: bool = False) -> tuple[Path, ...]:
    """移除前只接受 root 管理、无重定向且有本安装器标识的两份精确文件。"""
    paths = tuple(
        Path(SYSTEMD_UNIT_ROOT_PATH) / unit for unit in installation.application_instance_resources.database_units
    )
    if allow_absent and all(not path.exists() and not path.is_symlink() for path in paths):
        return ()
    for path in paths:
        text = read_trusted_root_regular_v1(path, mode=0o644, maximum_bytes=8192).decode("utf-8")
        if text != render_units(installation)[path.name]:
            raise ValueError("workbench_database_channel_not_owned")
    return paths


def manage_channel(action: str, *, installation: WorkbenchInstallation) -> dict[str, object]:
    """宿主管理入口执行有界命令；账号和 SQL 权限由原数据库保持，不读取凭据。"""
    application = installation.application_instance_resources
    database_socket, database_service = application.database_units
    arguments: tuple[str, ...]
    if action == "start":
        _require_owned_units(installation)
        arguments = (str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "enable", "--now", database_socket)
    elif action == "stop":
        if not _require_owned_units(installation, allow_absent=True):
            return {"action": action, "units": application.database_units, "output": "not_installed"}
        arguments = (str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "disable", "--now", *application.database_units)
    elif action == "status":
        arguments = (
            str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
            "show",
            *application.database_units,
            "--property=Id,LoadState,ActiveState,SubState,Result",
        )
    elif action == "logs":
        arguments = (
            str(HOST_JOURNALCTL_EXECUTABLE_PATH),
            "--no-pager",
            "--lines=100",
            f"--namespace={application.journal_namespace}",
            "--unit=" + database_service,
        )
    elif action == "remove":
        paths = _require_owned_units(installation, allow_absent=True)
        if not paths:
            return {"action": action, "units": application.database_units, "output": "not_installed"}
        manage_channel("stop", installation=installation)
        # stop 可能与外部安装竞争，删除前重新核对所有权及精确文件。
        _require_owned_units(installation)
        for path in paths:
            path.unlink()
        arguments = (str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "daemon-reload")
    else:
        raise ValueError("workbench_database_channel_action_invalid")
    result = subprocess.run(
        arguments, capture_output=True, text=True, timeout=30, check=True, env=workbench_host_environment()
    )
    return {"action": action, "units": application.database_units, "output": result.stdout.strip()}
