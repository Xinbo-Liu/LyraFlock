"""密集数值观察经原生 ModelRequest 分页；回读只引用唯一原日志并重查授权。"""

import asyncio
import json
from dataclasses import asdict, replace
from datetime import timedelta
from hashlib import sha256
from math import ceil

import pytest
from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import JsonValue
from agent_contracts.knowledge.evidence import ByteRangeV1, EvidenceBundle, GroundedGenerationInputV1
from agent_contracts.knowledge.reauthorization import (
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
    KnowledgeReauthorizedEvidenceV1,
)
from agent_contracts.runtime.native_model import ModelRequest
from agent_contracts.tasks.models import TaskFinish, TaskObservation
from agent_contracts.tasks.sources import TaskSourceBinding
from agent_runtime.errors import ModelInputTooLarge
from agent_runtime.state import RuntimeLimits
from app.application.tasks.models import TaskRun, TaskState
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.runner import TaskRunner
from knowledge_base.application.agent_tools.evidence import search_evidence_observation
from knowledge_base.application.query.facts import SourceNumericExtractorV1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _Query, _uuid
from tests.unit.knowledge_base.agent_tools.reading_support import _ReadingWorld, _setup
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _request
from tests.unit.tasks.support import (
    CITATION,
    Authorization,
    ScriptModel,
    ScriptResult,
    Tool,
    call_arguments,
    model_calls,
    model_observations,
    native_tool_turn,
    saved_calls,
    setup_run,
    task_answer_turns,
)

_OBSERVATION = TypeAdapter(TaskObservation)


def _validate_request_bytes(request: ModelRequest) -> None:
    """核对运行时实际交给端口的完整 UTF-8 请求不超过本轮冻结上限。"""
    payload = json.dumps(asdict(request), ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(payload) > request.max_input_bytes:
        raise ModelInputTooLarge("model_context_capacity_exhausted")


def _dense_search_observation(*, per_source_limit: int | None = None) -> TaskObservation:
    """十二条合法短数值证据使用真实提取器及正式任务检索投影。"""
    query = _Query(change_before_write=False)
    body = " ".join(str(index) for index in range(100))
    evidence = tuple(
        replace(
            query.evidence[0],
            evidence_unit_ref=_uuid(1000 + index),
            content=body,
            content_digest="sha256:" + sha256(body.encode()).hexdigest(),
            citation_id=f"CIT-{index + 1:02}",
            evidence_fact_refs=(f"fact_{index}",),
        )
        for index in range(12)
    )
    bundle = EvidenceBundle("sha256:" + "1" * 64, evidence, 12 * 200)
    numeric = SourceNumericExtractorV1().extract(
        bundle, native_sources={query.materials[0].material_ref: ("sha256:" + "2" * 64, ImportMediaTypeV1.DOCX.value)}
    )
    generation = GroundedGenerationInputV1("核对数值", bundle, numeric)
    allowed = KnowledgeReauthorizationResultV1(
        KnowledgeReauthorizationStatus.ALLOWED,
        _uuid(1),
        _uuid(6),
        1,
        _NOW,
        query.materials[0].authorization_expiry,
        (query.materials[0],),
        tuple(
            KnowledgeReauthorizedEvidenceV1(
                query.materials[0],
                item.evidence_unit_ref,
                "sha256:" + "3" * 64,
                item.content_digest,
                ByteRangeV1(0, len(body.encode())),
            )
            for item in evidence
        ),
        (),
        None,
    )
    return search_evidence_observation(
        bundle, generation, allowed, _request().knowledge_scope, "search_dense", per_source_limit=per_source_limit
    )


def test_source_overview_records_only_the_returned_original_and_its_facts() -> None:
    result = _dense_search_observation(per_source_limit=1)
    assert len(_dense_search_observation(per_source_limit=3).citations) == 3
    citation, = result.citations
    facts = result.data["numeric_facts"]
    assert isinstance(facts, list) and len(facts) == 100
    assert all(isinstance(fact, dict) and fact["citation_id"] == citation.citation_id for fact in facts)
    assert {item.source_ref for item in result.citations} == set(result.source_refs)
    assert len(result.source_bindings) == 1 and "per_source_limit" in result.text


def _assert_numeric_directory(visible: ModelObservation, facts: list[JsonValue]) -> None:
    """模型目录连续覆盖原记录且关联真实引文；完整记录由显式回读验证。"""
    assert visible.observation_ref and "numeric_facts" not in visible.data
    assert visible.data["numeric_fact_read"] == {"observation_ref": visible.observation_ref,
                                                 "component": "data", "data_path": ["numeric_facts"]}
    pages = visible.data["numeric_fact_pages"]
    assert isinstance(pages, list) and pages
    covered = 0
    for page in pages:
        assert isinstance(page, dict) and page["start"] == covered
        limit = page["limit"]
        assert type(limit) is int and limit > 0
        selected = facts[covered:covered + limit]
        assert len(selected) == limit
        assert all(isinstance(fact, dict) and fact["citation_id"] == page["citation_id"] for fact in selected)
        assert any(item.citation_id == page["citation_id"] and item.quote for item in visible.citations)
        covered += limit
    assert covered == len(facts)


@pytest.mark.parametrize("kind", ("read", "search", "dense_unit"))
def test_dense_numeric_observation_can_be_indexed_and_read_in_complete_record_pages(kind: str) -> None:
    """真实工具观察按完整事实记录分页；原文日志唯一，页结果只保存回读收据。"""

    async def scenario() -> None:
        if kind in {"read", "dense_unit"}:
            body = " ".join(str(index) for index in range(200 if kind == "dense_unit" else 100))
            count = 1 if kind == "dense_unit" else 20
            tool, context, _ = _setup(_ReadingWorld(nodes=count, bodies=(body,) * count))
            original = await tool.execute({}, context)
        else:
            original = _dense_search_observation()
        raw_facts = original.data["numeric_facts"]
        assert isinstance(raw_facts, list) and len(raw_facts) >= (200 if kind == "dense_unit" else 1200)
        facts: list[JsonValue] = raw_facts
        assert len(original.text) < 16000
        seen: list[JsonValue] = []
        page_count = 0

        async def dense(_context: TaskToolContext) -> TaskObservation:
            return replace(original, tool_ref="knowledge.search")

        def respond(request: ModelRequest) -> ScriptResult:
            nonlocal page_count
            searches = model_calls(request, "knowledge.search")
            if not searches:
                return native_tool_turn(("knowledge.search", {}))
            rereads = model_calls(request, "task.observe")
            if not rereads:
                (visible,) = model_observations(request, "knowledge.search")[-1:]
                _assert_numeric_directory(visible, facts)
                return native_tool_turn(
                    (
                        "task.observe",
                        {
                            "observation_ref": visible.observation_ref,
                            "component": "data",
                            "data_path": ["numeric_facts"],
                            "start": 0,
                            "limit": 128,
                        },
                    )
                )

            (page,) = model_observations(request, "task.observe")[-1:]
            view = page.view
            assert view is not None and view.component == "data" and view.total == len(facts)
            selected = page.data["numeric_facts"]
            assert isinstance(selected, list) and selected
            assert selected == facts[view.start : view.end_exclusive]
            page_count += 1
            seen.extend(selected)
            assert store.runs[run.task_ref].state is TaskState.RUNNING
            assert store.runs[run.task_ref].claim_ref is not None
            if view.end_exclusive < view.total:
                return native_tool_turn(
                    (
                        "task.observe",
                        {
                            "observation_ref": view.original_observation_ref,
                            "component": "data",
                            "data_path": ["numeric_facts"],
                            "start": view.end_exclusive,
                            "limit": 128,
                        },
                    )
                )
            return task_answer_turns(
                TaskFinish(answer=f"全部数值已逐页核对。[^{original.citations[0].citation_id}]",
                           citation_ids=(original.citations[0].citation_id,))
            )

        real_tool = Tool(dense)
        model = ScriptModel(*(respond for _ in range(64)), request_validator=_validate_request_bytes)
        limit = 1_000_000
        runner, store, _, _, run = await setup_run(
            model, tool=real_tool, limits=RuntimeLimits(input_bytes=limit)
        )
        finished = await runner.run(run)
        expected_pages = ceil(len(facts) / 128)
        assert finished.state is TaskState.COMPLETED and finished.result
        assert finished.round.model_calls == 1 + expected_pages + 2
        assert seen == facts and real_tool.calls == 1 and page_count == expected_pages
        saved = next(
            step for step, call in saved_calls(store.journal[run.task_ref]) if call.tool_ref == "knowledge.search"
        )
        last = facts[-1]
        assert isinstance(last, dict) and isinstance(last["fact_ref"], str)
        assert saved.result_json is not None and last["fact_ref"] in saved.result_json
        rereads = [step for step, call in saved_calls(store.journal[run.task_ref]) if call.tool_ref == "task.observe"]
        assert len(rereads) == expected_pages
        assert all(step.result_json and len(step.result_json.encode()) < 2048 for step in rereads)
        assert all(step.result_json and last["fact_ref"] not in step.result_json for step in rereads)
        assert all(step.state != "unknown" for step in store.journal[run.task_ref])

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ("read", "search"))
def test_dense_product_observation_can_read_last_requested_facts(kind: str) -> None:
    """模型按用户指定窗口读取末尾事实；不得重查或把窗口外记录冒称已读。"""

    async def scenario() -> None:
        if kind == "read":
            body = " ".join(str(index) for index in range(100))
            tool, context, _ = _setup(_ReadingWorld(nodes=20, bodies=(body,) * 20))
            original = await tool.execute({}, context)
        else:
            original = _dense_search_observation()
        raw_facts = original.data["numeric_facts"]
        assert isinstance(raw_facts, list) and len(raw_facts) >= 1200
        facts: list[JsonValue] = raw_facts
        seen_requests: list[ModelRequest] = []

        async def dense(_context: TaskToolContext) -> TaskObservation:
            return replace(original, tool_ref="knowledge.search")

        def respond(request: ModelRequest) -> ScriptResult:
            seen_requests.append(request)
            searches = model_calls(request, "knowledge.search")
            rereads = model_calls(request, "task.observe")
            if not searches:
                return native_tool_turn(("knowledge.search", {}))
            if not rereads:
                (visible,) = model_observations(request, "knowledge.search")[-1:]
                _assert_numeric_directory(visible, facts)
                return native_tool_turn(
                    (
                        "task.observe",
                        {
                            "observation_ref": visible.observation_ref,
                            "component": "data",
                            "data_path": ["numeric_facts"],
                            "start": len(facts) - 20,
                            "limit": 20,
                        },
                    )
                )
            (page,) = model_observations(request, "task.observe")[-1:]
            assert page.view and page.view.start == len(facts) - 20 and page.view.end_exclusive == len(facts)
            assert page.data["numeric_facts"] == facts[-20:]
            assert page.source_refs == original.source_refs
            assert all('"source_bindings"' not in message.content_text for message in request.messages)
            last = facts[-1]
            assert isinstance(last, dict) and isinstance(last["citation_id"], str)
            assert last["citation_id"] in {item.citation_id for item in page.citations}
            return task_answer_turns(
                TaskFinish(
                    answer=f"已核对用户指定的末尾数值，其余记录尚未逐项核对。[^{last['citation_id']}]",
                    citation_ids=(last["citation_id"],)
                )
            )

        real_tool = Tool(dense)
        model = ScriptModel(*(respond for _ in range(6)), request_validator=_validate_request_bytes)
        runner, store, _, _, run = await setup_run(
            model, tool=real_tool, limits=RuntimeLimits(input_bytes=1_000_000)
        )
        finished = await runner.run(run)
        assert finished.state is TaskState.COMPLETED and finished.round.model_calls == 4
        assert real_tool.calls == 1 and len(seen_requests) == 3
        saved = next(
            step for step, call in saved_calls(store.journal[run.task_ref]) if call.tool_ref == "knowledge.search"
        )
        assert saved.result_json
        raw = _OBSERVATION.validate_json(saved.result_json)
        assert raw.data["numeric_facts"] == facts and raw.source_bindings == original.source_bindings
        reread = next(
            step for step, call in saved_calls(store.journal[run.task_ref]) if call.tool_ref == "task.observe"
        )
        assert reread.result_json and len(reread.result_json.encode()) < 2048

    asyncio.run(scenario())


def test_one_record_can_be_read_whole_then_its_nested_value_paged() -> None:
    """先读一个完整记录，再显式定位其中字符串页；来源日志不被改写。"""

    async def scenario() -> None:
        body = "大" * 22000
        original = TaskObservation(
            tool_ref="knowledge.search",
            status="success",
            text="已取得一条原记录。",
            data={"records": [{"description": body, "count": 1}]},
            citations=(CITATION,),
            source_refs=(CITATION.source_ref,),
        )

        async def record(_context: TaskToolContext) -> TaskObservation:
            return original

        def respond(request: ModelRequest) -> ScriptResult:
            searches = model_calls(request, "knowledge.search")
            rereads = model_calls(request, "task.observe")
            if not searches:
                return native_tool_turn(("knowledge.search", {}))
            if not rereads:
                (visible,) = model_observations(request, "knowledge.search")[-1:]
                assert visible.observation_ref
                return native_tool_turn(
                    (
                        "task.observe",
                        {
                            "observation_ref": visible.observation_ref,
                            "component": "data",
                            "data_path": ["records"],
                            "start": 0,
                            "limit": 1,
                        },
                    )
                )
            (page,) = model_observations(request, "task.observe")[-1:]
            if len(rereads) == 1:
                assert page.view and page.view.data_path == ("records",)
                assert page.view.start == 0 and page.view.end_exclusive == 1
                assert page.data == {"records": [{"description": body, "count": 1}]}
                return native_tool_turn(
                    (
                        "task.observe",
                        {
                            "observation_ref": page.view.original_observation_ref,
                            "component": "data",
                            "data_path": ["records", 0, "description"],
                            "start": 0,
                            "limit": 128,
                        },
                    )
                )
            if len(rereads) == 2:
                assert page.view and page.view.data_path == ("records", 0, "description")
                assert page.view.start == 0 and page.view.end_exclusive == 128 and page.view.total == len(body)
                assert page.data == {"value": body[:128]}
                return native_tool_turn(
                    (
                        "task.observe",
                        {
                            "observation_ref": page.view.original_observation_ref,
                            "component": "citations",
                            "start": 0,
                            "limit": 1,
                        },
                    )
                )
            assert [(item.citation_id, item.quote) for item in page.citations] == [
                (CITATION.citation_id, CITATION.quote)]
            return task_answer_turns(
                TaskFinish(answer=f"已读取记录说明的前128字，其余内容尚未读取。[^{CITATION.citation_id}]",
                           citation_ids=(CITATION.citation_id,))
            )

        model = ScriptModel(*(respond for _ in range(8)), request_validator=_validate_request_bytes)
        real_tool = Tool(record)
        runner, store, _, _, run = await setup_run(model, tool=real_tool)
        finished = await runner.run(run)
        assert finished.state is TaskState.COMPLETED and finished.round.model_calls == 6 and real_tool.calls == 1
        saved = next(
            step for step, call in saved_calls(store.journal[run.task_ref]) if call.tool_ref == "knowledge.search"
        )
        assert saved.result_json and body in saved.result_json

    asyncio.run(scenario())


@pytest.mark.parametrize("revoke_after_restart", (False, True))
def test_reread_receipt_restart_resolves_original_evidence_and_rechecks_authorization(
    revoke_after_restart: bool,
) -> None:
    """回读收据恢复原页、原调用和预算；当前撤权时不再向模型派发。"""

    async def scenario() -> None:
        original = _dense_search_observation()
        raw_facts = original.data["numeric_facts"]
        assert isinstance(raw_facts, list)
        facts: list[JsonValue] = raw_facts
        last = facts[-1]
        assert isinstance(last, dict) and isinstance(last["citation_id"], str)
        original_citation = last["citation_id"]

        async def source(_context: TaskToolContext) -> TaskObservation:
            return original

        def initial_reply(request: ModelRequest) -> ScriptResult:
            searches, rereads = model_calls(request, "knowledge.search"), model_calls(request, "task.observe")
            if not searches:
                return native_tool_turn(("knowledge.search", {}))
            if not rereads:
                (visible,) = model_observations(request, "knowledge.search")[-1:]
                assert visible.observation_ref
                return native_tool_turn(
                    (
                        "task.observe",
                        {
                            "observation_ref": visible.observation_ref,
                            "component": "data",
                            "data_path": ["numeric_facts"],
                            "start": len(facts) - 20,
                            "limit": 20,
                        },
                    )
                )
            (page,) = model_observations(request, "task.observe")[-1:]
            assert page.view and page.view.start == len(facts) - 20
            assert page.data["numeric_facts"] == facts[-20:]
            return task_answer_turns(TaskFinish(answer=f"恢复后已核对指定末尾事实。[^{original_citation}]",
                                               citation_ids=(original_citation,)))

        model, real_tool = ScriptModel(*(initial_reply for _ in range(4))), Tool(source)
        runner, store, _, clock, run = await setup_run(
            model, tool=real_tool, limits=RuntimeLimits(input_bytes=1_000_000)
        )

        class InterruptAfterReceipt(Authorization):
            """回读收据写入内存 journal 后、下个模型调用前模拟进程中断。"""

            async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
                if sum(step.kind == "tool" and step.state == "completed" for step in store.journal[run.task_ref]) >= 2:
                    raise asyncio.CancelledError
                await super().authorize(run, source_bindings=source_bindings)

        runner.authorization = InterruptAfterReceipt()
        with pytest.raises(asyncio.CancelledError):
            await runner.run(run)
        journal = store.journal[run.task_ref]
        reread = next(step for step, call in saved_calls(journal) if call.tool_ref == "task.observe")
        assert reread.result_json and len(reread.result_json.encode()) < 2048
        assert _OBSERVATION.validate_json(reread.result_json).reread_of is not None
        clock.now += timedelta(seconds=46)

        class CurrentAuthorization(Authorization):
            """领取原轮后再次核对当前来源，撤权时阻止恢复页进入模型。"""

            async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
                if revoke_after_restart and run.state is TaskState.RUNNING:
                    self.allowed = False
                await super().authorize(run, source_bindings=source_bindings)

        resumed_model = ScriptModel(initial_reply, request_validator=_validate_request_bytes)
        authorization = CurrentAuthorization()
        resumed = TaskRunner(store, resumed_model, runner.tools, authorization, clock=clock)
        result = await resumed.run(run)
        assert authorization.calls and all(authorization.calls)
        assert result.state is (TaskState.REVOKED if revoke_after_restart else TaskState.COMPLETED)
        assert len(resumed_model.requests) == (0 if revoke_after_restart else 2) and real_tool.calls == 1
        assert result.round.deadline_at == run.round.deadline_at
        assert result.round.model_calls == (2 if revoke_after_restart else 4)
        if not revoke_after_restart:
            (page,) = model_observations(resumed_model.requests[0], "task.observe")[-1:]
            assert page.view and page.view.start == len(facts) - 20 and page.data["numeric_facts"] == facts[-20:]

    asyncio.run(scenario())


@pytest.mark.parametrize("component,field", (
    ("text", "quote"), ("citations", "quote"), ("citations", "interpretation")))
def test_long_source_page_keeps_exact_cursor_quote_and_original_call(component: str, field: str) -> None:
    """原文和模型解读按字段分页，保留原引用身份与唯一原始日志。"""

    async def scenario() -> None:
        quote = "甲乙" * 7500
        query = "问" * 16000
        original = TaskObservation(
            tool_ref="knowledge.search",
            status="success",
            text=quote,
            citations=(replace(CITATION, quote=quote if field == "quote" else None,
                               interpretation=quote if field == "interpretation" else "模型观察"),),
            source_refs=(CITATION.source_ref,),
        )
        segments: list[str] = []

        async def long_source(_context: TaskToolContext) -> TaskObservation:
            return original

        def respond(request: ModelRequest) -> ScriptResult:
            searches, rereads = model_calls(request, "knowledge.search"), model_calls(request, "task.observe")
            if not searches:
                return native_tool_turn(("knowledge.search", {"query": query}))
            if not rereads:
                (visible,) = model_observations(request, "knowledge.search")[-1:]
                assert visible.observation_ref and call_arguments(searches[0]) == {"query": query}
                return native_tool_turn(
                    (
                        "task.observe",
                        {
                            "observation_ref": visible.observation_ref,
                            "component": component,
                            "data_path": [0, field] if component == "citations" else [],
                            "start": 0,
                            "limit": 8000,
                        },
                    )
                )
            (page,) = model_observations(request, "task.observe")[-1:]
            assert page.view and page.view.start == sum(map(len, segments)) and page.view.total == len(quote)
            assert call_arguments(searches[0]) == {"query": query}
            segment = page.text if component == "text" else getattr(page.citations[0], field)
            if component == "text":
                assert all(item.quote is None and item.interpretation is None for item in page.citations)
            elif field == "quote":
                assert page.citations[0].interpretation is None
            else:
                assert page.citations[0].quote is None
            assert segment and segment == quote[page.view.start : page.view.end_exclusive]
            assert len(segment) < len(quote)
            segments.append(segment)
            if len(segments) == 2:
                return task_answer_turns(
                    TaskFinish(answer=f"已核对两段原文；其余内容仍可继续回读。[^{CITATION.citation_id}]",
                               citation_ids=(CITATION.citation_id,))
                )
            return native_tool_turn(
                (
                    "task.observe",
                    {
                        "observation_ref": page.view.original_observation_ref,
                        "component": component,
                        "data_path": [0, field] if component == "citations" else [],
                        "start": page.view.end_exclusive,
                        "limit": 8000,
                    },
                )
            )

        model = ScriptModel(*(respond for _ in range(8)), request_validator=_validate_request_bytes)
        runner, store, _, _, run = await setup_run(
            model, tool=Tool(long_source), limits=RuntimeLimits(input_bytes=1_000_000)
        )
        finished = await runner.run(run)
        assert finished.state is TaskState.COMPLETED and finished.round.model_calls == 5
        assert "".join(segments) == quote[: sum(map(len, segments))]
        saved = next(
            step for step, call in saved_calls(store.journal[run.task_ref]) if call.tool_ref == "knowledge.search"
        )
        assert saved.result_json and quote in saved.result_json and query in saved.input_json

    asyncio.run(scenario())
