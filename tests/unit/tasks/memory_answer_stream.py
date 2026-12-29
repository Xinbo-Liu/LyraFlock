"""执行器测试的纯内存正文流替身；数据库事务与并发由 PostgreSQL 集成测试验证。"""

from dataclasses import dataclass, field
from typing import Literal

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
from app.schemas.task_stream import TaskAnswerStreamEvent


@dataclass
class _Head:
    next_sequence: int = 1
    minimum_sequence: int = 1
    draft_ref: str | None = None
    closed: bool = False
    text_chars: int = 0
    events: list[TaskAnswerStreamEvent] = field(default_factory=list)


class MemoryAnswerStream:
    """只实现测试依赖的可观察游标、草稿与终态语义，不模拟 SQL。"""

    def __init__(self) -> None:
        self.heads: dict[tuple[str, int], _Head] = {}

    def _head(self, run: TaskRun) -> _Head:
        return self.heads.setdefault((run.task_ref, run.round.number), _Head())

    def _append(
        self,
        run: TaskRun,
        kind: Literal["answer.started", "answer.delta", "answer.reset", "round.finished"],
        draft: str | None,
        text: str | None = None,
    ) -> None:
        head = self._head(run)
        head.events.append(
            TaskAnswerStreamEvent(
                event_id=stream_cursor(run.task_ref, run.round.number, head.next_sequence),
                task_ref=run.task_ref,
                round_number=run.round.number,
                sequence=head.next_sequence,
                event_type=kind,
                draft_ref=draft,
                delta_text=text,
                state=run.state.value if kind == "round.finished" else None,
                created_at=run.updated_at,
            )
        )
        head.next_sequence += 1

    def _compact(self, run: TaskRun) -> None:
        head = self._head(run)
        head.events.clear()
        head.minimum_sequence = head.next_sequence
        head.text_chars = 0

    def write(self, run: TaskRun, draft_ref: str, action: str, text: str = "") -> None:
        head = self.heads.get((run.task_ref, run.round.number))
        if action == "reset":
            if head is not None and head.draft_ref == draft_ref:
                self._compact(run)
                self._append(run, "answer.reset", draft_ref)
                head.draft_ref = None
            return
        if action not in {"begin", "append"}:
            raise AssertionError(action)
        if len(text) > PUBLIC_ANSWER_TEXT_MAX_CHARS:
            raise TaskConflict("answer_attempt_changed_or_full")
        if action == "begin":
            head = self._head(run)
            if head.draft_ref == draft_ref:
                raise TaskConflict("answer_attempt_already_started")
            self._compact(run)
            if head.draft_ref is not None:
                self._append(run, "answer.reset", head.draft_ref)
            head.draft_ref, head.closed = draft_ref, False
            self._append(run, "answer.started", draft_ref)
        if (head is None or head.closed or head.draft_ref != draft_ref
                or head.text_chars + len(text) > PUBLIC_ANSWER_TEXT_MAX_CHARS):
            raise TaskConflict("answer_attempt_changed_or_full")
        for frame in text_frames(text):
            self._append(run, "answer.delta", draft_ref, frame)
        head.text_chars += len(text)

    def settle(self, run: TaskRun) -> None:
        head = self.heads.get((run.task_ref, run.round.number))
        if run.state is TaskState.QUEUED:
            if head is not None and head.draft_ref is not None:
                self.write(run, head.draft_ref, "reset")
            return
        if run.state is TaskState.RUNNING or (head is not None and head.closed):
            return
        head = self._head(run)
        self._compact(run)
        if head.draft_ref is not None and run.state is not TaskState.COMPLETED:
            self._append(run, "answer.reset", head.draft_ref)
        self._append(run, "round.finished", None)
        head.draft_ref, head.closed = None, True

    def _position(self, task_ref: str, round_number: int, cursor: str | None) -> tuple[_Head | None, int]:
        """核对原轮游标，只返回内存流头及已读位置。"""
        sequence = cursor_sequence(task_ref, round_number, cursor)
        head = self.heads.get((task_ref, round_number))
        if head is None:
            if sequence is not None:
                raise TaskStreamCursorInvalid("answer_cursor_unknown")
            return None, 0
        if sequence is not None:
            if sequence >= head.next_sequence:
                raise TaskStreamCursorInvalid("answer_cursor_unknown")
            if sequence < head.minimum_sequence - 1:
                raise TaskStreamCursorExpired("answer_cursor_compacted")
        return head, sequence or 0

    def probe(self, task_ref: str, round_number: int, cursor: str | None) -> AnswerStreamHead:
        """只探测事件是否可读和轮次终态，不读取正文。"""
        head, sequence = self._position(task_ref, round_number, cursor)
        if head is None:
            return AnswerStreamHead(False, False)
        return AnswerStreamHead(max(sequence, head.minimum_sequence - 1) < head.next_sequence - 1, head.closed)

    def read(self, task_ref: str, round_number: int, cursor: str | None) -> AnswerStreamPage:
        """每次只交付一帧，以便应用在帧间重新核权。"""
        head, sequence = self._position(task_ref, round_number, cursor)
        if head is None:
            return AnswerStreamPage((), False)
        events = tuple(event for event in head.events if event.sequence > sequence)[:1]
        through = events[-1].sequence if events else sequence or 0
        return AnswerStreamPage(events, bool(head.closed and through >= head.next_sequence - 1))
