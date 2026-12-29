"""验证完整 Docker 容器 ID 与 Linux cgroup 记录中的容器身份。"""

from __future__ import annotations

import re
from typing import Final

_CONTAINER_ID: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_CGROUP_CONTROLLER: Final[re.Pattern[str]] = re.compile(r"(?:[a-z0-9_]+|name=[a-z0-9][a-z0-9_.-]{0,63})")


def is_full_docker_container_id_v1(value: object) -> bool:
    """判断值是否为 Docker 完整 64 位小写十六进制容器 ID。

    参数:
        value（object）表示待检查的未知值。

    返回:
        bool: 值为完整规范容器标识时为真。
    """

    return isinstance(value, str) and _CONTAINER_ID.fullmatch(value) is not None


def validate_broker_peer_cgroup_v1(cgroup_text: str, *, container_id: str) -> None:
    """证明 peer PID 的每个 cgroup 条目都精确属于同一完整容器 ID。

    参数:
        cgroup_text（str）表示从已认证 peer PID 的 ``/proc`` 文件读取的完整 cgroup 文本。
        container_id（str）表示父进程已绑定的 64 位小写 Docker 容器 ID。
    """

    if not is_full_docker_container_id_v1(container_id) or broker_peer_container_id_v1(cgroup_text) != container_id:
        raise ValueError("broker peer cgroup 身份不符")


def broker_peer_container_id_v1(cgroup_text: str) -> str:
    """从已认证对端的全部控制组记录解析唯一的完整容器 ID。"""
    if not isinstance(cgroup_text, str) or "\r" in cgroup_text or "\x00" in cgroup_text:
        raise ValueError("broker peer cgroup 输入无效")
    normalized = cgroup_text[:-1] if cgroup_text.endswith("\n") else cgroup_text
    lines = normalized.split("\n")
    if not lines or len(lines) != len(set(lines)):
        raise ValueError("broker peer cgroup 无效")
    container_id = None
    for line in lines:
        fields = line.split(":", 2)
        if len(fields) != 3 or not fields[0].isascii() or not fields[0].isdigit():
            raise ValueError("broker peer cgroup 无效")
        controllers = fields[1]
        path = fields[2]
        match = re.fullmatch(r"/docker/([0-9a-f]{64})|/system\.slice/docker-([0-9a-f]{64})\.scope", path)
        if not match or (controllers and any(not _CGROUP_CONTROLLER.fullmatch(x) for x in controllers.split(","))):
            raise ValueError("broker peer cgroup 无效")
        current = match.group(1) or match.group(2)
        if container_id is not None and current != container_id:
            raise ValueError("broker peer cgroup 身份不符")
        container_id = current
    assert container_id is not None
    return container_id


__all__ = ["broker_peer_container_id_v1", "is_full_docker_container_id_v1", "validate_broker_peer_cgroup_v1"]
