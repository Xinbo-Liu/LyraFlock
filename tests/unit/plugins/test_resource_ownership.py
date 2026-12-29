"""插件忽略取消时仍必须保持硬截止和唯一资源所有权，不把迟到结果用于原调用。"""

import asyncio
import sys
import threading
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from agent_contracts.foundation.exceptions import preserve_boundary_control_flow
from agent_contracts.plugins.models import PluginCallContext, PluginConfiguration, PluginResult
from agent_runtime.state import RuntimeLimits
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.plugins.manager import PluginManager, PluginUnavailable
from app.composition.plugins import ApplicationPluginRuntime
from app.infrastructure.plugins.configuration import (
    PluginDeploymentStore,
    atomic_private_json,
)
from app.infrastructure.plugins.control import PluginControlServer
from app.runtime_lifecycle import HardLifecycleDeadlineExceeded, LifecycleTaskSupervisor
from tests.plugin_test_support import Provider, Runtime, authorized, call_context, configuration


def test_control_close_failure_still_releases_plugin_resources(tmp_path: Path) -> None:
    """管理入口关闭失败仍释放已启动插件，同时向外层保留原关闭异常。"""
    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        failure = OSError("control socket cleanup failed")

        class FailingControl(PluginControlServer):
            """在入口关闭阶段注入文件或 socket 失败，保留真实插件资源状态。"""

            async def aclose(self) -> None:
                """入口先停止，插件随后才能关闭。"""
                assert not provider.resources[0].closed
                raise failure

        runtime = ApplicationPluginRuntime("", tmp_path, AuthorizationCatalogState(),
                                           storage_generation="test-generation", runtime_limits=RuntimeLimits())
        runtime.manager = manager
        runtime.control = FailingControl(manager, PluginDeploymentStore(tmp_path / "plugins.json"),
                                         runtime_root=tmp_path / "control", instance_id="test-instance")
        try:
            with pytest.raises(OSError) as caught:
                await runtime.aclose()
            assert caught.value is failure
            assert provider.resources[0].closed
            assert manager.status()[0]["state"] == "disabled"
        finally:
            await manager.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("delay_cleanup,pause_writer_close", ((False, False), (True, False), (False, True)))
def test_control_shutdown_retains_connections_and_plugin_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delay_cleanup: bool, pause_writer_close: bool,
) -> None:
    """内存传输驱动真实连接清理；迟到登记和关闭取消均不遗失任务或提前释放插件资源。"""
    async def scenario() -> None:
        accepted, release_handler = asyncio.Event(), asyncio.Event()
        writer_closing, release_writer = asyncio.Event(), asyncio.Event()
        cleanup_entered, release_cleanup, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
        provider, supervisor = Provider(), LifecycleTaskSupervisor()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        runtime = ApplicationPluginRuntime("", tmp_path, AuthorizationCatalogState(),
                                           storage_generation="test-generation", runtime_limits=RuntimeLimits())
        runtime.manager = manager
        control_root = tmp_path / "control"
        control = PluginControlServer(manager, PluginDeploymentStore(tmp_path / "plugins.json"),
                                      runtime_root=control_root, instance_id="test-instance")
        runtime.control = control
        # 普通临时文件记录端点的 inode 归属；socket 类型、权限和内核锁由真实 IPC 用例核验。
        control_root.mkdir()
        endpoint = control_root / "plugins.sock"
        endpoint.touch()
        monkeypatch.setattr(control, "_socket_identity", endpoint.stat())
        lock = Mock(__exit__=Mock())
        monkeypatch.setattr(control, "_lock", lock)
        reader = asyncio.StreamReader()
        reader.feed_data(b'\n' if pause_writer_close else b'{"action":')
        sent: list[bytes] = []

        async def finish_writer_close() -> None:
            """暂停正常关闭等待，观察取消是否中止传输并释放连接登记。"""
            writer_closing.set()
            if pause_writer_close:
                await release_writer.wait()

        writer = Mock(spec=asyncio.StreamWriter, write=sent.append, drain=AsyncMock(),
                      wait_closed=AsyncMock(side_effect=finish_writer_close))
        server = Mock(spec=asyncio.AbstractServer, close=stopped.set, is_serving=lambda: not stopped.is_set())
        monkeypatch.setattr(control, "_server", server)
        # 对端身份由真实 IPC 用例核验；本组只替换传输边界，保留连接处理与清理实现。
        monkeypatch.setattr("app.infrastructure.plugins.control.os.geteuid", lambda: 0, raising=False)
        monkeypatch.setattr("app.infrastructure.plugins.control._peer_uid", lambda _writer: 0)

        async def connected() -> None:
            """接入任务可晚于停止监听才登记到实际 handler。"""
            accepted.set()
            if not delay_cleanup and not pause_writer_close:
                await release_handler.wait()
            await control._connected(reader, writer)

        handler = asyncio.create_task(connected())

        async def wait_closed() -> None:
            """监听器等待全部接入任务，包括尚未登记到控制服务的连接。"""
            await asyncio.gather(handler, return_exceptions=True)
            cleanup_entered.set()
            if delay_cleanup:
                await release_cleanup.wait()

        server.wait_closed = AsyncMock(side_effect=wait_closed)
        closer: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(accepted.wait(), timeout=1)
            if pause_writer_close:
                await asyncio.wait_for(writer_closing.wait(), timeout=1)
            closer = asyncio.create_task(supervisor.close(runtime, timeout_seconds=0.01 if delay_cleanup else 1,
                timeout_reason="plugin_control_close_timeout"))
            await asyncio.wait_for(stopped.wait(), timeout=1)
            release_handler.set()
            if delay_cleanup:
                with pytest.raises(HardLifecycleDeadlineExceeded):
                    await closer
                await asyncio.wait_for(cleanup_entered.wait(), timeout=1)
                assert runtime.has_deferred_cleanup and supervisor.has_deferred_cleanup
                assert not control._connections and not provider.resources[0].closed
                assert control._server is server and endpoint.exists()
                lock.__exit__.assert_not_called()
                release_cleanup.set()
                failures = await supervisor.observe_deferred_cleanup(timeout_seconds=1,
                    timeout_reason="plugin_control_cleanup_timeout", failure_reason="plugin_control_cleanup_failed")
                assert not failures
            else:
                await closer
            response = b"".join(sent)
            assert b'"ok":false' in response if pause_writer_close else response == b""
            assert (runtime.has_deferred_cleanup, supervisor.has_deferred_cleanup) == (False, False)
            assert provider.resources[0].closed and not control._connections
            assert handler.done() and control._server is None
            assert not endpoint.exists() and control._socket_identity is None and control._lock is None
            lock.__exit__.assert_called_once_with(None, None, None)
            writer.transport.abort.assert_called_once()
            if pause_writer_close:
                writer.close.assert_called_once()
                writer.wait_closed.assert_awaited_once()
            else:
                writer.close.assert_not_called()
                writer.wait_closed.assert_not_awaited()
        finally:
            release_handler.set()
            release_cleanup.set()
            release_writer.set()
            reader.feed_eof()
            if closer is not None:
                await asyncio.gather(closer, return_exceptions=True)
            await asyncio.gather(runtime.aclose(), return_exceptions=True)
            await asyncio.gather(handler, return_exceptions=True)
            await control.aclose()
            await manager.aclose()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "linux", reason="插件控制服务仅支持 Linux")
@pytest.mark.parametrize("cancel_start", (False, True))
def test_shutdown_retains_late_control_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_start: bool,
) -> None:
    """控制资源归唯一启动持有；关闭等待启动交付，不等待调用者后续业务，取消不遗失资源。"""
    async def scenario() -> None:
        created, release = asyncio.Event(), asyncio.Event()
        started, release_caller = asyncio.Event(), asyncio.Event()
        path = tmp_path / "plugins.json"
        atomic_private_json(path, {"schema": 2, "plugins": []})
        runtime = ApplicationPluginRuntime(str(path), tmp_path, AuthorizationCatalogState(),
                                           storage_generation="test-generation", runtime_limits=RuntimeLimits())
        from tests.plugin_test_support import MemoryPluginPolicies
        runtime.bind_policy_store(MemoryPluginPolicies({}))
        runtime.control_root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

        async def delayed_start() -> None:
            """控制资源已取得，启动交付由事件推进。"""
            created.set()
            await release.wait()

        control = Mock(spec=PluginControlServer, astart=AsyncMock(side_effect=delayed_start), aclose=AsyncMock())
        factory = Mock(return_value=control)

        async def caller() -> None:
            """启动完成后另有独立业务等待，不能将其视为启动资源的一部分。"""
            await runtime.astart()
            started.set()
            await release_caller.wait()

        monkeypatch.setattr("app.composition.plugins.PluginControlServer", factory)
        starter = asyncio.create_task(caller())
        closer: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(created.wait(), timeout=1)
            assert runtime.control is control
            with pytest.raises(PluginUnavailable, match="plugin_runtime_already_started"):
                await runtime.astart()
            if cancel_start:
                starter.cancel("startup observer cancelled")
            closer = asyncio.create_task(runtime.aclose())
            completed, _pending = await asyncio.wait((closer,), timeout=0.02)
            assert not completed, "关闭不能早于控制资源的交付终态"
            control.aclose.assert_not_awaited()
            release.set()
            if cancel_start:
                with pytest.raises(asyncio.CancelledError, match="startup observer cancelled"):
                    await starter
            else:
                await asyncio.wait_for(started.wait(), timeout=1)
                assert not starter.done()
            await asyncio.wait_for(asyncio.shield(closer), timeout=1)
            factory.assert_called_once()
            control.astart.assert_awaited_once()
            control.aclose.assert_awaited_once()
            assert not runtime.has_deferred_cleanup
            with pytest.raises(PluginUnavailable):
                await runtime.astart()
        finally:
            release.set()
            release_caller.set()
            await asyncio.gather(starter, return_exceptions=True)
            if closer is not None:
                await asyncio.gather(closer, return_exceptions=True)
            await asyncio.gather(runtime.aclose(), return_exceptions=True)

    asyncio.run(scenario())



def test_shutdown_deadline_keeps_one_close_owner_until_calls_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    """宿主硬截止后仍跟踪实际排空，并发关闭观察者的取消须在资源释放后传播。"""
    async def scenario() -> None:
        gate = asyncio.Event()
        provider = Provider(gate=gate)
        manager = PluginManager((provider,), drain_seconds=1.0, cleanup_seconds=0.1)
        await manager.start((configuration(),))
        close_calls: list[Runtime] = []
        original_close = Runtime.aclose

        async def record_close(runtime: Runtime) -> None:
            """记录实际释放次数，保留原资源关闭行为。"""
            close_calls.append(runtime)
            await original_close(runtime)

        monkeypatch.setattr(Runtime, "aclose", record_close)
        caller = asyncio.create_task(manager.invoke(manager.snapshot()[0], "{}", call_context(), authorize=authorized))
        observer: asyncio.Task[None] | None = None
        supervisor = LifecycleTaskSupervisor()
        try:
            await asyncio.wait_for(provider.resources[0].called.wait(), timeout=1)
            with pytest.raises(HardLifecycleDeadlineExceeded):
                await supervisor.close(manager, timeout_seconds=0.01, timeout_reason="plugin_test_close_timeout")
            await asyncio.sleep(0)
            assert (supervisor.has_deferred_cleanup, provider.resources[0].closed) == (True, False)
            observer = asyncio.create_task(manager.aclose())
            await asyncio.sleep(0)
            observer.cancel()
            await asyncio.sleep(0)
            assert not observer.done()
            gate.set()
            assert (await caller).status == "success"
            with pytest.raises(asyncio.CancelledError):
                await observer
            failures = await supervisor.observe_deferred_cleanup(timeout_seconds=1,
                timeout_reason="plugin_test_cleanup_timeout", failure_reason="plugin_test_cleanup_failed")
            assert not failures and not supervisor.has_deferred_cleanup
            assert provider.resources[0].closed and close_calls == [provider.resources[0]]
            assert manager.status()[0]["state"] == "disabled"
            await manager.aclose()
            assert close_calls == [provider.resources[0]]
        finally:
            gate.set()
            await asyncio.gather(*(task for task in (caller, observer) if task is not None), return_exceptions=True)
            await manager.aclose()

    asyncio.run(scenario())


def test_cancelled_shutdown_waiter_preserves_accepted_refresh() -> None:
    """关闭等待者被取消不能中断已受理刷新；候选交付后仍由唯一关闭任务释放。"""
    async def scenario() -> None:
        opening, release = asyncio.Event(), asyncio.Event()

        class RefreshProvider(Provider):
            """只阻塞第二个资源的交付，观察管理操作与关闭的先后关系。"""

            async def open(self, config: PluginConfiguration) -> Runtime:
                """已关闭旧资源后才允许刷新构造继续。"""
                if self.resources:
                    assert self.resources[0].closed
                    opening.set()
                    await release.wait()
                return await super().open(config)

        provider = RefreshProvider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        operation = manager.submit("refresh", configuration(configuration_json='{"revision":2}'))
        observer: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(opening.wait(), timeout=1)
            observer = asyncio.create_task(manager.aclose())
            await asyncio.sleep(0)
            observer.cancel()
            await asyncio.sleep(0)
            assert not observer.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await observer
            assert manager.operation(operation.operation_id).state == "completed"
            assert len(provider.resources) == 2 and all(resource.closed for resource in provider.resources)
            assert manager.status()[0]["state"] == "disabled"
        finally:
            release.set()
            if observer is not None:
                await asyncio.gather(observer, return_exceptions=True)
            await manager.aclose()

    asyncio.run(scenario())


def test_failed_shutdown_can_retry_without_restarting_pending_resource_close(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """宿主在关闭预算耗尽后仍看到待办，并继续观察同一资源释放直到清理完成。"""
    async def scenario() -> None:
        release = asyncio.Event()
        provider = Provider()
        manager = PluginManager((provider,), cleanup_seconds=0.01)
        await manager.start((configuration(),))
        runtime = ApplicationPluginRuntime("", tmp_path, AuthorizationCatalogState(),
                                           storage_generation="test-generation", runtime_limits=RuntimeLimits())
        runtime.manager = manager
        supervisor = LifecycleTaskSupervisor()
        close_calls: list[Runtime] = []
        original_close = Runtime.aclose

        async def blocked_close(runtime: Runtime) -> None:
            """超过一次观察预算后完成同一个资源释放。"""
            close_calls.append(runtime)
            await release.wait()
            await original_close(runtime)

        monkeypatch.setattr(Runtime, "aclose", blocked_close)
        try:
            assert (manager.has_deferred_cleanup, runtime.has_deferred_cleanup) == (False, False)
            with pytest.raises(PluginUnavailable, match="plugin_shutdown_incomplete"):
                await supervisor.close(runtime, timeout_seconds=1, timeout_reason="plugin_test_close_timeout")
            assert manager.status()[0]["cleanup_pending"] is True
            assert (manager.has_deferred_cleanup, runtime.has_deferred_cleanup,
                    supervisor.has_deferred_cleanup) == (True, True, True)
            assert (close_calls, provider.resources[0].closed) == ([provider.resources[0]], False)
            release.set()
            failures = await supervisor.observe_deferred_cleanup(timeout_seconds=1,
                timeout_reason="plugin_test_cleanup_timeout", failure_reason="plugin_test_cleanup_failed")
            assert not failures
            assert (manager.has_deferred_cleanup, runtime.has_deferred_cleanup,
                    supervisor.has_deferred_cleanup) == (False, False, False)
            assert manager.status()[0]["state"] == "disabled"
            assert manager.status()[0]["cleanup_pending"] is False
            assert close_calls == [provider.resources[0]] and provider.resources[0].closed
            await manager.aclose()
            assert close_calls == [provider.resources[0]]
        finally:
            release.set()
            await manager.aclose()

    asyncio.run(scenario())


def test_cancelled_shutdown_waiter_keeps_cancel_and_unobserved_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """清理预算耗尽不能覆盖原取消；迟到成功后仍先交付原失败，再观察同一资源终态。"""
    async def scenario() -> None:
        entered, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        provider = Provider()
        manager = PluginManager((provider,), cleanup_seconds=0.02)
        await manager.start((configuration(),))
        close_calls: list[Runtime] = []
        original_close = Runtime.aclose

        async def blocked_close(resource: Runtime) -> None:
            """真实释放跨过内部预算后，仍在原任务内完成。"""
            close_calls.append(resource)
            entered.set()
            await release.wait()
            await original_close(resource)
            closed.set()

        monkeypatch.setattr(Runtime, "aclose", blocked_close)
        observer = asyncio.create_task(manager.aclose())
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            observer.cancel("shutdown observer cancelled")
            with pytest.raises(asyncio.CancelledError, match="shutdown observer cancelled"):
                await observer
            assert (manager.has_deferred_cleanup, provider.resources[0].closed) == (True, False)
            release.set()
            await asyncio.wait_for(closed.wait(), timeout=1)
            with pytest.raises(PluginUnavailable, match="plugin_shutdown_incomplete"):
                await manager.aclose()
            assert (manager.has_deferred_cleanup, provider.resources[0].closed) == (True, True)
            await manager.aclose()
            assert manager.has_deferred_cleanup is False
            assert close_calls == [provider.resources[0]] and provider.resources[0].closed
        finally:
            release.set()
            await asyncio.gather(observer, manager.aclose(), return_exceptions=True)

    asyncio.run(scenario())


def test_noncooperative_call_returns_on_deadline_and_blocks_replacement_until_real_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原调用按时返回未知，晚结束的真实任务继续持有租约，不能与替代资源重叠。"""
    async def scenario() -> None:
        release, finished = asyncio.Event(), asyncio.Event()

        class NoncooperativeRuntime(Runtime):
            """明确吞掉取消直到外部结束，模拟不能立即停机的第三方实现。"""

            async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
                """迟到返回值仅供清理，不得变为已超时业务调用的成功结果。"""
                self.called.set()
                try:
                    while not release.is_set():
                        try:
                            await release.wait()
                        except asyncio.CancelledError:
                            continue
                    assert not self.closed
                    return PluginResult("success", "迟到结果", "sample.result.v1", '{"value":1}')
                finally:
                    finished.set()

        class NoncooperativeProvider(Provider):
            """记录实际资源数，以观察刷新是否错误创建第二套。"""

            async def open(self, config: PluginConfiguration) -> Runtime:
                """每次真实启动保留独立资源身份。"""
                runtime = NoncooperativeRuntime(config)
                self.resources.append(runtime)
                return runtime

        provider = NoncooperativeProvider()
        manager = PluginManager((provider,), drain_seconds=0.01, cleanup_seconds=0.01)
        await manager.start((configuration(),))
        loop = asyncio.get_running_loop()
        original_clock, clock_offset = loop.time, [0.0]
        monkeypatch.setattr(loop, "time", lambda: original_clock() + clock_offset[0])
        deadline = call_context().deadline_monotonic
        caller = asyncio.create_task(manager.invoke(manager.snapshot()[0], "{}",
            replace(call_context(), deadline_monotonic=deadline), authorize=authorized))
        entered = asyncio.create_task(provider.resources[0].called.wait())
        try:
            started, _ = await asyncio.wait((entered, caller), timeout=0.2, return_when=asyncio.FIRST_COMPLETED)
            assert entered in started, "调用在真正进入专项前已失败，不能无限等候 called 信号"
            # 只有真实资源已经在途后才推进时钟越过原截止，隔离 Schema 首次编译的机器耗时。
            clock_offset[0] += deadline - loop.time() + 0.01
            completed, _ = await asyncio.wait((caller,), timeout=0.2)
            assert caller in completed
            with pytest.raises(PluginUnavailable, match="plugin_call_outcome_unknown"):
                await caller
            operation = manager.submit("refresh", configuration())
            receipt = await manager.wait(operation.operation_id)
            assert receipt.state == "failed" and receipt.error_code == "plugin_calls_cleanup_pending"
            assert manager.status()[0]["cleanup_pending"] is True
            assert len(provider.resources) == 1 and not provider.resources[0].closed
            release.set()
            await finished.wait()
            operation = manager.submit("disable", configuration())
            assert (await manager.wait(operation.operation_id)).state == "completed"
            assert provider.resources[0].closed
        finally:
            release.set()
            entered.cancel()
            await asyncio.gather(caller, entered, return_exceptions=True)
            await manager.aclose()
            monkeypatch.setattr(loop, "time", original_clock)
    asyncio.run(scenario())


def test_failed_resource_close_can_retry_without_reopening(monkeypatch: pytest.MonkeyPatch) -> None:
    """实际关闭失败后可显式重试同一个资源；不重复读取已交付异常，也不创建替代资源。"""
    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        attempts: list[Runtime] = []
        original_close = Runtime.aclose

        async def fail_once(resource: Runtime) -> None:
            """第一次释放失败，后一次对同一资源完成真实关闭。"""
            attempts.append(resource)
            if len(attempts) == 1:
                raise OSError("resource close failed")
            await original_close(resource)

        monkeypatch.setattr(Runtime, "aclose", fail_once)
        try:
            with pytest.raises(PluginUnavailable, match="plugin_shutdown_incomplete"):
                await manager.aclose()
            assert (manager.has_deferred_cleanup, provider.resources[0].closed) == (True, False)
            await manager.aclose()
            assert not manager.has_deferred_cleanup and provider.resources[0].closed
            assert len(provider.resources) == 1 and attempts == [provider.resources[0], provider.resources[0]]
        finally:
            await asyncio.gather(manager.aclose(), return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_start", (False, True))
def test_startup_failure_is_delivered_once_after_observer_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_start: bool,
) -> None:
    """配置读取迟到失败只交付一次；取消掩盖的原失败由关闭接管，已交付失败不重复报告。"""
    async def scenario() -> None:
        loop, entered, release = asyncio.get_running_loop(), asyncio.Event(), threading.Event()
        failure = OSError("plugin configuration read failed")
        runtime = ApplicationPluginRuntime(str(tmp_path / "plugins.json"), tmp_path,
                                           AuthorizationCatalogState(), storage_generation="test-generation",
                                           runtime_limits=RuntimeLimits())

        def failed_load(_store: PluginDeploymentStore) -> tuple[PluginConfiguration, ...]:
            """保留配置在线程中读取的真实执行边界，延后报告同一个 I/O 失败。"""
            loop.call_soon_threadsafe(entered.set)
            release.wait()
            raise failure

        monkeypatch.setattr(PluginDeploymentStore, "load", failed_load)
        starter = asyncio.create_task(runtime.astart())
        closer: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            if cancel_start:
                starter.cancel("startup observer cancelled")
            closer = asyncio.create_task(runtime.aclose())
            release.set()
            if cancel_start:
                with pytest.raises(asyncio.CancelledError, match="startup observer cancelled"):
                    await starter
                with pytest.raises(OSError) as caught:
                    await closer
            else:
                with pytest.raises(OSError) as caught:
                    await starter
                await closer
            assert caught.value is failure
            await runtime.aclose()
            assert not runtime.has_deferred_cleanup
        finally:
            release.set()
            await asyncio.gather(starter, return_exceptions=True)
            if closer is not None:
                await asyncio.gather(closer, return_exceptions=True)
            await asyncio.gather(runtime.aclose(), return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ("open", "close"))
def test_resource_process_control_reaches_the_observer(phase: str) -> None:
    """资源创建或释放的进程控制流经原调用链交付，不能先越过调用者打断事件循环。"""
    async def scenario() -> None:
        interruption = SystemExit(31)

        class ExitingRuntime(Runtime):
            async def aclose(self) -> None:
                """以同一个进程退出信号验证实际资源关闭边界。"""
                raise interruption

        class ExitingProvider(Provider):
            async def open(self, config: PluginConfiguration) -> Runtime:
                """启动阶段可直接发出退出信号，其他情况下交付可关闭资源。"""
                if phase == "open":
                    raise interruption
                runtime = ExitingRuntime(config)
                self.resources.append(runtime)
                return runtime

        manager = PluginManager((ExitingProvider(),))
        try:
            with pytest.raises(BaseExceptionGroup) as caught:
                await manager.start((configuration(),))
                await manager.aclose()
            assert preserve_boundary_control_flow(caught.value) is interruption
        finally:
            await asyncio.gather(manager.aclose(), return_exceptions=True)

    asyncio.run(scenario())


def test_late_factory_cleanup_keeps_cancelled_start_and_close_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """启动超时后的工厂仍持有资源；迟到关闭交付原取消和失败，不能只留下取消。"""
    async def scenario() -> None:
        cleanup_started, release_cleanup = asyncio.Event(), asyncio.Event()
        cleanup_error = OSError("synthetic completed factory cleanup failure")
        cancellations: list[asyncio.CancelledError] = []
        closed: list[Runtime] = []
        original_close = Runtime.aclose

        async def record_close(resource: Runtime) -> None:
            """记录实际资源释放次数，避免把重复清理误当成失败交付。"""
            closed.append(resource)
            await original_close(resource)

        class LateFactory(Provider):
            async def open(self, config: PluginConfiguration) -> Runtime:
                """资源就绪前等待取消，完成原资源释放后一起交付启动和关闭失败。"""
                resource = await super().open(config)
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as error:
                    cancellations.append(error)
                    cleanup_started.set()
                    await release_cleanup.wait()
                    await resource.aclose()
                    raise BaseExceptionGroup("PLUGIN_STARTUP_CLEANUP_FAILED", [error, cleanup_error]) from None
                return resource

        monkeypatch.setattr(Runtime, "aclose", record_close)
        provider = LateFactory()
        manager = PluginManager((provider,), startup_seconds=0.001)
        try:
            await manager.start((configuration(),))
            await asyncio.wait_for(cleanup_started.wait(), timeout=1)
            assert manager.status()[0]["cleanup_pending"] is True
            assert (len(provider.resources), provider.resources[0].closed) == (1, False)
            release_cleanup.set()
            with pytest.raises(BaseExceptionGroup) as caught:
                await manager.aclose()
            assert caught.value.exceptions == (cancellations[0], cleanup_error)
            assert provider.resources[0].closed and closed == provider.resources
            await manager.aclose()
            assert not manager.has_deferred_cleanup and closed == provider.resources
        finally:
            release_cleanup.set()
            await asyncio.gather(manager.aclose(), return_exceptions=True)

    asyncio.run(scenario())
