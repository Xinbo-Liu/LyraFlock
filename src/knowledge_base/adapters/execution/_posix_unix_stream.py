"""集中持有评测本机 AF_UNIX 流的创建与 peer credential 原语；不承载业务帧或授权语义。"""

from __future__ import annotations

import asyncio
import os
import socket
import struct
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class PosixUnixPeerCredentialsV1:
    """Linux AF_UNIX 对端进程身份，由内核 SO_PEERCRED 返回。"""

    pid: int
    uid: int
    gid: int


def posix_unix_peer_credentials_v1(writer: asyncio.StreamWriter) -> PosixUnixPeerCredentialsV1:
    """从既有 AF_UNIX stream 读取内核 peer credentials，不接受调用方声明身份。

    参数:
        writer（asyncio.StreamWriter）表示已建立的本机 Unix stream 写端。

    返回:
        PosixUnixPeerCredentialsV1: 内核报告的对端 PID、UID 与 GID。

    异常:
        OSError: 传输不支持或读取 SO_PEERCRED 失败时原样传播。
        ValueError: 传输没有底层 socket 时抛出。
    """

    transport = writer.get_extra_info("socket")
    if transport is None:
        raise ValueError("AF_UNIX stream 缺少底层 socket")
    pid, uid, gid = struct.unpack(
        "3i",
        transport.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12),
    )
    return PosixUnixPeerCredentialsV1(pid, uid, gid)


async def open_posix_unix_connection_v1(
    path: Path,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """通过目录 FD 连接已验证的本机 socket，与服务端共用长路径地址及目录生命周期。

    参数:
        path（Path）表示业务层已完成所有者、权限与文件类型核验的绝对 socket 路径。

    返回:
        tuple[asyncio.StreamReader, asyncio.StreamWriter]: 新建立的同机流。
    """

    with _posix_unix_address_v1(path) as (_parent, address):
        return await asyncio.open_unix_connection(address)


async def start_posix_unix_server_v1(
    connected: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
    *,
    path: Path,
) -> asyncio.AbstractServer:
    """通过受管目录描述符绑定 socket，避免隔离部署的完整路径超过 AF_UNIX 地址长度。

    参数:
        connected（Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]）表示每条本机连接的
            异步处理器。
        path（Path）表示尚不存在的 socket 路径。

    返回:
        asyncio.AbstractServer: 已绑定但生命周期仍由调用方管理的 server。
    """

    with _posix_unix_address_v1(path) as (parent, address):
        listener: socket.socket | None = None
        bound: os.stat_result | None = None
        try:
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.setblocking(False)
            listener.bind(address)
            bound = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            return await asyncio.start_unix_server(connected, sock=listener)
        except BaseException:
            if listener is not None:
                listener.close()
            if bound is not None:
                # 名称已由外部清理时保留原启动异常；不能误删后来占用同名路径的文件。
                with suppress(FileNotFoundError):
                    named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                    if os.path.samestat(bound, named):
                        os.unlink(path.name, dir_fd=parent)
            raise


@contextmanager
def _posix_unix_address_v1(path: Path) -> Iterator[tuple[int, str]]:
    """在绑定或连接完成前持有原父目录 FD，成功、失败和取消均关闭该 FD。

    参数:
        path（Path）表示调用方已验证的 socket 路径；父目录不得是末级符号链接。

    返回:
        Iterator[tuple[int, str]]: 原父目录 FD 与 Linux procfs 短地址，不改变进程工作目录。
    """
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        yield parent, f"/proc/self/fd/{parent}/{path.name}"
    finally:
        os.close(parent)


__all__ = [
    "PosixUnixPeerCredentialsV1",
    "open_posix_unix_connection_v1",
    "posix_unix_peer_credentials_v1",
    "start_posix_unix_server_v1",
]
