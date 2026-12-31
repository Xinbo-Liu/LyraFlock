"""轮次正文流的 PostgreSQL 原语；写入复用任务短事务，执行草稿由调用者核 claim 与租约。"""

from collections.abc import Mapping
from datetime import datetime

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.tasks.models import PUBLIC_ANSWER_TEXT_MAX_CHARS
from app.application.tasks.answer_stream import (
    AnswerStreamHead,
    AnswerStreamPage,
    cursor_sequence,
    stream_cursor,
    text_frames,
)
from app.application.tasks.errors import TaskConflict, TaskStreamCursorExpired, TaskStreamCursorInvalid
from app.application.tasks.models import TaskRun, TaskState
from app.infrastructure.postgres import PostgresRow, PostgresTransaction
from app.infrastructure.task_store.rows import task_snapshot_errors
from app.schemas.task_stream import AnswerEventKind, TaskAnswerStreamEvent


def _event_from_row(row: PostgresRow, task_ref: str, round_number: int) -> TaskAnswerStreamEvent:
    """按原完整字节和 SQL 身份解码持久帧，不以事件默认值补齐缺失字段。"""
    with task_snapshot_errors():
        event = TaskAnswerStreamEvent.model_validate_json(row["event_json"])
        if (
            (event.task_ref, event.round_number, event.sequence) != (task_ref, round_number, row["sequence"])
            or event.event_id != stream_cursor(task_ref, round_number, event.sequence)
            or dumps_canonical_json(event.model_dump(mode="json")) != row["event_json"]
        ):
            raise ValueError("answer_stream_event_identity_invalid")
    return event


async def _head(connection: PostgresTransaction, task_ref: str, round_number: int) -> PostgresRow:
    """每个轮次只有一个顺序和活动草稿，空头由已授权写事务建立。"""
    await connection.execute(
        (
            "INSERT INTO agent_task_answer_streams "
            "(task_ref,round_number,next_sequence,minimum_sequence,text_chars) VALUES "
            "(%s,%s,1,1,0) ON CONFLICT DO NOTHING"
        ),
        (task_ref, round_number),
    )
    row = await connection.fetch_one(
        "SELECT * FROM agent_task_answer_streams WHERE task_ref=%s AND round_number=%s", (task_ref, round_number)
    )
    assert isinstance(row, Mapping)
    return row


async def _insert_events(
    connection: PostgresTransaction, run: TaskRun, kind: AnswerEventKind, first: int,
    parts: tuple[str | None, ...], draft_ref: str | None, now: datetime,
) -> None:
    """在原事务一次写入已预留的连续序号，每帧仍按原合同编码并可独立续读。"""
    payloads = []
    for sequence, text in enumerate(parts, first):
        event = TaskAnswerStreamEvent(
            event_id=stream_cursor(run.task_ref, run.round.number, sequence),
            task_ref=run.task_ref, round_number=run.round.number, sequence=sequence, event_type=kind,
            draft_ref=draft_ref, delta_text=text, state=run.state.value if kind == "round.finished" else None,
            created_at=now,
        )
        payloads.append(dumps_canonical_json(event.model_dump(mode="json")))
    await connection.execute(
        "INSERT INTO agent_task_answer_events(task_ref,round_number,sequence,event_json) "
        "SELECT %s,%s,%s::bigint+ordinal-1,payload FROM unnest(%s::text[]) WITH ORDINALITY AS batch(payload,ordinal)",
        (run.task_ref, run.round.number, first, payloads),
    )


async def _append_control(
    connection: PostgresTransaction, run: TaskRun, kind: AnswerEventKind, *, draft_ref: str | None, now: datetime,
) -> None:
    """在已建立的流头预留一个控制事件，与事件写入同时提交。"""
    head = await connection.fetch_one(
        "UPDATE agent_task_answer_streams SET next_sequence=next_sequence+1 WHERE task_ref=%s AND round_number=%s "
        "RETURNING next_sequence-1 AS first_sequence", (run.task_ref, run.round.number))
    assert head is not None
    await _insert_events(connection, run, kind, head["first_sequence"], (None,), draft_ref, now)


async def _compact(connection: PostgresTransaction, run: TaskRun) -> None:
    """废弃正文立即移除，保留高水位以明确区分过期与非法游标。"""
    await connection.execute(
        "DELETE FROM agent_task_answer_events WHERE task_ref=%s AND round_number=%s", (run.task_ref, run.round.number)
    )
    await connection.execute(
        (
            "UPDATE agent_task_answer_streams SET "
            "minimum_sequence=next_sequence,text_chars=0 WHERE task_ref=%s AND "
            "round_number=%s"
        ),
        (run.task_ref, run.round.number),
    )


async def begin_answer(connection: PostgresTransaction, run: TaskRun, draft_ref: str, now: datetime) -> None:
    """新的模型尝试先撤回原草稿，不能继续拼接未知上游调用的部分结果。"""
    head = await _head(connection, run.task_ref, run.round.number)
    if head["draft_ref"] == draft_ref:
        raise TaskConflict("answer_attempt_already_started")
    await _compact(connection, run)
    if head["draft_ref"] is not None:
        await _append_control(connection, run, "answer.reset", draft_ref=head["draft_ref"], now=now)
    await connection.execute(
        ("UPDATE agent_task_answer_streams SET draft_ref=%s,closed=0 WHERE " "task_ref=%s AND round_number=%s"),
        (draft_ref, run.task_ref, run.round.number),
    )
    await _append_control(connection, run, "answer.started", draft_ref=draft_ref, now=now)


async def append_answer(
    connection: PostgresTransaction, run: TaskRun, draft_ref: str, text: str, now: datetime
) -> None:
    """只向活动尝试追加有界正文，终态和更换尝试均禁止迟到写入。"""
    if len(text) > PUBLIC_ANSWER_TEXT_MAX_CHARS:
        raise TaskConflict("answer_attempt_changed_or_full")
    frames = text_frames(text)
    head = await connection.fetch_one(
        "UPDATE agent_task_answer_streams SET text_chars=text_chars+%s,next_sequence=next_sequence+%s "
        "WHERE task_ref=%s AND round_number=%s AND draft_ref=%s AND closed=0 AND text_chars+%s<=%s "
        "RETURNING next_sequence-%s AS first_sequence",
        (len(text), len(frames), run.task_ref, run.round.number, draft_ref, len(text),
         PUBLIC_ANSWER_TEXT_MAX_CHARS, len(frames)))
    if head is None:
        raise TaskConflict("answer_attempt_changed_or_full")
    if frames:
        await _insert_events(connection, run, "answer.delta", head["first_sequence"], frames, draft_ref, now)


async def reset_answer(connection: PostgresTransaction, run: TaskRun, now: datetime) -> None:
    """正文校验失败或执行中断时撤回当前草稿，原私有执行日志仍由任务所有者管理。"""
    head = await _head(connection, run.task_ref, run.round.number)
    if head["draft_ref"] is None:
        return
    await _compact(connection, run)
    await _append_control(connection, run, "answer.reset", draft_ref=head["draft_ref"], now=now)
    await connection.execute(
        ("UPDATE agent_task_answer_streams SET draft_ref=NULL WHERE task_ref=%s AND " "round_number=%s"),
        (run.task_ref, run.round.number),
    )


async def settle_answer(connection: PostgresTransaction, run: TaskRun, *, finish_review: bool = False) -> None:
    """轮次状态变化和草稿回收在任务同一事务提交，最终正文只留正式结果。"""
    if run.state is TaskState.RUNNING:
        return
    head = await connection.fetch_one(
        "SELECT * FROM agent_task_answer_streams WHERE task_ref=%s AND round_number=%s",
        (run.task_ref, run.round.number),
    )
    if run.state is TaskState.QUEUED or (
        run.state is TaskState.WAITING_INPUT and run.reason == "web_review_required" and not finish_review
    ):
        if head is not None and head["draft_ref"] is not None:
            await reset_answer(connection, run, run.updated_at)
        return
    if head is not None and head["closed"]:
        return
    head = await _head(connection, run.task_ref, run.round.number)
    await _compact(connection, run)
    if head["draft_ref"] is not None and run.state is not TaskState.COMPLETED:
        await _append_control(connection, run, "answer.reset", draft_ref=head["draft_ref"], now=run.updated_at)
    await _append_control(connection, run, "round.finished", draft_ref=None, now=run.updated_at)
    await connection.execute(
        ("UPDATE agent_task_answer_streams SET draft_ref=NULL,closed=1 WHERE " "task_ref=%s AND round_number=%s"),
        (run.task_ref, run.round.number),
    )


async def _position(
    connection: PostgresTransaction, task_ref: str, round_number: int, cursor: str | None
) -> tuple[PostgresRow | None, int]:
    """探测和正文读取共用流头及游标校验，不查询正文事件。"""
    sequence = cursor_sequence(task_ref, round_number, cursor)
    head = await connection.fetch_one(
        "SELECT * FROM agent_task_answer_streams WHERE task_ref=%s AND round_number=%s", (task_ref, round_number)
    )
    if head is None:
        if sequence is not None:
            raise TaskStreamCursorInvalid("answer_cursor_unknown")
        return None, 0
    if sequence is not None:
        if sequence >= head["next_sequence"]:
            raise TaskStreamCursorInvalid("answer_cursor_unknown")
        if sequence < head["minimum_sequence"] - 1:
            raise TaskStreamCursorExpired("answer_cursor_compacted")
    return head, sequence or 0


async def read_answer_head(
    connection: PostgresTransaction, task_ref: str, round_number: int, cursor: str | None
) -> AnswerStreamHead:
    """只读取流头；调用者在同一事务核对任务、轮次和归属。"""
    head, sequence = await _position(connection, task_ref, round_number, cursor)
    if head is None:
        return AnswerStreamHead(False, False)
    return AnswerStreamHead(
        max(sequence, head["minimum_sequence"] - 1) < head["next_sequence"] - 1, bool(head["closed"])
    )


async def read_answer(
    connection: PostgresTransaction, task_ref: str, round_number: int, cursor: str | None
) -> AnswerStreamPage:
    """在调用方已核权的短读事务中加载下一帧，并判断是否读完终态流。"""
    head, sequence = await _position(connection, task_ref, round_number, cursor)
    if head is None:
        return AnswerStreamPage((), False)
    rows = await connection.fetch_all(
        (
            "SELECT sequence,event_json FROM agent_task_answer_events WHERE task_ref=%s AND "
            "round_number=%s AND sequence>%s ORDER BY sequence LIMIT 1"
        ),
        (task_ref, round_number, sequence or 0),
    )
    events = tuple(_event_from_row(row, task_ref, round_number) for row in rows)
    through = events[-1].sequence if events else sequence or 0
    return AnswerStreamPage(events, bool(head["closed"] and through >= head["next_sequence"] - 1))


async def validate_answer_streams(connection: PostgresTransaction) -> None:
    """离线复核持久游标、草稿归属与正文容量，拒绝不一致的答案流记录。"""
    for head in await connection.fetch_all("SELECT * FROM agent_task_answer_streams"):
        identity = (head["task_ref"], head["round_number"])
        if head["closed"] and (head["draft_ref"] is not None or head["text_chars"]):
            raise ValueError("answer_stream_closed_with_draft")
        sequence = head["minimum_sequence"]
        characters = 0
        for row in await connection.fetch_all(
            ("SELECT * FROM agent_task_answer_events WHERE task_ref=%s AND " "round_number=%s ORDER BY sequence"),
            identity,
        ):
            event = _event_from_row(row, *identity)
            if event.sequence != sequence:
                raise ValueError("answer_stream_event_identity_invalid")
            if event.delta_text is not None:
                if event.draft_ref != head["draft_ref"] or len(event.delta_text.encode()) > 4096:
                    raise ValueError("answer_stream_draft_identity_invalid")
                characters += len(event.delta_text)
            sequence += 1
        if characters != head["text_chars"] or sequence != head["next_sequence"]:
            raise ValueError("answer_stream_head_invalid")
