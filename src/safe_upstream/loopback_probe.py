"""本机探测只访问回环地址和固定路径，工作台 HTTPS 使用实例专属证书。"""

import http.client
import ssl
from pathlib import Path
from typing import Final

from agent_contracts.runtime.readiness import PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH
from agent_contracts.runtime_topology import load_frozen_runtime_topology

__all__ = ["read_loopback_probe", "read_workbench_probe"]

_PORT: Final = load_frozen_runtime_topology().backend.internal_http_port
_MAX_BODY: Final = 32 * 1024


def read_loopback_probe(path: str) -> bytes:
    """直连 IPv4 回环，不读取系统代理、不转发凭据，也不跟随跳转。"""
    if path not in {PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH}:
        raise ValueError("维护探针路径无效")
    try:
        return _read(http.client.HTTPConnection("127.0.0.1", _PORT, timeout=10), path, ready_only=True)[1]
    except (OSError, http.client.HTTPException) as error:
        raise ValueError("本机探测失败") from error


def read_workbench_probe(path: str, *, port: int, certificate: Path) -> tuple[int, bytes]:
    """只信任本机实例证书。存储未就绪时返回服务的受限诊断，不接受重定向。"""
    if path not in {PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH} or not 1024 <= port <= 65535:
        raise ValueError("工作台探针地址无效")
    context = ssl.create_default_context(cafile=str(certificate))
    try:
        connection = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=10)
        return _read(connection, path, ready_only=False)
    except http.client.HTTPException as error:
        raise ConnectionError("本机工作台探测失败") from error


def _read(connection: http.client.HTTPConnection, path: str, *, ready_only: bool) -> tuple[int, bytes]:
    """限制响应类型、传输方式和字节数，避免从管理探针读取任意正文。"""
    try:
        connection.request("GET", path, headers={"Connection": "close", "Accept": "application/json"})
        with connection.getresponse() as response:
            if (response.status not in ((200,) if ready_only else (200, 503))
                    or response.getheader("Content-Type") != "application/json"
                    or response.getheader("Content-Encoding") is not None
                    or response.getheader("Transfer-Encoding") is not None
                    or response.length is None or not 0 < response.length <= _MAX_BODY):
                raise ValueError("维护探针响应无效")
            length = response.length
            body = response.read(_MAX_BODY + 1)
            if len(body) != length:
                raise ValueError("维护探针响应被截断")
            return response.status, body
    finally:
        connection.close()
