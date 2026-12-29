"""完整观察经原生请求到达模型；UTF-8 容量与明确回读不损坏来源和事实。"""

import asyncio
import json
from dataclasses import replace
from hashlib import sha256
from typing import TypeGuard

import pytest
from pydantic import JsonValue, TypeAdapter

from agent_contracts.runtime.model_configuration import OLLAMA_NATIVE_HTTP_PROVIDER_REF
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import TaskCallTool, TaskFinish, TaskObservation
from agent_runtime.errors import ModelInputTooLarge
from app.application.tasks.models import TaskState
from app.application.tasks.observation_paging import reread_receipt
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.ports import TaskToolContext
from model_gateway.providers.ollama import (
    OllamaNativeHttpModelProvider,
    compile_ollama_model_provider_profile,
)
from model_gateway.settings import build_model_provider_settings
from tests.unit.model_gateway.model_gateway_test_support import _FakeSafeUpstreamClient
from tests.unit.tasks.support import (
    CITATION,
    ScriptModel,
    ScriptResult,
    Tool,
    model_calls,
    native_tool_turn,
    setup_run,
    source_result,
    task_answer_turns,
)

_OBSERVATION = TypeAdapter(TaskObservation)
_MODEL_OBSERVATION = TypeAdapter(ModelObservation)
_CALL = TypeAdapter(TaskCallTool)
_JSON_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


def _is_json_integer(value: object) -> TypeGuard[int]:
    """JSON 游标必须是整数，不接受 Python 中 bool 也是 int 子类的情况。"""
    return type(value) is int


def _observations(request: ModelRequest, tool_ref: str | None = None) -> list[ModelObservation]:
    """按消息绑定的工具读取模型实际可见观察，不从正文工具名推断回读调用。"""
    values = []
    for message in request.messages:
        if message.role is not MessageRole.TOOL:
            continue
        if tool_ref is not None and message.tool_ref != tool_ref:
            continue
        try:
            value = json.loads(message.content_text)
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict) or not isinstance(value.get("tool_ref"), str):
            continue
        try:
            observation = _MODEL_OBSERVATION.validate_python(value)
        except Exception:
            continue
        values.append(observation)
    return values


def test_sixteen_thousand_character_page_keeps_next_cursor_and_reading_reference() -> None:
    """正常一页 16k 原文不能在装包时丢失续读定位和未读范围。"""
    async def scenario() -> None:
        async def page(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="文" * 16000,
                citations=(replace(CITATION, quote="文" * 16000),),
                data={"reading_ref": "reading_1", "next": {"unit_index": 0, "character_offset": 16000}})

        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})),
            task_answer_turns(TaskFinish(answer="该页已读。[^C1]", citation_ids=("C1",))),
        )
        runner, _, _, _, run = await setup_run(model, tool=Tool(page))
        result = await runner.run(run)
        observations = _observations(model.requests[1], "knowledge.search")
        assert len(observations) == 1
        observed = observations[0]
        assert observed.data["reading_ref"] == "reading_1"
        assert observed.data["next"] == {"unit_index": 0, "character_offset": 16000}
        assert len(observed.text) == 16000 and observed.citations[0].quote == "文" * 16000
        assert result.result and result.result.citations[0].quote == "文" * 16000
    asyncio.run(scenario())


def test_full_reading_window_includes_last_original_character_after_citation_markers() -> None:
    """原文限额不含引用标记；模型请求须见到末尾条件，不能只信 EOF 元数据。"""
    async def scenario() -> None:
        last = "最后条件：须核验授权后才能采用。"
        bodies = ["甲" * 800 for _ in range(19)] + ["乙" * (800 - len(last)) + last]
        citations = tuple(replace(CITATION, citation_id=f"read_step:{index}", quote=body)
                          for index, body in enumerate(bodies, 1))
        original = "\n\n".join(f"[{item.citation_id}] {item.quote}" for item in citations)
        assert sum(map(len, bodies)) == 16000 and len(original) > 16000

        async def read(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.read", status="success", text=original, citations=citations,
                                   data={"next": None, "read_characters": 16000})

        class ReadTool(Tool):
            @property
            def definition(self) -> ToolSpec:
                return replace(super().definition, tool_ref="knowledge.read")

        model = ScriptModel(
            native_tool_turn(("knowledge.read", {})),
            task_answer_turns(TaskFinish(answer=last + "[^read_step:20]", citation_ids=("read_step:20",))),
        )
        runner, _, _, _, run = await setup_run(model, tool=ReadTool(read))
        finished = await runner.run(run)
        observed, = _observations(model.requests[1], "knowledge.read")
        assert observed.text == original and observed.text.endswith(last)
        assert observed.data["next"] is None and finished.result and finished.result.text == last + "[^1]"
    asyncio.run(scenario())


def test_numeric_facts_survive_large_observation_data() -> None:
    """计算事实超过旧 8k 装包门槛时仍完整保留，不能把数据整包清空。"""
    async def scenario() -> None:
        async def numeric(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="原金额为 1.25 元。",
                citations=(CITATION,), data={"details": "甲" * 4000,
                    "numeric_facts": [{"fact_ref": "amount", "value": "1.25", "unit": "元", "citation_id": "C1"}]})

        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})),
            task_answer_turns(TaskFinish(answer="保留金额。[^C1]", citation_ids=("C1",))),
        )
        runner, _, _, _, run = await setup_run(model, tool=Tool(numeric))
        await runner.run(run)
        observed, = _observations(model.requests[1], "knowledge.search")
        assert observed.data["numeric_facts"] == [
            {"fact_ref": "amount", "value": "1.25", "unit": "元", "citation_id": "C1"},
        ]
    asyncio.run(scenario())


def test_reader_findings_remain_after_more_than_eight_other_observations() -> None:
    """子任务结论经显式等待返回；主请求保留该发现和后续九次查询的原文。"""
    def respond(request: ModelRequest) -> ScriptResult:
        if request.trace_id.startswith("child_"):
            searches = model_calls(request, "knowledge.search")
            if not searches:
                return native_tool_turn(("knowledge.search", {"query": "reader前置条件"}))
            return task_answer_turns(TaskFinish(answer="早先发现的关键条件。[^C1]", citation_ids=("C1",)))

        delegates = model_calls(request, "agent.delegate")
        waits = model_calls(request, "agent.wait")
        searches = model_calls(request, "knowledge.search")
        if not delegates:
            return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "阅读前置条件"}))
        if not waits:
            result = next(message for message in reversed(request.messages)
                          if message.role is MessageRole.TOOL and message.tool_ref == "agent.delegate")
            child_ref = json.loads(result.content_text)["job_ref"]
            return native_tool_turn(("agent.wait", {"job_ref": child_ref}))
        if len(searches) < 9:
            return native_tool_turn(("knowledge.search", {"query": f"补查{len(searches) + 1}"}))
        child_result = next(message for message in reversed(request.messages)
                            if message.role is MessageRole.TOOL and message.tool_ref == "agent.wait")
        assert "早先发现的关键条件。" in child_result.content_text
        return task_answer_turns(TaskFinish(answer="结合全部发现完成。[^C1]", citation_ids=("C1",)))

    async def scenario() -> None:
        scopes: list[tuple[str, ...]] = []

        async def source(context: TaskToolContext) -> TaskObservation:
            scopes.append(context.source_scope)
            return await source_result(context)

        model = ScriptModel(*(respond for _ in range(16)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source))
        store.runs[run.task_ref] = run.model_copy(update={"source_scope": ("source1",)})
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.round.delegation_tasks == 1
        assert scopes == [("source1",)] * 10
        children = [request for request in model.requests if request.trace_id.startswith("child_")]
        assert len(children) == 3
        assert all(not any(f"补查{index}" in message.content_text for index in range(1, 10))
                   for request in children for message in request.messages)
        final_root = next(request for request in reversed(model.requests) if request.trace_id == run.task_ref)
        assert len(model_calls(final_root, "knowledge.search")) == 9
        assert any(message.tool_ref == "agent.wait" and "早先发现的关键条件。" in message.content_text
                   for message in final_root.messages)
    asyncio.run(scenario())


def test_large_history_uses_indexes_and_rereads_whole_original_observation() -> None:
    """上下文收据经分页回读原观察，再由 task.observe 核证；工具日志仍唯一。"""
    async def scenario() -> None:
        refs: list[str] = []
        page_number = 0
        context_index: int | None = None
        context_receipt: dict[str, JsonValue] | None = None
        next_context_start = 0
        context_text: list[str] = []
        context_pages: list[dict[str, JsonValue]] = []

        async def page(context: TaskToolContext) -> TaskObservation:
            nonlocal page_number
            page_number += 1
            return TaskObservation(tool_ref="knowledge.search", status="success",
                text=f"page{page_number}:" + "x" * 50000 + ":tail", citations=(CITATION,))

        def respond(request: ModelRequest) -> ScriptResult:
            nonlocal context_index, context_receipt, next_context_start
            searches = model_calls(request, "knowledge.search")
            rereads = model_calls(request, "task.observe")

            if page_number < 5:
                if page_number and not refs:
                    first, = _observations(request, "knowledge.search")[-1:]
                    refs.append(first.observation_ref or "")
                return native_tool_turn(("knowledge.search", {"query": f"page{page_number + 1}"}))

            if rereads:
                observed, = _observations(request, "task.observe")[-1:]
                assert observed.text == "page1:" + "x" * 50000 + ":tail"
                assert observed.observation_ref == refs[0]
                return task_answer_turns(TaskFinish(answer="已按原始窗口核对全部资料。[^C1]", citation_ids=("C1",)))

            if context_index is None:
                receipts: list[dict[str, JsonValue]] = []
                for message in request.messages:
                    if message.role is not MessageRole.TOOL or message.tool_ref != "knowledge.search":
                        continue
                    try:
                        value = json.loads(message.content_text)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(value, dict) and value.get("read_with") == "agent.read_context":
                        receipts.append(_JSON_OBJECT.validate_python(value))
                assert refs and refs[0] and receipts
                context_receipt = receipts[0]
                assert context_receipt.get("content_available") is False
                stored_message = context_receipt.get("stored_message")
                original_characters = context_receipt.get("original_characters")
                receipt_sha256 = context_receipt.get("sha256")
                assert _is_json_integer(stored_message)
                assert _is_json_integer(original_characters)
                assert isinstance(receipt_sha256, str)
                context_index = stored_message
                assert len(searches) == 5
                return native_tool_turn(("agent.read_context", {
                    "message_index": context_index, "start": 0, "limit": 8192,
                }))

            read_result: dict[str, JsonValue] | None = None
            for message in reversed(request.messages):
                if message.role is not MessageRole.TOOL or message.tool_ref != "agent.read_context":
                    continue
                try:
                    value = json.loads(message.content_text)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict) and "total_characters" in value and "next_start" in value:
                    read_result = _JSON_OBJECT.validate_python(value)
                    break
            assert read_result is not None and context_receipt is not None
            assert read_result["message_index"] == context_index
            assert read_result["start"] == next_context_start
            assert read_result["total_characters"] == context_receipt["original_characters"]
            assert read_result["sha256"] == context_receipt["sha256"]
            page_text = read_result.get("text")
            assert isinstance(page_text, str)
            context_pages.append(read_result)
            context_text.append(page_text)

            following = read_result.get("next_start")
            if following is not None:
                assert _is_json_integer(following) and following > next_context_start
                next_context_start = following
                return native_tool_turn(("agent.read_context", {
                    "message_index": context_index, "start": next_context_start, "limit": 8192,
                }))

            recovered_json = "".join(context_text)
            assert len(recovered_json) == context_receipt["original_characters"]
            assert sha256(recovered_json.encode()).hexdigest() == context_receipt["sha256"]
            recovered = _MODEL_OBSERVATION.validate_json(recovered_json)
            assert recovered.observation_ref == refs[0]
            assert recovered.text == "page1:" + "x" * 50000 + ":tail"
            return native_tool_turn(("task.observe", {"observation_ref": recovered.observation_ref}))

        model = ScriptModel(*(respond for _ in range(32)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(page))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and page_number == 5
        steps = [step for step in store.journal[run.task_ref] if step.kind == "tool"]
        calls = [(step, _CALL.validate_json(step.input_json)) for step in steps]
        searches = [step for step, call in calls if call.tool_ref == "knowledge.search"]
        rereads = [(step, call) for step, call in calls if call.tool_ref == "task.observe"]
        context_reads = [(step, call) for step, call in calls if call.tool_ref == "agent.read_context"]
        assert len(searches) == 5 and len(rereads) == 1 and len(context_reads) == len(context_pages)
        assert all(step.result_json and ":tail" in step.result_json for step in searches)
        previous = _OBSERVATION.validate_json(searches[0].result_json or "{}")
        reread_step, _ = rereads[0]
        assert reread_step.result_json and len(reread_step.result_json.encode()) < 2048
        receipt = _OBSERVATION.validate_json(reread_step.result_json)
        assert receipt == reread_receipt(previous, observation_ref=reread_step.step_ref)
        assert len(context_pages) > 1 and context_pages[0]["start"] == 0
        assert context_pages[-1]["next_start"] is None
        for earlier, later in zip(context_pages, context_pages[1:], strict=False):
            assert earlier["next_start"] == later["start"]
        for (step, _call), read_page in zip(context_reads, context_pages, strict=True):
            assert step.result_json
            stored = _OBSERVATION.validate_json(step.result_json)
            stored_page = _JSON_OBJECT.validate_json(stored.text)
            assert stored_page["start"] == read_page["start"]
            assert context_receipt is not None
            expected_sha256 = context_receipt.get("sha256")
            assert isinstance(expected_sha256, str)
            assert stored_page["sha256"] == expected_sha256
        assert result.round.tool_calls == 5 + len(context_pages) + len(rereads) + 1
    asyncio.run(scenario())


def test_complete_native_request_and_actual_ollama_body_enforce_byte_limit() -> None:
    """原生 ModelRequest 与 Ollama 最终工具载荷都按 UTF-8 字节限额检查。"""
    from model_gateway.admission import ModelResourceAdmission
    from model_gateway.native import NativeModelGateway
    from model_gateway.providers.contracts import ModelProviderCompiledContract

    async def scenario() -> None:
        settings = build_model_provider_settings(provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
            timeout_seconds=1.0, temperature=0.1, provider_options={
                "endpoint_url": "http://model.invalid/api/chat", "model_id": "model_unit",
                "allowed_hosts": "model.invalid", "allowed_ip_cidrs": "10.0.0.0/8"})
        profile = compile_ollama_model_provider_profile(settings)
        client = _FakeSafeUpstreamClient({})
        provider = OllamaNativeHttpModelProvider(profile, client)
        gateway = NativeModelGateway(provider=provider, contract=ModelProviderCompiledContract(
            provider_ref=profile.provider_ref, model_config_ref=profile.model_config_ref,
            resource_ref=profile.resource_ref, timeout_seconds=profile.timeout_seconds,
            temperature=profile.temperature), admission=ModelResourceAdmission(),
            new_ref=lambda kind: kind + "_" + "a" * 32)

        too_large = ModelRequest(trace_id="trace_large", messages=(
            ModelMessage(role=MessageRole.USER, content_text="原文" * 1000),), max_input_bytes=1024)
        with pytest.raises(ModelInputTooLarge):
            gateway.validate_request(too_large)

        normal = ModelRequest(trace_id="trace_fits", messages=(
            ModelMessage(role=MessageRole.USER, content_text="正常原生请求"),))
        compiled = gateway._compile(normal)
        limited = replace(normal, max_input_bytes=1)
        provider_request = replace(compiled, native_request=limited)
        with pytest.raises(ModelInputTooLarge):
            await provider.generate(provider_request)
        assert not client.calls

    asyncio.run(scenario())
