"""集中实现 POSIX Unix socket 的 SCM_RIGHTS 接收与描述符回收原语。"""

from __future__ import annotations

import array
import os
import socket
from collections.abc import Sequence
from contextlib import suppress
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING or os.name == "posix":
    import fcntl

_INTEGER_ITEM_SIZE: Final[int] = array.array("i").itemsize

__all__ = [
    "PosixScmRightsError",
    "close_descriptors_v1",
    "collect_received_descriptors_v1",
    "descriptor_is_close_on_exec_v1",
    "receive_seqpacket_v1",
    "send_seqpacket_v1",
]


class PosixScmRightsError(RuntimeError):
    """控制消息或数据包不满足不可降级的 Unix FD 传输合同。"""

    def __init__(self, failure_code: str) -> None:
        """保存可由调用边界稳定映射的 FD 传输失败码。

        参数:
            failure_code（str）表示不含系统细节的固定协议失败分类。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code


def close_descriptors_v1(descriptors: Sequence[int]) -> None:
    """关闭当前协议已取得所有权的每个描述符，并容忍清理期重复关闭。

    参数:
        descriptors（Sequence[int]）表示必须在当前失败路径统一回收的描述符集合。
    """

    for descriptor in descriptors:
        with suppress(OSError):
            os.close(descriptor)


def collect_received_descriptors_v1(
    ancillary: Sequence[tuple[int, int, bytes]],
    descriptors: list[int],
) -> bool:
    """先登记内核已安装的全部完整 FD，再报告未知、畸形或非 CLOEXEC 控制消息。

    参数:
        ancillary（Sequence[tuple[int, int, bytes]]）表示一次 ``recvmsg`` 返回的全部控制消息。
        descriptors（list[int]）表示接收已安装 FD 所有权的清理列表。

    返回:
        bool: 任一控制消息未知、畸形或 FD 不具备 CLOEXEC 时为真。
    """

    invalid = False
    for level, kind, data in ancillary:
        if level != socket.SOL_SOCKET or kind != socket.SCM_RIGHTS:
            invalid = True
            continue
        values = array.array("i")
        complete_size = len(data) - len(data) % values.itemsize
        if complete_size:
            values.frombytes(data[:complete_size])
            installed = values.tolist()
            descriptors.extend(installed)
            if any(not descriptor_is_close_on_exec_v1(descriptor) for descriptor in installed):
                invalid = True
        if not data or complete_size != len(data):
            invalid = True
    return invalid


def descriptor_is_close_on_exec_v1(descriptor: int) -> bool:
    """从内核 FD flags 确认接收的描述符不会泄露给后续 exec。

    参数:
        descriptor（int）表示待读取内核 FD flags 的非负进程描述符。

    返回:
        bool: POSIX 内核确认 ``FD_CLOEXEC`` 已设置时为真，无法读取时为假。
    """

    if os.name != "posix":
        return False
    try:
        flags = int(fcntl.fcntl(descriptor, fcntl.F_GETFD))
    except (OSError, AttributeError, TypeError, ValueError):
        return False
    return bool(flags & fcntl.FD_CLOEXEC)


def send_seqpacket_v1(
    connection: socket.socket,
    payload: bytes,
    *,
    descriptors: Sequence[int] = (),
    maximum_payload_bytes: int,
) -> None:
    """用恰好一次 sendmsg 发送一个有界数据包及其同包 SCM_RIGHTS。

    参数:
        connection（socket.socket）表示已连接的 Unix ``SOCK_SEQPACKET`` socket。
        payload（bytes）表示必须在单个数据包内完整发送的协议正文。
        descriptors（Sequence[int]）表示随正文转移给对端的本进程 FD。
        maximum_payload_bytes（int）表示协议允许的正文硬上限。
    """

    _require_seqpacket_socket_v1(connection)
    if not isinstance(payload, bytes) or not 0 < len(payload) <= maximum_payload_bytes:
        raise PosixScmRightsError("seqpacket_payload_size_invalid")
    if any(type(descriptor) is not int or descriptor < 0 for descriptor in descriptors):
        raise PosixScmRightsError("seqpacket_descriptor_invalid")
    ancillary: list[tuple[int, int, bytes]] = []
    if descriptors:
        ancillary.append(
            (
                socket.SOL_SOCKET,
                socket.SCM_RIGHTS,
                array.array("i", descriptors).tobytes(),
            )
        )
    try:
        sent = connection.sendmsg([payload], ancillary)
    except OSError as error:
        raise PosixScmRightsError("seqpacket_send_failed") from error
    if sent != len(payload):
        raise PosixScmRightsError("seqpacket_short_send")


def receive_seqpacket_v1(
    connection: socket.socket,
    *,
    maximum_payload_bytes: int,
    maximum_descriptors: int,
) -> tuple[bytes, tuple[int, ...]]:
    """单次 recvmsg 接收一个数据包；截断或任一控制错误时回收全部已安装 FD。

    参数:
        connection（socket.socket）表示已连接的 Unix ``SOCK_SEQPACKET`` socket。
        maximum_payload_bytes（int）表示正文的协议硬上限。
        maximum_descriptors（int）表示本帧允许接收的 FD 数量上限。

    返回:
        tuple[bytes, tuple[int, ...]]: 完整正文及所有权已转交调用方的 CLOEXEC 描述符。
    """

    _require_seqpacket_socket_v1(connection)
    if maximum_payload_bytes <= 0 or maximum_descriptors < 0:
        raise ValueError("seqpacket receive limits invalid")
    if os.name != "posix" or getattr(socket, "MSG_CMSG_CLOEXEC", 0) == 0:
        raise PosixScmRightsError("seqpacket_transport_unavailable")
    descriptors: list[int] = []
    ownership_transferred = False
    try:
        ancillary_size = socket.CMSG_SPACE(_INTEGER_ITEM_SIZE * (maximum_descriptors + 1))
        try:
            payload, ancillary, flags, _address = connection.recvmsg(
                maximum_payload_bytes + 1,
                ancillary_size,
                socket.MSG_CMSG_CLOEXEC,
            )
        except OSError as error:
            raise PosixScmRightsError("seqpacket_receive_failed") from error
        ancillary_invalid = collect_received_descriptors_v1(ancillary, descriptors)
        if flags & (getattr(socket, "MSG_TRUNC", 0) | getattr(socket, "MSG_CTRUNC", 0)):
            raise PosixScmRightsError("seqpacket_truncated")
        if ancillary_invalid:
            raise PosixScmRightsError("seqpacket_ancillary_invalid")
        if not payload or len(payload) > maximum_payload_bytes:
            raise PosixScmRightsError("seqpacket_payload_size_invalid")
        if len(descriptors) > maximum_descriptors:
            raise PosixScmRightsError("seqpacket_descriptor_count_invalid")
        ownership_transferred = True
        return payload, tuple(descriptors)
    finally:
        if not ownership_transferred:
            close_descriptors_v1(descriptors)


def _require_seqpacket_socket_v1(connection: socket.socket) -> None:
    """拒绝把 stream、datagram、TCP 或非 Unix socket 当作单包 FD 协议。"""

    try:
        socket_type = connection.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE)
    except OSError as error:
        raise PosixScmRightsError("seqpacket_socket_invalid") from error
    if connection.family != socket.AF_UNIX or socket_type != socket.SOCK_SEQPACKET:
        raise PosixScmRightsError("seqpacket_socket_invalid")
