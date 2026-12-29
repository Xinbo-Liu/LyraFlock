"""按监听入口的 Host 和路径分派 ASGI 请求，生命周期由宿主承接。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.responses import PlainTextResponse
from starlette.types import Receive, Scope, Send

from lyraflock_server.health import accepts_local_probe
from lyraflock_server.path_policy import is_workbench_http_path

if TYPE_CHECKING:
    from fastapi import FastAPI


class OriginDispatch:
    """按准确 Host 与固定路径将请求交给各自中间件，生命周期只在组合根运行。"""

    def __init__(
        self,
        *,
        lifecycle: FastAPI,
        workbench: FastAPI,
        workbench_host: str,
    ) -> None:
        self._lifecycle = lifecycle
        self._workbench = workbench
        self._workbench_host = workbench_host.encode("ascii")
        self.state = lifecycle.state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """拒绝未知 Host、重复 Host、交叉路径及 WebSocket。"""
        if scope["type"] == "lifespan":
            await self._lifecycle(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            raise RuntimeError("应用只支持 HTTP 与受控生命周期")
        if accepts_local_probe(scope):
            await self._lifecycle(scope, receive, send)
            return
        hosts = [value for key, value in scope.get("headers", ()) if key.lower() == b"host"]
        path = scope.get("path", "")
        if (
            len(hosts) == 1
            and hosts[0] == self._workbench_host
            and is_workbench_http_path(path)
        ):
            await self._workbench(scope, receive, send)
            return
        await PlainTextResponse("此地址没有对应的应用入口", status_code=404)(scope, receive, send)
