"""OCI 节点登记的本地 Docker 引擎。解析声明不依赖宿主平台。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class DockerEngine:
    """端点、管理 daemon 的服务及首次登记核实的 Engine ID。"""

    endpoint: str
    systemd_unit: str
    engine_id: str

    @classmethod
    def parse(cls, value: object) -> DockerEngine:
        if not isinstance(value, dict) or set(value) != {"endpoint", "systemd_unit", "engine_id"}:
            raise ValueError("docker_engine_registration_invalid")
        endpoint, unit, identity = value["endpoint"], value["systemd_unit"], value["engine_id"]
        if not isinstance(endpoint, str) or not endpoint.startswith("unix:///"):
            raise ValueError("docker_engine_local_endpoint_required")
        path = endpoint[len("unix://"):]
        if (not re.fullmatch(r"/[a-zA-Z0-9_./@+-]+", path) or path.startswith("//")
                or str(PurePosixPath(path)) != path or ".." in PurePosixPath(path).parts):
            raise ValueError("docker_engine_local_endpoint_required")
        if not isinstance(unit, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]{0,199}\.service", unit):
            raise ValueError("docker_engine_service_invalid")
        if not isinstance(identity, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9:-]{0,127}", identity):
            raise ValueError("docker_engine_identity_invalid")
        return cls(endpoint, unit, identity)

    @property
    def socket_path(self) -> str:
        return self.endpoint[len("unix://"):]

    @property
    def cli_host_arguments(self) -> tuple[str, str]:
        """显式选择本节点登记的引擎，不受终端 Docker context 影响。"""
        return "--host", self.endpoint

    def document(self) -> dict[str, str]:
        return {"endpoint": self.endpoint, "systemd_unit": self.systemd_unit, "engine_id": self.engine_id}
