"""验证 outbox 完成结果必须在写事务提交前完成领域与任务身份校验。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest

from knowledge_base.adapters.postgres import outbox as postgres_outbox
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.governance.outbox import (
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)

_NOW = datetime(2026, 9, 1, tzinfo=UTC)
_OUTBOX_REF = "018f0a12-3456-7001-8000-000000000001"
_OPERATION_REF = "018f0a12-3456-7001-8000-000000000002"
_OTHER_REF = "018f0a12-3456-7001-8000-000000000003"


def _claimed_task() -> OutboxTaskV1:
    """建立由真实领域构造器验证的一项已领取备份任务。"""

    return OutboxTaskV1(
        outbox_ref=_OUTBOX_REF,
        space_ref=None,
        operation_ref=_OPERATION_REF,
        task_type=OutboxTaskTypeV1.BACKUP,
        payload={"reconciliation": {"claimed_at": _NOW.isoformat()}},
        payload_canonical_bytes=None,
        payload_digest=None,
        state=OutboxTaskStateV1.RUNNING,
        attempt_count=1,
        next_attempt_at=None,
        external_result_digest=None,
        created_at=_NOW,
        completed_at=None,
    )


def _completion_row(task: OutboxTaskV1, state: OutboxTaskStateV1) -> list[object]:
    """按受控函数十三列顺序形成服务器终态记录，不替换领域解码器。"""

    terminal = state in {OutboxTaskStateV1.SUCCEEDED, OutboxTaskStateV1.FAILED}
    payload = task.payload_object()
    if state is OutboxTaskStateV1.SUCCEEDED:
        # 完成函数成功时唯一允许的载荷变更是登记本次服务器验证结果。
        payload["server_verified_result"] = {}
    return [
        task.outbox_ref,
        task.space_ref,
        task.operation_ref,
        task.task_type.value,
        payload,
        task.payload_canonical_bytes,
        task.payload_digest,
        state.value,
        task.attempt_count,
        _NOW + timedelta(minutes=5) if state is OutboxTaskStateV1.FAILED else None,
        b"r" * 32 if terminal else None,
        task.created_at,
        _NOW + timedelta(seconds=1) if terminal else None,
    ]


class _CompletionConnection:
    """仅模拟驱动的提交/回滚语义，记录真实仓储是否把校验纳入事务。"""

    def __init__(self, row: Sequence[object] | None, *, failure: str | None = None) -> None:
        """绑定服务器返回行和可选驱动失败阶段。"""

        self.row = row
        self.failure = failure
        self.events: list[str] = []
        self.statements: list[tuple[str, Sequence[object]]] = []

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """只有上下文无异常退出才能提交；任何异常均回滚且继续传播。"""

        self.events.append("begin")
        try:
            yield
        except BaseException:
            self.events.append("rollback")
            raise
        else:
            self.events.append("commit")

    @asynccontextmanager
    async def cursor(self) -> AsyncIterator[_CompletionConnection]:
        """保持游标释放位于事务结束前，并覆盖释放失败的回滚路径。"""

        try:
            yield self
        finally:
            self.events.append("cursor_closed")
            if self.failure == "cursor_close":
                raise OSError("unit cursor close failure")

    async def execute(self, query: str, params: Sequence[object]) -> None:
        """记录受控函数调用，不模拟数据库业务规则。"""

        self.statements.append((query, params))
        if self.failure == "execute":
            raise OSError("unit execute failure")

    async def fetchone(self) -> Sequence[object] | None:
        """交付固定数据库行，或在读取阶段注入驱动失败。"""

        if self.failure == "fetch":
            raise OSError("unit fetch failure")
        return self.row


def _bind_connection(monkeypatch: pytest.MonkeyPatch, connection: _CompletionConnection) -> None:
    """只替换数据库连接工厂，保留完成方法与十三列领域解码全链路。"""

    @asynccontextmanager
    async def open_connection(
        profile: PostgresCredentialProfileV1, *, endpoints: KnowledgeServiceEndpointsV1 | None,
    ) -> AsyncIterator[_CompletionConnection]:
        """连接关闭独立记录，不能把事务回滚误记为成功提交。"""

        assert profile is PostgresCredentialProfileV1.CONTROL_SERVICE
        assert endpoints is None
        try:
            yield connection
        finally:
            connection.events.append("connection_closed")

    monkeypatch.setattr(postgres_outbox, "open_postgres_async_transaction_connection", open_connection)


@pytest.mark.parametrize("mutation", ("missing", "columns", "uuid", "payload", "outbox_ref", "task_type"))
def test_invalid_completion_rolls_back_before_leaving_transaction(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    """缺行、坏结构、领域拒绝及任务身份不符均不得在报错前提交副作用。"""

    task = _claimed_task()
    row = _completion_row(task, OutboxTaskStateV1.SUCCEEDED)
    if mutation == "columns":
        row.pop()
    elif mutation == "uuid":
        row[0] = "not-a-uuid"
    elif mutation == "payload":
        row[4] = []
    elif mutation == "outbox_ref":
        row[0] = _OTHER_REF
    elif mutation == "task_type":
        row[3] = OutboxTaskTypeV1.DELETION.value
    connection = _CompletionConnection(None if mutation == "missing" else row)
    _bind_connection(monkeypatch, connection)
    completion = OutboxTaskCompletionV1(
        terminal_state=OutboxTaskStateV1.SUCCEEDED,
        external_result_digest=b"r" * 32,
        verified_result={},
    )

    with pytest.raises(postgres_outbox.PostgresOutboxAdapterError):
        asyncio.run(postgres_outbox.PostgresOutboxTaskRepository().complete(task, completion))

    assert connection.events == ["begin", "cursor_closed", "rollback", "connection_closed"]
    assert len(connection.statements) == 1


@pytest.mark.parametrize(
    "state",
    (OutboxTaskStateV1.SUCCEEDED, OutboxTaskStateV1.FAILED, OutboxTaskStateV1.RESULT_UNKNOWN),
)
def test_valid_completion_commits_once_and_preserves_server_retry_time(
    monkeypatch: pytest.MonkeyPatch,
    state: OutboxTaskStateV1,
) -> None:
    """三个合法终态只提交一次，失败退避时间继续由服务器决定。"""

    task = _claimed_task()
    row = _completion_row(task, state)
    connection = _CompletionConnection(row)
    _bind_connection(monkeypatch, connection)
    completion = OutboxTaskCompletionV1(
        terminal_state=state,
        external_result_digest=None if state is OutboxTaskStateV1.RESULT_UNKNOWN else b"r" * 32,
        verified_result={},
    )

    completed = asyncio.run(postgres_outbox.PostgresOutboxTaskRepository().complete(task, completion))

    assert completed.state is state
    assert completed.next_attempt_at == row[9]
    assert connection.events == ["begin", "cursor_closed", "commit", "connection_closed"]
    assert len(connection.statements) == 1
    assert "kb_control.complete_outbox_task_v1" in connection.statements[0][0]
    assert connection.statements[0][1] == (
        _OUTBOX_REF, state.value, completion.external_result_digest, "{}", None, None
    )


@pytest.mark.parametrize("failure", ("execute", "fetch", "cursor_close"))
def test_driver_failures_do_not_commit_or_retry(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """执行、取行和游标释放失败均回滚，不增加第二次完成调用。"""

    task = _claimed_task()
    connection = _CompletionConnection(_completion_row(task, OutboxTaskStateV1.RESULT_UNKNOWN), failure=failure)
    _bind_connection(monkeypatch, connection)

    with pytest.raises(OSError):
        asyncio.run(
            postgres_outbox.PostgresOutboxTaskRepository().complete(task, OutboxTaskCompletionV1.still_unknown())
        )

    assert connection.events == ["begin", "cursor_closed", "rollback", "connection_closed"]
    assert len(connection.statements) == 1


@pytest.mark.parametrize(
    "state",
    (OutboxTaskStateV1.SUCCEEDED, OutboxTaskStateV1.FAILED, OutboxTaskStateV1.RESULT_UNKNOWN),
)
@pytest.mark.parametrize(
    "mutation",
    ("space", "operation", "attempt", "created", "claim_time", "payload", "outcome", "digest"),
)
def test_completion_rejects_well_formed_but_unrelated_return_before_commit(
    monkeypatch: pytest.MonkeyPatch,
    state: OutboxTaskStateV1,
    mutation: str,
) -> None:
    """同引用、同类型不足以证明完成：其余身份或结果漂移必须在原事务回滚。"""

    task = _claimed_task()
    row = _completion_row(task, state)
    if mutation == "space":
        row[1] = _OTHER_REF
    elif mutation == "operation":
        row[2] = _OTHER_REF
    elif mutation == "attempt":
        row[8] = task.attempt_count + 1
    elif mutation == "created":
        row[11] = _NOW - timedelta(seconds=1)
    elif mutation in {"claim_time", "payload"}:
        payload = row[4]
        assert isinstance(payload, dict)
        if mutation == "claim_time":
            payload["reconciliation"] = {"claimed_at": (_NOW - timedelta(seconds=1)).isoformat()}
        else:
            payload["other_task_input"] = True
    elif mutation == "outcome":
        other = OutboxTaskStateV1.FAILED if state is OutboxTaskStateV1.SUCCEEDED else OutboxTaskStateV1.SUCCEEDED
        row = _completion_row(task, other)
    elif mutation == "digest":
        row[10] = b"x" * 32
    # 先证明反例自身能解码，避免把字段格式失败误当成跨记录身份校验。
    assert postgres_outbox._task_from_row(row) is not None
    connection = _CompletionConnection(row)
    _bind_connection(monkeypatch, connection)
    completion = OutboxTaskCompletionV1(
        terminal_state=state,
        external_result_digest=None if state is OutboxTaskStateV1.RESULT_UNKNOWN else b"r" * 32,
        verified_result={},
    )

    with pytest.raises(postgres_outbox.PostgresOutboxAdapterError):
        asyncio.run(postgres_outbox.PostgresOutboxTaskRepository().complete(task, completion))

    assert connection.events == ["begin", "cursor_closed", "rollback", "connection_closed"]
    assert len(connection.statements) == 1


@pytest.mark.parametrize("mutation", ("missing", "different", "boolean_alias"))
def test_success_requires_the_exact_server_verified_result(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    """服务器成功结果必须与提交证明一致；布尔值不能冒充相等的整数。"""

    task = _claimed_task()
    row = _completion_row(task, OutboxTaskStateV1.SUCCEEDED)
    payload = row[4]
    assert isinstance(payload, dict)
    if mutation == "missing":
        del payload["server_verified_result"]
    else:
        payload["server_verified_result"] = {"count": True if mutation == "boolean_alias" else 2}
    connection = _CompletionConnection(row)
    _bind_connection(monkeypatch, connection)
    completion = OutboxTaskCompletionV1(
        terminal_state=OutboxTaskStateV1.SUCCEEDED,
        external_result_digest=b"r" * 32,
        verified_result={"count": 1},
    )

    with pytest.raises(postgres_outbox.PostgresOutboxAdapterError):
        asyncio.run(postgres_outbox.PostgresOutboxTaskRepository().complete(task, completion))
    assert connection.events == ["begin", "cursor_closed", "rollback", "connection_closed"]


@pytest.mark.parametrize("state", (OutboxTaskStateV1.SUCCEEDED, OutboxTaskStateV1.FAILED))
def test_completion_replay_preserves_exact_persisted_identity(
    monkeypatch: pytest.MonkeyPatch,
    state: OutboxTaskStateV1,
) -> None:
    """同一已完成行可幂等返回，不强制更新完成时间或重试时间。"""

    row = _completion_row(_claimed_task(), state)
    task = postgres_outbox._task_from_row(row)
    assert task is not None
    connection = _CompletionConnection(row)
    _bind_connection(monkeypatch, connection)
    result = asyncio.run(
        postgres_outbox.PostgresOutboxTaskRepository().complete(
            task,
            OutboxTaskCompletionV1(terminal_state=state, external_result_digest=b"r" * 32, verified_result={}),
        )
    )
    assert result == task
    assert connection.events == ["begin", "cursor_closed", "commit", "connection_closed"]
