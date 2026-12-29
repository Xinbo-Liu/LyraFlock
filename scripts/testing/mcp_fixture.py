"""独立 MCP 合成服务；仅返回只读合成数据，不连接其他业务系统。"""

from __future__ import annotations

import hmac

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.subscriptions import SubscriptionBus
from mcp.types import ToolAnnotations
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

__all__ = ["create_mcp_acceptance_app"]


class _FixtureAuthorization:
    """验收服务独立认证边界，不允许把宿主或真实平台 凭证用于此夹具。"""

    def __init__(self, app: ASGIApp, expected_bearer_token: str) -> None:
        """保留独立合成凭证，禁止在响应与日志中回显。"""
        self._app = app
        self._expected = ("Bearer " + expected_bearer_token).encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """只放行一个匹配的认证头，lifespan 直接交给 SDK。"""
        if scope["type"] == "http":
            values = [value for key, value in scope["headers"] if key.lower() == b"authorization"]
            if len(values) != 1 or not hmac.compare_digest(values[0], self._expected):
                await Response(status_code=401)(scope, receive, send)
                return
        await self._app(scope, receive, send)


def create_mcp_acceptance_app(expected_bearer_token: str, *, host: str,
                              subscriptions: SubscriptionBus | None = None) -> Starlette:
    """创建独立认证的官方 SDK 服务，可接入调用方发布目录变化的订阅总线。"""
    if not expected_bearer_token or not expected_bearer_token.isascii():
        raise ValueError("MCP 验收服务需要独立的非空 ASCII 凭证")
    server = MCPServer("lyraflock-isolated-mcp-acceptance", version="1.0.0", subscriptions=subscriptions)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def read_value(value: str) -> dict[str, object]:
        """返回调用者提供的合成值，用于验证完整结果与命名空间。"""
        return {"fixture": True, "value": value}

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def excluded_read() -> str:
        """验证服务端自报只读不能让未进入本地白名单的工具自动获得权限。"""
        return "该工具必须经过独立本地准入"

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def read_error() -> str:
        """返回合成执行失败，用于验证 isError 的独立失败语义。"""
        raise ValueError("合成验收失败")

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    async def announce_tool_change(ctx: Context) -> str:
        """向隔离验收订阅者发送合成目录变化事件，不修改实际工具。"""
        await ctx.notify_tools_changed()
        return "已发送合成目录变化通知"

    app = server.streamable_http_app(json_response=True, stateless_http=True, host=host)
    app.user_middleware.insert(0, Middleware(_FixtureAuthorization, expected_bearer_token=expected_bearer_token))
    return app
