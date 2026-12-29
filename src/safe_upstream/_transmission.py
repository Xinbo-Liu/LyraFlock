"""从实际 HTTP 传输阶段记录每请求证据；没有肯定证据的失败一律禁止重放。"""

from __future__ import annotations

import asyncio
import errno
from dataclasses import dataclass

__all__ = ["TransmissionEvidence"]


@dataclass(slots=True)
class TransmissionEvidence:
    """实例只属于一次请求，不与连接池或并发请求共享状态。"""

    stage: str = "unknown"
    http_started: bool = False
    retryable_connect_failure: bool = False
    tcp_connect_cancelled: bool = False

    async def trace(self, event: str, info: dict[str, object]) -> None:
        """从 httpcore2 trace 记录连接、TLS 和 HTTP 阶段，形成请求发送状态证据。"""
        if event.endswith(".send_request_headers.started") or event.endswith(".send_request_body.started"):
            self.http_started = True
            self.retryable_connect_failure = False
            self.stage = "http_send"
        elif event == "connection.connect_tcp.started":
            self.stage = "tcp_connect"
            self.retryable_connect_failure = False
            self.tcp_connect_cancelled = False
        elif event == "connection.connect_tcp.complete":
            self.stage = "tcp_connected"
            self.tcp_connect_cancelled = False
        elif event == "connection.start_tls.started":
            self.stage = "tls_handshake"
        elif event == "connection.start_tls.complete":
            self.stage = "tls_connected"
        elif event.endswith(".receive_response_headers.started"):
            self.stage = "response_headers"
            self.http_started = True
            self.retryable_connect_failure = False
        elif event.endswith(".receive_response_body.started"):
            self.stage = "response_body"
            self.http_started = True
            self.retryable_connect_failure = False
        elif event == "connection.connect_tcp.failed" and not self.http_started:
            error = info.get("exception")
            self.retryable_connect_failure = _is_pre_send_connect_failure(error)
            self.tcp_connect_cancelled = isinstance(error, asyncio.CancelledError)
        # TLS 失败（包括证书、握手超时）不会变成 TCP 连接失败证据。

    def confirm_data_deadline(self) -> None:
        """由请求自身已到期的 timeout context 确认 TCP 取消来自连接阶段超时。

        调用方取消没有此确认；TLS、池排队、发送阶段及缺失 trace 的取消也不能据此重放。
        """
        if self.stage == "tcp_connect" and self.tcp_connect_cancelled and not self.http_started:
            self.retryable_connect_failure = True


def _is_pre_send_connect_failure(error: object) -> bool:
    """只接受连接超时或明确的 TCP 拒绝/不可达 errno；不能按异常文本猜测。"""
    import httpcore2

    if isinstance(error, httpcore2.ConnectTimeout):
        return True
    if not isinstance(error, httpcore2.ConnectError):
        return False
    seen: set[int] = set()
    current: BaseException | None = error
    allowed = {errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ETIMEDOUT, 10060, 10061, 10065, 10051}
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OSError) and current.errno in allowed:
            return True
        current = current.__cause__ or current.__context__
    return False
