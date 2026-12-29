"""空网络 broker 通过专用 Unix FD 请求宿主当前权限裁决，不取得数据库连接或凭据。"""

from __future__ import annotations

import os
import re
import socket
import struct
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict
from typing import Protocol

from agent_contracts.foundation.visual_index import VISUAL_FRAME_BYTES, VisualReading
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from knowledge_base.adapters.execution._posix_scm_rights import (
    PosixScmRightsError,
    close_descriptors_v1,
    collect_received_descriptors_v1,
    receive_seqpacket_v1,
    send_seqpacket_v1,
)
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.governance.operation_authority import resolve_operation_authority_v1
from knowledge_base.adapters.governance.visual_recognition import HostVisualSession
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.import_processing.import_operation_identity import ImportOperationIdentityV1
from knowledge_base.ports.local_launcher import AuthorityLookup

AUTHORITY_RELAY_DESCRIPTOR_V1 = 6
_MAXIMUM_BYTES = 4096
_REQUEST_SECONDS = 5.0
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")



def _remaining(operation: ImportOperationIdentityV1, boottime_ns: Callable[[], int]) -> float:
    now = boottime_ns()
    if type(now) is not int or not operation.parent_started_boottime_ns <= now < operation.parent_deadline_boottime_ns:
        raise LocalLauncherFailure("content_task_broker_authority_deadline_exhausted")
    return min(_REQUEST_SECONDS, (operation.parent_deadline_boottime_ns - now) / 1_000_000_000)


class OperationAuthorityResolverV1(Protocol):
    """单次当前权限核验，不允许传入路径、SQL、账户或连接设置。"""

    def resolve(self, *, operation_ref: str, request_digest: str) -> ManagementAccessContextV1 | None:
        """按原操作和请求摘要读取当前管理授权，失效时返回空结果。"""
        ...


    def recognize(self, *, descriptor: int, pixel_digest: str, describe: bool, deadline_ns: int) -> VisualReading:
        """在当前授权导入操作内提交单幅已封存像素。"""
        ...


class OperationAuthorityRelayClientV1:
    """只持有私有 FD6；每帧绑定原操作、递增序列与第一份请求摘要。"""

    def __init__(
        self,
        connection: socket.socket,
        *,
        operation: ImportOperationIdentityV1,
        launcher_pid: int,
        boottime_ns: Callable[[], int],
    ) -> None:
        if (
            connection.family != socket.AF_UNIX
            or connection.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_SEQPACKET
            or struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            != (launcher_pid, 0, 0)
        ):
            raise LocalLauncherFailure("content_task_broker_authority_peer_invalid")
        connection.set_inheritable(False)
        self._connection, self._operation, self._boottime_ns = connection, operation, boottime_ns
        self._sequence = 0
        self._digest: str | None = None
        self._closed = False

    def resolve(self, *, operation_ref: str, request_digest: str) -> ManagementAccessContextV1 | None:
        """不缓存授权结果；每次调用都让宿主以原主体重核当前权限。"""
        if (
            self._closed
            or operation_ref != self._operation.operation_ref
            or _DIGEST.fullmatch(request_digest) is None
            or self._digest not in (None, request_digest)
        ):
            raise LocalLauncherFailure("content_task_broker_authority_request_invalid")
        self._digest = request_digest
        self._sequence += 1
        request = {
            "version": 1,
            "operation_ref": operation_ref,
            "operation_identity_digest": self._operation.digest,
            "request_digest": request_digest,
            "sequence": self._sequence,
        }
        try:
            self._connection.settimeout(_remaining(self._operation, self._boottime_ns))
            send_seqpacket_v1(self._connection, canonical_json_bytes_v1(request), maximum_payload_bytes=_MAXIMUM_BYTES)
            raw, descriptors = receive_seqpacket_v1(
                self._connection,
                maximum_payload_bytes=_MAXIMUM_BYTES,
                maximum_descriptors=0,
            )
            if descriptors:
                close_descriptors_v1(descriptors)
                raise ValueError("authority descriptors")
            value = decode_canonical_json_object_v1(raw, field_name="authority relay response")
            if (
                set(value) != {*request, "available", "authority"}
                or type(value["version"]) is not int
                or type(value["sequence"]) is not int
                or any(value[key] != member for key, member in request.items())
                or type(value["available"]) is not bool
                or not value["available"]
            ):
                raise ValueError("authority response")
            _remaining(self._operation, self._boottime_ns)
            return None if value["authority"] is None else ManagementAccessContextV1.from_object(value["authority"])
        except (OSError, ValueError, RuntimeError) as error:
            self.close()
            raise LocalLauncherFailure("content_task_broker_authority_unavailable") from error

    def recognize(self, *, descriptor: int, pixel_digest: str, describe: bool, deadline_ns: int) -> VisualReading:
        """按剩余期限设置超时并转发像素 FD，核对响应身份；传输或协议失败时关闭中继。"""
        if self._closed:
            raise LocalLauncherFailure("content_task_broker_authority_unavailable")
        remaining = (min(deadline_ns, self._operation.parent_deadline_boottime_ns) - self._boottime_ns()) / 1e9
        if remaining <= 0:
            return VisualReading()
        self._sequence += 1
        request = {"version": 1, "operation_ref": self._operation.operation_ref,
                   "operation_identity_digest": self._operation.digest, "request_digest": self._digest,
                   "sequence": self._sequence, "pixel_digest": pixel_digest, "describe": describe,
                   "deadline": str(deadline_ns)}
        try:
            self._connection.settimeout(remaining)
            send_seqpacket_v1(self._connection, canonical_json_bytes_v1(request),
                              descriptors=(descriptor,), maximum_payload_bytes=_MAXIMUM_BYTES)
            raw, _ = receive_seqpacket_v1(
                self._connection, maximum_payload_bytes=VISUAL_FRAME_BYTES, maximum_descriptors=0
            )
            value = decode_canonical_json_object_v1(raw, field_name="visual relay response")
            if set(value) != {*request, "reading"} or any(value[k] != v for k, v in request.items()):
                raise ValueError("visual_response_invalid")
            return VisualReading.from_object(value["reading"])
        except (OSError, ValueError, RuntimeError) as error:
            self.close()
            raise LocalLauncherFailure("content_task_broker_authority_unavailable") from error

    def close(self) -> None:
        """任一协议失败或 broker 退出后关闭资格，不重连也不自动重放。"""
        if not self._closed:
            self._closed = True
            self._connection.close()


class OperationAuthorityRelayV1:
    """宿主 launcher 拥有的单连接中继，只有此端可调用 root 账号读取 helper。"""

    def __init__(
        self,
        *,
        operation: ImportOperationIdentityV1,
        deployment_paths: DeploymentPathsV1,
        boottime_ns: Callable[[], int],
        authority_lookup: AuthorityLookup | None = None,
    ) -> None:
        if os.name != "posix" or os.geteuid() != 0 or os.getegid() != 0:
            raise LocalLauncherFailure("content_task_broker_authority_host_required")
        self._visual = HostVisualSession(deployment_paths)
        self._server, self._child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            self._server.set_inheritable(False)
            self._child.set_inheritable(False)
            self._server.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
        except BaseException:
            self._server.close()
            self._child.close()
            raise
        self._operation, self._paths, self._boottime_ns = operation, deployment_paths, boottime_ns
        self._lookup = authority_lookup or (
            lambda ref, digest, timeout: resolve_operation_authority_v1(
                deployment_paths=deployment_paths, operation_ref=ref, request_digest=digest, timeout_seconds=timeout,
            )
        )
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._broker_pid: int | None = None
        self._sequence = 0
        self._digest: str | None = None

    @property
    def child_descriptor(self) -> int:
        """只供 fresh-exec file-actions 映射，不能放入工作器容器或环境变量。"""
        return self._child.fileno()

    def start(self, *, broker_pid: int) -> None:
        """PID 已移交 process handle 后才服务，逐包凭据必须来自该精确 broker。"""
        if self._thread is not None or self._stopping.is_set() or type(broker_pid) is not int or broker_pid <= 1:
            raise LocalLauncherFailure("content_task_broker_authority_peer_invalid")
        self._broker_pid = broker_pid
        self._child.close()
        self._thread = threading.Thread(target=self._serve, name="operation-authority-relay", daemon=True)
        self._thread.start()

    def _receive(self) -> tuple[dict[str, object], int | None]:
        """核对内核进程凭据。视觉请求只接收一个像素 FD，授权查询不接收 FD。"""
        descriptors: list[int] = []
        try:
            raw, ancillary, flags, _address = self._server.recvmsg(
                _MAXIMUM_BYTES + 1,
                socket.CMSG_SPACE(12) + socket.CMSG_SPACE(4),
                socket.MSG_CMSG_CLOEXEC,
            )
            credentials: list[tuple[int, int, int]] = []
            invalid = False
            for level, kind, data in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS and len(data) == 12:
                    credentials.append(struct.unpack("3i", data))
                elif level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    collect_received_descriptors_v1([(level, kind, data)], descriptors)
                else:
                    invalid = True
            if (
                invalid
                or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
                or not 0 < len(raw) <= _MAXIMUM_BYTES
                or credentials != [(self._broker_pid, 0, 0)]
            ):
                raise ValueError("authority peer")
            request = decode_canonical_json_object_v1(raw, field_name="authority relay request")
            visual = "pixel_digest" in request
            extra = {"pixel_digest", "describe", "deadline"} if visual else set()
            if (
                len(descriptors) != int(visual)
                or (
                    visual
                    and (
                        not isinstance(request.get("pixel_digest"), str)
                        or not _DIGEST.fullmatch(str(request["pixel_digest"]))
                        or type(request.get("describe")) is not bool
                        or not isinstance(request.get("deadline"), str)
                        or not str(request["deadline"]).isdecimal()
                        or not self._boottime_ns()
                        < int(str(request["deadline"]))
                        <= self._operation.parent_deadline_boottime_ns
                    )
                )
                or set(request)
                != {"version", "operation_ref", "operation_identity_digest", "request_digest", "sequence", *extra}
                or type(request["version"]) is not int
                or request["version"] != 1
                or request["operation_ref"] != self._operation.operation_ref
                or request["operation_identity_digest"] != self._operation.digest
                or type(request["sequence"]) is not int
                or request["sequence"] != self._sequence + 1
                or (visual and request["request_digest"] != self._digest)
                or (
                    not visual
                    and (
                        not isinstance(request["request_digest"], str)
                        or _DIGEST.fullmatch(request["request_digest"]) is None
                        or self._digest not in (None, request["request_digest"])
                    )
                )
            ):
                raise ValueError("authority request")
            self._sequence += 1
            if isinstance(request["request_digest"], str):
                self._digest = request["request_digest"]
            return dict(request), descriptors.pop() if visual else None
        finally:
            close_descriptors_v1(descriptors)

    def _serve(self) -> None:
        try:
            while not self._stopping.is_set():
                self._server.settimeout(min(0.25, _remaining(self._operation, self._boottime_ns)))
                try:
                    request, pixels = self._receive()
                except TimeoutError:
                    continue
                if pixels is not None:
                    try:
                        reading = self._visual.recognize(
                            request=request, descriptor=pixels, stopping=self._stopping.is_set
                        )
                        self._server.settimeout(_remaining(self._operation, self._boottime_ns))
                        send_seqpacket_v1(
                            self._server,
                            canonical_json_bytes_v1({**request, "reading": asdict(reading)}),
                            maximum_payload_bytes=VISUAL_FRAME_BYTES,
                        )
                    finally:
                        os.close(pixels)
                    continue
                timeout = _remaining(self._operation, self._boottime_ns)
                started = time.monotonic()
                response: dict[str, object] = {**request, "available": False, "authority": None}
                try:
                    assert self._digest is not None
                    authority = self._lookup(self._operation.operation_ref, self._digest, timeout)
                    _remaining(self._operation, self._boottime_ns)
                    if time.monotonic() - started >= timeout or self._stopping.is_set():
                        raise TimeoutError("authority deadline")
                    response.update(available=True, authority=None if authority is None else authority.to_json_object())
                except (OSError, ValueError, RuntimeError):
                    pass
                self._server.settimeout(_remaining(self._operation, self._boottime_ns))
                send_seqpacket_v1(self._server, canonical_json_bytes_v1(response), maximum_payload_bytes=_MAXIMUM_BYTES)
                if not response["available"]:
                    return
        except (OSError, ValueError, RuntimeError, PosixScmRightsError):
            return
        finally:
            self._visual.close()
            with suppress(OSError):
                self._server.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        """同步回收线程和两个端点；helper 最多五秒，清理不得留下失去 owner 的后台调用。"""
        self._stopping.set()
        self._child.close()
        with suppress(OSError):
            self._server.shutdown(socket.SHUT_RDWR)
        if self._thread is not None and self._thread.ident is not None:
            self._thread.join(_REQUEST_SECONDS + 1.0)
            if self._thread.is_alive():
                raise LocalLauncherFailure("content_task_broker_authority_cleanup_failed")
        self._server.close()


__all__ = [
    "AUTHORITY_RELAY_DESCRIPTOR_V1", "OperationAuthorityRelayV1",
    "OperationAuthorityRelayClientV1", "OperationAuthorityResolverV1",
]
