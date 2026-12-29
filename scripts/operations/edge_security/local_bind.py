"""以最小 socket 能力核对边缘端点或本机工作台端口的绑定。"""

from __future__ import annotations

import socket
from ipaddress import IPv4Address


class LocalEndpointBindError(RuntimeError):
    """表示正式边缘端点输入非法或当前宿主不能精确绑定。"""


def assert_tcp_endpoint_bindable(
    address: IPv4Address,
    port: int,
) -> None:
    """短暂绑定后立即释放一个已验证的宿主 IPv4 TCP 端点。

    参数:
        address（IPv4Address）表示正式 gateway 将精确监听的宿主单播地址。
        port（int）表示正式 gateway 将发布的非零 TCP 端口。

    异常:
        LocalEndpointBindError: 输入类型、端口范围、socket 创建或精确 bind 失败时抛出。

    副作用:
        仅在当前进程持有端点期间创建未监听 TCP socket；不连接、监听或发送网络数据。
    """

    if not isinstance(address, IPv4Address) or type(port) is not int or not 1 <= port <= 65_535:
        raise LocalEndpointBindError("正式边缘端点输入未通过类型边界")
    candidate: socket.socket | None = None
    try:
        candidate = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        candidate.bind((str(address), port))
    except OSError as exc:
        raise LocalEndpointBindError("正式边缘端点不能被当前宿主精确绑定") from exc
    finally:
        if candidate is not None:
            candidate.close()


def loopback_port(port: int) -> int:
    """短暂核实工作台 IPv4 回环监听。端口为零时让内核选择，启动前仍需再次核实。"""
    if type(port) is not int or not (port == 0 or 1024 <= port <= 65535):
        raise LocalEndpointBindError("请指定非特权的本机端口")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
            probe.listen(1)
            return int(probe.getsockname()[1])
    except OSError as error:
        raise LocalEndpointBindError(f"本机端口 {port} 不可用") from error


__all__ = [
    "loopback_port",
    "LocalEndpointBindError",
    "assert_tcp_endpoint_bindable",
]
