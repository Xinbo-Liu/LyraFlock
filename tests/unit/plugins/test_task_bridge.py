"""原轮工具合同恢复与插件结果采用；控制定义和当前授权不能被隐式扩张。"""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Never

import pytest
from pydantic import JsonValue

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import PluginCallContext, PluginConfiguration, PluginResult
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind, record_external_dispatch
from agent_contracts.runtime.tool_catalog import ToolOperation, ToolParameterValidation, ToolSpec
from agent_contracts.tasks import models as task_models
from agent_contracts.tasks.models import TaskFinish
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.auth.task_identity_models import TaskExecutionIdentity
from app.application.plugins.configuration import PluginConfigurationService
from app.application.plugins.directory import PluginDirectoryService
from app.application.plugins.manager import PluginManager, PluginUnavailable
from app.application.plugins.snapshots import RoundPluginCatalog, decode_round_catalog
from app.application.plugins.task_bridge import PluginTaskTool
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_identity_reference, task_owner
from app.application.tasks.calculator import CalculatorTool
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskAuthorizationUnavailable,
    TaskDependencyUnavailable,
)
from app.application.tasks.models import ExecutionRound, TaskOrigin, TaskOwner, TaskRun, TaskState
from app.application.tasks.ports import TaskToolAccess, TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.task_store.validation import validate_task_step_result
from app.schemas.context import TrustedContext
from app.schemas.mcp_configuration import McpPluginConfiguration
from app.schemas.plugin_configuration import PluginActivationConfiguration
from app.schemas.time_calibration import (
    TIME_CALIBRATION_PLUGIN_ID,
    TimeCalibrationConfiguration,
    TimeCalibrationSnapshot,
)
from tests.identity_access_test_support import build_test_trusted_context
from tests.plugin_test_support import (
    MemoryPluginPolicies,
    Provider,
    Runtime,
    authorized,
    call_context,
    configuration,
)
from tests.unit.tasks.support import (
    OWNER,
    Authorization,
    MemoryStore,
    ScriptModel,
    Tool,
    native_tool_turn,
    setup_run,
    source_result,
    task_answer_turns,
)


@pytest.mark.parametrize("change", [None, "missing_agent", "missing_task", "changed_definition",
                                    "task_description", "agent_description", "schema", "authorization"])
def test_round_restore_requires_the_original_control_contract(change: str | None) -> None:
    """任务控制说明在本轮内固定；控制工具缺失、执行合同或编排版本变化时暂停恢复。"""
    bindings = TaskToolBindings((Tool(source_result),))
    snapshot = decode_round_catalog(bindings.capture({}))
    if change in {"missing_agent", "missing_task"}:
        removed = "agent.read" if change == "missing_agent" else "task.ask_user"
        snapshot = replace(snapshot, tools=tuple(item for item in snapshot.tools if item.tool_ref != removed))
    elif change:
        spec = snapshot.tool("agent.read" if change == "agent_description" else "task.prepare_answer")
        if change == "schema":
            old = replace(spec, parameters_json='{"type":"object","properties":{}}')
        elif change == "authorization":
            old = replace(spec, operations=(replace(spec.operations[0], authorization="child"),))
        elif change == "changed_definition":
            old = replace(spec, contract_version=spec.contract_version + 1)
        else:
            old = replace(spec, description="原轮控制工具说明")
        snapshot = replace(snapshot, tools=tuple(old if item == spec else item for item in snapshot.tools))
    document = snapshot.encode()
    if change not in {None, "task_description"}:
        with pytest.raises(TaskDependencyUnavailable, match="round_control_contract_changed") as error:
            bindings.for_round(document)
        assert not error.value.retryable and error.value.reason_code == "runtime_blocked"
        return
    assert bindings.for_round(document).catalog.specs == snapshot.tools
    if change == "task_description":
        assert bindings.capture({}, original_catalog=document) == bindings.capture({})

        async def run() -> None:
            model = ScriptModel(native_tool_turn(("knowledge.search", {})),
                                task_answer_turns(TaskFinish(answer="可按甲方案执行。[^C1]", citation_ids=("C1",))))
            runner, store, _, _, task = await setup_run(model, tool=Tool(source_result))
            task = store._save_run(task.model_copy(update={"round": task.round.model_copy(
                update={"tool_catalog_json": document})}))
            assert (await runner.run(task)).state is TaskState.COMPLETED
            shown = next(t for t in model.requests[1].tools if t.tool_ref == "task.prepare_answer")
            assert shown.description == snapshot.tool(shown.tool_ref).description

        asyncio.run(run())


def test_round_restore_requires_an_executor_for_the_isolated_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """全部原轮工具须有匹配执行者；执行者或静态合同不匹配时，不得提前计算其中的 Schema。"""
    bindings = TaskToolBindings((CalculatorTool(),))
    snapshot = decode_round_catalog(bindings.capture({}))
    restored = bindings.for_round(snapshot.encode())
    assert restored.catalog.get("calculator.compute") == bindings.catalog.get("calculator.compute")
    with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
        TaskToolBindings(()).for_round(snapshot.encode())
    original = Runtime(configuration()).contributions[0]
    contribution = replace(original, spec=replace(original.spec,
        parameter_validation=ToolParameterValidation(mode="isolated")))
    snapshot = replace(snapshot, tools=(*snapshot.tools, contribution.spec), plugins=(contribution,))
    assert decode_round_catalog(snapshot.encode()) == snapshot
    document = json.loads(snapshot.encode())
    document["plugins"] = []
    with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
        bindings.for_round(json.dumps(document))

    class IsolatedCalculator(CalculatorTool):
        @property
        def definition(self) -> ToolSpec:
            return replace(super().definition, parameter_validation=ToolParameterValidation(mode="isolated"))

    local = TaskToolBindings((IsolatedCalculator(),))
    local_document = local.capture({})
    assert not decode_round_catalog(local_document).plugins
    restored_local = local.for_round(local_document)
    result = asyncio.run(restored_local.execute(task_models.TaskCallTool(
        tool_ref="calculator.compute", arguments={"operation": "add", "decimal_places": 0,
            "operands": [{"constant": "1"}, {"constant": "2"}]},
    ), TaskToolContext(task_ref="task_local", step_ref="step_local", owner=OWNER,
                       source_scope=(), deadline_at=datetime.now(UTC) + timedelta(seconds=5)), metadata={},
        current=TaskToolAccess()))
    assert result.status == "success" and result.calculations[0].value == "3"
    with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
        bindings.for_round(local_document)

    async def reject_unverified_static() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        guarded = TaskToolBindings((), plugins=manager, plugin_tool_factory=lambda _item:
            pytest.fail("静态合同未匹配时不能创建执行桥接器"))
        unsafe = replace(original, spec=replace(original.spec,
            parameters_json='{"type":"object","properties":{"value":{"pattern":"^(a+)+$"}}}'))
        document = RoundPluginCatalog((*TaskToolBindings(()).catalog.specs, unsafe.spec), (unsafe,)).encode()
        try:
            with monkeypatch.context() as patch:
                patch.setattr("app.application.tools.catalog._parameter_validator",
                              lambda _document: pytest.fail("未验证静态插件不能在核对前编译"))
                for has_verified_contract in (True, False):
                    if not has_verified_contract:
                        await manager.aclose()
                    value = json.loads(document)
                    with pytest.raises(PluginUnavailable, match="^plugin_contract_changed$"):
                        guarded.for_round(json.dumps(value))
                    value["plugins"] = []
                    assert decode_round_catalog(json.dumps(value)).tool(unsafe.spec.tool_ref) == unsafe.spec
                    with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
                        guarded.for_round(json.dumps(value))
            assert not provider.resources[0].called.is_set()
        finally:
            await manager.aclose()

    asyncio.run(reject_unverified_static())


def test_service_names_freeze_with_actual_plugin_membership_without_restarting_resources() -> None:
    """服务改名不改变执行身份；历史名称可恢复，代码 owner 和相似工具名不能改变归属。"""
    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        initial = replace(configuration(plugin_id="research"), display_name="研究数据")
        await manager.start((initial,))
        try:
            bindings = TaskToolBindings((CalculatorTool(),), plugins=manager,
                plugin_tool_factory=lambda item: PluginTaskTool(item, manager, TaskKnowledgeAuthorization(None)))
            metadata: dict[str, JsonValue] = {"identity_ref": {
                "tool_refs": ["sample.query"], "scope_refs": ["ai.conversations.write"]}}
            document = bindings.capture(metadata)
            frozen = bindings.for_round(document)
            groups = frozen.capability_groups(frozen.definitions_for(metadata))
            plugin = next(item for item in groups if isinstance(item, dict) and item.get("kind") == "plugin")
            assert plugin == {"kind": "plugin", "plugin_id": "research", "display_name": "研究数据",
                              "tools": ["sample.query"]}
            assert any(isinstance(item, dict) and item.get("kind") == "workbench"
                       and item.get("tools") == ["calculator.compute"] for item in groups)
            renamed = replace(initial, display_name="研究资料服务")
            manager.invalidate_admission("research")
            assert manager.retain_unchanged_configuration(renamed)
            assert len(provider.resources) == 1 and not provider.resources[0].closed
            assert initial.revision == renamed.revision
            assert decode_round_catalog(bindings.capture(metadata)).plugin_names == (("research", "研究资料服务"),)
            assert frozen.capability_groups(frozen.definitions_for(metadata)) == groups
            assert frozen.capability_groups(frozen.definitions_for({})) == [
                {"kind": "workbench", "plugin_id": None, "display_name": "工作台内建能力",
                 "tools": ["calculator.compute"]}]
        finally:
            await manager.aclose()
    asyncio.run(scenario())


def test_task_catalog_reuses_current_contract_and_tracks_plugin_visibility(monkeypatch: pytest.MonkeyPatch) -> None:
    """任务目录保留原轮合同；管理目录按持久期望与实际资源状态区分停用失败和成功。"""
    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        authorization = TaskKnowledgeAuthorization(None)
        bindings = TaskToolBindings((CalculatorTool(),), available_operations={"calculator.compute": ()},
            plugins=manager, plugin_tool_factory=lambda item: PluginTaskTool(item, manager, authorization))
        metadata: dict[str, JsonValue] = {"identity_ref": {
            "tool_refs": ["sample.query"], "scope_refs": ["ai.conversations.write"],
        }}
        policies = MemoryPluginPolicies({TIME_CALIBRATION_PLUGIN_ID: TimeCalibrationConfiguration(),
                                         "sample": PluginActivationConfiguration(enabled=True)})
        expected_runtime = configuration()
        directory = PluginDirectoryService((), bindings, manager, PluginConfigurationService(
            policies, effective_revision=lambda plugin_id, policy:
                replace(expected_runtime, enabled=policy.enabled).revision,
        ))
        trusted = build_test_trusted_context(
            scope_refs=("ai.conversations.write",), visible_tool_refs=("sample.query",))
        try:
            current = bindings.catalog
            assert bindings.catalog is current
            assert bindings.available_operations("calculator.compute") == ()
            assert bindings.available_operations("sample.query") == ("execute",)
            document = bindings.capture(metadata)
            frozen = bindings.for_round(document)
            original = decode_round_catalog(document).plugins[0]
            provider.resources[0].health_code = "upstream_unavailable"
            assert all(spec.tool_ref != "sample.query" for spec in bindings.definitions)
            assert bindings.for_round(document).catalog.get("sample.query") == frozen.catalog.get("sample.query")
            with pytest.raises(PluginUnavailable, match="^plugin_resource_unhealthy$"):
                await manager.invoke(original, "{}", call_context(), authorize=authorized)
            provider.resources[0].health_code = None
            assert any(spec.tool_ref == "sample.query" for spec in bindings.definitions)
            expected_runtime = configuration(configuration_json='{"semantic_version":2}')
            await policies.append("sample", PluginActivationConfiguration(enabled=True),
                                  expected_revision=1, modified_by="fixture")
            unapplied = next(item for item in (await directory.catalog(trusted, administrator=True)).items
                             if item.plugin_id == "sample")
            assert unapplied.state == "ready" and not unapplied.configuration_applied
            operation = manager.submit("refresh", expected_runtime)
            assert all(spec.tool_ref != "sample.query" for spec in bindings.definitions)
            assert bindings.for_round(document).catalog.get("sample.query") == frozen.catalog.get("sample.query")
            with pytest.raises(PluginUnavailable, match="^plugin_not_ready$"):
                await manager.invoke(original, "{}", call_context(), authorize=authorized)
            assert (await manager.wait(operation.operation_id)).state == "completed"
            renewed = bindings.catalog
            assert bindings.catalog is renewed and renewed is not current
            assert bindings.capture(metadata) != document
            assert frozen.catalog.get("sample.query") == current.get("sample.query")
            with pytest.raises(PluginUnavailable, match="^plugin_contract_changed$"):
                bindings.for_round(document)
            applied = next(item for item in (await directory.catalog(trusted, administrator=True)).items
                           if item.plugin_id == "sample")
            assert applied.configuration_applied
            await policies.append("sample", PluginActivationConfiguration(enabled=False),
                                  expected_revision=2, modified_by="fixture")

            async def fail_close() -> None:
                """资源未关闭时，已保存的停用策略不能被展示为启用或已经生效。"""
                raise OSError("模拟关闭失败")

            with monkeypatch.context() as patch:
                patch.setattr(provider.resources[-1], "aclose", fail_close)
                operation = manager.submit("disable", expected_runtime)
                assert (await manager.wait(operation.operation_id)).state == "failed"
                failed = next(item for item in (await directory.catalog(trusted, administrator=True)).items
                              if item.plugin_id == "sample")
                assert failed.state == "failed" and not failed.enabled and not failed.configuration_applied
            operation = manager.submit("disable", expected_runtime)
            assert all(spec.tool_ref != "sample.query" for spec in bindings.definitions)
            assert (await manager.wait(operation.operation_id)).state == "completed"
            disabled = next(item for item in (await directory.catalog(trusted, administrator=True)).items
                            if item.plugin_id == "sample")
            assert disabled.state == "disabled" and not disabled.enabled and disabled.configuration_applied
        finally:
            await manager.aclose()

    asyncio.run(scenario())


def test_mcp_directory_groups_instances_without_expanding_member_authorization() -> None:
    """同实现的多个实例各占一项；成员只看到当前授权的操作，不继承管理权限。"""
    class DirectoryProvider(Provider):
        async def open(self, config: PluginConfiguration) -> Runtime:
            """每实例提供两个独立工具，名称不含用于分类的服务商特征。"""
            runtime = await super().open(config)
            original = runtime.contributions[0]
            runtime.contributions = tuple(replace(original, spec=replace(original.spec,
                tool_ref=f"{config.plugin_id}.{suffix}", owner=config.plugin_id,
                operations=(replace(original.spec.operations[0], authorization_ref=f"{config.plugin_id}.{suffix}"),),
            )) for suffix in ("query", "lookup"))
            return runtime

    async def scenario() -> None:
        manager = PluginManager((DirectoryProvider(),))
        await manager.start((configuration(), configuration(plugin_id="other"),
                             configuration(plugin_id="pending", enabled=False)))
        policies = MemoryPluginPolicies({
            TIME_CALIBRATION_PLUGIN_ID: TimeCalibrationConfiguration(),
            "sample": PluginActivationConfiguration(enabled=True), "other": PluginActivationConfiguration(enabled=True),
            "pending": McpPluginConfiguration(admission_profile_ref="pending", display_name="尚未配置的资料源"),
        })
        directory = PluginDirectoryService(
            (), TaskToolBindings((CalculatorTool(),)), manager,
            PluginConfigurationService(policies), integration_kinds={"sample_v1": "mcp"},
        )
        trusted = build_test_trusted_context(
            scope_refs=("ai.conversations.write",), visible_tool_refs=("sample.query",),
        )
        try:
            admin = [item for item in (await directory.catalog(trusted, administrator=True)).items
                     if item.integration_kind == "mcp"]
            assert [(item.plugin_id, item.published_tool_count) for item in admin] == [
                ("other", 2), ("pending", 0), ("sample", 2),
            ]
            assert admin[1].title == "尚未配置的资料源" and not admin[1].configured and admin[1].state == "unconfigured"
            assert all(item.category == "business" and item.configurable and item.tool_ref is None for item in admin)
            member = [item for item in (await directory.catalog(trusted, administrator=False)).items
                      if item.integration_kind == "mcp"]
            assert len(member) == 1 and member[0].plugin_id == "sample"
            assert member[0].published_tool_count == 1 and not member[0].configurable
            assert member[0].configuration_revision is None and member[0].runtime_error is None
            assert len(member[0].operations) == 1
            assert not [item for item in (await directory.catalog(
                build_test_trusted_context(scope_refs=(), visible_tool_refs=()), administrator=False)).items
                if item.integration_kind == "mcp"]
        finally:
            await manager.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(("result_changes", "reason_code"), [
    ({"value_json": '{"z":[{"z":2,"a":1}],"a":1}', "preview_json": json.dumps({
        "rows": [{"z": 2, "a": 1}], "metadata": {"z": 2, "a": 1}, "result_path": ["z"],
    })}, None),
    ({"value_json": '{"value":"\ud800"}'}, "plugin_result_invalid_json"),
    ({"preview_json": "{"}, "plugin_result_invalid"),
    ({"preview_json": '{"rows":[{"key":{"nested":1}}]}'}, "plugin_result_invalid"),
    ({"preview_json": '{"rows":[{"key":1,"key":2}]}'}, "plugin_result_invalid"),
    ({"preview_json": '{"rows":[{"value":NaN}]}'}, "plugin_result_invalid"),
    ({"preview_json": '{"metadata":"\\ud800"}'}, "plugin_result_invalid"),
    ({"preview_json": '{"rows":[{"value":-' + "1" * 4301 + "}]}"}, "plugin_result_invalid"),
    ({"preview_json": '{"metadata":' + "[" * 199 + "0" + "]" * 199 + "}"}, "plugin_result_invalid"),
    ({"value_json": '{"metadata":' + "[" * 199 + "0" + "]" * 199 + "}"}, "plugin_result_invalid"),
    ({"preview_json": '{"result_path":["missing"]}'}, "plugin_result_path_invalid"),
    ({"text": "\ud800"}, "plugin_result_invalid"),
    ({"warnings": ("\ud800",)}, "plugin_result_invalid"),
    ({"status": "unexpected"}, "plugin_result_invalid"),
    ({"value_json": 1}, "plugin_result_invalid"),
    ({"warnings": None}, "plugin_result_invalid"),
    ({"warnings": (1,)}, "plugin_result_invalid"),
    pytest.param(RecursionError("result_encoding_capacity_exhausted"), "plugin_result_invalid",
                 id="result-payload-recursion"),
], ids=["ordered_preview", "invalid_utf8", "invalid_preview_json", "invalid_preview_rows",
        "duplicate_preview_key", "nonfinite_preview_value", "invalid_preview_utf8", "preview_json_number_limit",
        "preview_observation_depth", "value_observation_depth", "missing_result_path",
        "invalid_text_utf8", "invalid_warning_utf8", "unknown_status", "invalid_value_type",
        "invalid_warnings_type", "invalid_warning_type", None])
def test_plugin_output_is_adopted_after_one_dispatch(
    result_changes: dict[str, Any] | RecursionError, reason_code: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完整结果保序，预览按展示合同保存；坏输出归为插件不可用，不重复业务外呼。"""
    changes: dict[str, Any] = {} if isinstance(result_changes, RecursionError) else result_changes
    if isinstance(result_changes, RecursionError):
        encoding_error = result_changes

        def exhausted_encoding(_value: object) -> Never:
            """模拟采用格式编码器的结构容量耗尽，不改变管理器的严格解析或业务外呼。"""
            raise encoding_error

        monkeypatch.setattr(task_models, "canonical_json_bytes", exhausted_encoding)

    async def scenario() -> None:
        trusted = build_test_trusted_context(scope_refs=("ai.conversations.write",),
                                             visible_tool_refs=("sample.query",))

        class CurrentAuthorization(TaskKnowledgeAuthorization):
            async def execution_context(self, owner: TaskOwner, metadata: dict[str, JsonValue],
                                        grant: TaskExecutionIdentity | None) -> TrustedContext:
                return trusted

        class ResultRuntime(Runtime):
            calls = 0

            async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
                self.calls += 1
                await record_external_dispatch(ExternalCallDispatch(ExternalCallKind.PLUGIN, context.call_id, "a" * 64))
                return replace(PluginResult("success", "读取完成", "sample.result.v1", '{"value":1}'), **changes)

        class ResultProvider(Provider):
            async def open(self, config: PluginConfiguration) -> Runtime:
                runtime = ResultRuntime(config)
                self.resources.append(runtime)
                return runtime

        provider = ResultProvider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        try:
            tool = PluginTaskTool(manager.snapshot()[0], manager, CurrentAuthorization(None))
            store, now = MemoryStore(), datetime.now(UTC)
            model = ScriptModel(native_tool_turn(("sample.query", {})),
                                task_answer_turns(TaskFinish(answer="本次调用已结束。")))
            run = TaskRun(task_ref="task_output", owner=OWNER, request_key="output", input_digest="digest",
                goal="读取合成值", created_at=now, updated_at=now,
                round=ExecutionRound(
                    time_calibration=TimeCalibrationSnapshot(),
                    number=1, started_at=now, deadline_at=now + timedelta(seconds=30)),
                metadata={"identity_ref": task_identity_reference(trusted)})
            await store.admit(run)
            runner = TaskRunner(store, model, TaskToolBindings((tool,), contributions=(tool.contribution,)),
                                Authorization(TaskToolAccess.from_context(trusted)), clock=lambda: now)
            completed = await runner.run(run)
            assert completed.state is TaskState.COMPLETED
            runtime = provider.resources[0]
            assert isinstance(runtime, ResultRuntime) and runtime.calls == 1
            steps = [step for step in store.journal[run.task_ref]
                     if step.kind == "tool" and json.loads(step.input_json)["tool_ref"] == tool.definition.tool_ref]
            assert len(steps) == 1 and steps[0].state == "completed" and len(steps[0].dispatches) == 1
            assert steps[0].result_json is not None
            observation = validate_task_step_result(steps[0])
            assert observation is not None
            if reason_code is not None:
                assert observation.status == "unavailable" and observation.data == {"reason_code": reason_code}
                assert observation.result_payload is None and observation.artifacts == ()
            else:
                assert observation.status == "success" and observation.result_payload is not None
                assert len(observation.artifacts) == 1
                card = observation.artifacts[0]
                assert card.rows == ({"a": 1, "z": 2},) and list(card.rows[0]) == ["a", "z"]
                assert card.result_path == ("z",) and card.result_ref == observation.result_payload.result_ref
                assert "rows" not in observation.data
                metadata = observation.data["metadata"]
                assert isinstance(metadata, dict) and list(metadata) == ["a", "z"]
                value = observation.result_payload.value
                assert isinstance(value, dict) and list(value) == ["z", "a"]
                assert value == {"z": [{"z": 2, "a": 1}], "a": 1}
        finally:
            await manager.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ("revoked", "unavailable"))
def test_plugin_dispatch_rechecks_adopted_sources_after_identity_wait(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """插件身份仍允许时，已采用来源失效也必须在派发前停止；安全重试不嵌套扩大。"""
    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        sent: list[str] = []
        delays: list[float] = []
        trusted = build_test_trusted_context(scope_refs=("ai.conversations.write",),
                                             visible_tool_refs=("sample.query",))

        async def sleep(delay: float) -> None:
            """仅记录授权退避，不使本次行为断言依赖墙钟等待。"""
            delays.append(delay)

        monkeypatch.setattr("app.application.tasks.recovery.asyncio.sleep", sleep)

        class SourceAuthorization(Authorization):
            """身份持续有效，只有已采用来源在插件核权等待期间失效。"""
            error: Exception | None = None
            rejected = 0

            async def authorize(self, run: TaskRun, *,
                                source_bindings: tuple[TaskSourceBinding, ...] = ()) -> TaskToolAccess | None:
                access = await super().authorize(run, source_bindings=source_bindings)
                if source_bindings and self.error is not None:
                    self.rejected += 1
                    raise self.error
                return access

        class PluginIdentity(TaskKnowledgeAuthorization):
            """真实查询等待期间可变更资料授权，具体工具与 Scope 仍允许。"""

            async def execution_context(self, owner: TaskOwner, metadata: dict[str, JsonValue],
                                        grant: TaskExecutionIdentity | None) -> TrustedContext:
                entered.set()
                await release.wait()
                return trusted

        class SendingRuntime(Runtime):
            """按原派发合同登记后，才模拟向外部能力发送来源正文。"""

            async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
                await record_external_dispatch(ExternalCallDispatch(ExternalCallKind.PLUGIN, context.call_id, "a" * 64))
                sent.append(arguments_json)
                return PluginResult("success", "读取完成", "sample.result.v1", '{"value":1}')

        class SendingProvider(Provider):
            async def open(self, config: PluginConfiguration) -> Runtime:
                runtime = SendingRuntime(config)
                contribution, = runtime.contributions
                operation, = contribution.spec.operations
                runtime.contributions = (replace(contribution, spec=replace(contribution.spec,
                    parameters_json='{"type":"object","properties":{"query":{"type":"string"}},'
                                    '"required":["query"],"additionalProperties":false}',
                    operations=(replace(operation, recovery="safe_retry"),))),)
                self.resources.append(runtime)
                return runtime

        provider, authorization = SendingProvider(), SourceAuthorization(TaskToolAccess.from_context(trusted))
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        store, now = MemoryStore(), datetime.now(UTC)
        run = TaskRun(task_ref="task_source_wait", owner=OWNER, request_key="source_wait", input_digest="digest",
            goal="读取来源并查询该方案", created_at=now, updated_at=now,
            round=ExecutionRound(
                time_calibration=TimeCalibrationSnapshot(),
                number=1, started_at=now, deadline_at=now + timedelta(seconds=30)),
            metadata={"identity_ref": task_identity_reference(trusted)})
        await store.admit(run)
        plugin = PluginTaskTool(manager.snapshot()[0], manager, PluginIdentity(None))
        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
                            native_tool_turn(("sample.query", {"query": "甲方案有前置条件。"})))
        runner = TaskRunner(store, model, TaskToolBindings((Tool(source_result), plugin),
                            contributions=(plugin.contribution,)), authorization,
                            clock=lambda: now)
        running = asyncio.create_task(runner.run(run))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            assert await store.bindings(OWNER, run.task_ref)
            authorization.error = (TaskAuthorizationDenied("source_revoked") if failure == "revoked"
                else TaskAuthorizationUnavailable("source_temporarily_unavailable", retryable=True))
            release.set()
            result = await asyncio.wait_for(running, timeout=1)
            assert not sent
            assert result.state is (TaskState.REVOKED if failure == "revoked" else TaskState.WAITING_INPUT)
            assert result.reason == ("authorization_revoked" if failure == "revoked" else "reauthorization_unavailable")
            assert result.claim_ref is None and result.lease_expires_at is None
            assert not any(step.dispatches for step in store.journal[run.task_ref])
            assert authorization.rejected == (1 if failure == "revoked" else 3)
            assert delays == ([] if failure == "revoked" else [0.5, 1.0])
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            await manager.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(("schema_case", "entrypoint"), [
    ("parameters", "manager"), ("parameters", "task"), ("result", "task"), ("finite", "task"),
])
def test_recursive_schema_execution_is_owned_by_the_call_boundary(
    entrypoint: str, schema_case: str,
) -> None:
    """参数合同失败不派发，结果合同失败只派发一次；有限递归仍通过实际调用。"""
    async def scenario() -> None:
        node: dict[str, object] = ({"anyOf": [{"type": "integer"},
            {"type": "array", "items": {"$ref": "#/$defs/node"}}]} if schema_case == "finite"
            else {"$ref": "#/$defs/node"})
        schema = dumps_canonical_json({"type": "object", "$defs": {"node": node},
            "properties": {"value": {"$ref": "#/$defs/node"}}})
        arguments: dict[str, JsonValue] = {"value": [1, [2]]}
        trusted = build_test_trusted_context(scope_refs=("ai.conversations.write",),
                                             visible_tool_refs=("sample.query",))

        class CurrentAuthorization(TaskKnowledgeAuthorization):
            async def execution_context(self, owner: TaskOwner, metadata: dict[str, JsonValue],
                                        grant: TaskExecutionIdentity | None) -> TrustedContext:
                return trusted

        class SchemaRuntime(Runtime):
            calls = 0

            async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
                self.calls += 1
                await record_external_dispatch(ExternalCallDispatch(ExternalCallKind.PLUGIN, context.call_id, "a" * 64))
                return PluginResult("success", "读取完成", "sample.result.v1", arguments_json)

        class SchemaProvider(Provider):
            async def open(self, config: PluginConfiguration) -> Runtime:
                runtime = SchemaRuntime(config)
                contribution, = runtime.contributions
                runtime.contributions = (replace(contribution,
                    spec=replace(contribution.spec, parameters_json=schema if schema_case != "result" else
                                 '{"type":"object"}'),
                    result_schema_json=schema if schema_case != "parameters" else '{"type":"object"}'),)
                self.resources.append(runtime)
                return runtime

        provider = SchemaProvider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        try:
            contribution, = manager.snapshot()
            if entrypoint == "manager":
                with pytest.raises(PluginUnavailable, match="^plugin_schema_unavailable$"):
                    await manager.invoke(contribution, dumps_canonical_json(arguments), call_context(),
                                         authorize=authorized)
            else:
                tool = PluginTaskTool(contribution, manager, CurrentAuthorization(None))
                store, now = MemoryStore(), datetime.now(UTC)
                model = ScriptModel(native_tool_turn(("sample.query", arguments)),
                                    task_answer_turns(TaskFinish(answer="本次调用已结束。")))
                run = TaskRun(task_ref="task_schema", owner=OWNER, request_key="schema", input_digest="digest",
                    goal="读取合成值", created_at=now, updated_at=now,
                    round=ExecutionRound(
                        time_calibration=TimeCalibrationSnapshot(),
                        number=1, started_at=now, deadline_at=now + timedelta(seconds=30)),
                    metadata={"identity_ref": task_identity_reference(trusted)})
                await store.admit(run)
                runner = TaskRunner(store, model, TaskToolBindings((tool,), contributions=(tool.contribution,)),
                                    Authorization(TaskToolAccess.from_context(trusted)), clock=lambda: now)
                assert (await runner.run(run)).state is TaskState.COMPLETED
                step, = (step for step in store.journal[run.task_ref] if step.kind == "tool"
                         and json.loads(step.input_json)["tool_ref"] == "sample.query")
                assert step.state == "completed" and len(step.dispatches) == (0 if schema_case == "parameters" else 1)
                observation = validate_task_step_result(step)
                assert observation is not None
                if schema_case == "finite":
                    assert observation.status == "success" and observation.result_payload is not None
                    assert observation.result_payload.value == arguments
                else:
                    assert observation.status == "unavailable"
                    assert observation.data == {"reason_code": "schema_evaluation_failed"
                        if schema_case == "parameters" else "plugin_schema_unavailable"}
                    assert observation.result_payload is None and observation.artifacts == ()
            runtime, = provider.resources
            assert isinstance(runtime, SchemaRuntime) and runtime.calls == (0 if schema_case == "parameters" else 1)
        finally:
            await manager.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("revoked", ["tool", "scope", None])
def test_result_adoption_rechecks_operation_grant_after_delayed_call(revoked: Literal["tool", "scope"] | None) -> None:
    """同一在途调用返回前撤销叶引用或 Scope，结果均不得生成可读取引用和展示卡。"""
    async def scenario() -> None:
        gate = asyncio.Event()

        class ScopedProvider(Provider):
            async def open(self, config: PluginConfiguration) -> Runtime:
                runtime = await super().open(config)
                contribution = runtime.contributions[0]
                runtime.contributions = (replace(contribution, spec=replace(contribution.spec, operations=(
                    ToolOperation("execute", authorization="scoped", authorization_ref="sample.read",
                                  required_scopes=("sample.read",)),))),)
                return runtime

        original = build_test_trusted_context(scope_refs=("sample.read",), visible_tool_refs=("sample.read",))

        class CurrentAuthorization(TaskKnowledgeAuthorization):
            """复用正式授权对象边界，只替换本次执行身份读取以精确控制撤权时刻。"""
            current = original
            calls = 0

            async def execution_context(self, owner: TaskOwner, metadata: dict[str, JsonValue],
                                        grant: TaskExecutionIdentity | None) -> TrustedContext:
                self.calls += 1
                return self.current

        authorization = CurrentAuthorization(None)
        provider = ScopedProvider(gate=gate)
        manager = PluginManager((provider,))
        await manager.start((configuration(),))

        context = TaskToolContext(task_ref="task_one", step_ref="step_one", owner=task_owner(original),
            source_scope=(), deadline_at=datetime.now(UTC)+timedelta(seconds=30),
            origin=TaskOrigin(None, None, task_identity_reference(original)))
        tool = PluginTaskTool(manager.snapshot()[0], manager, authorization)
        running = asyncio.create_task(tool.execute({}, context))
        try:
            await provider.resources[0].called.wait()
            if revoked == "tool":
                authorization.current = original.model_copy(update={"visible_tool_refs": ()})
            elif revoked == "scope":
                authorization.current = original.model_copy(update={"effective_scope":
                    original.effective_scope.model_copy(update={"scope_refs": []})})
            gate.set()
            observation = await running
            assert authorization.calls == 2 and len(provider.resources) == 1
            if revoked is None:
                assert observation.status == "success" and observation.result_payload is not None
                assert observation.result_payload.value == {"value": 1}
            else:
                assert observation.status == "unavailable"
                assert observation.data == {"reason_code": "plugin_authorization_denied"}
                assert observation.result_payload is None and observation.artifacts == ()
        finally:
            gate.set()
            await asyncio.gather(running, return_exceptions=True)
            await manager.aclose()

    asyncio.run(scenario())
