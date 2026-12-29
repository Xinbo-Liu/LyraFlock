"""管理受理即关闭准入，慢授权和并发排队不能抢过有效停用或刷新屏障。"""

import asyncio
import json
import logging
from pathlib import Path
from typing import Literal

import pytest

from agent_contracts.plugins.models import PluginCallContext, PluginConfiguration, PluginResult
from app.application.conversation.knowledge_log_inventory import validate_application_retained_logs_v1
from app.application.plugins.manager import PluginManager, PluginUnavailable
from app.observability.logger import DIAGNOSTIC_LOGGER_NAME, JsonRedactingFormatter
from tests.plugin_test_support import Provider, Runtime, authorized, call_context, configuration


@pytest.mark.parametrize("action", ["disable", "refresh"])
def test_accepted_management_blocks_invocation_without_event_loop_yield(action: Literal["disable", "refresh"]) -> None:
    """submit 返回与紧随其后的 invoke 之间不让出事件循环，也必须立即拒绝新调用。"""
    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        original = manager.snapshot()[0]
        operation = manager.submit(action, configuration())
        assert manager.snapshot() == ()
        with pytest.raises(PluginUnavailable, match="plugin_not_ready"):
            await manager.invoke(original, "{}", call_context(), authorize=authorized)
        assert all(not resource.called.is_set() for resource in provider.resources)
        assert (await manager.wait(operation.operation_id)).state == "completed"
        await manager.aclose()
    asyncio.run(scenario())


def test_blocked_authorization_neither_delays_disable_nor_admits_queued_invocation() -> None:
    """已有查询及随后排队查询都未取得调用租约；停用无需等待用户授权查询返回。"""
    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        original = manager.snapshot()[0]
        release, entered = asyncio.Event(), asyncio.Event()
        authorizations = 0

        async def blocked_authorize() -> bool:
            """由测试显式放行权限读取，模拟授权查询停滞。"""
            nonlocal authorizations
            authorizations += 1
            entered.set()
            await release.wait()
            return True

        first = asyncio.create_task(manager.invoke(original, "{}", call_context(), authorize=blocked_authorize))
        second = None
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            second = asyncio.create_task(manager.invoke(original, "{}", call_context(), authorize=blocked_authorize))
            await asyncio.sleep(0)
            operation = manager.submit("disable", configuration())
            with pytest.raises(PluginUnavailable, match="plugin_not_ready"):
                await manager.invoke(original, "{}", call_context(), authorize=blocked_authorize)
            assert (await asyncio.wait_for(manager.wait(operation.operation_id), timeout=1)).state == "completed"
            assert not first.done() and not second.done() and authorizations == 2
            # 完整 disable/enable 周期后旧查询仍不能借到新资源，必须重新发起本次授权。
            enabled = manager.submit("enable", configuration())
            await manager.wait(enabled.operation_id)
            release.set()
            with pytest.raises(PluginUnavailable, match="plugin_not_ready"):
                await first
            with pytest.raises(PluginUnavailable, match="plugin_not_ready"):
                await second
            assert all(not resource.called.is_set() for resource in provider.resources)
        finally:
            release.set()
            await asyncio.gather(*(task for task in (first, second) if task is not None), return_exceptions=True)
            await manager.aclose()
    asyncio.run(scenario())


def test_queued_management_barriers_preserve_latest_permissions_and_hide_intermediate_ready() -> None:
    """每个操作只释放自身屏障，较早转换完成不重写最新权限或暴露中间资源。"""
    async def scenario() -> None:
        final_opened, release = asyncio.Event(), asyncio.Event()

        class QueuedProvider(Provider):
            """暂停最后一次打开，让前一个管理操作先结束以观察排队屏障。"""

            async def open(self, candidate: PluginConfiguration) -> Runtime:
                if candidate.configuration_json == '{"revision":3}':
                    final_opened.set()
                    await release.wait()
                return await super().open(candidate)

        provider = QueuedProvider()
        projected: list[str] = []
        manager = PluginManager((provider,), configuration_changed=lambda candidate:
                                projected.append(candidate.configuration_json))
        await manager.start((configuration(),))
        observations: list[tuple[bool, int]] = []

        def observe() -> None:
            """在操作完成的同步观察点核对真实可见目录。"""
            state = manager.status()[0]
            if state["state"] == "ready":
                observations.append((bool(state["management_pending"]), len(manager.snapshot())))

        manager.set_state_observer(observe)
        first = manager.submit("refresh", configuration(configuration_json='{"revision":2}'))
        second = manager.submit("refresh", configuration(configuration_json='{"revision":3}'))
        try:
            # 受理立即关门，权限投影由后台管理任务持锁按顺序发布。
            assert projected == ['{}']
            await manager.wait(first.operation_id)
            await asyncio.wait_for(final_opened.wait(), timeout=1)
            assert projected == ['{}', '{"revision":2}', '{"revision":3}']
            assert manager.snapshot() == () and manager.status()[0]["management_pending"] is True
            assert all(count == 0 for pending, count in observations if pending)
            release.set()
            assert (await manager.wait(second.operation_id)).state == "completed"
            assert projected == ['{}', '{"revision":2}', '{"revision":3}']
            assert manager.status()[0]["management_pending"] is False and len(manager.snapshot()) == 1
        finally:
            release.set()
            await manager.aclose()
    asyncio.run(scenario())


def test_invalid_candidate_and_receipt_failure_leave_admission_and_permissions_unchanged() -> None:
    """纯校验或耐久受理失败均不能关门、关闭资源或投影未受理的权限。"""
    async def scenario() -> None:
        provider, projected = Provider(), []
        reject_receipt = [False]

        def sink(_operation: object) -> None:
            if reject_receipt[0]:
                raise OSError("合成回执持久化失败")

        manager = PluginManager((provider,), operation_sink=sink,
            configuration_changed=lambda candidate: projected.append(candidate.configuration_json))
        await manager.start((configuration(),))
        original = manager.snapshot()
        invalid = manager.submit("refresh", configuration(configuration_json='{"invalid":true}'))
        assert manager.snapshot() == original and projected == ['{}']
        assert (await manager.wait(invalid.operation_id)).phase == "validate"
        reject_receipt[0] = True
        with pytest.raises(OSError):
            manager.submit("disable", configuration())
        assert manager.snapshot() == original and projected == ['{}']
        assert not provider.resources[0].closed and manager.status()[0]["management_pending"] is False
        reject_receipt[0] = False
        await manager.aclose()
    asyncio.run(scenario())


def test_state_observer_failure_cannot_change_lifecycle_or_expose_exception(caplog: pytest.LogCaptureFixture) -> None:
    """诊断发布失败保留安全位置，不能回滚准入屏障或把异常正文写入日志。"""
    caplog.set_level(logging.INFO, logger=PluginManager.__module__)
    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))

        def failing_observer() -> None:
            raise RuntimeError("synthetic-sensitive-observer-text")

        manager.set_state_observer(failing_observer)
        operation = manager.submit("refresh", configuration())
        assert manager.snapshot() == ()
        assert (await manager.wait(operation.operation_id)).state == "completed"
        assert len(manager.snapshot()) == 1 and provider.resources[0].closed
        await manager.aclose()
    asyncio.run(scenario())
    assert "synthetic-sensitive-observer-text" not in caplog.text
    lines = [JsonRedactingFormatter().format(record) for record in caplog.records
             if record.name in {PluginManager.__module__, DIAGNOSTIC_LOGGER_NAME}]
    assert lines
    for line in lines:
        record = json.loads(line)
        assert record["event_name"] == "internal.failure" and record["status"] == "failed"
        assert record["operation_id"] == "plugin.state.publish" and record["context"] == {"failure_stage": "unhandled"}
        assert "synthetic-sensitive-observer-text" not in line
        assert record["exception"]["message"] == "exception_details_withheld"
        assert json.loads(record["exception"]["traceback"])["causes"][-1]["function"] == "failing_observer"
    assert validate_application_retained_logs_v1(
        service_code="backend", stdout="\n".join(lines) + "\n", stderr="").record_count == len(lines)


@pytest.mark.parametrize("failure_stage", ["compose", "compose_known", "compose_io", "receipt", "unchanged"])
def test_saved_policy_blocks_old_calls_even_when_application_fails(
    failure_stage: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """保存后的装配或回执失败保持关闸；完全相同的有效资源可显式恢复准入。"""
    from datetime import UTC, datetime

    from app.application.plugins.configuration_policy import PluginConfigurationInvalid
    from app.composition.plugins import ApplicationPluginRuntime
    from app.infrastructure.plugins.configuration import PluginConfigurationError
    from app.schemas.plugin_configuration import PluginActivationConfiguration, PluginConfigurationRevision

    async def scenario() -> None:
        failing = False

        def sink(_operation: object) -> None:
            if failing and failure_stage == "receipt":
                raise OSError("synthetic receipt failure")

        provider = Provider()
        manager = PluginManager((provider,), operation_sink=sink)
        await manager.start((configuration(),))
        original = manager.snapshot()[0]
        application = object.__new__(ApplicationPluginRuntime)
        application.manager = manager

        def compose(_revision: PluginConfigurationRevision) -> PluginConfiguration:
            if failure_stage == "compose":
                raise ValueError("synthetic deployment reread failure")
            if failure_stage == "compose_known":
                raise PluginConfigurationError("plugin_configuration_unknown")
            if failure_stage == "compose_io":
                raise OSError("synthetic deployment read failure")
            return configuration(enabled=failure_stage == "unchanged")

        monkeypatch.setattr(application, "runtime_configuration", compose)
        revision = PluginConfigurationRevision(plugin_id="sample", revision=2,
            configuration=PluginActivationConfiguration(enabled=failure_stage == "unchanged"),
            created_at=datetime.now(UTC), modified_by="fixture")
        failing = True
        try:
            if failure_stage == "unchanged":
                application._apply_policy(revision, None)
                assert manager.snapshot() == (original,)
                assert manager.status()[0]["management_pending"] is False
                assert len(provider.resources) == 1
            else:
                expected_error = ValueError if failure_stage == "compose" else PluginConfigurationInvalid
                with pytest.raises(expected_error):
                    application._apply_policy(revision, None)
                assert manager.snapshot() == () and manager.status()[0]["management_pending"] is True
                with pytest.raises(PluginUnavailable, match="plugin_not_ready"):
                    await manager.invoke(original, "{}", call_context(), authorize=authorized)
                assert not provider.resources[0].called.is_set()
        finally:
            failing = False
            await manager.aclose()
    asyncio.run(scenario())


def test_saved_policy_receipt_io_failure_can_reapply_without_another_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无资源变更不报告提交；回执目录不可写保留已保存修订，恢复后只重新应用。"""
    from agent_runtime.state import RuntimeLimits
    from app.application.auth.catalog import AuthorizationCatalogState
    from app.composition.plugins import ApplicationPluginRuntime
    from app.schemas.plugin_configuration import PluginActivationConfiguration
    from app.schemas.time_calibration import TIME_CALIBRATION_PLUGIN_ID, TimeCalibrationConfiguration
    from tests.plugin_test_support import MemoryPluginPolicies, configuration_store

    async def scenario() -> None:
        deployment = configuration_store(tmp_path)
        provider = Provider()
        monkeypatch.setattr("app.composition.plugins.registered_plugin_providers", lambda *_a, **_kw: (provider,))
        authorization = AuthorizationCatalogState(base_plugin_specs={
            "sample": (Runtime(configuration()).contributions[0].spec,),
        })
        application = ApplicationPluginRuntime(str(deployment.path), tmp_path,
            authorization,
            storage_generation="generation_receipt", runtime_limits=RuntimeLimits())
        application.control_root.mkdir(mode=0o700, parents=True)
        memory = MemoryPluginPolicies({"sample": PluginActivationConfiguration(enabled=True),
            TIME_CALIBRATION_PLUGIN_ID: TimeCalibrationConfiguration()})
        application.bind_policy_store(memory)
        service, manager = application.configuration_service, application.manager
        assert application.operations is not None
        await manager.start((application.runtime_configuration(await service.current("sample")),))
        original = manager.snapshot()[0]
        before = set(application.operations.path.glob("*.json"))
        backup = tmp_path / "operation-backup"
        try:
            time_policy = await service.resolve_time()
            saved_time = await service.update(TIME_CALIBRATION_PLUGIN_ID, TimeCalibrationConfiguration(timezone="UTC"),
                expected_revision=1, modified_by="fixture")
            assert saved_time.revision == 2 and saved_time.application_status == "not_requested"
            assert time_policy.configuration.timezone == "Asia/Shanghai"
            assert (await service.resolve_time()).configuration.timezone == "UTC"
            unchanged = await service.update("sample", PluginActivationConfiguration(enabled=True),
                expected_revision=1, modified_by="fixture")
            assert unchanged.revision == 2 and unchanged.application_status == "not_requested"
            assert set(application.operations.path.glob("*.json")) == before and len(provider.resources) == 1
            application.control_root.rename(backup)
            saved = await service.update("sample", PluginActivationConfiguration(enabled=False),
                expected_revision=2, modified_by="fixture")
            assert saved.revision == 3 and saved.application_status == "unavailable"
            current = await service.current("sample")
            assert current.revision == 3 and current.application_status == "not_requested"
            assert not current.configuration.enabled and len(memory.history) == 5
            assert manager.snapshot() == () and manager.status()[0]["management_pending"] is True
            with pytest.raises(PluginUnavailable, match="plugin_not_ready"):
                await manager.invoke(original, "{}", call_context(), authorize=authorized)
            backup.rename(application.control_root)
            before = set(application.operations.path.glob("*.json"))
            applied = await service.apply_current("sample", expected_revision=3)
            assert applied.revision == 3 and applied.application_status == "submitted"
            added = set(application.operations.path.glob("*.json")) - before
            assert len(added) == 1
            assert (await manager.wait(added.pop().stem)).state == "completed"
            assert len(memory.history) == 5 and manager.status()[0]["state"] == "disabled"
        finally:
            if backup.exists():
                backup.rename(application.control_root)
            await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("revocation", ["policy", "authorization", "unchanged"])
def test_resource_waiting_call_rechecks_admission_before_send(revocation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """取得租约不等于可无限等待后派发；内部队列结束时核对保存屏障和当前授权。"""
    async def scenario() -> None:
        waiting, release, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
        allowed = True

        class WaitingRuntime(Runtime):
            async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
                waiting.set()
                await release.wait()
                assert context.require_admission is not None
                await context.require_admission()
                sent.set()
                return await super().invoke(tool_ref, arguments_json, context)

        class WaitingProvider(Provider):
            async def open(self, candidate: PluginConfiguration) -> Runtime:
                runtime = WaitingRuntime(candidate)
                self.resources.append(runtime)
                return runtime

        async def authorize() -> bool:
            return allowed

        manager = PluginManager((WaitingProvider(),))
        await manager.start((configuration(),))
        task = asyncio.create_task(manager.invoke(manager.snapshot()[0], "{}", call_context(), authorize=authorize))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=1)
            if revocation == "policy":
                manager.invalidate_admission("sample")
            elif revocation == "authorization":
                allowed = False
            else:
                from datetime import UTC, datetime

                from app.composition.plugins import ApplicationPluginRuntime
                from app.schemas.plugin_configuration import PluginActivationConfiguration, PluginConfigurationRevision

                application = object.__new__(ApplicationPluginRuntime)
                application.manager = manager
                monkeypatch.setattr(application, "runtime_configuration", lambda _revision: configuration())
                application._apply_policy(PluginConfigurationRevision(plugin_id="sample", revision=2,
                    configuration=PluginActivationConfiguration(enabled=True), created_at=datetime.now(UTC),
                    modified_by="fixture"), None)
            release.set()
            if revocation == "unchanged":
                assert (await task).status == "success" and sent.is_set()
            else:
                with pytest.raises(PluginUnavailable, match="plugin_not_ready|plugin_authorization_denied"):
                    await task
                assert not sent.is_set()
        finally:
            release.set()
            await manager.aclose()
    asyncio.run(scenario())
