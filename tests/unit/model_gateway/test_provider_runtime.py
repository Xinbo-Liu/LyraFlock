"""模型 provider 的启动/调用/关闭 deadline、并发、取消语义和 Gateway 结果映射测试。"""

from __future__ import annotations

import asyncio
import gc
from collections.abc import Coroutine, Mapping
from dataclasses import replace
from time import monotonic
from types import CoroutineType
from typing import Any

import httpx2
import pytest

import model_gateway.providers.ollama as ollama_module
import model_gateway.providers.runtime_wrapper as runtime_wrapper_module
from agent_contracts.foundation.exceptions import create_boundary_task
from agent_contracts.observability.diagnostics import (
    DiagnosticEmitter,
    DiagnosticEvent,
    DiagnosticEventName,
    exception_diagnostic_from_exception,
)
from agent_contracts.runtime.execution_budget import ExecutionBudget, ExecutionBudgetExhausted, bind_execution_budget
from agent_contracts.runtime.model import (
    ModelFinishReason,
    ModelInputCapacity,
    ModelProviderFailure,
    ModelProviderFailureReason,
    ModelProviderPort,
    ModelProviderRequest,
    ModelProviderResponse,
)
from agent_contracts.runtime.model_configuration import OLLAMA_NATIVE_HTTP_PROVIDER_REF
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn
from agent_contracts.runtime.readiness import ExternalDependencyReadinessObligation
from agent_runtime.errors import ModelInputTooLarge, ModelNotDispatched, ModelUnavailable
from model_gateway.providers.catalog import DEFAULT_MODEL_PROVIDER_REGISTRY
from model_gateway.providers.registry import (
    CompiledModelProviderProfile,
    ModelProviderRegistration,
    ModelProviderRegistry,
)
from model_gateway.runtime import (
    ConfiguredChatModelGateway,
    MaterialBlockedModelGateway,
    build_model_gateway_runtime,
)
from model_gateway.settings import ModelProviderRuntimeSettings, build_model_provider_settings
from safe_upstream import SafeUpstreamJsonClient
from tests.unit.model_gateway.model_gateway_test_support import (
    _MODEL_CIDR,
    _MODEL_HOST,
    _TEST_PROVIDER_REF,
    _assert_sanitized_runtime_failure,
    _build_test_provider,
    _compile_test_provider_profile,
    _enabled_provider,
    _FakeProvider,
    _material_gate,
    _no_provider_readiness,
    _provider_plan,
    _provider_registration,
    _provider_request,
    _settings,
    _StableRefs,
)


def _native_request() -> ModelRequest:
    """构造不依赖业务动作 JSON 的原生消息请求。"""
    return ModelRequest(trace_id="trace_provider_runtime", messages=(
        ModelMessage(role=MessageRole.USER, content_text="继续当前模型轮次"),
    ))


def _native_response(provider_ref: str, turn: ModelTurn) -> ModelProviderResponse:
    """把原生助手轮次放入当前 provider 成功 DTO。"""
    bound = _provider_request()
    return ModelProviderResponse(output_text=turn.message.content_text, request_hash=bound.request_hash,
        provider_input_hash=bound.provider_input_hash, finish_reason=ModelFinishReason(turn.finish_reason),
         adapter_ref=provider_ref, native_turn=turn)


def _native_gateway(
    provider_ref: str, provider: ModelProviderPort, *, diagnostic_emitter: DiagnosticEmitter | None = None,
) -> ConfiguredChatModelGateway:
    """用具名注册项构造共享生命周期的原生网关。"""
    registration = _provider_registration(provider_ref, lambda _profile: provider)
    registry = ModelProviderRegistry((registration,))
    return ConfiguredChatModelGateway(_provider_plan(_settings(provider_ref=provider_ref), registry=registry),
        _StableRefs().new_ref, _material_gate(allowed=True), diagnostic_emitter)


def _ollama_settings() -> ModelProviderRuntimeSettings:
    """构造 Ollama 完整实现参数；中立共享 fixture 保持空 options。"""
    return build_model_provider_settings(
        provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={
            "endpoint_url": "http://model.invalid/api/chat",
            "model_id": "model_unit",
            "allowed_hosts": _MODEL_HOST,
            "allowed_ip_cidrs": _MODEL_CIDR,
        },
    )


class _ControlledCloseTransport(httpx2.AsyncBaseTransport):
    """用 ``httpx2`` transport 替身把关闭暂停在确定性同步点。"""

    def __init__(self) -> None:
        """初始化关闭事件、终态与唯一调用计数。"""

        self.close_started = asyncio.Event()
        self.release_close = asyncio.Event()
        self.close_count: int = 0
        self._closed = asyncio.Event()

    def is_closed(self) -> bool:
        """返回 transport 替身是否已完成关闭。"""

        return self._closed.is_set()

    async def handle_async_request(self, _request: httpx2.Request) -> httpx2.Response:
        """返回合法 JSON；本组生命周期测试不会发送请求。"""

        return httpx2.Response(200, headers={"Content-Type": "application/json"}, json={"ok": True})

    async def aclose(self) -> None:
        """记录唯一关闭，等待测试放行后标记完成。"""

        self.close_count += 1
        self.close_started.set()
        await self.release_close.wait()
        self._closed.set()


@pytest.mark.parametrize("completion", ("pending", "synchronous"))
def test_registered_provider_enforces_compiled_deadline_and_cancels_slow_call(
    completion: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """截止后取消挂起调用；同步收尾越过截止也不能采用成功结果。"""

    cancelled = False
    clock = [0.0]
    provider_ref = "slow_sdk_provider_v1"

    class _SlowProvider(_FakeProvider):
        """故意不实现任何内部超时的扩展 provider。"""

        async def generate(
            self,
            request: ModelProviderRequest,
        ) -> ModelProviderResponse | ModelProviderFailure:
            """挂起等待取消，或以假时钟模拟同步收尾越过截止。"""

            nonlocal cancelled
            self.requests.append(request)
            if completion == "synchronous":
                clock[0] += 1.0
                return _native_response(provider_ref, ModelTurn(message=ModelMessage(
                    role=MessageRole.ASSISTANT, content_text="完整模型响应")))
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled = True
                raise
            return ModelProviderFailure(
                ModelProviderFailureReason.PROVIDER_EXCEPTION,
                request_hash=request.request_hash,
                provider_input_hash=request.provider_input_hash,
            )

    concrete = _SlowProvider(None)
    registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: concrete),))
    settings = replace(
        _settings(provider_ref=provider_ref),
        timeout_seconds=0.01,
    )
    provider = _build_test_provider(settings, registry=registry)
    assert provider is not None

    async def execute() -> ModelProviderResponse | ModelProviderFailure:
        """在同一事件循环内启动、调用并关闭延迟 provider。"""

        await provider.astart()
        try:
            with monkeypatch.context() as scoped_patch:
                if completion == "synchronous":
                    loop = asyncio.get_running_loop()
                    clock[0] = loop.time()
                    scoped_patch.setattr(loop, "time", lambda: clock[0])
                return await provider.generate(_provider_request())
        finally:
            await provider.aclose()

    result = asyncio.run(execute())
    assert isinstance(result, ModelProviderFailure)
    assert result.reason is ModelProviderFailureReason.DEADLINE_EXCEEDED
    assert cancelled is (completion == "pending")
    assert len(concrete.requests) == 1 and concrete.close_count == 1


def test_registered_provider_call_deadline_survives_implementation_cancellation_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """扩展 provider 吞掉取消时，调用仍须按 compiled deadline 返回且迟到结果不得生效。"""

    provider_ref = "cancel_suppressing_call_v1"

    class _CancellationSuppressingProvider(_FakeProvider):
        """在测试释放前持续吞掉取消的非协作 provider。"""

        def __init__(self) -> None:
            super().__init__(None)
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.finished = asyncio.Event()
            self.cancel_count = 0

        async def generate(self, request: ModelProviderRequest) -> ModelProviderResponse:
            """等待释放并持续吞掉 deadline 发出的取消。"""

            self.requests.append(request)
            self.entered.set()
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    self.cancel_count += 1
            self.finished.set()
            return ModelProviderResponse(
                output_text="该迟到结果不得返回给调用方。",
                request_hash=request.request_hash,
                provider_input_hash=request.provider_input_hash,
                finish_reason=ModelFinishReason.STOP,
                adapter_ref=provider_ref,
                native_turn=ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT,
                    content_text="该迟到结果不得返回给调用方。")),
            )

    concrete = _CancellationSuppressingProvider()
    registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: concrete),))
    provider = _build_test_provider(
        replace(_settings(provider_ref=provider_ref), timeout_seconds=1.0),
        registry=registry,
    )
    assert provider is not None

    async def execute() -> (
        tuple[
            ModelProviderResponse | ModelProviderFailure,
            ModelProviderResponse | ModelProviderFailure,
            ModelProviderResponse | ModelProviderFailure,
            float,
        ]
    ):
        """受控推进事件循环时钟触发真实计时器，排除宿主调度延迟对恢复断言的干扰。"""

        await provider.astart()
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        current_time = started_at
        with monkeypatch.context() as clock:
            clock.setattr(loop, "time", lambda: current_time)
            first_attempt = asyncio.create_task(provider.generate(_provider_request()))
            entered = asyncio.create_task(concrete.entered.wait())
            try:
                # 请求在实现执行前失败时直接传播，不能永远等待一个不会发出的事件。
                done, _ = await asyncio.wait((first_attempt, entered), return_when=asyncio.FIRST_COMPLETED)
                if first_attempt in done:
                    result = await first_attempt
                    raise AssertionError(f"调用在实现进入前结束：{result!r}")
                # 虚拟时钟以秒推进，避免 Windows 计时分辨率提前耗尽毫秒级预算；无真实等待。
                current_time += 2.0
                first_attempt_result = await first_attempt
                first_elapsed = loop.time() - started_at
                assert not concrete.finished.is_set()
                second_attempt_result = await provider.generate(_provider_request())
                assert len(concrete.requests) == 1
                concrete.release.set()
                await concrete.finished.wait()
                recovery_result = await provider.generate(_provider_request())
            finally:
                concrete.release.set()
                entered.cancel()
                await asyncio.gather(entered, first_attempt, return_exceptions=True)
                await provider.aclose()
        return first_attempt_result, second_attempt_result, recovery_result, first_elapsed

    first_result, second_result, recovered_result, elapsed = asyncio.run(execute())
    assert isinstance(first_result, ModelProviderFailure)
    assert first_result.reason is ModelProviderFailureReason.DEADLINE_EXCEEDED
    assert isinstance(second_result, ModelProviderFailure)
    assert second_result.reason is ModelProviderFailureReason.CALL_ISOLATED
    assert isinstance(recovered_result, ModelProviderResponse)
    assert len(concrete.requests) == 2
    assert elapsed == pytest.approx(2.0)
    assert concrete.cancel_count >= 1


def test_isolated_provider_late_exception_emits_one_internal_failure() -> None:
    """调用已按 deadline 返回后，非协作实现的迟到普通异常仍须形成一次内部失败证据。"""

    release = asyncio.Event()
    events: list[DiagnosticEvent] = []
    late_failure = RuntimeError("late provider Authorization: Bearer credential-invalid")

    class _LateFailingProvider(_FakeProvider):
        """吞掉 deadline 取消，待测试放行后抛出同一迟到异常对象。"""

        async def generate(
            self,
            request: ModelProviderRequest,
        ) -> ModelProviderResponse | ModelProviderFailure:
            """记录请求，吞掉一次取消并等待受控迟到失败。"""

            self.requests.append(request)
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            raise late_failure

    provider_ref = "late_failure_sdk_v1"
    concrete = _LateFailingProvider(None)
    registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: concrete),))
    provider = runtime_wrapper_module.build_model_provider(
        _provider_plan(
            replace(_settings(provider_ref=provider_ref), timeout_seconds=0.01),
            registry=registry,
        ),
        lambda event: events.append(event),
    )
    assert isinstance(provider, runtime_wrapper_module._RegisteredModelProvider)

    async def scenario() -> ModelProviderFailure:
        """取得 deadline 结果后放行迟到任务，并等待回调消费终态。"""

        await provider.astart()
        result = await provider.generate(_provider_request())
        assert isinstance(result, ModelProviderFailure)
        isolated_calls = tuple(provider._isolated_calls)
        release.set()
        await asyncio.gather(*isolated_calls, return_exceptions=True)
        await asyncio.sleep(0)
        await provider.aclose()
        return result

    result = asyncio.run(scenario())

    assert result.reason is ModelProviderFailureReason.DEADLINE_EXCEEDED
    internal_failures = [event for event in events if event.event_name == DiagnosticEventName.INTERNAL_FAILURE]
    assert len(internal_failures) == 1
    assert internal_failures[0].context == {
        "component": "model.provider",
        "failure_stage": "isolated_call_terminal",
    }
    assert internal_failures[0].exception == exception_diagnostic_from_exception(late_failure)


@pytest.mark.parametrize("reject_compensation", (False, True))
def test_registered_provider_start_and_close_have_hard_lifecycle_deadlines(
    reject_compensation: bool, recwarn: pytest.WarningsRecorder, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生命周期吞掉取消仍按期返回；补偿创建失败保留归属，显式关闭重试只释放一次迟到句柄。"""

    class _CancellationSuppressingLifecycleProvider(_FakeProvider):
        """分别允许测试控制启动与关闭阶段的非协作实现。"""

        def __init__(self, *, block_start: bool, block_close: bool) -> None:
            super().__init__(None)
            self.block_start = block_start
            self.block_close = block_close
            self.start_release = asyncio.Event()
            self.close_release = asyncio.Event()
            self.handle_open = False
            self.released_handles = 0

        async def astart(self) -> None:
            """按测试配置持续吞掉启动取消。"""

            self.start_count += 1
            while self.block_start and not self.start_release.is_set():
                try:
                    await self.start_release.wait()
                except asyncio.CancelledError:
                    continue
            self.handle_open = True

        async def aclose(self) -> None:
            """按测试配置持续吞掉关闭取消。"""

            self.close_count += 1
            self.released_handles += int(self.handle_open)
            self.handle_open = False
            while self.block_close and not self.close_release.is_set():
                try:
                    await self.close_release.wait()
                except asyncio.CancelledError:
                    continue

    async def execute_start_timeout() -> tuple[str, str, float, int, int]:
        """验证迟到启动始终由第二次补偿关闭收口，且不会发布或累积。"""

        concrete = _CancellationSuppressingLifecycleProvider(block_start=True, block_close=False)
        provider_ref = "cancel_suppressing_start_v1"
        registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: concrete),))
        provider = _build_test_provider(
            replace(_settings(provider_ref=provider_ref), timeout_seconds=0.01),
            registry=registry,
        )
        assert provider is not None
        loop = asyncio.get_running_loop()
        rejected = 0

        def reject_cleanup_creation(operation: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
            """只拒绝补偿调度，首次关闭仍交给真实任务工厂。"""
            nonlocal rejected
            if isinstance(operation, CoroutineType) and operation.cr_code.co_name == "_compensate_late_start":
                rejected += 1
                operation.close()
                raise RuntimeError("synthetic-task-factory-rejection")
            return create_boundary_task(operation)

        with monkeypatch.context() as scoped_patch:
            if reject_compensation:
                scoped_patch.setattr(runtime_wrapper_module, "create_boundary_task", reject_cleanup_creation)
            try:
                started_at = loop.time()
                with pytest.raises(RuntimeError) as captured:
                    await provider.astart()
                elapsed = loop.time() - started_at
                with pytest.raises(BaseExceptionGroup) as late_cleanup_captured:
                    await provider.aclose()
                assert concrete.close_count == 1 and concrete.released_handles == 0
                with pytest.raises(RuntimeError):
                    await provider.astart()
                with pytest.raises(RuntimeError):
                    await provider.astart()
                with pytest.raises(RuntimeError):
                    await provider.generate(_provider_request())
            finally:
                concrete.start_release.set()
        assert (rejected > 0) is reject_compensation
        await provider.aclose()
        await provider.aclose()
        assert concrete.released_handles == 1 and not concrete.handle_open
        late_cleanup_message = " ".join(str(error) for error in late_cleanup_captured.value.exceptions)
        return str(captured.value), late_cleanup_message, elapsed, concrete.close_count, concrete.start_count

    async def execute_close_timeout() -> tuple[str, float]:
        """验证关闭 deadline 后包装器进入终态且迟到异常被隔离。"""

        concrete = _CancellationSuppressingLifecycleProvider(block_start=False, block_close=True)
        provider_ref = "cancel_suppressing_close_v1"
        registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: concrete),))
        provider = _build_test_provider(
            replace(_settings(provider_ref=provider_ref), timeout_seconds=0.01),
            registry=registry,
        )
        assert provider is not None
        await provider.astart()
        started_at = asyncio.get_running_loop().time()
        with pytest.raises(BaseExceptionGroup) as captured:
            await provider.aclose()
        elapsed = asyncio.get_running_loop().time() - started_at
        concrete.close_release.set()
        await asyncio.sleep(0)
        await provider.aclose()
        return " ".join(str(error) for error in captured.value.exceptions), elapsed

    start_error, late_cleanup_error, start_elapsed, close_count, start_count = asyncio.run(execute_start_timeout())
    close_error, close_elapsed = asyncio.run(execute_close_timeout())
    assert ("MODEL_PROVIDER_START_FAILED" if reject_compensation else "MODEL_PROVIDER_START_TIMEOUT") in start_error
    assert ("MODEL_PROVIDER_LATE_START_CLEANUP_FAILED" if reject_compensation
            else "MODEL_PROVIDER_LATE_START_CLEANUP_TIMEOUT") in late_cleanup_error
    assert start_elapsed < 0.5
    assert close_count == 2
    assert start_count == 1
    assert "MODEL_PROVIDER_CLOSE_TIMEOUT" in close_error
    assert close_elapsed < 0.5
    gc.collect()
    assert not [warning for warning in recwarn if issubclass(warning.category, RuntimeWarning)]


def test_registered_provider_preserves_late_start_and_close_source_exceptions() -> None:
    """provider 越过生命周期 deadline 后的普通异常仍须作为固定失败 cause 返回。"""

    class _LateLifecycleFailureProvider(_FakeProvider):
        def __init__(self, *, fail_start: bool) -> None:
            super().__init__(None)
            self.fail_start = fail_start
            self.start_release = asyncio.Event()
            self.close_release = asyncio.Event()

        async def astart(self) -> None:
            if not self.fail_start:
                return
            try:
                await self.start_release.wait()
            except asyncio.CancelledError:
                await self.start_release.wait()
            raise ValueError("late provider start source")

        async def aclose(self) -> None:
            if self.fail_start:
                return
            try:
                await self.close_release.wait()
            except asyncio.CancelledError:
                await self.close_release.wait()
            raise OSError("late provider close source")

    async def scenario() -> tuple[BaseExceptionGroup, BaseExceptionGroup]:
        start_concrete = _LateLifecycleFailureProvider(fail_start=True)
        start_ref = "late_start_source_provider_v1"
        start_provider = _build_test_provider(
            replace(_settings(provider_ref=start_ref), timeout_seconds=0.01),
            registry=ModelProviderRegistry((_provider_registration(start_ref, lambda _profile: start_concrete),)),
        )
        assert start_provider is not None
        with pytest.raises(RuntimeError, match="MODEL_PROVIDER_START_TIMEOUT"):
            await start_provider.astart()
        start_concrete.start_release.set()
        with pytest.raises(BaseExceptionGroup) as start_cleanup:
            await start_provider.aclose()

        close_concrete = _LateLifecycleFailureProvider(fail_start=False)
        close_ref = "late_close_source_provider_v1"
        close_provider = _build_test_provider(
            replace(_settings(provider_ref=close_ref), timeout_seconds=0.01),
            registry=ModelProviderRegistry((_provider_registration(close_ref, lambda _profile: close_concrete),)),
        )
        assert close_provider is not None
        await close_provider.astart()
        with pytest.raises(BaseExceptionGroup) as initial_close:
            await close_provider.aclose()
        assert "MODEL_PROVIDER_CLOSE_TIMEOUT" in repr(initial_close.value)
        close_concrete.close_release.set()
        with pytest.raises(BaseExceptionGroup) as close_cleanup:
            await close_provider.aclose()
        return start_cleanup.value, close_cleanup.value

    start_group, close_group = asyncio.run(scenario())
    start_failure = start_group.exceptions[0]
    close_failure = close_group.exceptions[0]
    assert str(start_failure) == "MODEL_PROVIDER_LATE_START_FAILED"
    assert isinstance(start_failure.__cause__, ValueError)
    assert str(start_failure.__cause__) == "late provider start source"
    assert str(close_failure) == "MODEL_PROVIDER_DEFERRED_CLOSE_FAILED"
    assert isinstance(close_failure.__cause__, OSError)
    assert str(close_failure.__cause__) == "late provider close source"


@pytest.mark.parametrize(
    "close_trigger",
    ("deadline", "parent_cancel", "deadline_finalizer_cancel"),
)
def test_ollama_runtime_retains_transport_close_ownership(
    monkeypatch: pytest.MonkeyPatch,
    close_trigger: str,
) -> None:
    """正式 Ollama 包装器在超时或父取消后只观察同一 SafeUpstream 关闭终态。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示只替换 Ollama 工厂创建客户端的方式，保留正式注册、包装器与
            provider 生命周期路径。
        close_trigger（str）表示由 hard deadline、父任务取消或 deadline 后 finalizer 取消结束首次等待。
    """

    async def scenario() -> None:
        """暂停 transport 替身的关闭，验证延迟观察、控制流与 exactly-once 释放。"""

        events: list[DiagnosticEvent] = []
        transport = _ControlledCloseTransport()
        client = SafeUpstreamJsonClient(transport=transport)
        monkeypatch.setattr(ollama_module, "SafeUpstreamJsonClient", lambda: client)
        provider = runtime_wrapper_module.build_model_provider(
            _provider_plan(
                replace(_ollama_settings(), timeout_seconds=0.05),
                registry=DEFAULT_MODEL_PROVIDER_REGISTRY,
            ),
            lambda event: events.append(event),
        )
        assert isinstance(provider, runtime_wrapper_module._RegisteredModelProvider)
        await provider.astart()

        if close_trigger == "deadline":
            with pytest.raises(BaseExceptionGroup) as initial_close:
                await provider.aclose()
            assert "MODEL_PROVIDER_CLOSE_TIMEOUT" in repr(initial_close.value)
        else:
            owner = asyncio.create_task(provider.aclose())
            await asyncio.wait_for(transport.close_started.wait(), timeout=1.0)
            async with provider._lifecycle_condition:
                if close_trigger == "parent_cancel":
                    owner.cancel("model-parent-close-cancel")

                async def wait_for_deferred_close_registration() -> None:
                    """等待 hard-deadline helper 把唯一外层关闭任务登记给 runtime。"""

                    while provider._deferred_close_task is None:
                        await asyncio.sleep(0)

                await asyncio.wait_for(wait_for_deferred_close_registration(), timeout=1.0)
                if close_trigger == "parent_cancel":
                    await asyncio.sleep(0)
                    owner.cancel("model-repeated-parent-close-cancel")
                    expected_cancellation = "model-parent-close-cancel"
                else:
                    owner.cancel("model-timeout-finalizer-cancel")
                    await asyncio.sleep(0)
                    owner.cancel("model-repeated-timeout-finalizer-cancel")
                    expected_cancellation = "model-timeout-finalizer-cancel"
                await asyncio.sleep(0)
                assert not owner.done()
                assert provider._state == "closing"
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await owner
            assert cancelled.value.args == (expected_cancellation,)
            assert provider._state == "closed"

        await asyncio.wait_for(transport.close_started.wait(), timeout=1.0)
        assert transport.is_closed() is False
        assert transport.close_count == 1
        with pytest.raises(BaseExceptionGroup) as pending_cleanup:
            await provider.aclose()
        assert "MODEL_PROVIDER_CLOSE_CLEANUP_TIMEOUT" in repr(pending_cleanup.value)
        assert transport.close_count == 1

        observer = asyncio.create_task(provider.aclose())
        await asyncio.sleep(0)
        assert not observer.done()
        transport.release_close.set()
        await asyncio.wait_for(observer, timeout=1.0)
        assert transport.is_closed() is True
        assert transport.close_count == 1
        await provider.aclose()
        assert transport.close_count == 1
        lifecycle_failures = [
            event for event in events
            if event.event_name == DiagnosticEventName.INTERNAL_FAILURE
            and event.operation_id == "model.provider.lifecycle"
        ]
        assert len(lifecycle_failures) == int(close_trigger == "deadline_finalizer_cancel")
        if lifecycle_failures:
            assert lifecycle_failures[0].context == {"failure_stage": "unhandled"}
            assert "_HardDeadlineExceeded" in repr(lifecycle_failures[0].exception)

    asyncio.run(scenario())


def test_registered_provider_calls_remain_concurrent_and_close_waits_for_active_calls() -> None:
    """provider 包装器只短暂持有生命周期锁，关闭等待两个并发 generate 完成后执行一次。"""

    provider_ref = "concurrent_sdk_v1"

    class _ConcurrentProvider:
        """用事件暴露并发调用与关闭顺序的 provider。"""

        def __init__(self) -> None:
            self.active_calls = 0
            self.start_count = 0
            self.close_count = 0
            self.both_entered = asyncio.Event()
            self.release_calls = asyncio.Event()

        async def astart(self) -> None:
            """记录显式启动。"""

            self.start_count += 1

        async def generate(self, request: ModelProviderRequest) -> ModelProviderResponse:
            """等待两个调用同时进入后由测试释放。"""

            self.active_calls += 1
            if self.active_calls == 2:
                self.both_entered.set()
            await self.release_calls.wait()
            self.active_calls -= 1
            return ModelProviderResponse(
                output_text="并发调用已完成。",
                request_hash=request.request_hash,
                provider_input_hash=request.provider_input_hash,
                finish_reason=ModelFinishReason.STOP,
                adapter_ref=provider_ref,
                native_turn=ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT,
                    content_text="并发调用已完成。")),
            )

        async def aclose(self) -> None:
            """记录具体 provider 关闭。"""

            self.close_count += 1

    concrete = _ConcurrentProvider()
    registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: concrete),))
    provider = _build_test_provider(_settings(provider_ref=provider_ref), registry=registry)
    assert provider is not None

    async def scenario() -> (
        tuple[
            ModelProviderResponse | ModelProviderFailure,
            ModelProviderResponse | ModelProviderFailure,
        ]
    ):
        """启动后并发调用，并验证关闭在调用释放前保持等待。"""

        await provider.astart()
        calls = (
            asyncio.create_task(provider.generate(_provider_request())),
            asyncio.create_task(provider.generate(_provider_request())),
        )
        await asyncio.wait_for(concrete.both_entered.wait(), timeout=1)
        close_task = asyncio.create_task(provider.aclose())
        await asyncio.sleep(0)
        assert not close_task.done()
        assert concrete.close_count == 0
        concrete.release_calls.set()
        gathered_results = await asyncio.gather(*calls)
        await close_task
        await provider.aclose()
        return gathered_results[0], gathered_results[1]

    results = asyncio.run(scenario())

    assert all(result is not None for result in results)
    assert concrete.start_count == 1
    assert concrete.close_count == 1


def test_provider_close_cancellation_transfers_active_calls_to_deferred_cleanup() -> None:
    """关闭 drain 被外层取消时，存活调用与 provider 必须一并移交延迟清理。"""

    provider_ref = "cancelled_active_drain_sdk_v1"

    class _CancellationSuppressingProvider(_FakeProvider):
        """调用吞掉 shutdown 取消，直到测试释放后才允许资源关闭。"""

        def __init__(self) -> None:
            super().__init__(None)
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.call_finished = False
            self.closed_while_call_active = False

        async def generate(
            self,
            request: ModelProviderRequest,
        ) -> ModelProviderResponse | ModelProviderFailure:
            """登记调用并吞掉首次取消，随后返回与请求身份一致的响应。"""

            self.entered.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                await self.release.wait()
            self.call_finished = True
            return ModelProviderResponse(
                output_text="延迟调用已收口。",
                request_hash=request.request_hash,
                provider_input_hash=request.provider_input_hash,
                finish_reason=ModelFinishReason.STOP,
                adapter_ref=provider_ref,
                native_turn=ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT,
                    content_text="延迟调用已收口。")),
            )

        async def aclose(self) -> None:
            """记录关闭是否错误越过仍存活的调用。"""

            self.closed_while_call_active = not self.call_finished
            await super().aclose()

    concrete = _CancellationSuppressingProvider()
    registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: concrete),))
    provider = _build_test_provider(_settings(provider_ref=provider_ref), registry=registry)
    assert provider is not None

    async def scenario() -> ModelProviderResponse | ModelProviderFailure:
        """取消活跃调用 drain，再释放调用并观察后续显式关闭。"""

        await provider.astart()
        call_task = asyncio.create_task(provider.generate(_provider_request()))
        await concrete.entered.wait()
        close_task = asyncio.create_task(provider.aclose())
        await asyncio.sleep(0)
        close_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close_task
        assert concrete.close_count == 0
        assert not call_task.done()
        concrete.release.set()
        result = await call_task
        await provider.aclose()
        return result

    result = asyncio.run(scenario())
    assert isinstance(result, ModelProviderResponse)
    assert concrete.closed_while_call_active is False
    assert concrete.close_count == 1


@pytest.mark.parametrize("through_gateway", (False, True))
def test_provider_factory_runtime_failure_is_sanitized_at_direct_and_gateway_boundaries(
    through_gateway: bool,
) -> None:
    """factory 普通异常在直接端口与 Gateway 公开固定原因，原异常保留为内部 cause。

    参数:
        through_gateway（bool）表示本轮经日常问答 Gateway 生命周期还是直接注册端口触发 factory。
    """

    sensitive_marker = "factory-secret-runtime-marker"
    provider_ref = "failing_factory_sdk_v1"

    def factory(_profile: CompiledModelProviderProfile) -> ModelProviderPort:
        """模拟携带敏感实现配置文本的第三方 factory 失败。"""

        raise RuntimeError(sensitive_marker)

    registry = ModelProviderRegistry((_provider_registration(provider_ref, factory),))
    plan = _provider_plan(_settings(provider_ref=provider_ref), registry=registry)
    direct_provider = _enabled_provider(plan)
    runtime: ModelProviderPort | ConfiguredChatModelGateway
    runtime = (
        ConfiguredChatModelGateway(plan, _StableRefs().new_ref, _material_gate(allowed=True))
        if through_gateway
        else direct_provider
    )

    async def scenario() -> BaseException:
        """触发 factory 后验证失败实例关闭保持幂等。"""

        with pytest.raises(RuntimeError) as captured:
            await runtime.astart()
        await runtime.aclose()
        return captured.value

    error = asyncio.run(scenario())
    _assert_sanitized_runtime_failure(
        error,
        sensitive_marker=sensitive_marker,
        expected_reason="MODEL_PROVIDER_FACTORY_FAILED",
    )


@pytest.mark.parametrize("through_gateway", (False, True))
def test_provider_start_failure_closes_child_and_is_sanitized(
    through_gateway: bool,
) -> None:
    """启动失败先关闭子资源；直接端口与 Gateway 公开固定原因，源异常通过 cause 保留。

    参数:
        through_gateway（bool）表示本轮经日常问答 Gateway 生命周期还是直接注册端口触发启动。
    """

    sensitive_marker = "start-secret-runtime-marker"

    class _FailingStartProvider(_FakeProvider):
        """启动时失败、关闭可观察的 provider。"""

        async def astart(self) -> None:
            """模拟 SDK 会话初始化失败。"""

            self.start_count += 1
            raise RuntimeError(sensitive_marker)

    concrete = _FailingStartProvider(None)
    provider_ref = "failing_start_sdk_v1"
    registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: concrete),))
    plan = _provider_plan(
        _settings(provider_ref=provider_ref),
        registry=registry,
    )
    direct_provider = _enabled_provider(plan)
    runtime: ModelProviderPort | ConfiguredChatModelGateway
    runtime = (
        ConfiguredChatModelGateway(plan, _StableRefs().new_ref, _material_gate(allowed=True))
        if through_gateway
        else direct_provider
    )

    async def scenario() -> BaseException:
        """触发启动失败并确认上层重复关闭不会再次调用子资源。"""

        with pytest.raises(RuntimeError) as captured:
            await runtime.astart()
        await runtime.aclose()
        return captured.value

    error = asyncio.run(scenario())
    _assert_sanitized_runtime_failure(
        error,
        sensitive_marker=sensitive_marker,
        expected_reason="MODEL_PROVIDER_START_FAILED",
    )
    assert concrete.start_count == 1
    assert concrete.close_count == 1


def test_provider_generate_runtime_failure_returns_typed_failure_and_task_reports_unavailable() -> None:
    """调用异常必须成为强类型安全失败，上层明确 degraded，且不得形成伪成功或泄漏原文。"""

    sensitive_marker = "generate-secret-runtime-marker"
    provider_ref = "failing_generate_sdk_v1"

    class _FailingGenerateProvider(_FakeProvider):
        """启动和关闭正常、执行阶段抛出敏感普通异常的 provider。"""

        async def generate(
            self,
            request: ModelProviderRequest,
        ) -> ModelProviderResponse | ModelProviderFailure:
            """记录请求后模拟第三方执行失败。

            参数:
                request（ModelProviderRequest）表示包装器已经校验配置身份的原生请求。

            返回:
                ModelProviderResponse | ModelProviderFailure: 本测试总是抛出异常，不产生 provider 结果。
            """

            self.requests.append(request)
            raise RuntimeError(sensitive_marker)

    direct_concrete = _FailingGenerateProvider(None)
    direct_registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: direct_concrete),))
    direct_provider = _build_test_provider(
        _settings(provider_ref=provider_ref),
        registry=direct_registry,
    )
    assert direct_provider is not None

    async def execute_direct() -> ModelProviderResponse | ModelProviderFailure:
        """经直接注册端口执行失败调用并完整关闭资源。"""

        await direct_provider.astart()
        try:
            return await direct_provider.generate(_provider_request())
        finally:
            await direct_provider.aclose()

    direct_result = asyncio.run(execute_direct())
    assert isinstance(direct_result, ModelProviderFailure)
    assert direct_result.reason is ModelProviderFailureReason.PROVIDER_EXCEPTION
    assert direct_result.exception is not None
    assert direct_result.exception.exception_type == "builtins.RuntimeError"
    assert direct_result.exception.message == "exception_details_withheld"
    assert sensitive_marker not in direct_result.exception.traceback
    assert "test_provider_runtime.py" in direct_result.exception.traceback
    assert '"function":"generate"' in direct_result.exception.traceback
    assert direct_concrete.close_count == 1

    gateway_concrete = _FailingGenerateProvider(None)
    gateway = _native_gateway(provider_ref, gateway_concrete)

    async def execute_gateway() -> None:
        """真实任务调用只公开稳定失败原因，并完整关闭同一资源。"""
        await gateway.astart()
        try:
            with pytest.raises(ModelUnavailable, match="^model_response_unavailable$") as captured:
                await gateway.generate_turn(_native_request())
            assert sensitive_marker not in repr(captured.value)
        finally:
            await gateway.aclose()

    asyncio.run(execute_gateway())
    assert len(gateway_concrete.requests) == 1
    assert gateway_concrete.close_count == 1


@pytest.mark.parametrize("through_gateway", (False, True))
def test_provider_close_runtime_failure_is_sanitized_at_direct_and_gateway_boundaries(
    through_gateway: bool,
) -> None:
    """关闭普通异常必须成为固定聚合错误，直接端口与 Gateway 均不得泄漏原文本。

    参数:
        through_gateway（bool）表示本轮经日常问答 Gateway 还是直接注册端口触发关闭。
    """

    sensitive_marker = "close-secret-runtime-marker"
    provider_ref = "failing_close_sdk_v1"

    class _FailingCloseProvider(_FakeProvider):
        """关闭阶段抛出敏感普通异常的 provider。"""

        async def aclose(self) -> None:
            """记录关闭并模拟第三方清理失败。"""

            self.close_count += 1
            raise RuntimeError(sensitive_marker)

    concrete = _FailingCloseProvider(None)
    registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: concrete),))
    plan = _provider_plan(_settings(provider_ref=provider_ref), registry=registry)
    direct_provider = _enabled_provider(plan)
    runtime: ModelProviderPort | ConfiguredChatModelGateway
    runtime = (
        ConfiguredChatModelGateway(plan, _StableRefs().new_ref, _material_gate(allowed=True))
        if through_gateway
        else direct_provider
    )

    async def scenario() -> BaseException:
        """启动后触发关闭失败，并确认第二次关闭不重复进入第三方实现。"""

        await runtime.astart()
        with pytest.raises(BaseExceptionGroup) as captured:
            await runtime.aclose()
        await runtime.aclose()
        return captured.value

    error = asyncio.run(scenario())
    _assert_sanitized_runtime_failure(
        error,
        sensitive_marker=sensitive_marker,
        expected_reason="MODEL_PROVIDER_CLOSE_FAILED",
    )
    assert concrete.close_count == 1


def test_provider_async_stages_preserve_cancellation_semantics() -> None:
    """启动、调用和关闭阶段的 ``CancelledError`` 均不得转换为普通 provider 失败。"""

    class _CancelledStartProvider(_FakeProvider):
        """启动阶段主动取消且清理普通失败的 provider。"""

        async def astart(self) -> None:
            """模拟实现启动取消。"""

            raise asyncio.CancelledError("start-cancelled-unit")

        async def aclose(self) -> None:
            """验证清理普通失败不得把主取消改写成异常组。"""

            self.close_count += 1
            raise RuntimeError("cancel-cleanup-sensitive-unit")

    class _CancelledGenerateProvider(_FakeProvider):
        """调用阶段主动取消的 provider。"""

        async def generate(
            self,
            request: ModelProviderRequest,
        ) -> ModelProviderResponse | ModelProviderFailure:
            """接收中立请求后模拟调用取消。

            参数:
                request（ModelProviderRequest）表示已通过包装器能力校验的请求。

            返回:
                ModelProviderResponse | ModelProviderFailure: 本测试总是取消，不产生结果。
            """

            self.requests.append(request)
            raise asyncio.CancelledError("generate-cancelled-unit")

    class _CancelledCloseProvider(_FakeProvider):
        """关闭阶段主动取消的 provider。"""

        async def aclose(self) -> None:
            """记录关闭后模拟清理取消。"""

            self.close_count += 1
            raise asyncio.CancelledError("close-cancelled-unit")

    def runtime_for(provider_ref: str, concrete: ModelProviderPort) -> ModelProviderPort:
        """为一个控制流替身构造延迟启动注册端口。

        参数:
            provider_ref（str）表示当前测试实现的版本化注册引用。
            concrete（ModelProviderPort）表示本轮注入取消阶段的第三方端口。

        返回:
            ModelProviderPort: 已准备但尚未执行 factory 的注册包装器。
        """

        registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: concrete),))
        runtime = _build_test_provider(
            _settings(provider_ref=provider_ref),
            registry=registry,
        )
        assert runtime is not None
        return runtime

    async def scenario() -> None:
        """依次验证三个异步阶段的取消传播与失败后幂等关闭。"""

        start_concrete = _CancelledStartProvider(None)
        start_runtime = runtime_for("cancelled_start_sdk_v1", start_concrete)
        with pytest.raises(asyncio.CancelledError, match="start-cancelled-unit"):
            await start_runtime.astart()
        await start_runtime.aclose()
        assert start_concrete.close_count == 1

        generate_runtime = runtime_for(
            "cancelled_generate_sdk_v1",
            _CancelledGenerateProvider(None),
        )
        await generate_runtime.astart()
        with pytest.raises(asyncio.CancelledError):
            await generate_runtime.generate(_provider_request())
        await generate_runtime.aclose()

        close_concrete = _CancelledCloseProvider(None)
        close_runtime = runtime_for("cancelled_close_sdk_v1", close_concrete)
        await close_runtime.astart()
        with pytest.raises(asyncio.CancelledError, match="close-cancelled-unit"):
            await close_runtime.aclose()
        await close_runtime.aclose()
        assert close_concrete.close_count == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_path", (
    "request_contract", "runtime_state", "provider_result", "lifecycle_lock", "budget_setup", "budget_result",
))
def test_provider_diagnostics_close_runtime_state_and_cancellation_paths(failure_path: str) -> None:
    """每条退出路径补齐一次真实终态；预算拒绝保持原异常且不额外派发。"""
    events: list[DiagnosticEvent] = []
    budget_failure = ExecutionBudgetExhausted("original_budget_exhausted")

    class _ControlledProvider(_FakeProvider):
        """以固定取消或原预算耗尽结束真实调用，不产生 provider DTO。"""

        async def generate(self, request: ModelProviderRequest) -> ModelProviderResponse | ModelProviderFailure:
            """记录已派发请求并保留调用原有失败对象。"""
            self.requests.append(request)
            if failure_path == "budget_result":
                raise budget_failure
            raise asyncio.CancelledError("diagnostic-cancelled")

    provider_ref = "diagnostic_cancelled_sdk_v1"
    concrete = _ControlledProvider(None)
    registry = ModelProviderRegistry((_provider_registration(provider_ref, lambda _profile: concrete),))
    runtime = runtime_wrapper_module.build_model_provider(
        _provider_plan(_settings(provider_ref=provider_ref), registry=registry),
        lambda event: events.append(event),
    )
    assert isinstance(runtime, runtime_wrapper_module._RegisteredModelProvider)

    async def scenario() -> None:
        """从正式入口触发对应拒绝、取消或原预算耗尽，并回收已有资源。"""
        request = _provider_request()
        try:
            if failure_path == "request_contract":
                # 负向样例：模型配置必须与已经冻结的计划一致。
                object.__setattr__(request, "model_config_ref", "model_config_foreign")
                with pytest.raises(RuntimeError, match="prepared plan"):
                    await runtime.generate(request)
                return
            if failure_path == "runtime_state":
                with pytest.raises(RuntimeError, match="runtime 未启动"):
                    await runtime.generate(request)
                return
            await runtime.astart()
            if failure_path == "lifecycle_lock":
                async with runtime._lifecycle_condition:
                    waiting_call = asyncio.create_task(runtime.generate(request))
                    await asyncio.sleep(0)
                    waiting_call.cancel("diagnostic-lock-cancelled")
                    with pytest.raises(asyncio.CancelledError, match="diagnostic-lock-cancelled"):
                        await waiting_call
            elif failure_path == "budget_setup":
                with bind_execution_budget(ExecutionBudget(monotonic() - 1)), pytest.raises(ExecutionBudgetExhausted):
                    await runtime.generate(request)
            elif failure_path == "budget_result":
                with pytest.raises(ExecutionBudgetExhausted) as captured:
                    await runtime.generate(request)
                assert captured.value is budget_failure
            else:
                with pytest.raises(asyncio.CancelledError, match="diagnostic-cancelled"):
                    await runtime.generate(request)
        finally:
            await runtime.aclose()

    asyncio.run(scenario())
    assert len(concrete.requests) == int(failure_path in {"provider_result", "budget_result"})
    assert [event.event_name for event in events] == [
        DiagnosticEventName.MODEL_PROVIDER_REQUEST, DiagnosticEventName.MODEL_PROVIDER_RESPONSE,
    ]
    assert [event.status for event in events] == [
        "rejected" if failure_path == "request_contract" else "started",
        "cancelled" if failure_path in {"provider_result", "lifecycle_lock"} else "failed",
    ]
    assert events[1].context == {
        "adapter_ref": provider_ref,
        "failure_stage": {"budget_setup": "call_setup", "budget_result": "provider_result"}.get(
            failure_path, failure_path,
        ),
    }


def test_provider_factory_must_return_async_port_before_runtime_is_exposed() -> None:
    """provider 工厂返回普通对象时必须在启动装配期失败，不能延迟到首个请求。"""

    registry = ModelProviderRegistry(
        (
            ModelProviderRegistration(
                provider_ref="invalid_port_v1",
                factory=lambda _settings: object(),
                profile_compiler=_compile_test_provider_profile,
                readiness_probe_factory=_no_provider_readiness,
                readiness_obligation=ExternalDependencyReadinessObligation.NONE,
            ),
        )
    )

    with pytest.raises(ValueError, match="异步 ModelProviderPort"):
        provider = _build_test_provider(_settings(provider_ref="invalid_port_v1"), registry=registry)
        assert provider is not None
        asyncio.run(provider.astart())


def test_disabled_runtime_reports_native_model_not_dispatched() -> None:
    """未配置真实提供方只返回不可用，不产生固定代答。"""
    gateway = build_model_gateway_runtime(
        _StableRefs().new_ref, _provider_plan(_settings(enabled=False)),
        material_gate=_material_gate(allowed=True),
    )
    with pytest.raises(ModelNotDispatched, match="^task_model_not_configured$"):
        asyncio.run(gateway.generate_turn(_native_request()))


def test_enabled_runtime_blocks_before_provider_creation_when_material_is_not_ready() -> None:
    """材料未准入时装配无提供方的失败关闭实现。"""
    gateway = build_model_gateway_runtime(
        _StableRefs().new_ref, _provider_plan(_settings()),
        material_gate=_material_gate(allowed=False),
    )
    assert isinstance(gateway, MaterialBlockedModelGateway)
    with pytest.raises(ModelNotDispatched, match="^task_model_material_blocked$"):
        asyncio.run(gateway.generate_turn(_native_request()))


def test_gateway_returns_native_turn_and_closes_provider() -> None:
    """原生助手消息直接返回，不经过动作 JSON 解析；核真实输入计数并释放原生命周期资源。"""
    events: list[DiagnosticEvent] = []
    request = _native_request()
    turn = ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text="原生模型轮次"))
    provider = _FakeProvider(_native_response(_TEST_PROVIDER_REF, turn))
    gateway = _native_gateway(_TEST_PROVIDER_REF, provider, diagnostic_emitter=lambda event: events.append(event))

    async def scenario() -> None:
        """执行一次完整原生轮次并在同一事件循环完整关闭。"""
        await gateway.astart()
        try:
            assert await gateway.generate_turn(request) is turn
        finally:
            await gateway.aclose()
    asyncio.run(scenario())
    assert provider.start_count == provider.close_count == 1
    assert len(provider.requests) == 1
    assert provider.requests[0].native_request == request
    requests = [event for event in events if event.event_name == DiagnosticEventName.MODEL_PROVIDER_REQUEST]
    assert len(requests) == 1
    context = requests[0].context
    assert isinstance(context, Mapping)
    assert context["input_message_count"] == 1
    assert context["input_characters"] == 8
    assert "继续当前模型轮次" not in repr(events)


def test_registered_capacity_failure_preserves_measurement_without_request_content() -> None:
    """真实注册包装器保留容量反馈，诊断只记录计数，供 runtime 安全收缩后重新投影。"""
    events: list[DiagnosticEvent] = []
    capacity = ModelInputCapacity(input_tokens=43293, output_tokens=24576, context_tokens=65536)

    class CapacityProvider(_FakeProvider):
        async def generate(self, request: ModelProviderRequest) -> ModelProviderFailure:
            return ModelProviderFailure(ModelProviderFailureReason.INPUT_CAPACITY_EXCEEDED,
                request_hash=request.request_hash, provider_input_hash=request.provider_input_hash,
                input_capacity=capacity)

    gateway = _native_gateway(_TEST_PROVIDER_REF, CapacityProvider(None),
        diagnostic_emitter=lambda event: events.append(event))

    async def scenario() -> None:
        await gateway.astart()
        try:
            with pytest.raises(ModelInputTooLarge) as caught:
                await gateway.generate_turn(_native_request())
            assert caught.value.capacity == capacity
        finally:
            await gateway.aclose()

    asyncio.run(scenario())
    failure = next(event for event in events if event.event_name == DiagnosticEventName.MODEL_PROVIDER_RESPONSE)
    assert isinstance(failure.context, Mapping)
    assert failure.context["input_token_count"] == 43293
    assert failure.context["reserved_output_tokens"] == 24576
    assert failure.context["context_token_limit"] == 65536
    assert "继续当前模型轮次" not in repr(events)
