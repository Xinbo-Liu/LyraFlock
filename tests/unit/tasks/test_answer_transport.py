"""正文 SSE 的发送前错误、逐帧授权、终态与有界慢连接。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import cast
from unittest.mock import create_autospec

import httpx2 as httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect
from starlette.types import Message

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.observability.diagnostics import DiagnosticEvent, project_diagnostic_metadata_v1
from agent_contracts.observability.http import HttpFailureStage
from agent_contracts.runtime.model_output import emit_model_content
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from app import answer_stream_transport as task_answer_stream
from app.application.auth.session import SessionAuthorizationError
from app.application.tasks import answer_draft
from app.application.tasks.answer_stream import AnswerStreamHead, AnswerStreamPage, stream_cursor, text_frames
from app.application.tasks.errors import TaskAuthorizationDenied, TaskStreamCursorExpired
from app.application.tasks.models import TaskState
from app.application.tasks.ports import TaskReadGuard
from app.http.request_state import http_failure
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.task_store.answer_stream import read_answer, validate_answer_streams
from app.request_contracts import ApiRequestError
from app.schemas.response import ErrorCode
from app.schemas.task_stream import AnswerEventKind, TaskAnswerStreamEvent
from business_workbench.accounts import AccountError, AccountService
from business_workbench.security import register_account_routes
from business_workbench.tasks import answer_stream_response
from tests.unit.tasks.support import ScriptModel, native_assistant_turn, setup_run


def event(sequence: int, kind: AnswerEventKind = "answer.started", text: str | None = None) -> TaskAnswerStreamEvent:
    """用正式事件模型构造已提交的固定轮次帧。"""
    return TaskAnswerStreamEvent(event_id=stream_cursor("task_test", 1, sequence), task_ref="task_test",
        round_number=1, sequence=sequence, event_type=kind,
        draft_ref="draft_test" if kind.startswith("answer.") else None, delta_text=text,
        state="completed" if kind == "round.finished" else None,
        created_at=datetime(2026, 10, 23, tzinfo=UTC))


def request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/business-workbench-api/v1/tasks/task_test/rounds/1/stream",
            "headers": [],
        }
    )


async def changed_head(cursor: str | None) -> AnswerStreamHead:
    """已有传输用例始终进入正文读取；空流行为由独立用例控制。"""
    return AnswerStreamHead(True, False)


@pytest.mark.parametrize("corruption", (
    pytest.param(None, id="complete"), "duplicate_state", "missing_null", "scope", "sequence", "cursor", "invalid_json",
))
def test_persisted_answer_event_is_complete_before_stream_headers(corruption: str | None) -> None:
    """持久事件绑定 SQL 身份；坏帧在响应头前作为内部错误失败，完整空值和时间不变。"""
    original = event(1, "round.finished").model_copy(update={
        "created_at": datetime(2026, 10, 23, 12, 34, 56, 123456, tzinfo=timezone(timedelta(hours=5, minutes=45))),
    })
    document = original.model_dump(mode="json")
    if corruption == "missing_null":
        del document["delta_text"]
    elif corruption == "scope":
        document.update(task_ref="task_other", round_number=2, event_id=stream_cursor("task_other", 2, 1))
    elif corruption == "sequence":
        document.update(sequence=2, event_id=stream_cursor("task_test", 1, 2))
    elif corruption == "cursor":
        document["event_id"] = stream_cursor("task_other", 1, 1)
    raw = dumps_canonical_json(document)
    if corruption == "duplicate_state":
        raw = raw.replace('"state":"completed"', '"state":"completed","state":"failed"')
    elif corruption == "invalid_json":
        raw = raw[:-1]
    head = {"task_ref": "task_test", "round_number": 1, "next_sequence": 2,
            "minimum_sequence": 1, "text_chars": 0, "closed": 1, "draft_ref": None}
    row = {"sequence": 1, "event_json": raw}
    connection = create_autospec(PostgresTransaction, instance=True, spec_set=True)
    connection.fetch_one.return_value = head
    connection.fetch_all.return_value = [row]

    async def scenario() -> None:
        async def read(cursor: str | None) -> AnswerStreamPage:
            return await read_answer(connection, "task_test", 1, cursor)

        if corruption is None:
            page = await read(None)
            assert page == AnswerStreamPage((original,), True)
            assert dumps_canonical_json(page.events[0].model_dump(mode="json")) == raw
            connection.fetch_all.side_effect = ([head], [row])
            await validate_answer_streams(connection)
        else:
            with pytest.raises(RuntimeError, match="^task_snapshot_invalid$"):
                await answer_stream_response(request(), "task_test", 1, None, read, changed_head)
        connection.execute.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("character", ["é", "中", "😀"])
def test_stream_frames_keep_multibyte_characters_at_the_byte_limit(character: str) -> None:
    """紧邻字节上限的码点留在下一帧，后续正文不丢失或重复。"""
    size = len(character.encode("utf-8"))
    body = "a" * 4095 + character + "z" * 4096
    assert text_frames(body) == ("a" * 4095, character + "z" * (4096 - size), "z" * size)


def test_markdown_runner_frames_reach_sse_before_model_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实发布、journal 和 SSE 接线逐批交付；模型替身等待消费确认，存储使用内存端口。"""
    tick = [2.0]
    monkeypatch.setattr(answer_draft, "monotonic", lambda: tick[0])
    parts = (
        "## 方案\n\n**预算**说明：" + "公开内容。" * 80,
        "\n\n- 分项说明：" + "公开内容。" * 50 + "\n\n独立说明。" + "公开内容。" * 20,
        "\n\n[公开依据](https://example.test/) " + "公开内容。" * 80,
    )
    body = "".join(parts)

    async def scenario() -> None:
        delivered = [asyncio.Event() for _ in parts]
        deltas: list[str] = []
        returned = False
        terminal = False

        class StreamingModel(ScriptModel):
            async def generate_turn(self, incoming: ModelRequest) -> ModelTurn:
                nonlocal returned
                self.requests.append(incoming)
                for part, acknowledged in zip(parts, delivered, strict=True):
                    tick[0] += 0.11
                    await emit_model_content(part)
                    await acknowledged.wait()
                returned = True
                return native_assistant_turn(body)

        model = StreamingModel()
        runner, store, _, _, run = await setup_run(model)

        async def read(cursor: str | None) -> AnswerStreamPage:
            inspected, bindings = await store.inspect_sources(run.owner, run.task_ref, through_round=run.round.number)
            guard = TaskReadGuard.capture(inspected, bindings, through_round=run.round.number)
            return await store.read_answer_stream(guard, run.round.number, cursor)

        async def probe(cursor: str | None) -> AnswerStreamHead:
            return store.stream.probe(run.task_ref, run.round.number, cursor)

        async def send(message: Message) -> None:
            nonlocal terminal
            for line in message.get("body", b"").decode().splitlines():
                if not line.startswith("data: "):
                    continue
                frame = json.loads(line[6:])
                assert frame["event_type"] != "stream.error"
                if frame["event_type"] == "answer.delta":
                    deltas.append(frame["delta_text"])
                    published = "".join(deltas)
                    assert body.startswith(published)
                    for acknowledged, marker in zip(delivered, ("预算", "分项说明", "公开依据"), strict=True):
                        if not acknowledged.is_set() and marker in published:
                            assert not returned
                            assert store.runs[run.task_ref].state is TaskState.RUNNING
                            acknowledged.set()
                terminal |= frame["event_type"] == "round.finished"

        response = await answer_stream_response(request(), run.task_ref, run.round.number, None, read, probe)
        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
            group.create_task(response.stream_response(send))
            worker = group.create_task(runner.run(run))
        result = worker.result()
        assert all(acknowledged.is_set() for acknowledged in delivered) and terminal
        assert len(deltas) >= 3 and result.state is TaskState.COMPLETED
        assert result.result is not None and result.result.text == body
        assert result.round.model_calls == 1 and result.round.tool_calls == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["event", "revocation", "heartbeat"])
def test_idle_stream_probes_without_reloading_sources_and_reauthorizes_on_heartbeat(
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    """空流等待只探测流头；出现正文或到达心跳时重新授权，撤权不能被空等掩盖。"""
    observed: list[DiagnosticEvent] = []
    monkeypatch.setattr(task_answer_stream, "emit_diagnostic", observed.append)

    async def scenario() -> None:
        now, reads, probes = 0.0, 0, 0
        sent: list[Message] = []

        async def sleep(seconds: float) -> None:
            nonlocal now
            now += seconds

        async def read(cursor: str | None) -> AnswerStreamPage:
            nonlocal reads
            reads += 1
            if reads <= 2 or (change == "heartbeat" and reads == 3):
                return AnswerStreamPage((), False)
            if change == "revocation":
                raise TaskAuthorizationDenied("revoked")
            return AnswerStreamPage((event(1, "round.finished"),), True)

        async def probe(cursor: str | None) -> AnswerStreamHead:
            nonlocal probes
            probes += 1
            return AnswerStreamHead((change == "event" and probes == 6)
                                    or (change == "heartbeat" and reads >= 3), False)

        async def send(message: Message) -> None:
            sent.append(message)

        monkeypatch.setattr(task_answer_stream, "monotonic", lambda: now)
        monkeypatch.setattr(asyncio, "sleep", sleep)
        response = await answer_stream_response(request(), "task_test", 1, None, read, probe)
        await response.stream_response(send)
        assert reads == (4 if change == "heartbeat" else 3)
        assert probes == 6 if change == "event" else 10 <= now <= 10.2 + 1e-9
        body = b"".join(item.get("body", b"") for item in sent).decode()
        assert ("PERMISSION_DENIED" if change == "revocation" else "round.finished") in body
        assert len(observed) == 1
        context = project_diagnostic_metadata_v1(observed[0].context)
        assert context["sse_heartbeat_count"] == (1 if change == "heartbeat" else 0)
        assert context["sse_frame_count"] == (2 if change == "heartbeat" else 1)
        assert context["end_reason"] == ("stream_error" if change == "revocation" else "terminal")
        assert observed[0].status == ("failed" if change == "revocation" else "completed")
        assert "first_delta_send_ms" not in context

    asyncio.run(scenario())


def test_stream_reauthorizes_after_send_and_does_not_replay_stale_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """发送一帧后撤权，预先读取的下一帧不得继续公开。"""
    observed: list[DiagnosticEvent] = []
    monkeypatch.setattr(task_answer_stream, "emit_diagnostic", observed.append)

    async def scenario() -> None:
        allowed = True
        sent: list[Message] = []

        async def read(cursor: str | None) -> AnswerStreamPage:
            if not allowed:
                raise TaskAuthorizationDenied("revoked")
            return AnswerStreamPage((event(1), event(2, "answer.delta", "受限正文")), False)

        response = await answer_stream_response(request(), "task_test", 1, None, read, changed_head)

        async def send(message: Message) -> None:
            nonlocal allowed
            sent.append(message)
            if message["type"] == "http.response.body":
                allowed = False

        await response.stream_response(send)
        body = b"".join(item.get("body", b"") for item in sent).decode()
        assert "answer.started" in body and "stream.error" in body and "PERMISSION_DENIED" in body
        assert "受限正文" not in body and "answer.delta" not in body
        assert body.count("id: ") == 1
        assert len(observed) == 1 and observed[0].status == "failed"
        context = project_diagnostic_metadata_v1(observed[0].context)
        assert context["end_reason"] == "stream_error" and context["sse_frame_count"] == 2
        assert context["sse_delta_frame_count"] == 0 and "first_delta_send_ms" not in context

    asyncio.run(scenario())


def test_stream_cursor_failure_is_raised_before_headers() -> None:
    """过期游标在返回 StreamingResponse 之前抛出，由路由发送普通 HTTP 410。"""
    async def scenario() -> None:
        async def read(cursor: str | None) -> AnswerStreamPage:
            raise TaskStreamCursorExpired("compacted")

        with pytest.raises(TaskStreamCursorExpired, match="compacted"):
            await answer_stream_response(request(), "task_test", 1, "old_cursor", read, changed_head)

    asyncio.run(scenario())


@pytest.mark.parametrize("during_probe", [False, True])
@pytest.mark.parametrize("revoked", [False, True])
def test_live_stream_reauthorizes_after_compaction_and_delivers_terminal(during_probe: bool, revoked: bool) -> None:
    """只有游标回收才能重新读取。撤权异常即使由游标回收触发也必须立即结束。"""
    async def scenario() -> None:
        sent: list[Message] = []
        compacted = False
        reauthorized = 0

        def expire() -> None:
            if revoked:
                raise TaskAuthorizationDenied("revoked") from TaskStreamCursorExpired("compacted")
            raise TaskStreamCursorExpired("compacted")

        async def read(cursor: str | None) -> AnswerStreamPage:
            nonlocal reauthorized
            if compacted:
                if cursor:
                    if during_probe:
                        return AnswerStreamPage((), False)
                    expire()
                reauthorized += 1
                return AnswerStreamPage((event(3, "round.finished"),), True)
            return AnswerStreamPage((event(1),), False)

        async def probe(cursor: str | None) -> AnswerStreamHead:
            assert cursor and compacted
            expire()
            raise AssertionError("expired cursor must not return a head")

        async def send(message: Message) -> None:
            nonlocal compacted
            sent.append(message)
            if message["type"] == "http.response.body":
                compacted = True

        response = await answer_stream_response(request(), "task_test", 1, None, read, probe)
        await response.stream_response(send)
        body = b"".join(item.get("body", b"") for item in sent).decode()
        assert body.count("event: answer.started\n") == 1
        if revoked:
            assert not reauthorized and "PERMISSION_DENIED" in body and "round.finished" not in body
        else:
            assert reauthorized == 1 and "round.finished" in body and "stream.error" not in body

    asyncio.run(scenario())


@pytest.mark.parametrize("blocked_stage", ["headers", "body"])
def test_slow_stream_send_closes_reader_without_controlling_task(
    monkeypatch: pytest.MonkeyPatch, blocked_stage: str,
) -> None:
    """慢发送关闭正文迭代器；响应头发送未完成时不补正文，并保留超时。"""
    monkeypatch.setattr(task_answer_stream, "_SEND_SECONDS", 0.01)
    observed: list[DiagnosticEvent] = []
    monkeypatch.setattr(task_answer_stream, "emit_diagnostic", observed.append)

    async def scenario() -> None:
        reads = 0
        response_started = False
        attempted: list[str] = []

        async def read(cursor: str | None) -> AnswerStreamPage:
            nonlocal reads
            reads += 1
            return AnswerStreamPage((event(1),), False)

        response = await answer_stream_response(request(), "task_test", 1, None, read, changed_head)

        async def send(message: Message) -> None:
            nonlocal response_started
            attempted.append(message["type"])
            if message["type"] == "http.response.start":
                if blocked_stage == "headers":
                    await asyncio.Event().wait()
                response_started = True
            else:
                if not response_started:
                    raise RuntimeError("response_body_before_start")
                await asyncio.Event().wait()

        if blocked_stage == "headers":
            with pytest.raises(TimeoutError):
                await response.stream_response(send)
            assert attempted == ["http.response.start"] and reads == 1
        else:
            await response.stream_response(send)
            assert attempted == ["http.response.start", "http.response.body", "http.response.body"] and reads == 2
        with pytest.raises(StopAsyncIteration):
            await anext(aiter(response.body_iterator))
        assert len(observed) == 1 and observed[0].status == "failed"
        context = project_diagnostic_metadata_v1(observed[0].context)
        assert context["end_reason"] == "send_timeout"
        assert context["sse_frame_count"] == context["sse_byte_count"] == 0
        assert "first_delta_send_ms" not in context

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", [None, "clock", "first_delta_clock", "emitter"])
def test_transport_summary_counts_completed_sends_and_omits_unknown_times(
    monkeypatch: pytest.MonkeyPatch, fault: str | None,
) -> None:
    """本地发送量与首正文区间绑定实际 send；计时或诊断取消异常不能取消连接。"""
    tick = 0
    observed: list[DiagnosticEvent] = []

    def clock() -> int | None:
        if fault == "clock":
            raise asyncio.CancelledError
        if fault == "first_delta_clock" and tick == 13_000_000:
            return None
        return tick

    def emit(value: DiagnosticEvent) -> None:
        observed.append(value)
        if fault == "emitter":
            raise asyncio.CancelledError

    monkeypatch.setattr(task_answer_stream, "try_monotonic_start_ns", clock)
    monkeypatch.setattr(task_answer_stream, "emit_diagnostic", emit)

    async def scenario() -> None:
        nonlocal tick
        events = (event(1), event(2, "answer.delta", "公开正文🙂"),
                  event(3, "answer.delta", "后续文字"), event(4, "round.finished"))
        sent: list[Message] = []
        waits = iter((2, 3, 5, 7, 11, 13))
        reads = 0

        async def read(cursor: str | None) -> AnswerStreamPage:
            nonlocal reads, tick
            reads += 1
            tick += 1_000_000
            offset = 0 if cursor is None else next(i + 1 for i, item in enumerate(events) if item.event_id == cursor)
            return AnswerStreamPage(events[offset:], True)

        async def send(message: Message) -> None:
            nonlocal tick
            tick += next(waits) * 1_000_000
            sent.append(message)

        response = await answer_stream_response(request(), "task_test", 1, None, read, changed_head)
        await response.stream_response(send)
        assert reads == 5 and len(sent) == 6 and sent[-1]["more_body"] is False
        assert len(observed) == 1 and observed[0].status == "completed"
        context = project_diagnostic_metadata_v1(observed[0].context)
        assert context["phase"] == "transport_summary" and context["end_reason"] == "terminal"
        assert context["agent_task_ref"] == "task_test" and context["round_number"] == 1
        assert context["sse_frame_count"] == 4 and context["sse_delta_frame_count"] == 2
        assert context["sse_heartbeat_count"] == 0
        assert context["sse_byte_count"] == sum(len(message.get("body", b"")) for message in sent)
        assert "公开正文" not in json.dumps(context, ensure_ascii=False)
        if fault == "clock":
            assert {"duration_ms", "first_delta_send_ms", "send_wait_ms"}.isdisjoint(context)
        elif fault == "first_delta_clock":
            assert {"first_delta_send_ms", "send_wait_ms"}.isdisjoint(context)
            assert context["duration_ms"] == 45
        else:
            assert context["first_delta_send_ms"] == 12
            assert context["send_wait_ms"] == 41 and context["duration_ms"] == 45

    asyncio.run(scenario())


def test_transport_cleanup_failure_retains_exception_and_failed_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    """正文耗尽后清理失败仍传播同一异常，不能沿用先前的正常终态。"""
    observed: list[DiagnosticEvent] = []
    monkeypatch.setattr(task_answer_stream, "emit_diagnostic", observed.append)
    failure = OSError("reader_cleanup_failed")

    class Reader:
        def __aiter__(self) -> "Reader":
            return self

        async def __anext__(self) -> str:
            raise StopAsyncIteration

        async def aclose(self) -> None:
            raise failure

    async def scenario() -> None:
        async def send(message: Message) -> None:
            return None

        response = task_answer_stream.TaskAnswerStreamingResponse(
            Reader(), trace_id="trc_" + "a" * 32, task_ref="task_test", round_number=1)
        with pytest.raises(OSError) as caught:
            await response.stream_response(send)
        assert caught.value is failure
        assert len(observed) == 1 and observed[0].status == "failed"
        assert project_diagnostic_metadata_v1(observed[0].context)["end_reason"] == "transport_error"

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["window", "window_headers", "cancelled", "send_disconnect", "receive_disconnect"])
def test_transport_terminal_observation_preserves_window_cancellation_and_disconnect(
    monkeypatch: pytest.MonkeyPatch, ending: str,
) -> None:
    """连接窗口正常结束；取消与两种 ASGI 断连保留原控制流且不记未完成发送。"""
    observed: list[DiagnosticEvent] = []
    monkeypatch.setattr(task_answer_stream, "emit_diagnostic", observed.append)
    if ending in {"window", "window_headers"}:
        monkeypatch.setattr(task_answer_stream, "_WINDOW_SECONDS", 0.01)

    async def scenario() -> None:
        entered = asyncio.Event()
        sent: list[Message] = []
        attempted: list[str] = []
        reads = 0

        async def read(cursor: str | None) -> AnswerStreamPage:
            nonlocal reads
            reads += 1
            if reads > 1 and ending in {"window", "cancelled"}:
                entered.set()
                await asyncio.Event().wait()
            return AnswerStreamPage((event(1, "answer.delta", "尚未完成发送的正文"),), False)

        async def send(message: Message) -> None:
            attempted.append(message["type"])
            if ending == "window_headers":
                await asyncio.Event().wait()
            if message.get("body"):
                if ending == "send_disconnect":
                    raise OSError("connection_closed")
                entered.set()
                await asyncio.Event().wait()
            sent.append(message)

        async def receive() -> Message:
            await entered.wait()
            return {"type": "http.disconnect"}

        response = await answer_stream_response(request(), "task_test", 1, None, read, changed_head)
        if ending == "window_headers":
            with pytest.raises(TimeoutError):
                await response.stream_response(send)
            assert attempted == ["http.response.start"] and not sent
        elif ending == "cancelled":
            task = asyncio.create_task(response.stream_response(send))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif ending in {"send_disconnect", "receive_disconnect"}:
            scope = {"type": "http", "asgi": {"spec_version": "2.4" if ending == "send_disconnect" else "2.3"}}
            if ending == "send_disconnect":
                with pytest.raises(ClientDisconnect):
                    await response(scope, receive, send)
            else:
                await response(scope, receive, send)
        else:
            await response.stream_response(send)
            assert sent[-1]["more_body"] is False
        assert reads == (1 if ending == "window_headers" else 2)
        with pytest.raises(StopAsyncIteration):
            await anext(aiter(response.body_iterator))
        assert len(observed) == 1
        context = project_diagnostic_metadata_v1(observed[0].context)
        expected = "window_expired" if ending in {"window", "window_headers"} else (
            "transport_error" if ending == "send_disconnect" else "cancelled")
        assert context["end_reason"] == expected
        assert observed[0].status == ("completed" if ending == "window" else (
            "failed" if ending in {"send_disconnect", "window_headers"} else "cancelled"))
        assert context["sse_frame_count"] == context["sse_delta_frame_count"] == context["sse_byte_count"] == 0
        assert "first_delta_send_ms" not in context

    asyncio.run(scenario())


def test_revocation_during_headers_prevents_first_draft_frame() -> None:
    """头部发送等待期间撤权时，预检已取得的正文同样不能作为首帧公开。"""
    async def scenario() -> None:
        allowed = True
        sent: list[Message] = []

        async def read(cursor: str | None) -> AnswerStreamPage:
            if not allowed:
                raise TaskAuthorizationDenied("revoked")
            return AnswerStreamPage((event(1, "answer.delta", "已撤权的首段正文"),), False)

        response = await answer_stream_response(request(), "task_test", 1, None, read, changed_head)

        async def send(message: Message) -> None:
            nonlocal allowed
            sent.append(message)
            if message["type"] == "http.response.start":
                allowed = False

        await response.stream_response(send)
        body = b"".join(item.get("body", b"") for item in sent).decode()
        assert "stream.error" in body and "PERMISSION_DENIED" in body
        assert "已撤权的首段正文" not in body and "id: " not in body

    asyncio.run(scenario())


def test_session_expiry_before_stream_headers_preserves_login_challenge() -> None:
    """首帧前会话已失效时返回工作台登录挑战，不能建立可读的事件流。"""
    app = FastAPI()
    register_account_routes(app, cast(AccountService, SimpleNamespace()))

    @app.get("/business-workbench-api/v1/tasks/{task_ref}/rounds/{round_number}/stream")
    async def stream(request: Request, task_ref: str, round_number: int) -> StreamingResponse:
        async def read(cursor: str | None) -> AnswerStreamPage:
            raise AccountError("login_required")

        return await answer_stream_response(request, task_ref, round_number, None, read, changed_head)

    async def scenario() -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://example.test") as client:
            return await client.get("/business-workbench-api/v1/tasks/task_test/rounds/1/stream")

    response = asyncio.run(scenario())
    assert response.status_code == 401
    assert response.json() == {"reason": "login_required", "next_action": "sign_in"}
    assert "www-authenticate" not in response.headers
    assert "text/event-stream" not in response.headers["content-type"]


@pytest.mark.parametrize('expire_after', ['headers', 'first_frame'])
def test_session_expiry_after_stream_start_preserves_authentication_error(expire_after: str) -> None:
    """头部或首帧发送后到期保留重新认证错误码，且不泄漏预读的下一段正文。"""
    async def scenario() -> None:
        expired = False
        sent: list[Message] = []

        async def authorize() -> AnswerStreamPage:
            if expired:
                raise SessionAuthorizationError(ErrorCode.AUTH_SESSION_EXPIRED)
            return AnswerStreamPage((event(1), event(2, 'answer.delta', '不得发送的正文')), False)

        async def read(cursor: str | None) -> AnswerStreamPage:
            return await authorize()

        incoming = request()
        response = await answer_stream_response(incoming, 'task_test', 1, None, read, changed_head)

        async def send(message: Message) -> None:
            nonlocal expired
            sent.append(message)
            trigger = 'http.response.start' if expire_after == 'headers' else 'http.response.body'
            if message['type'] == trigger:
                expired = True

        await response.stream_response(send)
        body = b''.join(item.get('body', b'') for item in sent).decode()
        payloads = [json.loads(line[6:]) for line in body.splitlines() if line.startswith('data: ')]
        errors = [payload for payload in payloads if payload['event_type'] == 'stream.error']
        assert len(errors) == 1
        assert errors[0]['error']['code'] == 'AUTH_SESSION_EXPIRED'
        assert '不得发送的正文' not in body
        assert body.count('id: ') == (0 if expire_after == 'headers' else 1)
        assert sent[0]['status'] == 200
        failure = http_failure(incoming.scope)
        assert failure is not None and failure.stage is HttpFailureStage.AUTHENTICATION
        assert failure.exception is None

    asyncio.run(scenario())


@pytest.mark.parametrize('error', [
    pytest.param(RuntimeError('不得公开的内部异常'), id='unknown_exception'),
    pytest.param(ApiRequestError(ErrorCode.MODEL_CONFIGURATION_CONFLICT), id='outside_stream_contract'),
])
def test_stream_untrusted_errors_keep_safe_internal_fallback(error: Exception) -> None:
    """共享错误转换仍拒绝未知异常与不属于该操作的错误码，不公开异常正文。"""
    async def scenario() -> None:
        calls = 0
        sent: list[Message] = []

        async def read(cursor: str | None) -> AnswerStreamPage:
            nonlocal calls
            calls += 1
            if calls > 1:
                raise error
            return AnswerStreamPage((), False)

        response = await answer_stream_response(request(), 'task_test', 1, None, read, changed_head)

        async def send(message: Message) -> None:
            sent.append(message)

        await response.stream_response(send)
        body = b''.join(item.get('body', b'') for item in sent).decode()
        payload = json.loads(next(line[6:] for line in body.splitlines() if line.startswith('data: ')))
        assert payload['error']['code'] == 'INTERNAL_ERROR'
        assert '不得公开的内部异常' not in body
        assert 'MODEL_CONFIGURATION_CONFLICT' not in body

    asyncio.run(scenario())
