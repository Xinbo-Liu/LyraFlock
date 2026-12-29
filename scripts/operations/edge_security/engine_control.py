"""核对已登记的本地 Docker 端点、守护进程及其所属 systemd 服务。"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from agent_contracts.deployment.docker_engine import DockerEngine
from scripts.operations.edge_security._docker_socket_peer import docker_socket_peer_pid


def docker_command(engine: DockerEngine, arguments: Sequence[str]) -> tuple[str, ...]:
    """显式端点优先于调用进程的 Docker 环境。"""
    return ("docker", *engine.cli_host_arguments, *arguments)


def _properties(query: Callable[[Sequence[str]], str], unit: str, names: str) -> dict[str, str]:
    raw = query(("systemctl", "show", "--property=" + names, "--", unit))
    return dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)


def _read_identity(command: Sequence[str]) -> str:
    """共享节点的只读探针仅执行 systemd 属性和 Docker 引擎 ID 查询。"""
    arguments = tuple(command)
    if (len(arguments) == 5 and arguments[:2] == ("systemctl", "show") and arguments[2].startswith("--property=")
            and arguments[3] == "--"):
        return subprocess.check_output(["systemctl", "show", arguments[2], "--", arguments[4]], text=True, timeout=10)
    if (len(arguments) == 6 and arguments[:2] == ("docker", "--host")
            and arguments[3:] == ("info", "--format", "{{.ID}}")):
        return subprocess.check_output(["docker", "--host", arguments[2], "info", "--format", "{{.ID}}"],
                                       text=True, timeout=10)
    raise ValueError("docker_engine_identity_query_invalid")


def verify_engine(engine: DockerEngine, query: Callable[[Sequence[str]], str] = _read_identity) -> None:
    """在读取 Docker 对象或变更入口前，以 Unix socket、systemd 和 Engine ID 交叉核对归属。"""
    path = Path(engine.socket_path)
    peer = docker_socket_peer_pid(path)
    service = _properties(query, engine.systemd_unit, "Id,ActiveState,MainPID,TriggeredBy")
    pid = int(service.get("MainPID") or "0")
    if service.get("Id") != engine.systemd_unit or service.get("ActiveState") != "active" or pid <= 1:
        raise ValueError("docker_engine_service_inactive")
    # 普通监听可直接匹配 MainPID。由 systemd 创建的 socket 还须反查实际触发服务及监听文件。
    owned = peer == pid
    if not owned and peer == 1:
        for name in service.get("TriggeredBy", "").split():
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]*\.socket", name):
                continue
            unit = _properties(query, name, "ActiveState,Triggers,Listen")
            if unit.get("ActiveState") != "active" or engine.systemd_unit not in unit.get("Triggers", "").split():
                continue
            listeners = re.findall(r"(/\S+) \(Stream\)", unit.get("Listen", ""))
            if any(os.path.exists(item) and path.samefile(item) for item in listeners):
                owned = True
                break
    if not owned:
        raise ValueError("docker_engine_socket_service_mismatch")
    if query(docker_command(engine, ("info", "--format", "{{.ID}}"))).strip() != engine.engine_id:
        raise ValueError("docker_engine_identity_changed")
