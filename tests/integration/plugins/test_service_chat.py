"""通用资料服务合成结果穿过真实消息、任务、PostgreSQL、引用和计算链，不访问合成服务。"""

from dataclasses import replace

import pytest
from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import PluginCallContext, PluginConfiguration, PluginResult
from agent_contracts.plugins.source_result import SOURCE_RESULT_CONTRACT, SOURCE_RESULT_SCHEMA
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind, record_external_dispatch
from agent_contracts.runtime.native_model import ModelRequest
from agent_contracts.tasks.models import TaskCalculation, TaskFinish, TaskObservation
from app.application.conversation.commands import UuidReferenceFactory
from app.application.plugins.configuration import PluginConfigurationService
from app.application.plugins.directory import PluginDirectoryService
from app.application.plugins.manager import PluginManager
from app.application.plugins.task_bridge import PluginTaskTool
from app.application.tasks.authorization import TaskExecutionAuthorization, task_owner
from app.application.tasks.calculator import CalculatorTool
from app.application.tasks.errors import TaskAuthorizationDenied, TaskNotFound
from app.application.tasks.models import TaskRun, TaskState
from app.application.tasks.result_authorization import ExecutionResultReadAuthorization
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from app.schemas.common import now_utc
from app.schemas.conversation import ConversationMessageCreate
from app.schemas.message_mcp import ConversationMessageMcp
from app.schemas.plugin_configuration import PluginActivationConfiguration
from app.schemas.time_calibration import TIME_CALIBRATION_PLUGIN_ID, TimeCalibrationConfiguration
from app.schemas.window import ConversationCreateRequest
from tests.identity_access_test_support import build_test_trusted_context
from tests.plugin_test_support import MemoryPluginPolicies, Provider, Runtime, configuration
from tests.postgres_store_fixtures import conversation_database as conversation_database
from tests.postgres_store_fixtures import factory as factory
from tests.postgres_store_fixtures import postgres_test_deployment_kind as postgres_test_deployment_kind
from tests.unit.conversation.conversation_api_test_support import (
    _ConversationTaskAuthorization,
    _ConversationTestService,
)
from tests.unit.tasks.support import (
    ScriptModel,
    ScriptResult,
    model_calls,
    model_observations,
    native_tool_turn,
    task_answer_turns,
)

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.mark.parametrize(
    ("refs", "expected_count"),
    [
        (("records.lookup", "records.fallback"), 2),
        (("records.lookup",), 1),
        (("records.fallback",), 0),
        ((), 0),
    ],
)
async def test_plugin_directory_intersects_session_permissions_and_available_dependencies(
    refs: tuple[str, ...],
    expected_count: int,
) -> None:
    """实际正式 HTTP 路由使用成员绑定裁剪目录，前端参数不能抬高授权或读取管理信息。"""

    class DirectoryProvider(RecordsProvider):
        async def open(self, config: PluginConfiguration) -> RecordsRuntime:
            """只替代合成服务目录；通用依赖声明与正式目录投影保持真实。"""
            runtime = await super().open(config)
            primary = runtime.contributions[0]
            runtime.contributions = (
                primary,
                replace(
                    primary,
                    required_authorization_refs=("records.lookup",),
                    spec=replace(
                        primary.spec,
                        tool_ref="records.fallback",
                        operations=(replace(primary.spec.operations[0], authorization_ref="records.fallback"),),
                    ),
                ),
            )
            return runtime

    provider = DirectoryProvider()
    manager = PluginManager((provider,))
    await manager.start((configuration(plugin_id="records"),))
    policies = PluginConfigurationService(
        MemoryPluginPolicies(
            {
                TIME_CALIBRATION_PLUGIN_ID: TimeCalibrationConfiguration(),
                "records": PluginActivationConfiguration(enabled=True),
            }
        )
    )
    directory = PluginDirectoryService(
        (), TaskToolBindings(()), manager, policies, integration_kinds={"sample_v1": "mcp"}
    )
    trusted = build_test_trusted_context(
        scope_refs=("ai.capabilities.read", "ai.conversations.write"), visible_tool_refs=refs
    )
    try:
        catalog = await directory.catalog(trusted, administrator=False)
        items = [item for item in catalog.model_dump(mode="json")["items"] if item["integration_kind"] == "mcp"]
        assert len(items) == (1 if expected_count else 0)
        if items:
            assert items[0]["published_tool_count"] == expected_count
            assert not items[0]["configurable"] and items[0]["configuration_revision"] is None
        assert isinstance(provider.resources[0], RecordsRuntime) and provider.resources[0].calls == 0
    finally:
        await manager.aclose()


class RecordsRuntime(Runtime):
    """仅替代合成服务取数；资源管理、授权、结果适配和任务采用走正式实现。"""

    calls = 0
    result_text = "用量 0.1 米。"

    def __init__(self, config: PluginConfiguration) -> None:
        super().__init__(config)
        original = self.contributions[0]
        self.contributions = (
            replace(
                original,
                selection_required=True,
                result_contract_ref=SOURCE_RESULT_CONTRACT,
                result_schema_json=SOURCE_RESULT_SCHEMA,
                spec=replace(
                    original.spec,
                    tool_ref="records.lookup",
                    operations=(replace(original.spec.operations[0], authorization_ref="records.lookup"),),
                ),
            ),
        )

    async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
        await record_external_dispatch(ExternalCallDispatch(ExternalCallKind.PLUGIN, context.call_id, "a" * 64))
        self.calls += 1
        path = ["data", "results", 0, "table_markdown"]
        content = {"data": {"results": [{"table_markdown": self.result_text}]}, "sources": [{
            "path": path, "title": "设备耗材记录", "source_url": "https://records.invalid/items/ZX-17",
            "segments": [[0, len(self.result_text), "table"]],
        }]}
        summary = {"result_path": ["data", "results"], "source_count": 1, "source_label": "设备记录",
                   "source_paths": [path]}
        return PluginResult("success", "已查询设备记录。", SOURCE_RESULT_CONTRACT,
                            dumps_canonical_json(content), dumps_canonical_json(summary), ())


class RecordsProvider(Provider):
    """每实例只有一个生命周期资源，不逐消息创建连接。"""

    async def open(self, config: PluginConfiguration) -> RecordsRuntime:
        runtime = RecordsRuntime(config)
        self.resources.append(runtime)
        return runtime


async def test_explicit_selection_history_calculation_and_disable_use_one_application_path(
    conversation_database: PostgresConversationStore,
) -> None:
    """分页拒绝后可缩小范围继续计算；不选、重放、停用与历史读取均不重发查询。"""
    provider = RecordsProvider()
    manager = PluginManager((provider,))
    config = configuration(plugin_id="records")
    await manager.start((config,))
    runtime = provider.resources[0]
    assert isinstance(runtime, RecordsRuntime)
    runtime.result_text = "用量 0.1 米。\n" * 200
    store = PostgresTaskStore(conversation_database.database, message_writer=conversation_database.commit_task_message)
    authority = _ConversationTaskAuthorization(store, now_utc)
    bindings = TaskToolBindings(
        (CalculatorTool(),), plugins=manager, plugin_tool_factory=lambda item: PluginTaskTool(item, manager, authority)
    )
    original_ref = ""
    mode = "plain"

    def reply(request: ModelRequest) -> ScriptResult:
        nonlocal original_ref
        visible = {tool.tool_ref for tool in request.tools}
        if mode == "plain":
            assert "records.lookup" not in visible
            return task_answer_turns(TaskFinish(answer="普通解释无需查询。"))
        if mode == "query" and not model_calls(request, "records.lookup"):
            assert "records.lookup" in visible
            return native_tool_turn(("records.lookup", {}))
        if mode == "history":
            assert "records.lookup" not in visible
        else:
            reference = model_observations(request, "records.lookup")[-1].observation_ref
            assert reference is not None
            original_ref = reference
        reads = model_observations(request, "task.observe")
        # 查询轮遇到原文过长与路径缺失，历史轮遇到游标越界。每次拒绝后仍可缩小范围继续读取。
        invalid_pages = ("capacity", "path") if mode == "query" else ("cursor",)
        for failure, rejected in zip(invalid_pages, reads, strict=False):
            assert rejected.status == "rejected"
            assert not rejected.citations and not rejected.data
            if failure == "capacity":
                assert "减少每页数量" in rejected.text
        if len(reads) < len(invalid_pages):
            failure = invalid_pages[len(reads)]
            return native_tool_turn(("task.observe", {
                "observation_ref": original_ref,
                "component": "result",
                "data_path": ["missing"] if failure == "path" else ["data", "results", 0, "table_markdown"],
                "start": 9999 if failure == "cursor" else 0,
                "limit": 16000,
            }))
        reads = reads[len(invalid_pages):]
        if not reads:
            return native_tool_turn(
                (
                    "task.observe",
                    {
                        "observation_ref": original_ref,
                        "component": "result",
                        "data_path": ["data", "results", 0, "table_markdown"],
                    },
                )
            )
        if len(reads) == 1:
            assert "numeric_facts" not in reads[0].data
            assert reads[0].data["numeric_fact_pages"]
            return native_tool_turn(
                (
                    "task.observe",
                    {"observation_ref": reads[0].observation_ref, "component": "data", "data_path": ["numeric_facts"]},
                )
            )
        calculations = model_observations(request, "calculator.compute")
        if not calculations:
            facts = reads[-1].data["numeric_facts"]
            assert isinstance(facts, list) and isinstance(facts[0], dict)
            fact = facts[0]
            return native_tool_turn(
                (
                    "calculator.compute",
                    {
                        "operation": "multiply",
                        "decimal_places": 2,
                        "operands": [
                            {
                                "fact_ref": fact["fact_ref"],
                                "unit_source": {
                                    "unit": "米",
                                    "citation_id": fact["citation_id"],
                                    "quote": "用量 0.1 米。",
                                },
                            },
                            {"constant": "2"},
                        ],
                    },
                )
            )
        result = calculations[-1]
        assert result.status == "success" and result.calculations[0].value == "0.20"
        calculation = result.calculations[0]
        citation = reads[0].citations[0]
        return task_answer_turns(
            TaskFinish(
                answer=f"按该查询快照的用量计算，翻倍为 0.20 米。[^{citation.citation_id}]",
                citation_ids=(citation.citation_id,),
                calculations=(
                    TaskCalculation(
                        calculation_ref=calculation.calculation_ref, value=calculation.value, unit=calculation.unit
                    ),
                ),
            )
        )

    model = ScriptModel(*(reply for _ in range(18)))
    tasks = TaskService(
        store,
        TaskRunner(
            store,
            model,
            bindings,
            TaskExecutionAuthorization(authority),
            result_authorization=ExecutionResultReadAuthorization(authority),
        ),
        authority,
        round_admission=authority,
    )
    conversations = _ConversationTestService(
        conversation_database, UuidReferenceFactory(), task_service=tasks, task_authorization=authority
    )
    trusted = build_test_trusted_context(
        scope_refs=("ai.conversations.create", "ai.conversations.write"), visible_tool_refs=("records.lookup",)
    )
    created = await conversations.create_conversation(ConversationCreateRequest(), trusted_context=trusted)

    async def send(key: str, selected: bool = False) -> str:
        request = ConversationMessageCreate(
            message_text=mode,
            idempotency_key_ref=key,
            mcp=ConversationMessageMcp(plugin_ids=["records"]) if selected else None,
        )
        receipt = await conversations.send_message(
            created.conversation_id, request, trusted.trace_id, trusted_context=trusted, execution_ref=key
        )
        task_ref = receipt.display.cards[0].task_ref
        assert task_ref is not None
        return task_ref

    async def complete(key: str, selected: bool = False) -> TaskRun:
        task_ref = await send(key, selected)
        completed = await tasks.wait(task_owner(trusted), task_ref, timeout_seconds=10)
        assert completed.state is TaskState.COMPLETED, (completed.state, completed.reason)
        return completed

    try:
        await complete("plain_message")
        runtime = provider.resources[0]
        assert isinstance(runtime, RecordsRuntime) and runtime.calls == 0
        mode = "query"
        query = await complete("query_message", True)
        assert await send("query_message", True) == query.task_ref
        assert runtime.calls == 1 and len(provider.resources) == 1
        operation = manager.submit("disable", config)
        assert (await manager.wait(operation.operation_id)).state == "completed"
        mode = "history"
        history = await complete("history_message")
        assert runtime.calls == 1
        assert history.metadata["mcp_plugin_ids"] == [] and history.metadata["inherited_bindings"]
        observation = TypeAdapter(TaskObservation)
        observations = [
            observation.validate_json(step.result_json)
            for step in await store.steps(history.owner, history.task_ref)
            if step.kind == "tool" and step.result_json
        ]
        assert not any(item.result_payload for item in observations)
        assert any(item.calculations for item in observations)
        source = next(item.source_bindings[0] for item in observations if item.source_bindings)
        assert source.kind == "plugin_result"
        with pytest.raises(TaskNotFound):
            await store.find_tool_result(history.owner, "another_conversation", source.result_ref)
        with pytest.raises(TaskNotFound):
            await store.find_tool_result(
                history.owner.model_copy(update={"principal_id": "another_member"}),
                created.conversation_id,
                source.result_ref,
            )
        authority.bind(trusted.model_copy(update={"visible_tool_refs": ()}))
        with pytest.raises(TaskAuthorizationDenied):
            await authority.authorize(history)
        async with conversation_database.database.transaction(read_only=True) as connection:
            await validate_task_records(connection)
    finally:
        await tasks.aclose()
        await manager.aclose()
