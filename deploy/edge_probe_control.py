"""在受限 operations 容器中执行唯一的无凭据正式 TLS 边缘探针。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from agent_contracts.edge_public_identity import normalize_public_ipv4s, parse_public_ipv4
from agent_contracts.tls_edge_probe import tls_edge_probe_document
from deploy.runtime_module_authorization import authorized_python_module_args

_CERTIFICATE_TARGET = "/run/lyraflock-edge-probe/server.crt"
_IMAGE_ID_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")
_CONTAINER_ID_PATTERN = re.compile(r"[0-9a-f]{64}")
_BACKEND_HOST_PATTERN = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_EDGE_PROBE_FIELDS = tls_edge_probe_document()
EDGE_PROBE_CONTAINER_PIDS_LIMIT = 64
EDGE_PROBE_CONTAINER_MEMORY = "256m"
EDGE_PROBE_CONTAINER_CPUS = "1"


def edge_probe_container_resource_arguments() -> tuple[str, ...]:
    """返回正式与候选 TLS 探针共用的固定 Docker 资源边界。

    返回:
        tuple[str, ...]: 固定 init、进程数、内存与 CPU 限制参数。
    """

    return (
        "--init",
        "--pids-limit",
        str(EDGE_PROBE_CONTAINER_PIDS_LIMIT),
        "--memory",
        EDGE_PROBE_CONTAINER_MEMORY,
        "--cpus",
        EDGE_PROBE_CONTAINER_CPUS,
    )


class EdgeProbeFailureKind(StrEnum):
    """区分输入、进程和返回文档三类稳定失败边界。"""

    INPUT = "input"
    EXECUTION = "execution"
    DOCUMENT = "document"


class EdgeProbeError(RuntimeError):
    """携带不包含路径、端点和外部输出的边缘探针失败类别。"""

    def __init__(self, kind: EdgeProbeFailureKind) -> None:
        """保存可由上层映射为稳定诊断码的失败类别。

        参数:
            kind（EdgeProbeFailureKind）表示输入、执行或文档失败边界。
        """

        self.kind = kind
        super().__init__(kind.value)


class _CompletedProbeCommand(Protocol):
    """声明探针控制器只消费的外部命令结果字段。"""

    @property
    def returncode(self) -> int: ...

    @property
    def stdout(self) -> str: ...


type EdgeProbeContainerRunner = Callable[[Sequence[str]], _CompletedProbeCommand]


@dataclass(frozen=True, slots=True)
class EdgeProbeRequest:
    """冻结一次正式边缘探针所需且不会写入结果文档的宿主材料。"""

    operations_image: str
    operations_image_release_root: Path
    gateway_container_id: str
    certificate_file: Path
    tls_identity_ipv4: str
    gateway_port: int
    public_port: int
    backend_host: str
    backend_port: int
    registered_ipv4s: tuple[str, ...]


def run_tls_edge_probe(
    request: EdgeProbeRequest,
    *,
    run_container: EdgeProbeContainerRunner,
) -> dict[str, str]:
    """经正式 IP TLS 边缘验证证书、路由和认证拒绝边界。

    参数:
        request（EdgeProbeRequest）表示镜像、gateway、TLS 和当前拓扑材料。
        run_container（EdgeProbeContainerRunner）表示创建、执行并确认临时容器已清理的唯一边界。

    返回:
        dict[str, str]: Schema 与三项固定通过证据组成的闭合文档。
    """

    if (
        _IMAGE_ID_PATTERN.fullmatch(request.operations_image) is None
        or not request.operations_image_release_root.is_absolute()
        or _CONTAINER_ID_PATTERN.fullmatch(request.gateway_container_id) is None
        or not request.certificate_file.is_absolute()
        or "," in str(request.certificate_file)
        or _BACKEND_HOST_PATTERN.fullmatch(request.backend_host) is None
        or type(request.backend_port) is not int
        or not 1 <= request.backend_port <= 65535
    ):
        raise EdgeProbeError(EdgeProbeFailureKind.INPUT)
    try:
        identities = normalize_public_ipv4s(request.registered_ipv4s)
        tls_identity_ipv4 = parse_public_ipv4(request.tls_identity_ipv4)
        if tls_identity_ipv4 not in identities:
            raise ValueError("TLS 身份未登记")
    except ValueError as exc:
        raise EdgeProbeError(EdgeProbeFailureKind.INPUT) from exc
    if (
        type(request.gateway_port) is not int
        or not 1 <= request.gateway_port <= 65535
        or type(request.public_port) is not int
        or not 1 <= request.public_port <= 65535
    ):
        raise EdgeProbeError(EdgeProbeFailureKind.INPUT)
    try:
        module_arguments = authorized_python_module_args(
            request.operations_image_release_root,
            "operations",
            "scripts.operations.runtime.tls_edge_probe",
        )
    except (OSError, ValueError) as exc:
        raise EdgeProbeError(EdgeProbeFailureKind.INPUT) from exc
    command = (
        "docker",
        "create",
        "--rm",
        "--network",
        f"container:{request.gateway_container_id}",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        *edge_probe_container_resource_arguments(),
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=16m",
        "--mount",
        (
            f"type=bind,src={request.certificate_file},"
            f"dst={_CERTIFICATE_TARGET},readonly"
        ),
        request.operations_image,
        *module_arguments,
        "--tls-identity-ipv4",
        tls_identity_ipv4,
        "--gateway-port",
        str(request.gateway_port),
        "--certificate-file",
        _CERTIFICATE_TARGET,
        "--public-port",
        str(request.public_port),
        "--backend-host",
        request.backend_host,
        "--backend-port",
        str(request.backend_port),
        *(argument for address in identities for argument in ("--registered-ipv4", address)),
    )
    completed = run_container(command)
    if completed.returncode != 0:
        raise EdgeProbeError(EdgeProbeFailureKind.EXECUTION)
    try:
        document = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise EdgeProbeError(EdgeProbeFailureKind.DOCUMENT) from exc
    if document != _EDGE_PROBE_FIELDS:
        raise EdgeProbeError(EdgeProbeFailureKind.DOCUMENT)
    return dict(_EDGE_PROBE_FIELDS)


__all__ = [
    "EDGE_PROBE_CONTAINER_CPUS",
    "EDGE_PROBE_CONTAINER_MEMORY",
    "EDGE_PROBE_CONTAINER_PIDS_LIMIT",
    "EdgeProbeContainerRunner",
    "EdgeProbeError",
    "EdgeProbeFailureKind",
    "EdgeProbeRequest",
    "edge_probe_container_resource_arguments",
    "run_tls_edge_probe",
]
