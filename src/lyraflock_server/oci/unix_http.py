"""实例内 HTTP 套接字仅接受工作台身份，每个请求在独立进程中处理。"""

import fcntl
import os
import socket
import socketserver
import stat
import struct
from http.server import BaseHTTPRequestHandler

from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID
from agent_contracts.foundation.strict_json import loads_strict_json
from app.composition.workbench.oci_configuration import OciPortRole, oci_port_socket


class PortRequest(BaseHTTPRequestHandler):
    """本机受控端口的请求处理；诊断与凭据字段不进入服务器访问日志。"""

    timeout = 5

    def log_message(self, format: str, *args: object) -> None:
        pass


def read_json(request: BaseHTTPRequestHandler, *, maximum: int) -> object:
    lengths = request.headers.get_all("content-length", [])
    if (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
            or not 0 < int(lengths[0]) <= maximum or request.headers.get("transfer-encoding")
            or request.headers.get_content_type() != "application/json"):
        raise ValueError("workbench_port_request_invalid")
    expected = int(lengths[0])
    raw = request.rfile.read(expected)
    if len(raw) != expected:
        raise ValueError("workbench_port_request_truncated")
    return loads_strict_json(raw.decode("utf-8"))


class _PortServer(socketserver.ForkingMixIn, socketserver.UnixStreamServer):
    max_children = 4

    def verify_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> bool:
        if not isinstance(request, socket.socket):
            return False
        credentials = request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _, uid, _ = struct.unpack("3i", credentials)
        return int(uid) == RUNTIME_UID


def serve_port(role: OciPortRole, handler: type[PortRequest], *, owner_uid: int) -> int:
    """独占本实例的套接字目录后接管前次退出留下的节点，隔离每次复制的截止时间。"""
    path = oci_port_socket(role)
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if (os.geteuid() != owner_uid or info.st_uid != owner_uid or info.st_gid != RUNTIME_GID
                or stat.S_IMODE(info.st_mode) != 0o750):
            raise ValueError("workbench_port_socket_directory_invalid")
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            stale = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(stale.st_mode) or stale.st_uid != owner_uid:
                raise ValueError("workbench_port_socket_invalid")
            path.unlink()
        os.umask(0o077)
        with _PortServer(str(path), handler) as server:
            os.chown(path, -1, RUNTIME_GID)
            os.chmod(path, 0o660)
            try:
                server.serve_forever()
            finally:
                path.unlink(missing_ok=True)
    finally:
        os.close(directory)
    return 0


__all__ = ["PortRequest", "read_json", "serve_port"]
