"""MCP 的真实 TCP 分页、超时与订阅测试；使用本机隔离私网，不替换客户端传输。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import IPv4Address

import pytest
import uvicorn
from mcp.server.subscriptions import InMemorySubscriptionBus
from mcp.shared.subscriptions import ToolsListChanged
from starlette.responses import JSONResponse
from starlette.types import Message, Receive, Scope, Send

from agent_contracts.plugins.models import PluginCallContext, PluginConfiguration
from app.infrastructure.plugins.mcp import McpPluginProvider
from app.schemas.mcp_configuration import McpLimits
from scripts.testing.mcp_fixture import create_mcp_acceptance_app
from tests.mcp_test_support import mcp_configuration

_PORT = int(os.environ.get("LYRAFLOCK_MCP_ACCEPTANCE_PORT", "0"))
_TOKEN = "synthetic-mcp-http-acceptance-token"


@pytest.fixture(scope="module")
def acceptance_host() -> str:
    """选择本机可绑定的隔离私网 IPv4；显式地址错误由实际绑定与准入校验报告。"""
    import fcntl
    import struct

    explicit = os.environ.get("LYRAFLOCK_MCP_ACCEPTANCE_HOST")
    if explicit is not None:
        return str(IPv4Address(explicit))
    try:
        interfaces = socket.if_nameindex()
        with socket.socket() as query:
            for _, name in interfaces:
                try:
                    # SIOCGIFADDR 只读取本机接口，不发送请求或建立外网连接。
                    data = fcntl.ioctl(query.fileno(), 0x8915, struct.pack("256s", name.encode()))
                    address = IPv4Address(data[20:24])
                    if (not address.is_private or address.is_loopback or address.is_link_local
                            or address.is_reserved or address.is_unspecified or address.is_multicast):
                        continue
                    host = str(address)
                    with socket.socket() as listener:
                        listener.bind((host, 0))
                    return host
                except OSError:
                    continue
    except OSError:
        pass
    pytest.skip("当前环境未提供可读取、可绑定的隔离私网 IPv4 地址")


class _ObservedService:
    """记录真实请求，并提供可结束的延迟及两页目录；工具执行交给官方 SDK。"""

    def __init__(self, mode: str, host: str, port: int) -> None:
        """每例独占服务、计数和故障模式，不读取真实业务系统。"""
        self.notifications = InMemorySubscriptionBus()
        self.app = create_mcp_acceptance_app(_TOKEN, host=host, subscriptions=self.notifications)
        self.mode = mode
        self.port = port
        self.methods: Counter[str] = Counter()
        self.release_call = asyncio.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """观察实际入站请求；只在指定反例修改官方响应或施加可结束的延迟。"""
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        messages, body = [], b""
        while True:
            message = await receive()
            messages.append(message)
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        document = json.loads(body)
        method = document.get("method")
        self.methods[method] += 1
        if self.mode == "timeout" and method == "tools/call":
            await self.release_call.wait()

        async def replay() -> Message:
            """请求只读一次，再按原顺序交给 SDK。"""
            return messages.pop(0) if messages else await receive()

        if self.mode != "pages" or method != "tools/list":
            # 订阅保持真实流式传输；只有分页目录使用有界合成响应。
            await self.app(scope, replay, send)
            return

        outgoing: list[Message] = []

        async def capture(message: Message) -> None:
            """只缓冲本夹具的有界合成 JSON 响应。"""
            outgoing.append(message)

        await self.app(scope, replay, capture)
        status = outgoing[0].get("status")
        if status != 200:
            for message in outgoing:
                await send(message)
            return
        payload = json.loads(b"".join(message.get("body", b"") for message in outgoing))
        tools = payload["result"]["tools"]
        selected = next(tool for tool in tools if tool["name"] == "read_value")
        if document.get("params", {}).get("cursor"):
            payload["result"]["tools"] = [tool for tool in tools if tool["name"] != "read_value"]
            payload["result"].pop("nextCursor", None)
        else:
            payload["result"]["tools"] = [selected]
            payload["result"]["nextCursor"] = "fixture_second"
        await JSONResponse(payload)(scope, receive, send)


@asynccontextmanager
async def _service(mode: str, host: str) -> AsyncIterator[_ObservedService]:
    """持有原监听 socket 直到退出，避免挑选端口后重新绑定产生竞争。"""
    with socket.socket() as listener:
        listener.bind((host, _PORT))
        observed = _ObservedService(mode, host, listener.getsockname()[1])
        server = uvicorn.Server(uvicorn.Config(observed, host=host, port=observed.port, access_log=False,
            log_level="critical", ws="none", timeout_graceful_shutdown=1))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(3):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("隔离 HTTP 服务未启动")
                    await asyncio.sleep(0.01)
            yield observed
        finally:
            observed.release_call.set()
            server.should_exit = True
            async with asyncio.timeout(3):
                await task


def _configuration(host: str, port: int, *,
                   plugin_id: str = "http_fixture", call_timeout: float = 2.0) -> PluginConfiguration:
    """只复用已登记授权范围；合成服务使用独立认证主体和完整实例策略。"""
    tools = {"read_value": "records.list"}
    limits = McpLimits(schema_timeout_seconds=1.5, call_timeout_seconds=call_timeout)
    return mcp_configuration(plugin_id=plugin_id, host=host, port=port, tools=tools, limits=limits)


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务")
@pytest.mark.parametrize("mode", ["pages", "timeout"])
def test_real_http_call_preserves_results_and_never_resubmits(mode: str, acceptance_host: str) -> None:
    """分页完整列举后只提交一次，派发后超时不重新发现或重发。"""
    async def scenario() -> None:
        async with _service(mode, acceptance_host) as observed:
            provider = McpPluginProvider(lambda _reference: _TOKEN)
            runtime = await provider.open(_configuration(acceptance_host, observed.port))
            try:
                assert [item.spec.tool_ref for item in runtime.contributions] == ["plugin.http_fixture.read_value"]
                schema_budget = runtime.contributions[0].spec.parameter_validation.timeout_ms / 1000
                deadline = asyncio.get_running_loop().time() + (schema_budget + 0.1 if mode == "timeout" else 2)
                result = await runtime.invoke("plugin.http_fixture.read_value", '{"value":"完整合成结果"}',
                    PluginCallContext("http_call", "http_trace", deadline))
                if mode == "pages":
                    assert result.status == "success" and result.value_json is not None
                    assert json.loads(result.value_json)["structuredContent"] == {
                        "fixture": True, "value": "完整合成结果"}
                    other = await provider.open(
                        _configuration(acceptance_host, observed.port, plugin_id="second_fixture"))
                    try:
                        assert other.contributions[0].spec.tool_ref == "plugin.second_fixture.read_value"
                    finally:
                        await other.aclose()
                else:
                    assert result.warnings == ("mcp_outcome_unknown",)
                denied = await runtime.invoke("plugin.http_fixture.excluded_read", "{}",
                    PluginCallContext("denied_call", "http_trace", asyncio.get_running_loop().time() + 2))
                assert denied.warnings == ("mcp_tool_denied",)
            finally:
                await runtime.aclose()
            assert runtime.health_code is not None
            assert observed.methods["tools/call"] == 1
            assert observed.methods["tools/list"] == (4 if mode == "pages" else 1)
            assert observed.methods["server/discover"] == (2 if mode == "pages" else 1)
    asyncio.run(scenario())


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="通知发生在外部 Schema 成功发布之后")
def test_real_http_catalog_notification_marks_refresh_without_rediscovery(acceptance_host: str) -> None:
    """真实订阅空闲后接收服务端目录变化，只标记待刷新，保留已发布目录。"""
    async def scenario() -> None:
        async with _service("notification", acceptance_host) as observed:
            call_timeout = 1.0
            configuration = _configuration(acceptance_host, observed.port, call_timeout=call_timeout)
            provider = McpPluginProvider(lambda _reference: _TOKEN)
            runtime = await provider.open(configuration)
            def refresh_pending() -> bool:
                """通知可能在任意 await 后到达，必须重新读取状态。"""
                return runtime.refresh_required
            try:
                assert runtime.catalog_notifications == "active" and not refresh_pending()
                # 订阅可以空闲超过普通调用超时，不能把静默当成连接丢失。
                await asyncio.sleep(call_timeout + 0.2)
                assert runtime.catalog_notifications == "active" and not refresh_pending()
                before = runtime.contributions
                await observed.notifications.publish(ToolsListChanged())
                async with asyncio.timeout(2):
                    while not refresh_pending():
                        await asyncio.sleep(0.01)
                assert runtime.contributions == before
                assert observed.methods["subscriptions/listen"] == 1
                assert observed.methods["server/discover"] == observed.methods["tools/list"] == 1
                assert observed.methods["tools/call"] == 0
            finally:
                await runtime.aclose()
    asyncio.run(scenario())
