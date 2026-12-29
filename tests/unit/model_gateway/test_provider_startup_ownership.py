"""提供方工厂交付后的准备失败、控制流和迟到关闭归属；不依赖具体模型、HTTP 或真实服务。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Coroutine, Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.observability.diagnostics import DiagnosticEmitter
from agent_contracts.runtime.model import ModelProviderRequest
from agent_contracts.runtime.readiness import ExternalDependencyReadinessObligation
from model_gateway.providers.contracts import (
    CompiledModelProviderProfile,
    ModelProviderFactory,
    ModelProviderReadinessContribution,
    ModelProviderRegistration,
)
from model_gateway.providers.planning import prepare_model_provider_plan
from model_gateway.providers.registry_core import ModelProviderRegistry
from model_gateway.providers.runtime_wrapper import _RegisteredModelProvider
from model_gateway.settings import ModelProviderRuntimeSettings


@dataclass(frozen=True, slots=True)
class _Profile:
    """合成注册项只提供生命周期要求的中立不可变配置。"""

    provider_ref: str
    model_config_ref: str
    timeout_seconds: float
    temperature: float
    resource_ref: str = "model_resource_startup"


def _compile(settings: ModelProviderRuntimeSettings) -> _Profile:
    """通过真实注册计划入口冻结设置，不让测试修改已准备的运行合同。"""
    return _Profile(settings.provider_ref, "model_config_startup_test", settings.timeout_seconds, settings.temperature)


def _no_readiness(_profile: CompiledModelProviderProfile) -> tuple[ModelProviderReadinessContribution, ...]:
    """本组提供方没有网络资源，不创建无关 readiness 替身。"""
    return ()


def _runtime(factory: ModelProviderFactory, *, emitter: DiagnosticEmitter | None = None,
             timeout_seconds: float = 0.02) -> _RegisteredModelProvider:
    """通过真实 compiler 和 registry 创建显式预算计划，只替换待检查的具体实现。"""
    settings = ModelProviderRuntimeSettings(provider_ref="startup_test_v1", timeout_seconds=timeout_seconds,
                                            temperature=0)
    registration = ModelProviderRegistration(
        provider_ref=settings.provider_ref,
        factory=factory,
        profile_compiler=_compile,
        readiness_probe_factory=_no_readiness,
        readiness_obligation=ExternalDependencyReadinessObligation.NONE,
    )
    plan = prepare_model_provider_plan(
        settings,
        registry=ModelProviderRegistry((registration,)),
    )
    return _RegisteredModelProvider(plan, emitter)


class _Provider:
    """生命周期计数替身；对象构造本身不取得活动外部资源。"""

    def __init__(self) -> None:
        """记录真实调用次数，不用状态设置代替关闭调用。"""
        self.start_count = 0
        self.close_count = 0

    async def astart(self) -> None:
        """记录开始执行。"""
        self.start_count += 1

    async def generate(self, request: ModelProviderRequest) -> object:
        """本组不发起业务生成。"""
        raise AssertionError("unexpected generation")

    async def aclose(self) -> None:
        """记录资源交还。"""
        self.close_count += 1


def test_long_generation_budget_keeps_start_and_close_waits_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """显式长生成配置通过真实启动和关闭路径时，不扩大生命周期等待。"""
    observed: list[float | None] = []
    real_wait = asyncio.wait

    async def recorded_wait(futures: Iterable[asyncio.Future[Any]], *, timeout: float | None = None,
                            return_when: str = asyncio.ALL_COMPLETED,
                            ) -> tuple[set[asyncio.Future[Any]], set[asyncio.Future[Any]]]:
        """保留真实异步等待和返回值，只观察实际等待边界接收到的预算。"""
        observed.append(timeout)
        return await real_wait(futures, timeout=timeout, return_when=return_when)

    async def scenario() -> None:
        """启动和关闭均由注册包装器拥有，提供方不伪造运行状态。"""
        provider = _Provider()
        runtime = _runtime(lambda _profile: provider, timeout_seconds=180.0)
        await runtime.astart()
        await runtime.aclose()
        assert provider.start_count == 1 and provider.close_count == 1

    monkeypatch.setattr(asyncio, "wait", recorded_wait)
    asyncio.run(scenario())
    assert observed == [30.0, 30.0]


@pytest.mark.parametrize("failure_stage", ["binder", "binder_property", "generate_property", "start_property"])
def test_preparation_failure_closes_once(failure_stage: str) -> None:
    """工厂已返回对象时，绑定方法或端口属性失败都必须先关闭，再对外报告失败。"""
    source = RuntimeError("implementation-private-detail")

    class Broken(_Provider):
        """在所选同步准备动作中抛出相同原异常。"""

        def __getattribute__(self, name: str) -> Any:
            """只改变受测方法的读取，不替换 wrapper 的形状检查或异步关闭实现。"""
            failing = {"binder_property": "bind_diagnostic_emitter", "generate_property": "generate",
                       "start_property": "astart"}.get(failure_stage)
            if name == failing:
                raise source
            return super().__getattribute__(name)

        def bind_diagnostic_emitter(self, emitter: DiagnosticEmitter) -> None:
            """同步绑定失败不发布可调用实例。"""
            if failure_stage == "binder":
                raise source

    async def scenario() -> None:
        """同时检查失败原因、实例未发布及显式再次关闭的幂等性。"""
        provider = Broken()
        runtime = _runtime(lambda profile: provider, emitter=lambda event: None)
        with pytest.raises(RuntimeError, match="MODEL_PROVIDER_FACTORY") as caught:
            await runtime.astart()
        assert caught.value.__cause__ is source
        assert provider.start_count == 0
        assert provider.close_count == 1
        assert str(caught.value) == "MODEL_PROVIDER_FACTORY_RESULT_INVALID"
        assert runtime._provider is None
        await runtime.aclose()
        assert provider.close_count == 1
        with pytest.raises(RuntimeError, match="已关闭"):
            await runtime.astart()

    asyncio.run(scenario())


def test_unused_diagnostic_hook_is_not_read() -> None:
    """没有诊断端时不访问实现的绑定属性，避免无关属性故障阻断正常启动。"""
    class Provider(_Provider):
        """访问未启用的扩展钩子即报错。"""

        @property
        def bind_diagnostic_emitter(self) -> DiagnosticEmitter:
            """标记不应发生的绑定属性读取。"""
            raise AssertionError("unused hook was accessed")

    async def scenario() -> None:
        """重复启动与重复关闭保持单次执行。"""
        provider = Provider()
        runtime = _runtime(lambda profile: provider)
        await runtime.astart()
        await runtime.astart()
        await runtime.aclose()
        await runtime.aclose()
        assert (provider.start_count, provider.close_count) == (1, 1)

    asyncio.run(scenario())


def test_saved_close_method_survives_later_attribute_failure() -> None:
    """关闭属性后续失效时仍使用交付时保存的绑定方法，不重新读取未信任属性。"""
    class Provider:
        """真实关闭方法与不稳定的访问属性分开，验证保存的是方法而非对象。"""

        def __init__(self) -> None:
            """初始化属性读取和关闭计数。"""
            self.read_count = 0
            self.close_count = 0

        @property
        def aclose(self) -> Callable[[], Coroutine[Any, Any, None]]:
            """只允许第一次取得关闭入口。"""
            self.read_count += 1
            if self.read_count != 1:
                raise RuntimeError("close lookup changed")
            return self._close

        async def _close(self) -> None:
            """执行已绑定的清理动作。"""
            self.close_count += 1

        async def astart(self) -> None:
            """准备失败后不应进入启动。"""
            raise AssertionError("unexpected start")

        async def generate(self, request: ModelProviderRequest) -> object:
            """准备失败后不应进入调用。"""
            raise AssertionError("unexpected generation")

    async def scenario() -> None:
        """同一关闭方法在属性失效后仍且仅执行一次。"""
        provider = Provider()
        runtime = _runtime(lambda profile: provider)
        with pytest.raises(RuntimeError, match="FACTORY_RESULT_INVALID"):
            await runtime.astart()
        assert provider.close_count == 1
        await runtime.aclose()
        assert provider.close_count == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("control_type", [asyncio.CancelledError, KeyboardInterrupt, SystemExit])
def test_preparation_control_flow_preserved_after_cleanup(control_type: type[BaseException]) -> None:
    """准备阶段的控制流保持原对象，不能因资源补偿被改写为普通失败。"""
    control = control_type()

    class Provider(_Provider):
        """用绑定入口同步交付控制流，关闭仍是独立异步操作。"""

        def bind_diagnostic_emitter(self, emitter: DiagnosticEmitter) -> None:
            """触发原始控制流。"""
            raise control

    async def scenario() -> None:
        """先检查清理完成，再检查异常对象身份。"""
        provider = Provider()
        runtime = _runtime(lambda profile: provider, emitter=lambda event: None)
        with pytest.raises(control_type) as caught:
            await runtime.astart()
        assert caught.value is control
        assert provider.close_count == 1
        await runtime.aclose()
        assert provider.close_count == 1

    asyncio.run(scenario())


def test_preparation_and_close_failures_retain_both_causes() -> None:
    """普通绑定异常与关闭异常同时发生时保留两条 cause，不让清理错误覆盖原失败。"""
    primary, cleanup = RuntimeError("private primary"), OSError("private cleanup")

    class Provider(_Provider):
        """在准备和关闭两个边界分别失败。"""

        def bind_diagnostic_emitter(self, emitter: DiagnosticEmitter) -> None:
            """制造主失败。"""
            raise primary

        async def aclose(self) -> None:
            """记录尝试后制造清理失败。"""
            self.close_count += 1
            raise cleanup

    async def scenario() -> None:
        """主错误与清理错误保持固定外层原因和各自原始原因。"""
        provider = Provider()
        runtime = _runtime(lambda profile: provider, emitter=lambda event: None)
        with pytest.raises(BaseExceptionGroup) as caught:
            await runtime.astart()
        first, second = caught.value.exceptions
        assert str(first) == "MODEL_PROVIDER_FACTORY_RESULT_INVALID" and first.__cause__ is primary
        assert str(second) == "MODEL_PROVIDER_CLOSE_FAILED" and second.__cause__ is cleanup
        assert provider.close_count == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_stage", ["shape", "start"])
@pytest.mark.parametrize("late_failure", [False, True])
def test_startup_failure_retains_late_close_ownership(failure_stage: str, late_failure: bool) -> None:
    """形状拒绝或启动失败后的关闭若吞掉取消，后续 aclose 必须观察同一任务而非重复关闭。"""
    async def scenario() -> None:
        """事件精确控制关闭终态；预算只用于验证真实 deadline 分支，不断言墙钟耗时。"""
        release, completed = asyncio.Event(), asyncio.Event()

        class CloseOnly:
            """缺少启动及生成端口，但仍交付可补偿的异步关闭方法。"""

            def __init__(self) -> None:
                """初始化唯一关闭计数。"""
                self.close_count = 0

            async def aclose(self) -> None:
                """模拟实现吞掉取消，等待测试明确结束清理。"""
                self.close_count += 1
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    await release.wait()
                finally:
                    completed.set()
                if late_failure:
                    raise OSError("late cleanup failed")

        class StartFailure(CloseOnly):
            """形状合法，真正启动失败后仍需要跟踪迟到的首次关闭。"""

            async def astart(self) -> None:
                """启动已经结束，不能依靠迟到启动补偿持有关闭任务。"""
                raise RuntimeError("startup failed")

            async def generate(self, request: ModelProviderRequest) -> object:
                """失败启动后不应接收请求。"""
                raise AssertionError("unexpected generation")

        provider = CloseOnly() if failure_stage == "shape" else StartFailure()
        runtime = _runtime(lambda profile: provider)
        try:
            with pytest.raises(BaseExceptionGroup):
                await runtime.astart()
            assert runtime._deferred_close_task is not None
            release.set()
            await asyncio.wait_for(completed.wait(), timeout=1)
            if late_failure:
                with pytest.raises(BaseExceptionGroup) as caught:
                    await runtime.aclose()
                assert str(caught.value.exceptions[0]) == "MODEL_PROVIDER_DEFERRED_CLOSE_FAILED"
            else:
                await runtime.aclose()
                await runtime.aclose()
            assert provider.close_count == 1
        finally:
            release.set()
            await asyncio.wait_for(completed.wait(), timeout=1)

    asyncio.run(scenario())


def test_binding_failure_releases_actual_file_descriptor(tmp_path: Path) -> None:
    """验证补偿确实关闭准备钩子中取得的内核 FD，而非只修改 wrapper 的状态字段。"""
    path = tmp_path / "owned-resource"
    path.write_bytes(b"resource")

    class Provider(_Provider):
        """资源只在被调用的准备钩子中取得，构造函数保持无资源。"""

        def __init__(self) -> None:
            """保存内核 FD 供核验，避免依赖析构函数。"""
            super().__init__()
            self.descriptor: int | None = None

        def bind_diagnostic_emitter(self, emitter: DiagnosticEmitter) -> None:
            """在取得资源后报告准备失败。"""
            self.descriptor = os.open(path, os.O_RDONLY)
            raise RuntimeError("binding failed after acquisition")

        async def aclose(self) -> None:
            """真实释放唯一 FD，不把变量清空当作资源关闭。"""
            self.close_count += 1
            if self.descriptor is not None:
                os.close(self.descriptor)

    async def scenario() -> None:
        """失败前后通过内核 fstat 判断 FD 是否已释放。"""
        provider = Provider()
        runtime = _runtime(lambda profile: provider, emitter=lambda event: None)
        try:
            with pytest.raises(RuntimeError, match="MODEL_PROVIDER_FACTORY"):
                await runtime.astart()
            assert provider.descriptor is not None
            with pytest.raises(OSError):
                os.fstat(provider.descriptor)
            assert provider.close_count == 1
        finally:
            if provider.descriptor is not None and provider.close_count == 0:
                with suppress(OSError):
                    os.close(provider.descriptor)

    asyncio.run(scenario())


@pytest.mark.parametrize("factory_result", [None, object()])
def test_unusable_factory_result_is_closed_without_publishing(factory_result: object) -> None:
    """没有可用清理入口的结果直接拒绝；不伪造已启动对象或推测替代实现。"""
    async def scenario() -> None:
        """再次关闭不重新调用工厂。"""
        calls = 0

        def factory(profile: CompiledModelProviderProfile) -> object:
            """记录对象只被构造一次。"""
            nonlocal calls
            calls += 1
            return factory_result

        runtime = _runtime(factory)
        with pytest.raises(ValueError, match="未返回异步"):
            await runtime.astart()
        assert runtime._provider is None and runtime._state == "closed"
        await runtime.aclose()
        assert calls == 1

    asyncio.run(scenario())


def test_factory_exception_keeps_original_factory_reason() -> None:
    """未交付对象的工厂失败仍使用工厂原因，不能混为交付后的准备失败。"""
    source = RuntimeError("factory failed")

    def factory(profile: CompiledModelProviderProfile) -> object:
        """构造未完成，不存在可供包装器关闭的返回值。"""
        raise source

    async def scenario() -> None:
        """保留原始 cause，关闭状态仍可幂等查询。"""
        runtime = _runtime(factory)
        with pytest.raises(RuntimeError, match="MODEL_PROVIDER_FACTORY_FAILED") as caught:
            await runtime.astart()
        assert caught.value.__cause__ is source
        await runtime.aclose()

    asyncio.run(scenario())


def test_successful_binding_precedes_start_and_close_remains_idempotent() -> None:
    """合法提供方仍先完成诊断绑定再启动；重复生命周期调用不重复执行实现。"""
    events: list[str] = []

    class Provider(_Provider):
        """只记录真实执行顺序，不读取框架内部状态。"""

        def bind_diagnostic_emitter(self, emitter: DiagnosticEmitter) -> None:
            """记录绑定在启动之前发生。"""
            events.append("bind")

        async def astart(self) -> None:
            """记录启动。"""
            events.append("start")
            await super().astart()

        async def aclose(self) -> None:
            """记录关闭。"""
            events.append("close")
            await super().aclose()

    async def scenario() -> None:
        """正常路径仍只有一次绑定、启动与关闭。"""
        provider = Provider()
        runtime = _runtime(lambda profile: provider, emitter=lambda event: None)
        await runtime.astart()
        await runtime.astart()
        await runtime.aclose()
        await runtime.aclose()
        assert events == ["bind", "start", "close"]
        assert (provider.start_count, provider.close_count) == (1, 1)

    asyncio.run(scenario())


def test_real_start_failure_still_uses_existing_compensation() -> None:
    """准备通过后的异步启动失败仍走原始启动补偿，不额外调用准备失败清理。"""
    source = RuntimeError("start failed")

    class Provider(_Provider):
        """准备正常，真正的异步启动阶段才失败。"""

        async def astart(self) -> None:
            """记录一次启动后失败。"""
            self.start_count += 1
            raise source

    async def scenario() -> None:
        """启动原因和资源关闭次数均保持原合同。"""
        provider = Provider()
        runtime = _runtime(lambda profile: provider)
        with pytest.raises(RuntimeError, match="MODEL_PROVIDER_START_FAILED") as caught:
            await runtime.astart()
        assert caught.value.__cause__ is source
        assert (provider.start_count, provider.close_count) == (1, 1)
        await runtime.aclose()
        assert provider.close_count == 1

    asyncio.run(scenario())


def test_mixed_preparation_exception_group_preserves_control_leaf() -> None:
    """混合异常组只恢复控制流叶子，补偿关闭不把敏感原组说明带入抛出结果。"""
    control = asyncio.CancelledError()

    class Provider(_Provider):
        """用同步准备动作交付混合异常组。"""

        def bind_diagnostic_emitter(self, emitter: DiagnosticEmitter) -> None:
            """普通失败与取消同时到达。"""
            raise BaseExceptionGroup("private group detail", [ValueError("private cause"), control])

    async def scenario() -> None:
        """真实控制流对象和一次关闭均必须保留。"""
        provider = Provider()
        runtime = _runtime(lambda profile: provider, emitter=lambda event: None)
        with pytest.raises(asyncio.CancelledError) as caught:
            await runtime.astart()
        assert caught.value is control
        assert control.__cause__ is None and control.__context__ is None
        assert provider.close_count == 1

    asyncio.run(scenario())


def test_late_start_and_primary_close_never_close_concurrently() -> None:
    """迟到启动已有补偿任务时，首次迟到关闭只交给该任务串行等待，不能再登记第二位所有者。"""
    async def scenario() -> None:
        """用独立事件控制启动、首次关闭与最终补偿，不通过 sleep 猜测执行进度。"""
        release_start, release_first_close = asyncio.Event(), asyncio.Event()
        start_finished, first_close_started = asyncio.Event(), asyncio.Event()
        events: list[str] = []

        class Provider(_Provider):
            """启动与首次关闭都能超过各自预算，第二次补偿仅允许串行执行。"""

            async def astart(self) -> None:
                """吞掉首次取消并等待测试放行。"""
                self.start_count += 1
                try:
                    await release_start.wait()
                except asyncio.CancelledError:
                    await release_start.wait()
                events.append("start_finished")
                start_finished.set()

            async def aclose(self) -> None:
                """首次关闭的终态到达前，不应调用补偿关闭。"""
                self.close_count += 1
                if self.close_count == 1:
                    events.append("first_close_started")
                    first_close_started.set()
                    try:
                        await release_first_close.wait()
                    except asyncio.CancelledError:
                        await release_first_close.wait()
                    events.append("first_close_finished")
                else:
                    events.append("compensating_close")
                    assert "first_close_finished" in events

        provider = Provider()
        runtime = _runtime(lambda profile: provider)
        try:
            with pytest.raises(BaseExceptionGroup):
                await runtime.astart()
            assert runtime._deferred_cleanup_task is not None
            assert runtime._deferred_close_task is None
            assert first_close_started.is_set()
            release_start.set()
            await asyncio.wait_for(start_finished.wait(), timeout=1)
            assert provider.close_count == 1
            release_first_close.set()
            await runtime.aclose()
            assert provider.close_count == 2
            assert events.index("first_close_finished") < events.index("compensating_close")
        finally:
            release_start.set()
            release_first_close.set()
            if runtime._deferred_cleanup_task is not None:
                await asyncio.wait_for(runtime._deferred_cleanup_task, timeout=1)

    asyncio.run(scenario())


def test_multiple_primary_control_leaves_override_ordinary_cleanup_failure() -> None:
    """多个控制流叶子不能因普通清理异常而重新组成含普通失败的混合异常组。"""
    first, second = asyncio.CancelledError("first"), asyncio.CancelledError("second")

    class Provider(_Provider):
        """准备失败包含多个控制流叶子，清理又产生普通异常。"""

        def bind_diagnostic_emitter(self, emitter: DiagnosticEmitter) -> None:
            """制造必须保留原控制流叶子的混合组。"""
            raise BaseExceptionGroup("private mixed group", [first, ValueError("private"), second])

        async def aclose(self) -> None:
            """清理必须执行，但普通关闭错误不得替代既有控制流。"""
            self.close_count += 1
            raise OSError("cleanup failed")

    async def scenario() -> None:
        """最终只传播两个原控制流对象，且资源关闭已经尝试一次。"""
        provider = Provider()
        runtime = _runtime(lambda profile: provider, emitter=lambda event: None)
        with pytest.raises(BaseExceptionGroup) as caught:
            await runtime.astart()
        assert caught.value.exceptions == (first, second)
        assert provider.close_count == 1

    asyncio.run(scenario())
