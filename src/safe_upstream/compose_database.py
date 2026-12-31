"""单机容器只解析本项目的固定数据库服务，禁止多目标或非私网地址。"""

import socket
from ipaddress import IPv4Address, IPv4Network, ip_address

__all__ = ["resolve_database_address"]

_PRIVATE_NETWORKS = tuple(IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def resolve_database_address() -> str:
    """要求 db 的全部 TCP 记录只指向一个私网 IPv4 地址，连接时仍需核验服务器证书。"""
    records = socket.getaddrinfo("db", 5432, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    addresses = {ip_address(str(record[4][0])) for record in records}
    if len(addresses) == 1:
        address = addresses.pop()
        if isinstance(address, IPv4Address) and any(address in network for network in _PRIVATE_NETWORKS):
            return str(address)
    raise ValueError("standalone_database_address_invalid")
