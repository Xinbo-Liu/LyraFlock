"""一个 MCP 资源所有者内的有界调用队列；按实例轮转分配共享容量。"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass


class McpQueueFull(RuntimeError):
    """资源等待位已满；请求尚未派发，可以由调用者明确重新发起。"""


@dataclass(slots=True)
class _Ticket:
    ready: asyncio.Future[None]
    limit: int
    active: bool = False


class McpCallBudget:
    """只在一个事件循环与 PluginManager 所有者内协调，不能冒充多进程供应商配额。"""

    def __init__(self, capacity: int = 16) -> None:
        if type(capacity) is not int or not 0 < capacity <= 64:
            raise ValueError("mcp_owner_capacity_invalid")
        self._capacity = capacity
        self._active: dict[str, int] = {}
        self._queues: dict[str, deque[_Ticket]] = {}
        self._turns: deque[str] = deque()

    def _wake(self) -> None:
        examined = 0
        while self._turns and sum(self._active.values()) < self._capacity and examined < len(self._turns):
            identity = self._turns.popleft()
            queue = self._queues[identity]
            while queue and queue[0].ready.cancelled():
                queue.popleft()
            if not queue:
                del self._queues[identity]
                examined = 0
                continue
            ticket = queue[0]
            if self._active.get(identity, 0) < ticket.limit:
                queue.popleft()
                ticket.active = True
                self._active[identity] = self._active.get(identity, 0) + 1
                ticket.ready.set_result(None)
                examined = 0
            else:
                examined += 1
            self._turns.append(identity)

    @asynccontextmanager
    async def lease(self, identity: str, *, limit: int, queued: int, deadline: float) -> AsyncIterator[None]:
        """等待计入原调用截止；取消释放原票据，不保留无人消费的许可。"""
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        queue = self._queues.get(identity)
        if queue is not None and len(queue) >= queued:
            raise McpQueueFull("mcp_queue_full")
        ticket = _Ticket(asyncio.get_running_loop().create_future(), limit)
        if queue is None:
            queue = self._queues[identity] = deque()
            self._turns.append(identity)
        queue.append(ticket)
        self._wake()
        try:
            async with asyncio.timeout_at(deadline):
                await ticket.ready
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError
                yield
        finally:
            if ticket.active:
                remaining = self._active[identity] - 1
                if remaining:
                    self._active[identity] = remaining
                else:
                    del self._active[identity]
            else:
                ticket.ready.cancel()
                queue = self._queues.get(identity)
                if queue is not None and ticket in queue:
                    queue.remove(ticket)
            self._wake()
