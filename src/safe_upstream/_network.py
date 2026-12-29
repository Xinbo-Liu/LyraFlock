"""受控 DNS 全候选解析与固定 IP TCP/TLS 连接实现。"""

from __future__ import annotations

import asyncio
import socket
import ssl
from ipaddress import IPv4Address, IPv6Address, ip_address

__all__ = ["connect_fixed_network_target", "resolve_network_target"]

type IpAddress = IPv4Address | IPv6Address


async def resolve_network_target(host: str, port: int) -> tuple[IpAddress, ...]:
    """异步解析规范域名的全部 TCP 候选，返回去重的 IPv4/IPv6 地址。

    端口由调用方校验；不支持的地址族及底层解析错误继续向上传播。
    """

    records = await asyncio.get_running_loop().getaddrinfo(
        host,
        port,
        family=socket.AF_UNSPEC,
        type=socket.SOCK_STREAM,
        proto=socket.IPPROTO_TCP,
    )
    addresses: list[IpAddress] = []
    for family, _socket_type, _protocol, _canonical_name, socket_address in records:
        if family not in {socket.AF_INET, socket.AF_INET6}:
            raise ValueError("DNS 返回不支持的地址族")
        candidate = ip_address(str(socket_address[0]))
        if candidate not in addresses:
            addresses.append(candidate)
    return tuple(addresses)

async def connect_fixed_network_target(host: str, port: int, tls_server_name: str | None) -> None:
    """连接调用方已准入的数值 IP 和端口，并在启用 TLS 时核验原主机证书。

    tls_server_name 为空时只建立 TCP，不创建 TLS 上下文。连接、握手或关闭失败向上传播；
    连接及可选握手完成后关闭 writer，并等待关闭结束。
    """

    tls_context = ssl.create_default_context() if tls_server_name is not None else None
    _reader, writer = await asyncio.open_connection(
        host=host,
        port=port,
        ssl=tls_context,
        server_hostname=tls_server_name,
    )
    writer.close()
    await writer.wait_closed()
