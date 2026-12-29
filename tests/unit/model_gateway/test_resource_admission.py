"""真实 asyncio 资源许可的容量、排队与迟到清理窗口。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from agent_contracts.foundation.exceptions import BoundaryControlFlowGroup
from model_gateway.admission import ModelAdmissionTimeout, ModelResourceAdmission, register_model_resource_call
from runtime_control.capacity import ResourceLease


def test_capacity_two_keeps_late_children_and_separates_resources() -> None:
    """两个迟到真实调用各占一个槽位；释放一个只放行一个，其他资源保持独立。"""
    async def scenario() -> None:
        admission = ModelResourceAdmission(max_concurrency=2)
        releases = [asyncio.Event(), asyncio.Event()]
        children = []
        for release in releases:
            async with admission.exclusive(resource_ref="resource", timeout_seconds=2):
                child = asyncio.create_task(release.wait())
                register_model_resource_call(child)
                children.append(child)
        async with admission.exclusive(resource_ref="other_resource", timeout_seconds=2):
            pass
        entered, finish = asyncio.Event(), asyncio.Event()

        async def third() -> None:
            async with admission.exclusive(resource_ref="resource", timeout_seconds=2):
                entered.set()
                await finish.wait()

        waiter = asyncio.create_task(third())
        await asyncio.sleep(0)
        assert not entered.is_set()
        releases[0].set()
        await asyncio.wait_for(entered.wait(), timeout=1)
        with pytest.raises(ModelAdmissionTimeout):
            async with admission.acquire("resource", remaining=lambda: 0):
                pytest.fail("迟到调用和第三条调用仍分别占用一个槽位")
        finish.set()
        releases[1].set()
        await asyncio.gather(waiter, *children)
        await admission.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("capacity", (0, -1, True, 1.5, 65))
def test_resource_capacity_rejects_invalid_count(capacity: object) -> None:
    """容量不能通过布尔值、小数或越界值绕过部署绑定。"""
    with pytest.raises(ValueError):
        # 负向类型测试：故意传入非整数或越界容量，验证运行时拒绝非法配置。
        ModelResourceAdmission(max_concurrency=capacity)  # type: ignore[arg-type]


def test_returned_call_retains_permit_until_actual_child_stops() -> None:
    """调用硬截止可返回，但迟到的本地外呼仍占用同一资源。"""

    async def scenario() -> None:
        admission = ModelResourceAdmission()
        release = asyncio.Event()
        async with admission.exclusive(resource_ref="resource", timeout_seconds=2):
            child = asyncio.create_task(release.wait())
            register_model_resource_call(child)
        entered = asyncio.Event()

        async def next_call() -> None:
            async with admission.exclusive(resource_ref="resource", timeout_seconds=2):
                entered.set()

        waiter = asyncio.create_task(next_call())
        await asyncio.sleep(0)
        assert not entered.is_set()
        release.set()
        await child
        await waiter
        assert entered.is_set()

    asyncio.run(scenario())


def test_expired_wait_has_no_permit() -> None:
    """预算耗尽不进入调用体，也不占用后续调用需要的容量。"""

    async def scenario() -> None:
        admission = ModelResourceAdmission()
        with pytest.raises(ModelAdmissionTimeout):
            async with admission.acquire("resource", remaining=lambda: 0):
                pytest.fail("已耗尽预算不得取得调用许可")
        async with admission.exclusive(resource_ref="resource", timeout_seconds=2):
            pass

    asyncio.run(scenario())


def test_two_admissions_keep_shared_capacity_until_original_provider_child_stops() -> None:
    """两个准入实例共用容量端口；未知外呼返回不提前归还原调用持有的许可。"""
    from runtime_control.capacity import ResourceCapacityTimeout

    async def scenario() -> None:
        semaphore = asyncio.Semaphore(1)
        releases: list[str] = []

        class Lease:
            def close(self) -> None:
                releases.append("released")
                semaphore.release()

        class SharedCapacity:
            async def acquire(self, resource_ref: str, *, remaining: Callable[[], float],
                              closing: Callable[[], bool]) -> ResourceLease:
                assert resource_ref == "resource"
                if remaining() <= 0:
                    raise ResourceCapacityTimeout()
                await semaphore.acquire()
                return Lease()

        capacity = SharedCapacity()
        first, second = ModelResourceAdmission(capacity=capacity), ModelResourceAdmission(capacity=capacity)
        finish = asyncio.Event()
        async with first.exclusive(resource_ref="resource", timeout_seconds=2):
            child = asyncio.create_task(finish.wait())
            register_model_resource_call(child)
        entered = asyncio.Event()

        async def next_call() -> None:
            async with second.exclusive(resource_ref="resource", timeout_seconds=2):
                entered.set()

        waiter = asyncio.create_task(next_call())
        await asyncio.sleep(0)
        assert not entered.is_set() and not releases
        finish.set()
        await child
        await waiter
        assert entered.is_set() and len(releases) == 2

    asyncio.run(scenario())


def test_shared_capacity_pre_dispatch_failure_releases_only_local_reservation() -> None:
    """向共享容量端口注入超时、不可用或取消时不进入派发，原本地预约不堵塞后续调用。"""
    from model_gateway.admission import ModelAdmissionUnavailable
    from runtime_control.capacity import ResourceCapacityTimeout, ResourceCapacityUnavailable

    async def scenario() -> None:
        class Lease:
            def close(self) -> None:
                pass

        class Capacity:
            failure: BaseException | None = None

            async def acquire(self, resource_ref: str, *, remaining: Callable[[], float],
                              closing: Callable[[], bool]) -> ResourceLease:
                if self.failure is not None:
                    raise self.failure
                return Lease()

        capacity = Capacity()
        admission = ModelResourceAdmission(capacity=capacity)
        for failure, expected in ((ResourceCapacityTimeout(), ModelAdmissionTimeout),
                                  (ResourceCapacityUnavailable(), ModelAdmissionUnavailable),
                                  (asyncio.CancelledError(), asyncio.CancelledError)):
            capacity.failure = failure
            with pytest.raises(expected):
                async with admission.exclusive(resource_ref="resource", timeout_seconds=2):
                    pytest.fail("尚未取得共享容量不得执行")
            capacity.failure = None
            async with admission.exclusive(resource_ref="resource", timeout_seconds=2):
                pass

    asyncio.run(scenario())


@pytest.mark.parametrize("late_child", (False, True))
def test_shared_capacity_release_failure_wakes_waiter_and_preserves_error(late_child: bool) -> None:
    """共享许可关闭失败仍唤醒实际等待者；调用或迟到回调保留原错误且不重复释放。"""
    async def scenario() -> None:
        failure = OSError("shared capacity close failed")
        acquired: list[int] = []
        released: list[int] = []
        callback_errors: list[object] = []
        reported, entered, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Lease:
            def __init__(self, identity: int) -> None:
                self.identity = identity

            def close(self) -> None:
                released.append(self.identity)
                if self.identity == 1:
                    raise failure

        class Capacity:
            async def acquire(self, resource_ref: str, *, remaining: Callable[[], float],
                              closing: Callable[[], bool]) -> ResourceLease:
                acquired.append(len(acquired) + 1)
                return Lease(acquired[-1])

        admission = ModelResourceAdmission(capacity=Capacity())

        async def next_call() -> None:
            async with admission.exclusive(resource_ref="resource", timeout_seconds=2):
                entered.set()

        def observe_callback_error(_loop: asyncio.AbstractEventLoop, context: dict[str, object]) -> None:
            callback_errors.append(context.get("exception"))
            reported.set()

        loop = asyncio.get_running_loop()
        original_handler = loop.get_exception_handler()
        loop.set_exception_handler(observe_callback_error)
        child: asyncio.Task[bool] | None = None
        waiter: asyncio.Task[None] | None = None
        try:
            async with admission.acquire("resource", remaining=lambda: 2) as permit:
                if late_child:
                    child = asyncio.create_task(finish.wait())
                    register_model_resource_call(child)
                waiter = asyncio.create_task(next_call())
                await asyncio.sleep(0)
                assert not entered.is_set() and acquired == [1]
                if not late_child:
                    with pytest.raises(OSError) as caught:
                        permit.close()
                    assert caught.value is failure
            if child is not None:
                assert not entered.is_set() and not released
                finish.set()
                await child
                await asyncio.wait_for(reported.wait(), timeout=1)
            await asyncio.wait_for(waiter, timeout=1)
            permit.close()
            assert entered.is_set() and acquired == released == [1, 2]
            assert callback_errors == ([failure] if late_child else [])
        finally:
            finish.set()
            tasks = tuple(task for task in (child, waiter) if task is not None)
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            loop.set_exception_handler(original_handler)
            await admission.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ("call_cancel", "pre_dispatch", "control_group"))
def test_release_failure_preserves_control_flow(phase: str) -> None:
    """租约清理失败保留原取消或退出、原失败链，并且只归还一次资源槽。"""
    async def scenario() -> None:
        close_error = OSError("shared capacity close failed")
        control = asyncio.CancelledError("request cancelled")
        exit_control = SystemExit("provider exit")
        entered = asyncio.Event()
        acquired: list[int] = []
        released: list[int] = []
        remaining_reads = 0

        class Lease:
            def __init__(self, identity: int) -> None:
                self.identity = identity

            def close(self) -> None:
                released.append(self.identity)
                if self.identity == 1:
                    raise close_error

        class Capacity:
            async def acquire(self, resource_ref: str, *, remaining: Callable[[], float],
                              closing: Callable[[], bool]) -> ResourceLease:
                acquired.append(len(acquired) + 1)
                return Lease(acquired[-1])

        def remaining() -> float:
            nonlocal remaining_reads
            remaining_reads += 1
            if phase == "pre_dispatch" and remaining_reads == 2:
                raise control
            return 2

        admission = ModelResourceAdmission(capacity=Capacity())

        async def request() -> None:
            nonlocal control
            async with admission.acquire("resource", remaining=remaining):
                entered.set()
                if phase == "control_group":
                    raise BaseExceptionGroup("provider failures", [ValueError("private detail"), control, exit_control])
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as error:
                    control = error
                    raise

        task = asyncio.create_task(request())
        try:
            if phase == "call_cancel":
                await asyncio.wait_for(entered.wait(), timeout=1)
                task.cancel("stop request")
            expected = BaseExceptionGroup if phase == "control_group" else asyncio.CancelledError
            with pytest.raises(expected) as caught:
                await task
            if phase == "control_group":
                assert isinstance(caught.value, BaseExceptionGroup)
                assert caught.value.message == BoundaryControlFlowGroup.BOUNDARY.value
                assert caught.value.exceptions == (control, exit_control)
            else:
                assert caught.value is control and task.cancelled()
            assert caught.value.__cause__ is close_error
            assert entered.is_set() is (phase != "pre_dispatch")
            assert acquired == released == [1]
            async with admission.acquire("resource", remaining=lambda: 2):
                assert acquired == [1, 2]
            assert released == [1, 2]
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await admission.aclose()

    asyncio.run(scenario())


def test_calls_compete_for_one_actual_resource_slot() -> None:
    """同一模型资源的后续调用须等待原调用归还容量。"""
    async def scenario() -> None:
        admission = ModelResourceAdmission()
        ready, finish, entered = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def first() -> None:
            async with admission.exclusive(resource_ref="resource", timeout_seconds=2):
                ready.set()
                await finish.wait()

        async def second() -> None:
            async with admission.exclusive(resource_ref="resource", timeout_seconds=2):
                entered.set()

        initial = asyncio.create_task(first())
        await ready.wait()
        later = asyncio.create_task(second())
        await asyncio.sleep(0)
        assert not entered.is_set()
        finish.set()
        await asyncio.gather(initial, later)
        assert entered.is_set()

    asyncio.run(scenario())


@pytest.mark.parametrize("changed", ("deadline", "closing"))
def test_shared_capacity_late_acquisition_rechecks_budget_and_close_before_dispatch(changed: str) -> None:
    """取得共享锁的最后一步也不能跨越原截止或关闭状态，锁随本次失败立即归还。"""
    from model_gateway.admission import ModelAdmissionUnavailable

    async def scenario() -> None:
        remaining_seconds = 2.0
        releases: list[bool] = []

        class Lease:
            def close(self) -> None:
                releases.append(True)

        class Capacity:
            async def acquire(self, resource_ref: str, *, remaining: Callable[[], float],
                              closing: Callable[[], bool]) -> ResourceLease:
                nonlocal remaining_seconds
                if changed == "deadline":
                    remaining_seconds = 0
                else:
                    await admission.begin_close()
                return Lease()

        admission = ModelResourceAdmission(capacity=Capacity())
        expected = ModelAdmissionTimeout if changed == "deadline" else ModelAdmissionUnavailable
        with pytest.raises(expected):
            async with admission.acquire("resource", remaining=lambda: remaining_seconds):
                pytest.fail("迟到许可不能派发模型")
        assert releases == [True]

    asyncio.run(scenario())


def test_separate_native_gateways_share_capacity_before_provider_dispatch() -> None:
    """两个任务侧 Gateway 共用实际资源端口，进入 provider 的并发受同一容量限制。"""
    from uuid import uuid4

    from agent_contracts.runtime.model import ModelFinishReason, ModelProviderRequest, ModelProviderResponse
    from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn
    from model_gateway.native import NativeModelGateway
    from model_gateway.providers.contracts import ModelProviderCompiledContract

    async def scenario() -> None:
        semaphore = asyncio.Semaphore(1)

        class Lease:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                if not self.closed:
                    self.closed = True
                    semaphore.release()

        class SharedCapacity:
            def __init__(self) -> None:
                self.acquisitions = 0
                self.second_waiting = asyncio.Event()

            async def acquire(self, resource_ref: str, *, remaining: Callable[[], float],
                              closing: Callable[[], bool]) -> ResourceLease:
                assert resource_ref == "resource_native_test"
                self.acquisitions += 1
                if self.acquisitions == 2:
                    self.second_waiting.set()
                await semaphore.acquire()
                return Lease()

        class BlockingProvider:
            def __init__(self) -> None:
                self.first_entered = asyncio.Event()
                self.release_first = asyncio.Event()
                self.active = 0
                self.maximum_active = 0
                self.requests: list[str] = []

            async def astart(self) -> None:
                pass

            async def aclose(self) -> None:
                pass

            def validate_native_request(self, request: ModelRequest, *, temperature: float) -> None:
                """并发测试替身不增加厂商包装；纯校验不获取共享许可。"""

            async def generate(self, request: ModelProviderRequest) -> ModelProviderResponse:
                assert request.native_request is not None
                trace_id = request.native_request.trace_id
                self.requests.append(trace_id)
                self.active += 1
                self.maximum_active = max(self.maximum_active, self.active)
                try:
                    if trace_id == "trace_native_first":
                        self.first_entered.set()
                        await self.release_first.wait()
                    turn = ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text="已返回。"))
                    return ModelProviderResponse(
                        output_text=turn.message.content_text,
                        request_hash=request.request_hash,
                        provider_input_hash=request.provider_input_hash,
                        finish_reason=ModelFinishReason.STOP,
                        adapter_ref="test_native_provider_v1",
                        native_turn=turn,
                    )
                finally:
                    self.active -= 1

        capacity, provider = SharedCapacity(), BlockingProvider()
        contract = ModelProviderCompiledContract(
            provider_ref="test_native_provider_v1",
            model_config_ref="model_config_native_test",
            resource_ref="resource_native_test",
            timeout_seconds=2,
            temperature=0.1,
        )

        def gateway() -> NativeModelGateway:
            return NativeModelGateway(
                provider=provider,
                contract=contract,
                admission=ModelResourceAdmission(capacity=capacity),
                new_ref=lambda kind: kind + "_" + uuid4().hex,
            )

        first_request = ModelRequest(
            trace_id="trace_native_first",
            messages=(ModelMessage(role=MessageRole.USER, content_text="第一项"),),
        )
        second_request = ModelRequest(
            trace_id="trace_native_second",
            messages=(ModelMessage(role=MessageRole.USER, content_text="第二项"),),
        )
        async with asyncio.timeout(3):
            first = asyncio.create_task(gateway().generate_turn(first_request))
            await provider.first_entered.wait()
            second = asyncio.create_task(gateway().generate_turn(second_request))
            await capacity.second_waiting.wait()
            assert provider.requests == ["trace_native_first"]
            provider.release_first.set()
            await asyncio.gather(first, second)

        assert provider.requests == ["trace_native_first", "trace_native_second"]
        assert provider.maximum_active == 1

    asyncio.run(scenario())
