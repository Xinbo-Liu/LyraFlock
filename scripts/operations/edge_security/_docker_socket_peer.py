"""通过本机已登记的 Docker Unix socket 读取监听进程的内核身份。"""

import socket
import stat
import struct
from pathlib import Path

__all__ = ["docker_socket_peer_pid"]


def docker_socket_peer_pid(path: Path) -> int:
    """核对 socket 及父目录的宿主权限，然后读取对端 PID。"""
    metadata = path.stat()
    if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & stat.S_IWOTH:
        raise ValueError("docker_engine_socket_invalid")
    resolved = path.resolve(strict=True)
    for parent in {*path.parents, *resolved.parents}:
        info = parent.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("docker_engine_socket_parent_invalid")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(path))
        data = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return int(struct.unpack("3i", data)[0])
