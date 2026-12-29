"""验证 PostgreSQL outbox 适配器保持扫描隔离级别与对账事务身份。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

import knowledge_base.adapters.postgres.outbox as outbox
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.protocol import AsyncPostgresTransactionConnectionPort
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.governance.outbox import (
    DueScanTypeV1,
    OutboxClaimActionV1,
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)

_OUTBOX_REF = "0190a000-0000-7000-8000-000000000001"
_OPERATION_REF = "0190a000-0000-7000-8000-000000000002"
_CLAIMED_AT_TEXT = "2026-08-30T00:00:00+00:00"
_CLAIMED_AT = datetime(2026, 8, 30, tzinfo=UTC)


def _task(*, reconcile_only: bool, attempt_count: int = 1) -> OutboxTaskV1:
    """构造数据库已领取的同一 Qdrant 控制任务。"""

    reconciliation: dict[str, object] = {"claimed_at": _CLAIMED_AT_TEXT}
    if reconcile_only:
        reconciliation["reconcile_only"] = True
    return OutboxTaskV1(
        outbox_ref=_OUTBOX_REF,
        space_ref=None,
        operation_ref=_OPERATION_REF,
        task_type=OutboxTaskTypeV1.QDRANT_CONTROL,
        payload={"reconciliation": reconciliation},
        payload_canonical_bytes=None,
        payload_digest=None,
        state=OutboxTaskStateV1.RUNNING if reconcile_only else OutboxTaskStateV1.RESULT_UNKNOWN,
        attempt_count=attempt_count,
        next_attempt_at=None,
        external_result_digest=None,
        created_at=_CLAIMED_AT,
        completed_at=None,
    )


class _Cursor:
    """记录 backup-verify-due 在领取前设置的事务隔离语句。"""

    def __init__(
        self,
        statements: list[str],
        row: Sequence[object] | None = None,
    ) -> None:
        self._statements = statements
        self._row = row

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, query: str, params: Sequence[object] | None = None) -> None:
        del params
        self._statements.append(query)

    async def fetchone(self) -> Sequence[object] | None:
        return self._row


class _Connection:
    """提供 scan_due 所需的最小异步事务连接。"""

    autocommit = False

    def __init__(
        self,
        statements: list[str],
        row: Sequence[object] | None = None,
    ) -> None:
        self._statements = statements
        self._row = row

    def cursor(self) -> _Cursor:
        return _Cursor(self._statements, self._row)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[object]:
        yield object()


def test_backup_verify_due_sets_serializable_before_server_side_selector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无候选参数的周调度只能在 SERIALIZABLE 事务调用数据库选择器。"""

    statements: list[str] = []
    connection = _Connection(statements)
    calls: list[tuple[OutboxClaimActionV1, str, int | None]] = []

    @asynccontextmanager
    async def _open(*args: object, **kwargs: object) -> AsyncIterator[_Connection]:
        del args, kwargs
        yield connection

    async def _fake_claim_one(
        actual_connection: AsyncPostgresTransactionConnectionPort,
        *,
        action: OutboxClaimActionV1,
        task_type: str,
        caller_uid: int | None,
    ) -> None:
        assert actual_connection is connection
        calls.append((action, task_type, caller_uid))
        return None

    monkeypatch.setattr(outbox, "open_postgres_async_transaction_connection", _open)
    monkeypatch.setattr(outbox, "_claim_one", _fake_claim_one)

    result = asyncio.run(
        outbox.PostgresOutboxTaskRepository().scan_due(
            DueScanTypeV1.BACKUP_VERIFY,
            caller_uid=10034,
        )
    )

    assert result is None
    assert statements == ["SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"]
    assert calls == [
        (
            OutboxClaimActionV1.SCAN_DUE,
            OutboxTaskTypeV1.RESTIC_RESTORE.value,
            10034,
        )
    ]


def test_deletion_scheduler_uses_only_control_profile_for_claim_reconcile_and_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一 kbctl 调度器的删除全路径不得请求独立 deletion Secret。"""

    running = OutboxTaskV1(
        outbox_ref=_OUTBOX_REF,
        space_ref=None,
        operation_ref=_OPERATION_REF,
        task_type=OutboxTaskTypeV1.DELETION,
        payload={"reconciliation": {"claimed_at": _CLAIMED_AT_TEXT}},
        payload_canonical_bytes=None,
        payload_digest=None,
        state=OutboxTaskStateV1.RUNNING,
        attempt_count=1,
        next_attempt_at=None,
        external_result_digest=None,
        created_at=_CLAIMED_AT,
        completed_at=None,
    )
    result_digest = b"d" * 32
    completed_at = datetime(2026, 8, 30, 0, 1, tzinfo=UTC)
    completed_row: Sequence[object] = (
        running.outbox_ref,
        running.space_ref,
        running.operation_ref,
        running.task_type.value,
        running.payload_object(),
        None,
        None,
        OutboxTaskStateV1.FAILED.value,
        running.attempt_count,
        None,
        result_digest,
        running.created_at,
        completed_at,
    )
    connections = iter(
        (
            _Connection([]),
            _Connection([]),
            _Connection([], completed_row),
        )
    )
    opened_profiles: list[PostgresCredentialProfileV1] = []

    @asynccontextmanager
    async def _open(
        profile: PostgresCredentialProfileV1,
        *, endpoints: KnowledgeServiceEndpointsV1 | None,
    ) -> AsyncIterator[_Connection]:
        assert endpoints is None
        opened_profiles.append(profile)
        yield next(connections)

    monkeypatch.setattr(outbox, "open_postgres_async_transaction_connection", _open)

    async def _run() -> OutboxTaskV1:
        repository = outbox.PostgresOutboxTaskRepository()
        assert (
            await repository.claim_next(
                OutboxTaskTypeV1.DELETION,
                action=OutboxClaimActionV1.CLAIM_NEXT,
            )
            is None
        )
        async with repository.reconcile_transaction(OutboxTaskTypeV1.DELETION) as transaction:
            assert await transaction.inspect_due() is None
        return await repository.complete(
            running,
            OutboxTaskCompletionV1(
                terminal_state=OutboxTaskStateV1.FAILED,
                external_result_digest=result_digest,
                verified_result={},
            ),
        )

    completed = asyncio.run(_run())
    assert completed.state is OutboxTaskStateV1.FAILED
    assert completed.completed_at == completed_at
    assert opened_profiles == [PostgresCredentialProfileV1.CONTROL_SERVICE] * 3


class _ClaimTransactionConnection:
    """用真实十三列行驱动领取适配器，记录事务是否在身份拒绝前错误提交。"""

    def __init__(self, rows: Sequence[Sequence[object] | None]) -> None:
        self.rows = iter(rows)
        self.events: list[str] = []
        self.actions: list[Sequence[object]] = []

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """不吞掉领域、仓储或调用方异常，任一拒绝均必须落在提交之前。"""

        self.events.append("begin")
        try:
            yield
        except BaseException:
            self.events.append("rollback")
            raise
        else:
            self.events.append("commit")

    @asynccontextmanager
    async def cursor(self) -> AsyncIterator[_ClaimTransactionConnection]:
        """只提供驱动动作，保留仓储的真实解码及身份判断。"""

        yield self

    async def execute(self, query: str, params: Sequence[object]) -> None:
        """核对唯一受控函数并记录动作，禁止测试通过额外基础表查询补读身份。"""

        assert "kb_control.claim_outbox_task_v1" in query
        self.actions.append(params)

    async def fetchone(self) -> Sequence[object] | None:
        """按调用顺序返回数据库原始行。"""

        return next(self.rows)


def _claim_row(task: OutboxTaskV1) -> list[object]:
    """列顺序独立对应受控数据库协议，不替换生产领域构造器。"""

    return [
        task.outbox_ref, task.space_ref, task.operation_ref, task.task_type.value,
        task.payload_object(), task.payload_canonical_bytes, task.payload_digest,
        task.state.value, task.attempt_count, task.next_attempt_at,
        task.external_result_digest, task.created_at, task.completed_at,
    ]


def _bind_claim_transaction(
    monkeypatch: pytest.MonkeyPatch,
    connection: _ClaimTransactionConnection,
) -> None:
    """只替换连接边界，并验证消费者没有从控制角色扩权。"""

    @asynccontextmanager
    async def open_connection(
        profile: PostgresCredentialProfileV1, *, endpoints: KnowledgeServiceEndpointsV1 | None,
    ) -> AsyncIterator[_ClaimTransactionConnection]:
        """保证连接最终退出不掩盖事务先提交还是先回滚。"""

        assert profile is PostgresCredentialProfileV1.CONTROL_SERVICE and endpoints is None
        try:
            yield connection
        finally:
            connection.events.append("connection_closed")

    monkeypatch.setattr(outbox, "open_postgres_async_transaction_connection", open_connection)


@pytest.mark.parametrize("mutation", ("type", "unknown", "pending", "failed", "succeeded", "reconcile", "digest"))
def test_normal_claim_context_rejection_occurs_before_commit(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    """本次普通领取返回别类任务、非运行态或残留结果时，不得先提交再交由调度器拒绝。"""

    row = _claim_row(_task(reconcile_only=True))
    row[4] = {"reconciliation": {"claimed_at": _CLAIMED_AT_TEXT}}
    if mutation == "type":
        row[3] = OutboxTaskTypeV1.DELETION.value
    elif mutation in {"unknown", "pending", "failed", "succeeded"}:
        row[7] = "result_unknown" if mutation == "unknown" else mutation
        if mutation in {"failed", "succeeded"}:
            row[12] = _CLAIMED_AT
    elif mutation == "reconcile":
        row[4] = {"reconciliation": {"claimed_at": _CLAIMED_AT_TEXT, "reconcile_only": True}}
    elif mutation == "digest":
        row[10] = b"r" * 32
    assert outbox._task_from_row(row) is not None
    connection = _ClaimTransactionConnection((row,))
    _bind_claim_transaction(monkeypatch, connection)

    with pytest.raises(outbox.PostgresOutboxAdapterError):
        asyncio.run(
            outbox.PostgresOutboxTaskRepository().claim_next(
                OutboxTaskTypeV1.QDRANT_CONTROL, action=OutboxClaimActionV1.CLAIM_NEXT
            )
        )
    assert connection.events == ["begin", "rollback", "connection_closed"]
    assert connection.actions == [("claim_next", OutboxTaskTypeV1.QDRANT_CONTROL.value, None)]


@pytest.mark.parametrize("present", (False, True))
def test_normal_claim_keeps_empty_and_valid_results(monkeypatch: pytest.MonkeyPatch, present: bool) -> None:
    """空领取与正确运行任务仍只调用一次，并在完整校验后提交。"""

    row = _claim_row(_task(reconcile_only=True))
    row[4] = {"reconciliation": {"claimed_at": _CLAIMED_AT_TEXT}}
    connection = _ClaimTransactionConnection((row if present else None,))
    _bind_claim_transaction(monkeypatch, connection)
    task = asyncio.run(
        outbox.PostgresOutboxTaskRepository().claim_next(
            OutboxTaskTypeV1.QDRANT_CONTROL, action=OutboxClaimActionV1.CLAIM_NEXT
        )
    )
    assert (task is not None) is present
    assert connection.events == ["begin", "commit", "connection_closed"]
    assert len(connection.actions) == 1


@pytest.mark.parametrize("initial_state", (OutboxTaskStateV1.RUNNING, OutboxTaskStateV1.RESULT_UNKNOWN))
@pytest.mark.parametrize(
    "mutation", ("space", "created", "payload", "claim_spelling", "digest", "operation", "attempt")
)
def test_reconcile_claim_binds_all_original_inputs_before_commit(
    monkeypatch: pytest.MonkeyPatch,
    initial_state: OutboxTaskStateV1,
    mutation: str,
) -> None:
    """对账只可保留原任务并追加只读标记；同引用、同时间对象不能掩盖原始输入换绑。"""

    candidate = _claim_row(_task(reconcile_only=False))
    candidate[7] = initial_state.value
    claimed = _claim_row(_task(reconcile_only=True))
    if mutation == "space":
        claimed[1] = "0190a000-0000-7000-8000-000000000003"
    elif mutation == "created":
        claimed[11] = datetime(2026, 8, 29, tzinfo=UTC)
    elif mutation == "payload":
        payload = claimed[4]
        assert isinstance(payload, dict)
        payload["target_ref"] = "other-target"
    elif mutation == "claim_spelling":
        claimed[4] = {"reconciliation": {"claimed_at": "2026-08-30T00:00:00Z", "reconcile_only": True}}
    elif mutation == "digest":
        claimed[10] = b"r" * 32
    elif mutation == "operation":
        claimed[2] = "0190a000-0000-7000-8000-000000000003"
    elif mutation == "attempt":
        claimed[8] = 2
    assert outbox._task_from_row(candidate) is not None
    assert outbox._task_from_row(claimed) is not None
    connection = _ClaimTransactionConnection((candidate, claimed))
    _bind_claim_transaction(monkeypatch, connection)

    async def scenario() -> None:
        """调用公开事务端口；拒绝必须传播到真实仓储的事务上下文。"""

        async with outbox.PostgresOutboxTaskRepository().reconcile_transaction(
            OutboxTaskTypeV1.QDRANT_CONTROL
        ) as transaction:
            inspected = await transaction.inspect_due()
            assert inspected is not None
            await transaction.claim_inspected(inspected)

    with pytest.raises(outbox.PostgresOutboxAdapterError):
        asyncio.run(scenario())
    assert connection.events == ["begin", "rollback", "connection_closed"]
    assert [values[0] for values in connection.actions] == ["inspect_reconcile_due", "reconcile_next"]


@pytest.mark.parametrize("initial_state", (OutboxTaskStateV1.RUNNING, OutboxTaskStateV1.RESULT_UNKNOWN))
@pytest.mark.parametrize("already_marked", (False, True))
def test_reconcile_claim_preserves_valid_locked_task_and_original_time(
    monkeypatch: pytest.MonkeyPatch,
    initial_state: OutboxTaskStateV1,
    already_marked: bool,
) -> None:
    """允许首次或重复只读对账，不重新创建尝试或要求原标记缺省。"""

    candidate = _claim_row(_task(reconcile_only=already_marked))
    candidate[7] = initial_state.value
    claimed = _claim_row(_task(reconcile_only=True))
    connection = _ClaimTransactionConnection((candidate, claimed))
    _bind_claim_transaction(monkeypatch, connection)

    async def scenario() -> OutboxTaskV1:
        """在同一连接中检查并领取原始任务，再正常退出事务。"""

        async with outbox.PostgresOutboxTaskRepository().reconcile_transaction(
            OutboxTaskTypeV1.QDRANT_CONTROL
        ) as transaction:
            inspected = await transaction.inspect_due()
            assert inspected is not None
            return await transaction.claim_inspected(inspected)

    result = asyncio.run(scenario())
    assert result.database_claimed_at == _CLAIMED_AT
    assert result.attempt_count == 1 and result.reconcile_only
    assert connection.events == ["begin", "commit", "connection_closed"]
    assert len(connection.actions) == 2
