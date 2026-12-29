"""原轮预算、管理截止和资源队列在真实异步边界上的行为。"""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from agent_contracts.plugins.models import PluginCallContext, PluginConfiguration, PluginExecutionLimits, PluginResult
from agent_contracts.runtime.tool_catalog import ToolParameterValidation
from app.application.plugins.manager import PluginManager, PluginUnavailable
from app.infrastructure.plugins.mcp import runtime as mcp_runtime
from app.infrastructure.plugins.mcp.resources import McpCallBudget, McpQueueFull
from tests.mcp_test_support import mcp_configuration
from tests.plugin_test_support import Provider, Runtime, authorized, call_context, configuration


def test_resource_queue_rejects_expired_free_slot_and_reclaims_cancelled_waiters() -> None:
    """截止在无挂起路径也生效；有界等待和取消不会保留幽灵许可或阻塞其他实例。"""
    async def scenario() -> None:
        budget, loop = McpCallBudget(capacity=1), asyncio.get_running_loop()
        with pytest.raises(TimeoutError):
            async with budget.lease("expired", limit=1, queued=1, deadline=loop.time() - 1):
                raise AssertionError("expired call entered the sending boundary")
        ready, release = asyncio.Event(), asyncio.Event()
        order: list[str] = []

        async def hold() -> None:
            async with budget.lease("holder", limit=1, queued=1, deadline=loop.time() + 2):
                ready.set()
                await release.wait()

        async def wait(identity: str, name: str) -> None:
            async with budget.lease(identity, limit=1, queued=2, deadline=loop.time() + 2):
                order.append(name)
                await asyncio.sleep(0)

        holder = asyncio.create_task(hold())
        await ready.wait()
        a1, a2 = asyncio.create_task(wait("a", "a1")), asyncio.create_task(wait("a", "a2"))
        b1, cancelled = asyncio.create_task(wait("b", "b1")), asyncio.create_task(wait("cancelled", "cancelled"))
        await asyncio.sleep(0)
        with pytest.raises(McpQueueFull):
            async with budget.lease("a", limit=1, queued=2, deadline=loop.time() + 2):
                raise AssertionError("full queue admitted another waiting call")
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        release.set()
        await asyncio.gather(holder, a1, a2, b1)
        assert order == ["a1", "b1", "a2"]
        async with budget.lease("after", limit=1, queued=1, deadline=loop.time() + 2):
            pass
    asyncio.run(scenario())


@pytest.mark.parametrize("probe", [False, True])
def test_failed_startup_keeps_shared_capacity_until_cleanup(monkeypatch: pytest.MonkeyPatch, probe: bool) -> None:
    """两份失败资源仍在关闭时，第三份激活或探测不能提前建立网络资源。"""
    async def scenario() -> None:
        closing, release = asyncio.Event(), asyncio.Event()
        started = 0

        class FailingRuntime:
            _owner = None

            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            async def start(self) -> None:
                nonlocal started
                started += 1
                raise RuntimeError("synthetic startup failure")

            async def aclose(self) -> None:
                if started == 2:
                    closing.set()
                await release.wait()

        monkeypatch.setattr(mcp_runtime, "McpPluginRuntime", FailingRuntime)
        provider = mcp_runtime.McpPluginProvider(lambda reference: "synthetic-secret")
        candidate = mcp_configuration(plugin_id="external", tools={"read": "external.read"})
        deadline = asyncio.get_running_loop().time() + 2
        open_resource = provider.probe if probe else provider.open_until
        tasks = [asyncio.create_task(open_resource(candidate, deadline)) for _ in range(2)]
        await closing.wait()
        tasks.append(asyncio.create_task(open_resource(candidate, deadline)))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert started == 2
        release.set()
        failures = await asyncio.gather(*tasks, return_exceptions=True)
        assert started == 3 and all(isinstance(error, RuntimeError) for error in failures)
    asyncio.run(scenario())


def test_authorization_wait_consumes_the_original_call_deadline() -> None:
    """调用在授权阶段耗尽预算时结束，不能再派发给资源。"""
    async def scenario() -> None:
        manager = PluginManager((Provider(),))
        await manager.start((configuration(),))
        waiting, cancelled = asyncio.Event(), asyncio.Event()

        async def authorize() -> bool:
            waiting.set()
            try:
                await asyncio.Event().wait()
                return True
            finally:
                cancelled.set()

        try:
            context = replace(call_context(), deadline_monotonic=asyncio.get_running_loop().time() + 0.02)
            with pytest.raises(PluginUnavailable, match="plugin_call_deadline_exhausted"):
                await manager.invoke(manager.snapshot()[0], "{}", context, authorize=authorize)
            assert waiting.is_set() and cancelled.is_set()
        finally:
            await manager.aclose()
    asyncio.run(scenario())


def test_provider_startup_and_manager_catalog_share_the_configured_deadline() -> None:
    """配置预算可大于管理器默认值，工厂取得同一绝对截止而非新的完整时长。"""
    async def scenario() -> None:
        deadlines: list[float] = []

        class BudgetProvider(Provider):
            def startup_timeout_seconds(self, candidate: PluginConfiguration) -> float:
                return 1.0

            async def open_until(self, candidate: PluginConfiguration, deadline: float) -> Runtime:
                deadlines.append(deadline)
                await asyncio.sleep(0.005)
                return await super().open(candidate)

        provider = BudgetProvider()
        manager = PluginManager((provider,), startup_seconds=0.001)
        start = asyncio.get_running_loop().time()
        await manager.start((configuration(),))
        try:
            assert manager.status()[0]["state"] == "ready"
            assert len(deadlines) == 1 and start < deadlines[0] < start + 1.1
        finally:
            await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["display-and-budgets", "permission", "schema"])
def test_original_tool_contract_survives_display_change_with_minimum_budgets(
    change: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """展示或额度变化可复用原合同；权限和参数语义变化仍拒绝原轮调用。"""
    monkeypatch.setattr("app.application.tools.catalog.prepare_schema", AsyncMock())
    monkeypatch.setattr("app.application.plugins.manager.schema_issues", AsyncMock(return_value=()))
    async def scenario() -> None:
        received: list[PluginCallContext] = []
        updated = False

        class CapturingRuntime(Runtime):
            async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
                received.append(context)
                return await super().invoke(tool_ref, arguments_json, context)

        class ChangingProvider(Provider):
            async def open(self, candidate: PluginConfiguration) -> Runtime:
                runtime = CapturingRuntime(candidate)
                original = runtime.contributions[0]
                spec = replace(original.spec, parameter_validation=ToolParameterValidation(
                    mode="isolated", timeout_ms=1000 if updated else 500),
                    description="当前模型说明" if updated else "原轮模型说明")
                if updated and change == "permission":
                    spec = replace(spec, operations=(replace(spec.operations[0], required_scopes=("other.read",)),))
                if updated and change == "schema":
                    spec = replace(spec, parameters_json='{"type":"object","required":["changed"]}')
                runtime.contributions = (replace(original, spec=spec, execution_limits=PluginExecutionLimits(
                    2.0 if updated else 1.0, 1 if updated else 2, 4 if updated else 2)),)
                self.resources.append(runtime)
                return runtime

        manager = PluginManager((ChangingProvider(),))
        await manager.start((configuration(),))
        original = manager.snapshot()[0]
        updated = True
        await manager.wait(manager.submit("refresh", configuration()).operation_id)
        try:
            if change == "display-and-budgets":
                before = asyncio.get_running_loop().time()
                result = await manager.invoke(original, "{}", call_context(), authorize=authorized)
                assert result.status == "success" and original.spec.description == "原轮模型说明"
                assert received[0].execution_limits == PluginExecutionLimits(1.0, 1, 2)
                assert received[0].parameter_validation is not None
                assert received[0].parameter_validation.timeout_ms == 500
                assert received[0].deadline_monotonic <= before + 1.1
            else:
                with pytest.raises(PluginUnavailable, match="plugin_contract_changed"):
                    await manager.invoke(original, "{}", call_context(), authorize=authorized)
                assert received == []
        finally:
            await manager.aclose()
    asyncio.run(scenario())
