"""按进程顺序写出已脱敏的日志行，限制排队条数、字节和停机等待。"""

from collections import deque
from concurrent.futures import Future, InvalidStateError
from contextlib import suppress
from contextvars import ContextVar
from threading import Condition, Thread
from time import monotonic
from typing import TextIO

from agent_contracts.observability.http import MAX_STRUCTURED_LOG_INTEGER
from app.observability.health import ObservabilityEmitResult, record_observability_result

delivery_receipt: ContextVar[Future[ObservabilityEmitResult] | None] = ContextVar("log_delivery_receipt", default=None)
_MAX_LINES = 512
_MAX_BYTES = 2 * 1024 * 1024
_RESERVED_LINES = 32
_RESERVED_BYTES = 128 * 1024


def _resolve(receipt: Future[ObservabilityEmitResult] | None, result: ObservabilityEmitResult) -> None:
    """请求方可以在投递期间结束等待，输出线程仍继续处理下一行。"""
    if receipt is not None:
        with suppress(InvalidStateError):
            receipt.set_result(result)


class LogOutput:
    """单一写线程拥有输出流。普通记录填满配额后仍为告警和错误预留空间。"""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._pending: deque[tuple[str, int, float, Future[ObservabilityEmitResult] | None]] = deque()
        self._bytes = 0
        self._enqueued = 0
        self._flushed = 0
        self._high_water = 0
        self._in_flight: float | None = None
        self._last_flush: float | None = None
        self._delivery_ms: int | None = None
        self._closing = False
        self._condition = Condition()
        self._writer = Thread(target=self._write, name="diagnostic-stdout", daemon=True)
        self._writer.start()

    def submit(self, line: str, *, priority: bool) -> ObservabilityEmitResult:
        """按实际 UTF-8 字节预留空间，传给线程的内容只包含已格式化的单行。"""
        size = len(line.encode("utf-8"))
        with self._condition:
            if self._closing:
                return record_observability_result(ObservabilityEmitResult.OUTPUT_CLOSED)
            if len(self._pending) >= (_MAX_LINES if priority else _MAX_LINES - _RESERVED_LINES) or (
                self._bytes + size > (_MAX_BYTES if priority else _MAX_BYTES - _RESERVED_BYTES)
            ):
                return record_observability_result(ObservabilityEmitResult.QUEUE_FULL)
            self._pending.append((line, size, monotonic(), delivery_receipt.get()))
            self._enqueued = min(self._enqueued + 1, MAX_STRUCTURED_LOG_INTEGER)
            self._high_water = max(self._high_water, len(self._pending))
            self._bytes += size
            self._condition.notify()
        return ObservabilityEmitResult.QUEUED

    def _write(self) -> None:
        """每条日志完成写入和刷新后才确认交付，单条失败仍可处理下一条。"""
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closing or self._pending)
                if not self._pending:
                    return
                line, size, submitted, receipt = self._pending.popleft()
                self._in_flight = submitted
                self._bytes -= size
            try:
                if self._stream.write(line) != len(line):
                    raise OSError("log_write_incomplete")
                self._stream.flush()
                result = ObservabilityEmitResult.ACCEPTED
            except Exception:
                result = record_observability_result(ObservabilityEmitResult.SINK_FAILURE)
            with self._condition:
                finished = monotonic()
                self._in_flight = None
                if result is ObservabilityEmitResult.ACCEPTED:
                    self._flushed = min(self._flushed + 1, MAX_STRUCTURED_LOG_INTEGER)
                    self._last_flush = finished
                    self._delivery_ms = int((finished - submitted) * 1000)
            _resolve(receipt, result)

    def statistics(self) -> dict[str, int]:
        """读取当前输出端的积压及实际刷新进度。时间以单调时钟计毫秒。"""
        with self._condition:
            now = monotonic()
            oldest = self._in_flight
            if oldest is None and self._pending:
                oldest = self._pending[0][2]
            values = {
                "enqueued": self._enqueued,
                "flushed": self._flushed,
                "depth": len(self._pending),
                "bytes": self._bytes,
                "high_water": self._high_water,
                "in_flight": int(self._in_flight is not None),
                "oldest_ms": 0 if oldest is None else int((now - oldest) * 1000),
            }
            if self._last_flush is not None and self._delivery_ms is not None:
                values.update(last_flush_age_ms=int((now - self._last_flush) * 1000), delivery_ms=self._delivery_ms)
            return values

    def close(self) -> None:
        """停止入队并限时排空。超时的待写行登记丢弃，在途写入以实际结果为准。"""
        with self._condition:
            if self._closing:
                return
            self._closing = True
            self._condition.notify()
        self._writer.join(timeout=1.0)
        with self._condition:
            while self._pending:
                _, _, _, receipt = self._pending.popleft()
                result = record_observability_result(ObservabilityEmitResult.SHUTDOWN_DROPPED)
                _resolve(receipt, result)
            self._bytes = 0
