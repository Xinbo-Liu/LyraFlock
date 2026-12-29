"""真实 PostgreSQL 草稿事务、重开续读、回收游标和迟到输出拒绝。"""

from datetime import timedelta

import pytest

from agent_contracts.tasks.models import PUBLIC_ANSWER_TEXT_MAX_CHARS
from app.application.tasks.answer_stream import stream_cursor
from app.application.tasks.errors import TaskConflict, TaskNotFound, TaskStreamCursorExpired, TaskStreamCursorInvalid
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.answer_stream import read_answer
from tests.integration.tasks.row_support import require_row
from tests.integration.tasks.support import _NOW, _OWNER, _claim, _store, collect_answer_stream

pytestmark = pytest.mark.anyio


async def test_committed_drafts_reopen_deduplicate_and_cancel_atomically(factory: PostgresDatabase) -> None:
    store = _store(factory)
    run = await _claim(store)
    assert run.claim_ref is not None
    empty = await store.probe_answer_stream(_OWNER, run.task_ref, 1, None)
    assert not empty.has_events and not empty.terminal
    with pytest.raises(TaskNotFound):
        await store.probe_answer_stream(_OWNER.model_copy(update={"principal_id": "other"}), run.task_ref, 1, None)
    with pytest.raises(TaskNotFound):
        await store.probe_answer_stream(_OWNER, run.task_ref, 2, None)
    draft_ref = "draft_test"
    body = "测试正文。" * 3000
    await store.write_answer_stream(
        _OWNER, run.task_ref, action="begin", text=body, round_number=1, claim_ref=run.claim_ref, draft_ref=draft_ref
    )
    # 新尝试首批失败时，旧草稿的正文及游标都必须留在原事务状态。
    with pytest.raises(TaskConflict):
        await store.write_answer_stream(
            _OWNER, run.task_ref, action="begin", text="长" * (PUBLIC_ANSWER_TEXT_MAX_CHARS + 1),
            round_number=1, claim_ref=run.claim_ref, draft_ref="too_large",
        )
    async with factory.transaction() as connection:
        page = await collect_answer_stream(connection, run.task_ref, 1, None)
    assert page.events[0].event_type == "answer.started"
    assert "".join(event.delta_text or "" for event in page.events) == body
    assert all(len((event.delta_text or "").encode()) <= 4096 for event in page.events)
    cursor = page.events[-1].event_id
    assert (await store.probe_answer_stream(_OWNER, run.task_ref, 1, None)).has_events
    assert not (await store.probe_answer_stream(_OWNER, run.task_ref, 1, cursor)).has_events
    with pytest.raises(TaskStreamCursorInvalid):
        await store.probe_answer_stream(_OWNER, run.task_ref, 1, stream_cursor(run.task_ref, 2, 1))
    reopened = _store(factory)
    async with factory.transaction() as connection:
        assert (await read_answer(connection, run.task_ref, 1, cursor)).events == ()
        with pytest.raises(TaskStreamCursorInvalid):
            await read_answer(connection, run.task_ref, 1, stream_cursor(run.task_ref, 2, 1))
    await reopened.control(
        _OWNER, run.task_ref, expected_revision=run.revision, action="cancel", now=_NOW + timedelta(seconds=3)
    )
    with pytest.raises(TaskConflict):
        await store.write_answer_stream(
            _OWNER,
            run.task_ref,
            action="append",
            text="迟到",
            round_number=1,
            claim_ref=run.claim_ref,
            draft_ref=draft_ref,
        )
    async with factory.transaction() as connection:
        end = await collect_answer_stream(connection, run.task_ref, 1, cursor)
        assert [event.event_type for event in end.events] == ["answer.reset", "round.finished"]
        assert end.terminal
        assert all(event.delta_text is None for event in end.events)
        with pytest.raises(TaskStreamCursorExpired):
            await read_answer(connection, run.task_ref, 1, page.events[0].event_id)
        assert (require_row(await connection.fetch_one("SELECT text_chars FROM agent_task_answer_streams")))[
            "text_chars"
        ] == 0
    terminal = await store.probe_answer_stream(_OWNER, run.task_ref, 1, end.events[-1].event_id)
    assert terminal.terminal and not terminal.has_events
    with pytest.raises(TaskStreamCursorExpired):
        await store.probe_answer_stream(_OWNER, run.task_ref, 1, page.events[0].event_id)


async def test_reset_starts_a_new_draft_without_joining_previous_text(factory: PostgresDatabase) -> None:
    store = _store(factory)
    run = await _claim(store)
    assert run.claim_ref is not None
    draft_ref = "first"
    await store.write_answer_stream(
        _OWNER, run.task_ref, action="begin", round_number=1, claim_ref=run.claim_ref, draft_ref=draft_ref
    )
    await store.write_answer_stream(
        _OWNER,
        run.task_ref,
        action="append",
        text="原正文",
        round_number=1,
        claim_ref=run.claim_ref,
        draft_ref=draft_ref,
    )
    await store.write_answer_stream(
        _OWNER, run.task_ref, action="reset", round_number=1, claim_ref=run.claim_ref, draft_ref=draft_ref
    )
    draft_ref = "second"
    await store.write_answer_stream(
        _OWNER, run.task_ref, action="begin", round_number=1, claim_ref=run.claim_ref, draft_ref=draft_ref
    )
    await store.write_answer_stream(
        _OWNER,
        run.task_ref,
        action="append",
        text="重试正文",
        round_number=1,
        claim_ref=run.claim_ref,
        draft_ref=draft_ref,
    )
    async with factory.transaction() as connection:
        page = await collect_answer_stream(connection, run.task_ref, 1, None)
        assert [event.event_type for event in page.events] == ["answer.started", "answer.delta"]
        assert page.events[-1].delta_text == "重试正文"
        assert all(event.draft_ref == "second" for event in page.events)
        with pytest.raises(TaskStreamCursorExpired):
            await read_answer(connection, run.task_ref, 1, stream_cursor(run.task_ref, 1, 1))
