"""任务受理冻结实例策略，重放和恢复不受后续管理员修改影响。"""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from pydantic import TypeAdapter, ValidationError

from agent_contracts.runtime.execution_budget import remaining_execution_seconds
from agent_contracts.runtime.model_configuration import OLLAMA_NATIVE_HTTP_PROVIDER_REF, ReasoningMode, TaskModelBinding
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from agent_contracts.tasks.models import TaskFinish
from app.application.model_configuration.service import (
    FrozenTaskModelConfiguration,
    ModelConfigurationConflict,
    ModelConfigurationInvalid,
    ModelConfigurationService,
    ModelConfigurationStore,
    ModelConfigurationUnavailable,
)
from app.application.tasks.errors import TaskConflict, TaskToolsRequired
from app.application.tasks.models import TaskState
from app.application.tasks.reasons import public_task_reason
from app.application.tasks.service import TaskService
from app.composition.model_profiles import RuntimeModelCompiler
from app.infrastructure.model_configuration import _revision as read_model_revision
from app.infrastructure.postgres import utc_microseconds
from app.schemas.model_configuration import (
    ModelConfigurationRevision,
    ModelConfigurationUpdate,
    ModelProfile,
    ModelProfileSelection,
    initial_model_configuration,
)
from model_gateway.providers.ollama import compile_ollama_model_provider_profile
from model_gateway.providers.vllm import VllmModelProviderProfile, compile_vllm_model_provider_profile
from model_gateway.settings import build_model_provider_settings
from tests.unit.tasks.support import OWNER, Clock, ScriptModel, setup_run, task_answer_turns


def _profile(**options: str) -> VllmModelProviderProfile:
    return compile_vllm_model_provider_profile(build_model_provider_settings(
        provider_ref="vllm_chat_http_v1", timeout_seconds=300, temperature=1,
        provider_options={"endpoint_url": "https://model.invalid/v1/chat/completions", "model_id": "unit",
                          "allowed_hosts": "model.invalid", "allowed_ip_cidrs": "127.0.0.1/32",
                          "tools": "true", "structured_output": "true",
                          "template_profile": "qwen", "context_length": "65536", **options}))


MODEL_REF = RuntimeModelCompiler(_profile()).description.model_ref


def _revision(number: int = 1, mode: ReasoningMode = ReasoningMode.MEDIUM) -> ModelConfigurationRevision:
    return ModelConfigurationRevision(
        model_ref=MODEL_REF,
        revision=number,
        created_at=Clock()(),
        modified_by="administrator",
        configuration=initial_model_configuration().model_copy(update={"default_mode": mode}),
    )


@pytest.mark.parametrize("corrupt", ["duplicate_enabled", "invalid_generation"])
def test_persisted_configuration_rejects_duplicate_or_invalid_values(corrupt: str) -> None:
    """完整策略保留枚举、元组和原修订；坏记录不能改变启用值或暴露原配置。"""
    initial = initial_model_configuration()
    policy = initial.model_copy(update={"profiles": (
        initial.profiles[0].model_copy(update={"enabled": False}), *initial.profiles[1:],
    )})
    row = {"model_ref": MODEL_REF, "revision": 7, "configuration_json": policy.model_dump_json(),
           "created_at": utc_microseconds(Clock()()), "modified_by": "fixture"}
    loaded = read_model_revision(row)
    assert loaded.configuration == policy and loaded.revision == 7
    assert loaded.configuration.default_mode is policy.default_mode
    assert isinstance(loaded.configuration.profiles, tuple)
    if corrupt == "duplicate_enabled":
        raw = policy.model_dump_json().replace('"enabled":false', '"enabled":false,"enabled":true', 1)
    else:
        document = policy.model_dump(mode="json")
        document["profiles"][0]["generation"]["seed"] = "private-model-policy"
        raw = json.dumps(document)
    with pytest.raises(ModelConfigurationUnavailable, match="模型配置无法读取") as failure:
        read_model_revision({**row, "configuration_json": raw})
    assert "private-model-policy" not in str(failure.value)


@pytest.mark.parametrize("field,value", [("seed", True), ("top_p", "0.8"), ("temperature", float("nan")),
                                        ("max_output_tokens", 512.0), ("preserve_thinking", 1),
                                        ("temperature", 10**400), ("repetition_penalty", 10**400),
                                        ("top_k", 2**53)])
def test_admin_input_preserves_raw_numeric_types(field: str, value: object) -> None:
    """拒绝宽松转换和非有限数，避免页面展示与实际快照身份不一致。"""
    original = initial_model_configuration().profiles[0].model_dump(mode="json")
    original["generation"][field] = value
    with pytest.raises(ValidationError):
        ModelProfile.model_validate(original)


def test_partial_generation_never_restores_initial_values() -> None:
    """管理保存、配置回读和任务回读都拒绝缺失参数，不能悄悄把自定义种子恢复为零。"""
    revision = _revision().model_dump(mode="json")
    configuration = revision["configuration"]
    del configuration["profiles"][0]["generation"]["seed"]
    with pytest.raises(ValidationError):
        ModelConfigurationUpdate.model_validate_json(json.dumps({"expected_revision": 1,
                                                                 "configuration": configuration}))
    with pytest.raises(ValidationError):
        ModelConfigurationRevision.model_validate_json(json.dumps(revision))
    binding = RuntimeModelCompiler(_profile()).compile(initial_model_configuration().profiles[0].generation, 1)
    adapter = TypeAdapter(TaskModelBinding)
    stored = json.loads(adapter.dump_json(binding))
    del stored["generation"]["seed"]
    with pytest.raises(ValidationError):
        adapter.validate_json(json.dumps(stored))


@pytest.mark.parametrize(("window", "budgets"), [
    (8192, [1024, 2048, 3072, 4096]), (32769, [4096, 8192, 12288, 16384]), (65536, [8192, 16384, 24576, 32768]),
])
def test_initial_profiles_compile_for_actual_context(window: int, budgets: list[int]) -> None:
    """首版持久化策略的每个档位都可用该模型的真实窗口编译为任务快照。"""
    profile = _profile(context_length=str(window))
    compiler = RuntimeModelCompiler(profile)
    generations = [item.generation for item in initial_model_configuration(window).profiles]
    for generation, budget in zip(generations, budgets, strict=True):
        bound = compiler.compile(generation, 1).generation
        assert bound is not None and bound.max_output_tokens == budget
    assert profile.generation == generations[2]


def test_snapshot_serialization_and_service_compatibility() -> None:
    """持久化往返不改变身份；服务容量不兼容不能静默降档。"""
    compiler = RuntimeModelCompiler(_profile())
    generation = initial_model_configuration().profiles[2].generation
    binding = compiler.compile(replace(generation, temperature=1), 7)
    assert TypeAdapter(TaskModelBinding).validate_json(TypeAdapter(TaskModelBinding).dump_json(binding)) == binding
    assert TaskModelBinding.from_canonical_object(binding.to_canonical_object()) == binding
    assert binding == compiler.compile(generation, 7)
    with pytest.raises(ModelConfigurationInvalid, match="完整生成快照"):
        compiler.compile(None, None)
    with pytest.raises(ModelConfigurationUnavailable, match="原有配置"):
        compiler.bind(replace(binding, revision=None, generation=None))
    boundary = compiler.compile(replace(generation, top_k=2**53 - 1), 7)
    assert TaskModelBinding.from_canonical_object(boundary.to_canonical_object()) == boundary
    with pytest.raises(ModelConfigurationInvalid):
        RuntimeModelCompiler(_profile(context_length="16384")).compile(generation, 7)
    with pytest.raises(ModelConfigurationUnavailable, match="服务绑定"):
        RuntimeModelCompiler(_profile(model_id="replacement")).bind(binding)


def test_runner_uses_snapshot_budget_and_bound_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """实际模型调用获得任务快照预算，不能被运行器原有固定预算提前截断。"""
    async def scenario() -> None:
        model = ScriptModel(task_answer_turns(TaskFinish(answer="已使用任务配置")))
        runner, store, _, _, run = await setup_run(model)
        binding = RuntimeModelCompiler(_profile()).compile(initial_model_configuration().profiles[2].generation, 1)
        store.runs[run.task_ref] = run.model_copy(update={"model_binding": binding})
        runner.model_timeout_seconds = 1
        runner.model = ScriptModel()
        runner.model_configuration = FrozenTaskModelConfiguration(binding, model)
        budgets: list[float] = []
        generate = model.generate_turn

        async def capture_budget(request: ModelRequest) -> ModelTurn:
            budgets.append(remaining_execution_seconds(1000))
            return await generate(request)

        monkeypatch.setattr(model, "generate_turn", capture_budget)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.model_binding == binding
        assert budgets and all(299 < budget <= 300 for budget in budgets)

    asyncio.run(scenario())


def test_plain_text_runtime_exposes_no_tools_and_rejects_selected_inputs() -> None:
    """无工具声明仍能直接交付文本，不能把需要访问的原件当作空结果。"""
    async def scenario() -> None:
        model = ScriptModel(task_answer_turns(TaskFinish(answer="已经收到消息")))
        runner, store, _, _, run = await setup_run(model)
        compiler = RuntimeModelCompiler(_profile(tools="false", structured_output="false"))
        binding = compiler.compile(initial_model_configuration().profiles[0].generation, 1)
        plain = run.model_copy(update={"model_binding": binding})
        plain.require_model_capabilities()
        inputs: tuple[dict[str, object], ...] = (
            {"knowledge_mode": "required"}, {"attachment_refs": ["upload"]}, {"explicit_source_selection": True},
            {"mcp_plugin_ids": ["selected"]}, {"upload_question": {}},
        )
        for explicit in inputs:
            with pytest.raises(TaskToolsRequired):
                plain.model_copy(update={"metadata": {**plain.metadata, **explicit}}).require_model_capabilities()
        store.runs[run.task_ref] = plain
        runner.model_configuration = FrozenTaskModelConfiguration(binding, model)
        result = await runner.run(plain)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert len(model.requests) == 1 and not model.requests[0].tools
        assert result.round.tool_calls == 0

    asyncio.run(scenario())


def test_new_tasks_select_current_default_but_replay_keeps_original(monkeypatch: pytest.MonkeyPatch) -> None:
    """原请求先查受理结果；新请求冲突、禁用和身份变化不能绕过明确选择。"""
    async def scenario() -> None:
        runner, store, authorization, clock, _ = await setup_run(ScriptModel())
        revisions = AsyncMock(spec=ModelConfigurationStore)
        revisions.latest.return_value = _revision()
        revisions.active.return_value = MODEL_REF
        manager = ModelConfigurationService(revisions, {MODEL_REF: RuntimeModelCompiler(_profile())})
        tasks = TaskService(store, runner, authorization, clock=clock, model_configuration=manager)
        monkeypatch.setattr(tasks, "_schedule", lambda run: None)
        accepted = await tasks.submit(OWNER, request_key="default", goal="事实问题", metadata={})
        explicit = ModelProfileSelection(model_ref=MODEL_REF, mode=ReasoningMode.LOW, revision=1)
        selected = await tasks.submit(OWNER, request_key="selected", goal="计算问题", metadata={},
                                      model_profile=explicit)
        revisions.latest.return_value = _revision(2, ReasoningMode.OFF)
        current = await tasks.submit(OWNER, request_key="new", goal="新问题", metadata={})
        reads = revisions.latest.await_count
        replay = await tasks.submit(OWNER, request_key="selected", goal="计算问题", metadata={}, model_profile=explicit)
        assert replay == selected and revisions.latest.await_count == reads
        assert accepted.model_binding is not None and current.model_binding is not None
        assert accepted.model_binding.generation is not None and current.model_binding.generation is not None
        assert accepted.model_binding.revision == 1 and accepted.model_binding.generation.mode is ReasoningMode.MEDIUM
        assert current.model_binding.revision == 2 and current.model_binding.generation.mode is ReasoningMode.OFF
        with pytest.raises(ModelConfigurationConflict):
            await tasks.submit(OWNER, request_key="stale", goal="问题", metadata={}, model_profile=explicit)
        with pytest.raises(TaskConflict):
            await tasks.submit(
                OWNER,
                request_key="selected",
                goal="计算问题",
                metadata={},
                model_profile=ModelProfileSelection(model_ref=MODEL_REF, mode=ReasoningMode.OFF, revision=2),
            )
        revisions.latest.side_effect = ModelConfigurationUnavailable("数据库暂不可读")
        assert await tasks.submit(OWNER, request_key="default", goal="事实问题", metadata={}) == accepted
    asyncio.run(scenario())


@pytest.mark.parametrize("changed", [{"model_id": "replacement"}, {"context_length": "16384"}])
def test_incompatible_service_pauses_and_continue_keeps_original_binding(
    monkeypatch: pytest.MonkeyPatch, changed: dict[str, str],
) -> None:
    """服务身份或容量不兼容给出稳定原因；修复服务后继续不解析当前默认值。"""
    async def scenario() -> None:
        model = ScriptModel(task_answer_turns(TaskFinish(answer="按原配置完成")))
        runner, store, authorization, clock, run = await setup_run(model)
        binding = RuntimeModelCompiler(_profile()).compile(initial_model_configuration().profiles[2].generation, 1)
        store.runs[run.task_ref] = run.model_copy(update={"model_binding": binding})
        revisions = AsyncMock(spec=ModelConfigurationStore)
        revisions.latest.side_effect = AssertionError("继续原任务不得读取当前策略")
        compiler = RuntimeModelCompiler(_profile(**changed))
        manager = ModelConfigurationService(revisions, {compiler.description.model_ref: compiler})
        runner.model_configuration = manager
        blocked = await runner.run(run)
        assert blocked.state is TaskState.WAITING_INPUT and not model.requests
        assert public_task_reason(blocked.reason) == "model_configuration_unavailable"
        assert blocked.model_binding == binding
        runner.model_configuration = FrozenTaskModelConfiguration(binding, model)
        tasks = TaskService(store, runner, authorization, clock=clock, model_configuration=manager)
        monkeypatch.setattr(tasks, "_schedule", lambda _: None)
        await tasks.continue_task(OWNER, run.task_ref, expected_revision=blocked.revision,
            round_number=blocked.round.number, request_key="continue_test")
        resumed = await tasks.get(OWNER, run.task_ref)
        assert resumed.model_binding == binding and resumed.round.number == 2
        completed = await runner.run(resumed)
        assert completed.state is TaskState.COMPLETED and completed.model_binding == binding
        revisions.latest.assert_not_awaited()
    asyncio.run(scenario())


def test_disabled_mode_and_invalid_default_cannot_be_selected() -> None:
    async def scenario() -> None:
        initial = initial_model_configuration()
        profiles = tuple(item.model_copy(update={"enabled": False}) if item.generation.mode is ReasoningMode.LOW
                         else item for item in initial.profiles)
        configuration = initial.model_copy(update={"profiles": profiles})
        revisions = AsyncMock(spec=ModelConfigurationStore)
        revisions.latest.return_value = _revision().model_copy(update={"configuration": configuration})
        revisions.active.return_value = MODEL_REF
        manager = ModelConfigurationService(revisions, {MODEL_REF: RuntimeModelCompiler(_profile())})
        assert [item.generation.mode for item in (await manager.catalog()).profiles] == [
            ReasoningMode.OFF, ReasoningMode.MEDIUM, ReasoningMode.XHIGH]
        with pytest.raises(ModelConfigurationConflict):
            await manager.resolve(ModelProfileSelection(model_ref=MODEL_REF, mode=ReasoningMode.LOW, revision=1))
        with pytest.raises(ValidationError):
            type(configuration)(default_mode=ReasoningMode.LOW, profiles=profiles)
    asyncio.run(scenario())


def test_text_generation_and_structured_output_are_independent_of_tools() -> None:
    """未启用工具的模型可生成文本，结构化请求可独立停用且旧快照不跟随服务修改。"""
    async def scenario() -> None:
        revisions = AsyncMock(spec=ModelConfigurationStore)
        revisions.active.return_value = MODEL_REF
        revisions.latest.return_value = _revision()
        compiler = RuntimeModelCompiler(_profile(tools="false"))
        manager = ModelConfigurationService(revisions, {MODEL_REF: compiler})
        assert (await manager.catalog()).available
        assert (await manager.catalog()).chat == "text"
        assert not (await manager.directory()).models[0].supports_tools
        text = await manager.resolve()
        assert not text.tools and text.structured_output
        assert TaskModelBinding.from_canonical_object(text.to_canonical_object()) == text
        revisions.latest.assert_awaited()
        tools_only = RuntimeModelCompiler(_profile(structured_output="false"))
        manager = ModelConfigurationService(revisions, {MODEL_REF: tools_only})
        assert (await manager.catalog()).available
        binding = await manager.resolve()
        assert not binding.structured_output
        assert TaskModelBinding.from_canonical_object(binding.to_canonical_object()) == binding
        with pytest.raises(ModelConfigurationUnavailable, match="服务绑定"):
            RuntimeModelCompiler(_profile()).bind(binding)
        with pytest.raises(ValueError):
            TaskModelBinding.from_canonical_object({**binding.to_canonical_object(), "structured_output": 1})
    asyncio.run(scenario())


def test_static_model_admission_is_independent_of_parameter_management() -> None:
    """静态采样参数不授予工具权限，配置改变会使已受理任务拒绝新绑定。"""
    def compiler(**flags: str) -> RuntimeModelCompiler:
        settings = build_model_provider_settings(
            provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF, timeout_seconds=30, temperature=0.1,
            provider_options={"model_id": "local-text:v1", "endpoint_url": "http://127.0.0.1:11434/api/chat",
                              "allowed_hosts": "127.0.0.1:11434", **flags},
        )
        return RuntimeModelCompiler(compile_ollama_model_provider_profile(settings))

    async def scenario() -> None:
        store = AsyncMock(spec=ModelConfigurationStore)
        initial = compiler()
        ref = initial.description.model_ref
        store.active.return_value = ref
        for plain in (initial, compiler(tools="false", structured_output="true")):
            manager = ModelConfigurationService(store, {ref: plain})
            assert not plain.managed and not plain.description.supports_tools
            assert not (await manager.resolve()).tools
            await manager.activate(ref, ref)
        assert store.activate.await_count == 2
        tools = compiler(tools="true")
        full = compiler(tools="true", structured_output="true")
        for current in (tools, full):
            assert current.description.supports_tools and not current.managed
            assert current.description.initial_registration() == (ref, None, None)
            manager = ModelConfigurationService(store, {ref: current})
            assert not (await manager.catalog()).available
            binding = await manager.resolve()
            assert binding.structured_output == (current is full)
            assert binding.generation is None and binding.revision is None
            assert TaskModelBinding.from_canonical_object(binding.to_canonical_object()) == binding
        store.latest.assert_not_called()
        binding = tools.compile(None, None)
        for changed in (initial, full):
            with pytest.raises(ModelConfigurationUnavailable, match="服务绑定"):
                changed.bind(binding)

    asyncio.run(scenario())
