"""经宿主已核验的目录探测本机 ClamAV，只返回应答进程的内核身份。"""

import socket
import struct

__all__ = ["ping_clamav_peer_v1"]


def ping_clamav_peer_v1(directory_fd: int) -> tuple[int, int, int] | None:
    """对固定 scan.sock 发送 PING，成功时返回 PID、UID、GID，错误应答返回空。"""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(1)
        peer.connect(f"/proc/self/fd/{directory_fd}/scan.sock")
        identity = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        peer.sendall(b"zPING\x00")
        with peer.makefile("rb") as response:
            return identity if response.read(5) == b"PONG\x00" else None
