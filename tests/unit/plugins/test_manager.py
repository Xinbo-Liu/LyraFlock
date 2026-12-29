"""插件生命周期、原轮合同和并发准入的行为测试；使用可控资源验证真实转换顺序。"""

import asyncio
import json
from collections.abc import Sequence
from dataclasses import asdict, replace
from typing import Any

import pytest

from agent_contracts.observability.execution_context import ExecutionCorrelation, bind_execution_correlation
from agent_contracts.plugins.models import (
    PluginCallContext,
    PluginConfiguration,
    PluginExecutionLimits,
    PluginFailure,
    PluginOperationPresentation,
    PluginResult,
    PluginToolContribution,
)
from agent_contracts.runtime.tool_catalog import ToolCatalogError, ToolOperation, ToolParameterValidation
from agent_contracts.tasks.models import ResultPayload
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.conversation.knowledge_log_inventory import validate_application_retained_logs_v1
from app.application.plugins.manager import PluginManager, PluginUnavailable
from app.application.plugins.snapshots import RoundPluginCatalog, decode_round_catalog
from app.application.tools.catalog import CompiledToolCatalog
from app.observability.logger import DIAGNOSTIC_LOGGER_NAME, JsonRedactingFormatter
from app.schemas.tasks import ToolResultPage
from tests.plugin_test_support import Provider, Runtime, authorized, call_context, configuration


def test_reserved_plugin_identity_cannot_select_another_registered_implementation() -> None:
    """受信专项身份不能通过配置切换成另一个合法 provider 并继承专项宿主桥接。"""
    provider = Provider()
    manager = PluginManager((provider,), reserved_plugin_ids={"sample": "specialized_v1"})
    with pytest.raises(PluginUnavailable, match="plugin_identity_reserved"):
        manager.validate(configuration())
    assert provider.resources == []


def test_plugin_contribution_requires_scoped_authorization_and_result_reference() -> None:
    """插件必须声明权限与有界结果引用；完整载荷遵循同一引用字符和长度边界。"""
    contribution = Runtime(configuration()).contributions[0]
    for operation in (ToolOperation("execute"), ToolOperation("execute", authorization="scoped",
                                                             authorization_ref="sample.query")):
        with pytest.raises(ValueError, match="plugin_tool_authorization_required"):
            replace(contribution, spec=replace(contribution.spec, operations=(operation,)))
    for contract_ref in ("", "sample.result/v1", "结果.v1", "a" * 129):
        with pytest.raises(ValueError, match="plugin_tool_contract_invalid"):
            replace(contribution, result_contract_ref=contract_ref)
        with pytest.raises(ValueError, match="result_contract_reference_invalid"):
            ResultPayload(result_ref="result_1", contract_ref=contract_ref, operation_id="execute", value={})
    for contract_ref in ("sample.result.v1", "a" * 128):
        assert replace(contribution, result_contract_ref=contract_ref).result_contract_ref == contract_ref
        assert ResultPayload(result_ref="result_1", contract_ref=contract_ref,
                             operation_id="execute", value={}).contract_ref == contract_ref


def test_host_must_register_operation_before_plugin_publication() -> None:
    """合法形状的插件声明仍需通过宿主授权目录；补齐真实映射后才能启用。"""
    async def scenario() -> None:
        state, provider = AuthorizationCatalogState(), Provider()
        manager = PluginManager((provider,), contribution_validator=lambda item:
            state.require_plugin_permissions(item.plugin_id, item.spec))
        await manager.start((configuration(),))
        assert manager.status()[0]["error_code"] == "plugin_authorization_contract_unregistered"
        assert manager.snapshot() == () and provider.resources[0].closed
        state.replace_plugin_permissions("sample", {"sample.query": ("ai.conversations.write",)})
        operation = manager.submit("enable", configuration())
        assert (await manager.wait(operation.operation_id)).state == "completed"
        assert len(manager.snapshot()) == 1
        await manager.aclose()
    asyncio.run(scenario())


def test_public_metadata_is_validated_before_publication_and_presentation_is_not_execution_identity() -> None:
    """公开文案和结果引用不得泄露环境或凭据；纯文案变动不改变原轮执行合同。"""
    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        original = manager.snapshot()[0]
        safe = replace(original, operation_presentations=(
            PluginOperationPresentation("execute", "查询", "查询已授权数据", ("查询示例",)),))
        assert safe == original and safe.document() == original.document()
        result = await manager.invoke(safe, "{}", call_context(), authorize=authorized)
        assert result.status == "success"
        assert result.value_json is not None
        page = ToolResultPage(result_ref="result_1", contract_ref=result.contract_ref,
            tool_ref=original.spec.tool_ref, data_path=[], start=0, end_exclusive=1, total=1,
            has_more=False, value_json=result.value_json)
        assert page.contract_ref == "sample.result.v1" and json.loads(page.value_json) == {"value": 1}
        snapshot = RoundPluginCatalog((safe.spec,), (safe,)).encode()
        assert "operation_presentations" not in snapshot and "查询示例" not in snapshot
        assert decode_round_catalog(snapshot).plugins[0] == original
        with pytest.raises(ValueError, match="presentations_mismatch"):
            replace(original, operation_presentations=(PluginOperationPresentation("missing", "查询", "说明"),))
        await manager.aclose()

        class UnsafeProvider(Provider):
            result_contract_ref: str | None = None

            async def open(self, config: PluginConfiguration) -> Runtime:
                runtime = await super().open(config)
                original = runtime.contributions[0]
                runtime.contributions = (replace(original, operation_presentations=(
                    PluginOperationPresentation("execute", "查询", "访问 http://10.0.0.1:8080"),))
                    if self.result_contract_ref is None else replace(original,
                        result_contract_ref=self.result_contract_ref),)
                return runtime

        for contract_ref in (None, "host.internal", "api:443", "Bearer:abcdefgh", "token:abcdefgh",
                             "EYJxxxxxxxxxx.xxxxxxxxxx.xxxxxxxxxx", "1.2.3.4"):
            unsafe = UnsafeProvider()
            unsafe.result_contract_ref = contract_ref
            isolated = PluginManager((unsafe,))
            await isolated.start((configuration(),))
            assert isolated.status()[0]["state"] == "failed"
            assert isolated.snapshot() == () and unsafe.resources[0].closed
            await isolated.aclose()
    asyncio.run(scenario())


def test_status_exposes_catalog_refresh_without_disabling_the_original_contract() -> None:
    """通知属于运维提示，不应隐式换目录或撤销原工具租约。"""
    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        contribution = manager.snapshot()[0]
        runtime = provider.resources[0]
        runtime.refresh_required = True
        runtime.catalog_notifications = "lost"
        status = manager.status("sample")[0]
        assert status["refresh_required"] is True and status["catalog_notifications"] == "lost"
        assert manager.snapshot() == (contribution,)
        result = await manager.invoke(contribution, "{}", call_context(), authorize=authorized)
        assert result.status == "success"
        await manager.aclose()
    asyncio.run(scenario())


def test_invalid_refresh_keeps_active_resource() -> None:
    async def scenario() -> None:
        provider, manager = Provider(), None
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        old = manager.snapshot()[0]
        operation = manager.submit("refresh", configuration(configuration_json='{"invalid":true}'))
        assert (await manager.wait(operation.operation_id)).phase == "validate"
        assert manager.snapshot() == (old,)
        assert not provider.resources[0].closed
        assert len(provider.resources) == 1
        await manager.aclose()
    asyncio.run(scenario())


def test_queued_refreshes_publish_each_configuration_inside_plugin_lock() -> None:
    """排队的后续配置不能覆盖正在启动的插件授权目录。"""
    async def scenario() -> None:
        started, release = asyncio.Event(), asyncio.Event()
        published: list[str] = []

        class PausedProvider(Provider):
            async def open(self, config: PluginConfiguration) -> Runtime:
                if config.configuration_json == '{"version":1}':
                    started.set()
                    await release.wait()
                return await super().open(config)

        def publish(config: PluginConfiguration) -> None:
            published.append(config.configuration_json)

        def validate(item: PluginToolContribution) -> None:
            if item.binding_identity != published[-1]:
                raise ValueError("wrong_configuration")

        provider = PausedProvider()
        manager = PluginManager((provider,), configuration_changed=publish, contribution_validator=validate)
        await manager.start((configuration(),))
        first = manager.submit("refresh", configuration(configuration_json='{"version":1}'))
        await started.wait()
        second = manager.submit("refresh", configuration(configuration_json='{"version":2}'))
        assert published == ["{}", '{"version":1}']
        release.set()
        assert (await manager.wait(first.operation_id)).state == "completed"
        assert (await manager.wait(second.operation_id)).state == "completed"
        assert published == ["{}", '{"version":1}', '{"version":2}']
        await manager.aclose()
    asyncio.run(scenario())


def test_invalid_host_permission_update_keeps_active_resource() -> None:
    """宿主权限配置验证失败时保留活动目录与资源，不进行排空。"""
    async def scenario() -> None:
        provider = Provider()

        def publish(config: PluginConfiguration) -> None:
            if config.configuration_json == '{"conflict":true}':
                raise ValueError("permission_conflict")

        manager = PluginManager((provider,), configuration_changed=publish)
        await manager.start((configuration(),))
        original = manager.snapshot()
        operation = manager.submit("refresh", configuration(configuration_json='{"conflict":true}'))
        receipt = await manager.wait(operation.operation_id)
        assert (receipt.state, receipt.phase) == ("failed", "validate")
        assert manager.snapshot() == original and not provider.resources[0].closed
        await manager.aclose()
    asyncio.run(scenario())


def test_failed_start_after_close_does_not_restore_old_resource() -> None:
    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        provider.fail_start = True
        operation = manager.submit("refresh", configuration())
        assert (await manager.wait(operation.operation_id)).state == "failed"
        assert provider.resources[0].closed
        assert manager.snapshot() == ()
        assert manager.status()[0]["state"] == "failed"
        await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize(
    "stage", ("start", "cleanup", "shutdown", "late_start", "validate_enabled", "validate_disabled"),
)
def test_downgraded_plugin_failures_keep_safe_correlated_locations(
    stage: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """校验、启动及清理消费的独立失败各留一次安全位置，原操作关联与公开回执保持一致。"""
    close_attempts: list[Runtime] = []
    release_late_start = asyncio.Event()
    correlation = ExecutionCorrelation("trace_plugin_failure", "task_plugin", 1, "step_plugin")

    class FailingRuntime(Runtime):
        async def aclose(self) -> None:
            close_attempts.append(self)
            if len(close_attempts) == 1:
                raise OSError("synthetic-sensitive-close-text")
            await super().aclose()

    class FailingProvider(Provider):
        def validate(self, config: PluginConfiguration) -> None:
            if stage.startswith("validate_"):
                raise ValueError("synthetic-sensitive-validation-text")
            super().validate(config)

        async def open(self, config: PluginConfiguration) -> Runtime:
            if stage == "late_start":
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await release_late_start.wait()
            if stage in {"start", "late_start"}:
                raise OSError("synthetic-sensitive-start-text")
            runtime = FailingRuntime(config)
            self.resources.append(runtime)
            return runtime

    def validate_contribution(_contribution: PluginToolContribution) -> None:
        if stage == "cleanup":
            raise ValueError("synthetic-sensitive-catalog-text")

    async def scenario() -> None:
        manager = PluginManager((FailingProvider(),), contribution_validator=validate_contribution,
                                startup_seconds=0.001 if stage == "late_start" else 30)
        with bind_execution_correlation(correlation):
            if stage == "validate_disabled":
                await manager.start((configuration(enabled=False),))
                receipt = None
                assert manager.status()[0]["state"] == "failed"
            else:
                operation = manager.submit("enable", configuration(), operation_id="pluginop_diagnostic")
                receipt = await manager.wait(operation.operation_id)
            release_late_start.set()
            if stage == "shutdown":
                assert receipt is not None and receipt.state == "completed"
                with pytest.raises(PluginUnavailable, match="plugin_shutdown_incomplete"):
                    await manager.aclose()
            elif receipt is not None:
                assert receipt.state == "failed"
            assert "synthetic-sensitive" not in json.dumps(
                (None if receipt is None else asdict(receipt), manager.status()),
            )
            await manager.aclose()
            await manager.aclose()

    asyncio.run(scenario())
    expected = {
        "start": (("plugin.start.pluginop_diagnostic", "open"),),
        "cleanup": (("plugin.catalog.pluginop_diagnostic", "validate_contribution"),
                    ("plugin.cleanup.pluginop_diagnostic", "aclose")),
        "shutdown": (("plugin.shutdown.sample", "aclose"),),
        "late_start": (("plugin.start_cleanup.sample", "open"),),
        "validate_enabled": (("plugin.validate.pluginop_diagnostic", "validate"),),
        "validate_disabled": (("plugin.validate.sample", "validate"),),
    }[stage]
    lines = [JsonRedactingFormatter().format(record) for record in caplog.records
             if record.name == DIAGNOSTIC_LOGGER_NAME]
    assert len(lines) == len(expected)
    assert "synthetic-sensitive" not in caplog.text
    for line, (operation_id, function) in zip(lines, expected, strict=True):
        record = json.loads(line)
        assert record["event_name"] == "internal.failure" and record["status"] == "failed"
        assert record["operation_id"] == operation_id and record["trace_id"] == correlation.trace_id
        assert record["context"] == {"failure_stage": "unhandled"}
        assert record["exception"]["message"] == "exception_details_withheld"
        assert json.loads(record["exception"]["traceback"])["causes"][0]["function"] == function
        assert "synthetic-sensitive" not in line
    assert validate_application_retained_logs_v1(
        service_code="backend", stdout="\n".join(lines) + "\n", stderr="").record_count == len(lines)


@pytest.mark.parametrize("outcome", (
    "timeout_failure", "cancel_done", "normal_failure", "normal_success", "synchronous_success",
    "late_success", "late_cancel", "late_mixed", "late_derived_mixed", "late_control_group",
))
def test_only_unobserved_call_failures_keep_the_original_correlation(
    outcome: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """退出等待后才接管未交付失败；原调用结论、准确租约及安全日志各保留自己的边界。"""
    source = OSError("synthetic-sensitive-call-text")
    timed_out = outcome == "timeout_failure" or outcome.startswith("late_")

    class DerivedGroup(BaseExceptionGroup[BaseException]):
        """普通子组保留派生类型，不因仅含普通叶就变成 Exception 子类。"""

        def derive(self, excs: Sequence[BaseException], /) -> Any:
            """遵循分组协议保留当前类型与被选中的原叶子。"""
            return DerivedGroup(self.message, excs)

    async def scenario() -> PluginCallContext:
        release, finished = asyncio.Event(), asyncio.Event()
        caller: asyncio.Task[PluginResult] | None = None

        async def invoke(runtime: Runtime, tool_ref: str, arguments_json: str,
                         context: PluginCallContext) -> PluginResult:
            runtime.called.set()
            try:
                if outcome == "cancel_done":
                    assert caller is not None
                    # 同一执行片内结束子任务，确保观察者恢复时原任务已经完成。
                    caller.cancel()
                elif outcome == "synchronous_success":
                    clock_offset[0] += context.deadline_monotonic - loop.time() + 1
                elif timed_out:
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        await release.wait()
                if outcome.endswith("success"):
                    return PluginResult("success", "读取完成", "sample.result.v1", '{"value":1}')
                if outcome == "late_cancel":
                    raise asyncio.CancelledError("synthetic-sensitive-control-text")
                if outcome in {"late_mixed", "late_derived_mixed", "late_control_group"}:
                    failures: list[BaseException] = [asyncio.CancelledError("synthetic-sensitive-control-text")]
                    if outcome != "late_control_group":
                        failures.append(source)
                    group_type = DerivedGroup if outcome == "late_derived_mixed" else BaseExceptionGroup
                    raise group_type("synthetic-sensitive-group-text", failures)
                raise source
            finally:
                finished.set()

        monkeypatch.setattr(Runtime, "invoke", invoke)
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        context = call_context()
        loop = asyncio.get_running_loop()
        original_clock, clock_offset = loop.time, [0.0]
        monkeypatch.setattr(loop, "time", lambda: original_clock() + clock_offset[0])
        with bind_execution_correlation(ExecutionCorrelation("trace_other", "task_other", 1, "step_other")):
            caller = asyncio.create_task(manager.invoke(manager.snapshot()[0], "{}", context, authorize=authorized))
        entered = asyncio.create_task(provider.resources[0].called.wait())
        try:
            started, _ = await asyncio.wait((entered, caller), return_when=asyncio.FIRST_COMPLETED)
            assert entered in started
            if timed_out:
                # 真实调用已在途才越过截止，不把 Schema 首次编译耗时当作调用超时。
                clock_offset[0] += context.deadline_monotonic - loop.time() + 1
                with pytest.raises(PluginUnavailable, match="plugin_call_outcome_unknown"):
                    await caller
                assert manager.status()[0]["inflight"] == 1 and not finished.is_set()
            elif outcome == "synchronous_success":
                with pytest.raises(PluginUnavailable, match="plugin_call_outcome_unknown"):
                    await caller
                assert finished.is_set()
            elif outcome == "cancel_done":
                with pytest.raises(asyncio.CancelledError):
                    await caller
                assert finished.is_set()
            elif outcome == "normal_failure":
                with pytest.raises(OSError) as observed:
                    await caller
                assert observed.value is source
            else:
                assert (await caller).status == "success"
            release.set()
            await finished.wait()
            await asyncio.sleep(0)
            assert manager.status()[0]["inflight"] == 0
        finally:
            monkeypatch.setattr(loop, "time", original_clock)
            release.set()
            entered.cancel()
            await asyncio.gather(caller, entered, return_exceptions=True)
            await manager.aclose()
            assert provider.resources[0].closed
        return context

    context = asyncio.run(scenario())
    lines = [JsonRedactingFormatter().format(record) for record in caplog.records
             if record.name == DIAGNOSTIC_LOGGER_NAME]
    assert len(lines) == int(outcome in {"timeout_failure", "cancel_done", "late_mixed", "late_derived_mixed"})
    assert "synthetic-sensitive" not in caplog.text
    if lines:
        record = json.loads(lines[0])
        assert record["operation_id"] == f"plugin.invoke.{context.call_id}"
        assert record["trace_id"] == context.trace_id and record["context"] == {"failure_stage": "unhandled"}
        assert record["exception"]["message"] == "exception_details_withheld"
        location = json.loads(record["exception"]["traceback"])
        assert location["causes"][0]["function"] == "invoke"
        assert "CancelledError" not in record["exception"]["traceback"]
        assert "synthetic-sensitive" not in lines[0]
        assert validate_application_retained_logs_v1(
            service_code="backend", stdout=lines[0] + "\n", stderr="").record_count == 1


def test_disable_blocks_new_calls_while_existing_call_drains() -> None:
    async def scenario() -> None:
        gate = asyncio.Event()
        provider = Provider(gate=gate)
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        contract = manager.snapshot()[0]
        running = asyncio.create_task(manager.invoke(contract, "{}", call_context(), authorize=authorized))
        await provider.resources[0].called.wait()
        operation = manager.submit("disable", configuration())
        for _ in range(20):
            if manager.status()[0]["state"] == "draining":
                break
            await asyncio.sleep(0)
        with pytest.raises(PluginUnavailable, match="plugin_not_ready"):
            await manager.invoke(contract, "{}", call_context(), authorize=authorized)
        assert not any(resource.closed for resource in provider.resources)
        gate.set()
        assert (await running).status == "success"
        assert (await manager.wait(operation.operation_id)).state == "completed"
        assert provider.resources[0].closed
        await manager.aclose()
    asyncio.run(scenario())


def test_refresh_changes_only_future_contract_and_operation_is_idempotent() -> None:
    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        old = manager.snapshot()[0]
        desired = configuration(configuration_json='{"semantic_version":2}')
        for identity in ("", "请求", "request\n", "x" * 129):
            with pytest.raises(ValueError, match="plugin_operation_identity_invalid"):
                manager.submit("refresh", desired, operation_id=identity)
        assert not manager.status()[0]["management_pending"] and len(provider.resources) == 1
        first = manager.submit("refresh", desired, operation_id="request_1")
        assert manager.submit("refresh", desired, operation_id="request_1") == first
        assert manager.submit("refresh", replace(desired, enabled=False), operation_id="request_1") == first
        assert (await manager.wait(first.operation_id)).state == "completed"
        assert manager.submit("refresh", desired, operation_id="request_1").state == "completed"
        assert len(provider.resources) == 2
        with pytest.raises(PluginUnavailable, match="plugin_contract_changed"):
            await manager.invoke(old, "{}", call_context(), authorize=authorized)
        with pytest.raises(PluginUnavailable, match="plugin_arguments_invalid"):
            await manager.invoke(manager.snapshot()[0], '{"unexpected":true}', call_context(), authorize=authorized)
        assert not provider.resources[1].called.is_set()
        result = await manager.invoke(manager.snapshot()[0], "{}", call_context(), authorize=authorized)
        assert result.status == "success"
        with pytest.raises(PluginUnavailable, match="plugin_operation_conflict"):
            manager.submit("disable", desired, operation_id="request_1")
        with pytest.raises(PluginUnavailable, match="plugin_operation_conflict"):
            manager.submit("enable", desired, operation_id="request_1")
        for candidate in (replace(desired, configuration_json='{"semantic_version":3}'),
                          replace(desired, plugin_id="other")):
            with pytest.raises(PluginUnavailable, match="plugin_operation_conflict"):
                manager.submit("refresh", candidate, operation_id="request_1")
        assert len(provider.resources) == 2 and len(manager.status()) == 1
        await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("path,value", [
    ((), None),
    (("schema_version",), True),
    (("schema_version",), 1.0),
    (("tools", 0, "contract_version"), True),
    (("plugins", 0, "spec", "contract_version"), True),
    (("tools", 0, "operations", 0, "delegatable"), "true"),
    (("plugins", 0, "spec", "operations", 0, "delegatable"), "true"),
    (("tools", 0, "contract_version"), ...),
    (("tools", 0, "parameter_validation"), ...),
    (("tools", 0, "parameter_validation", "timeout_ms"), ...),
    (("tools", 0, "parameter_validation", "timeout_ms"), True),
    (("tools", 0, "selector"), "missing"),
    (("plugins", 0, "spec", "parameter_validation", "mode"), "unknown"),
    (("plugins", 0, "execution_limits"), ...),
    (("tools", 0, "operations", 0, "delegatable"), ...),
    (("tools", 0, "operations", 0, "required_scopes"), ...),
    (("tools", 0, "operations", 0, "unexpected_policy"), True),
    (("tools", 0, "operations", 0, "effect"), []),
    (("plugins", 0, "spec", "operations", 0, "delegatable"), ...),
    (("plugins", 0, "unexpected_binding"), True),
])
def test_round_catalog_preserves_contracts_and_rejects_type_coercion(
    path: tuple[str | int, ...], value: object,
) -> None:
    """字段必须显式完整，工具自身的拒绝不能依赖另一份插件规格碰巧不匹配。"""
    runtime = Runtime(configuration())
    plugins = () if path and path[0] == "tools" else runtime.contributions
    catalog = RoundPluginCatalog(tuple(item.spec for item in runtime.contributions), plugins)
    document = catalog.encode()
    if path:
        changed = json.loads(document)
        target = changed
        for key in path[:-1]:
            target = target[key]
        if value is ...:
            del target[path[-1]]
        else:
            target[path[-1]] = value
        with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
            decode_round_catalog(json.dumps(changed))
        return
    decoded = decode_round_catalog(document)
    assert decoded == catalog
    for copies in (0, 2):
        changed = json.loads(document)
        changed["tools"] *= copies
        with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
            decode_round_catalog(json.dumps(changed))


def test_round_catalog_requires_current_format_without_compiling_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """原轮读取仅恢复当前完整合同，不执行 Schema；旧格式直接拒绝。"""
    contribution = Runtime(configuration()).contributions[0]
    contribution = replace(contribution, spec=replace(contribution.spec,
        parameters_json='{"type":"object","properties":{"value":{"type":"string","pattern":"^(a+)+$"}}}'),
        result_schema_json='{"type":"object","properties":{"structuredContent":{"pattern":"^(a+)+$"}}}')
    catalog = RoundPluginCatalog((contribution.spec,), (contribution,))
    document = json.loads(catalog.encode())
    monkeypatch.setattr("app.application.tools.catalog._parameter_validator",
                        lambda _document: pytest.fail("历史读取不能编译参数 Schema"))
    assert decode_round_catalog(json.dumps(document)) == catalog
    for version in (1, 2, 3):
        document["schema_version"] = version
        with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
            decode_round_catalog(json.dumps(document))


def test_round_catalog_preserves_execution_limits_without_defaulting_missing_values() -> None:
    """原调用资源预算完整往返，未知、缺失和布尔值不能改变旧轮执行额度。"""
    contribution = replace(Runtime(configuration()).contributions[0],
        execution_limits=PluginExecutionLimits(call_timeout_seconds=7.5, max_concurrent_calls=2, max_queued_calls=3))
    catalog = RoundPluginCatalog((contribution.spec,), (contribution,))
    assert decode_round_catalog(catalog.encode()) == catalog
    for change in ({"max_queued_calls": True}, {"max_concurrent_calls": 17}, {"call_timeout_seconds": None},
                   {"unexpected": 1}):
        document = json.loads(catalog.encode())
        document["plugins"][0]["execution_limits"].update(change)
        with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
            decode_round_catalog(json.dumps(document))
    document = json.loads(catalog.encode())
    del document["plugins"][0]["execution_limits"]["call_timeout_seconds"]
    with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
        decode_round_catalog(json.dumps(document))


def test_manager_compiles_isolated_contract_before_publishing(monkeypatch: pytest.MonkeyPatch) -> None:
    """编译未完成时不发布工具；编译失败后关闭已打开资源，不依赖宿主隔离能力。"""
    class IsolatedProvider(Provider):
        async def open(self, configuration: PluginConfiguration) -> Runtime:
            runtime = await super().open(configuration)
            item = runtime.contributions[0]
            runtime.contributions = (replace(item, spec=replace(item.spec,
                parameter_validation=ToolParameterValidation(mode="isolated"))),)
            return runtime
    async def run() -> None:
        started, release = asyncio.Event(), asyncio.Event()
        async def prepare(catalog: CompiledToolCatalog) -> None:
            assert len(catalog.specs) == 1 and catalog.specs[0].parameter_validation.mode == "isolated"
            started.set()
            await release.wait()
            raise ToolCatalogError(catalog.specs[0].tool_ref, "schema_invalid", "受控编译失败")
        monkeypatch.setattr(CompiledToolCatalog, "prepare", prepare)
        provider = IsolatedProvider()
        manager = PluginManager((provider,))
        starting = asyncio.create_task(manager.start((configuration(),)))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            assert not starting.done() and manager.snapshot() == ()
            assert [resource.closed for resource in provider.resources] == [False]
            release.set()
            await starting
            assert manager.snapshot() == () and provider.resources[0].closed
            assert manager.status()[0]["state"] == "failed"
            assert manager.status()[0]["error_code"] == "plugin_catalog_failed"
        finally:
            release.set()
            await asyncio.gather(starting, return_exceptions=True)
            await manager.aclose()
    asyncio.run(run())


def test_revoked_authorization_never_reaches_plugin() -> None:
    async def denied() -> bool:
        return False

    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        with pytest.raises(PluginUnavailable, match="plugin_authorization_denied"):
            await manager.invoke(manager.snapshot()[0], "{}", call_context(), authorize=denied)
        assert not provider.resources[0].called.is_set()
        await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("drain_timeout", (False, True))
def test_drain_releases_lease_without_waiting_for_conversation_task(drain_timeout: bool) -> None:
    """外呼完成或被排空取消后释放租约，调用者会话仍可继续。"""
    async def scenario() -> None:
        gate, conversation_end, call_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        provider = Provider(gate=gate)
        manager = PluginManager((provider,), drain_seconds=0.01 if drain_timeout else 0.1, cleanup_seconds=0.1)
        await manager.start((configuration(),))

        async def conversation() -> None:
            try:
                if drain_timeout:
                    with pytest.raises(PluginUnavailable, match="plugin_call_outcome_unknown"):
                        await manager.invoke(manager.snapshot()[0], "{}", call_context(), authorize=authorized)
                else:
                    await manager.invoke(manager.snapshot()[0], "{}", call_context(), authorize=authorized)
            finally:
                call_finished.set()
            await conversation_end.wait()

        running = asyncio.create_task(conversation())
        await provider.resources[0].called.wait()
        operation = manager.submit("disable", configuration())
        if not drain_timeout:
            gate.set()
        await call_finished.wait()
        assert (await manager.wait(operation.operation_id)).state == "completed"
        assert not running.done()
        assert manager.status()[0]["inflight"] == 0 and provider.resources[0].closed
        conversation_end.set()
        await running
        await manager.aclose()
    asyncio.run(scenario())


def test_pending_close_keeps_single_resource_and_single_close_task() -> None:
    """关闭超时后重复管理只观察原关闭任务，不再启动第二个资源或第二次关闭。"""
    async def scenario() -> None:
        release = asyncio.Event()
        close_count = 0

        class ClosingRuntime(Runtime):
            async def aclose(self) -> None:
                nonlocal close_count
                close_count += 1
                await release.wait()
                self.closed = True

        class ClosingProvider(Provider):
            async def open(self, config: PluginConfiguration) -> Runtime:
                resource = ClosingRuntime(config)
                self.resources.append(resource)
                return resource

        provider = ClosingProvider()
        manager = PluginManager((provider,), cleanup_seconds=0.01)
        await manager.start((configuration(),))
        for _ in range(2):
            operation = manager.submit("refresh", configuration())
            assert (await manager.wait(operation.operation_id)).state == "failed"
        assert close_count == 1 and len(provider.resources) == 1
        assert manager.status()[0]["cleanup_pending"] is True
        release.set()
        operation = manager.submit("disable", configuration())
        assert (await manager.wait(operation.operation_id)).state == "completed"
        assert close_count == 1
        await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("enabled", (True, False))
@pytest.mark.parametrize("classified", (True, False))
def test_initial_invalid_configuration_is_failed_not_disabled(enabled: bool, classified: bool) -> None:
    """初始纯校验保留受控原因；普通异常使用阶段码，失败不会展示为正常关闭。"""
    class InvalidProvider(Provider):
        def validate(self, config: PluginConfiguration) -> None:
            if classified:
                raise PluginFailure("fixture_configuration_invalid")
            super().validate(config)

    async def scenario() -> None:
        provider = InvalidProvider()
        manager = PluginManager((provider,))
        await manager.start((configuration(enabled=enabled, configuration_json='{"invalid":true}'),))
        assert manager.status()[0]["state"] == "failed"
        expected = ("fixture_configuration_invalid" if classified else
                    "plugin_validate_failed" if enabled else "plugin_configuration_invalid")
        assert manager.status()[0]["error_code"] == expected
        assert not provider.resources
        await manager.aclose()
    asyncio.run(scenario())
