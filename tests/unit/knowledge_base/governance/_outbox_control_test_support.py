"""共享 outbox 领取、对账、数据库和运行时替身。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256

import pytest

import knowledge_base.adapters.postgres.outbox as postgres_outbox
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.governance.cas_reclaim import CasProducerIdentityV1, CasReclaimTerminalInspectionV1
from knowledge_base.domain.governance.outbox import (
    DueScanTypeV1,
    OutboxClaimActionV1,
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
    task_profile_runtime_seconds_v1,
)
from knowledge_base.ports.outbox import OneShotTaskPreflightV1, TaskDiagnosticPreflightV1

_OUTBOX_REF = "018f0a12-3456-7abc-8123-456789abcdef"

_OPERATION_REF = "018f0a12-3458-7abc-8123-456789abcdef"

_SPACE_REF = "018f0a12-3459-7abc-8123-456789abcdef"

_CREATED_AT = datetime(2026, 8, 29, 8, 0, tzinfo=UTC)

_COMPLETED_AT = datetime(2026, 8, 29, 8, 1, tzinfo=UTC)

_DIGEST = b"d" * 32

_CLAIMED_AT_TEXT = "2026-08-29T08:00:30.000000Z"

_HOST_BOOT_ID = "75d73d2f-7d57-4cb1-9afa-9c3be4bfbe1d"

_PRECLAIM_BOOTTIME_NS = 1_000_000_000


def _access_server_result(payload_digest: bytes) -> dict[str, object]:
    """构造数据库在成功访问发布后追加的精确六字段结果。"""

    digest = "sha256:" + payload_digest.hex()
    return {
        "access_revision": "7",
        "readback_digest": digest,
        "readback_matches": True,
        "record_digest": digest,
        "repository_snapshot_ref": "access-snapshot-1",
        "space_ref": _SPACE_REF,
    }


def _task(
    *,
    task_type: OutboxTaskTypeV1 = OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,
    reconcile_only: bool = False,
    outbox_ref: str = _OUTBOX_REF,
    state: OutboxTaskStateV1 = OutboxTaskStateV1.RUNNING,
    completed_at: datetime | None = None,
    payload_digest: bytes | None = None,
    claimed_at_text: str = _CLAIMED_AT_TEXT,
    include_server_result: bool | None = None,
    server_result_override: Mapping[str, object] | None = None,
) -> OutboxTaskV1:
    """构造与 task type 的 payload 持久身份严格一致的任务。"""

    persists_payload_identity = task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH
    business_payload: dict[str, object] = (
        {"access_revision": 7, "change_type": "material_access_changed"}
        if persists_payload_identity
        else {"source": "fixture"}
    )
    payload_bytes = canonical_json_bytes_v1(business_payload)
    payload = {
        **business_payload,
        "reconciliation": {
            "claimed_at": claimed_at_text,
            **({"reconcile_only": True} if reconcile_only else {}),
        },
    }
    should_include_server_result = (
        persists_payload_identity and state is OutboxTaskStateV1.SUCCEEDED
        if include_server_result is None
        else include_server_result
    )
    if should_include_server_result:
        effective_payload_digest = payload_digest if payload_digest is not None else sha256(payload_bytes).digest()
        payload["server_verified_result"] = dict(
            _access_server_result(effective_payload_digest)
            if server_result_override is None
            else server_result_override
        )
    return OutboxTaskV1(
        outbox_ref=outbox_ref,
        space_ref=_SPACE_REF,
        operation_ref=_OPERATION_REF,
        task_type=task_type,
        payload=payload,
        payload_canonical_bytes=payload_bytes if persists_payload_identity else None,
        payload_digest=(
            payload_digest
            if payload_digest is not None
            else sha256(payload_bytes).digest()
            if persists_payload_identity
            else None
        ),
        state=state,
        attempt_count=1,
        next_attempt_at=None,
        external_result_digest=_DIGEST if state is OutboxTaskStateV1.SUCCEEDED else None,
        created_at=_CREATED_AT,
        completed_at=completed_at,
    )


class _Repository:
    """以动作和 task type 分队列记录调度器的受控领取与完成。"""

    async def read_abandoned_cas_publications(
        self, *, after_ref: str | None = None
    ) -> tuple[CasProducerIdentityV1, ...]:
        return ()

    async def prepare_cas_reclaim(self, producer: CasProducerIdentityV1, *, absence_digest: str) -> None:
        raise AssertionError("本夹具无 CAS 发布记录")

    async def read_terminal_cas_deletions(self, *, after_ref: str | None = None) -> tuple[OutboxTaskV1, ...]:
        return ()

    async def close_cas_deletion(self, inspection: CasReclaimTerminalInspectionV1) -> None:
        raise AssertionError("本夹具无 CAS 删除槽位")

    async def read_terminal(self, original: OneShotTaskInputV1) -> OutboxTaskV1 | None:
        """原队列夹具没有应用残留；若进入新读取必须由对应回归显式提供行。"""
        raise AssertionError(original.outbox_ref)

    def __init__(self) -> None:
        self.claims: dict[
            tuple[OutboxClaimActionV1, OutboxTaskTypeV1],
            list[OutboxTaskV1 | None],
        ] = {}
        self.scan_results: dict[DueScanTypeV1, list[OutboxTaskV1 | None]] = {}
        self.inspect_results: dict[OutboxTaskTypeV1, list[OutboxTaskV1 | None]] = {}
        self.reconcile_claims: dict[OutboxTaskTypeV1, list[OutboxTaskV1]] = {}
        self.claim_calls: list[tuple[OutboxClaimActionV1, OutboxTaskTypeV1]] = []
        self.scan_calls: list[tuple[DueScanTypeV1, int]] = []
        self.completions: list[tuple[OutboxTaskV1, OutboxTaskCompletionV1]] = []
        self.transaction_events: list[tuple[str, OutboxTaskTypeV1]] = []
        self.publication_required = True

    async def requires_access_change_publication(self) -> bool:
        """由用例选择是否已经建立备份保护，默认保留原发布场景。"""
        return self.publication_required

    async def scan_due(
        self,
        scan_type: DueScanTypeV1,
        *,
        caller_uid: int,
    ) -> OutboxTaskV1 | None:
        self.scan_calls.append((scan_type, caller_uid))
        queue = self.scan_results.get(scan_type)
        return None if not queue else queue.pop(0)

    async def claim_next(
        self,
        task_type: OutboxTaskTypeV1,
        *,
        action: OutboxClaimActionV1,
    ) -> OutboxTaskV1 | None:
        self.claim_calls.append((action, task_type))
        queue = self.claims.get((action, task_type))
        return None if not queue else queue.pop(0)

    async def complete(
        self,
        task: OutboxTaskV1,
        completion: OutboxTaskCompletionV1,
    ) -> OutboxTaskV1:
        self.completions.append((task, completion))
        terminal = completion.terminal_state
        return _task(
            task_type=task.task_type,
            reconcile_only=task.reconcile_only,
            outbox_ref=task.outbox_ref,
            state=terminal,
            completed_at=(
                _COMPLETED_AT if terminal in {OutboxTaskStateV1.SUCCEEDED, OutboxTaskStateV1.FAILED} else None
            ),
        )

    @asynccontextmanager
    async def normal_claim_transaction(self, task_type: OutboxTaskTypeV1) -> AsyncIterator[_NormalTransaction]:
        """以固定普通候选替身记录领取前事务，执行队列仍只在 claim 时消费。"""
        self.transaction_events.append(("begin", task_type))
        try:
            yield _NormalTransaction(self, task_type)
        except BaseException:
            self.transaction_events.append(("rollback", task_type))
            raise
        else:
            self.transaction_events.append(("commit", task_type))

    @asynccontextmanager
    async def reconcile_transaction(
        self,
        task_type: OutboxTaskTypeV1,
    ) -> AsyncIterator[_ReconcileTransaction]:
        """记录 inspect 与 reconcile_next 是否共享提交或回滚边界。"""

        transaction = _ReconcileTransaction(self, task_type)
        self.transaction_events.append(("begin", task_type))
        try:
            yield transaction
        except BaseException:
            self.transaction_events.append(("rollback", task_type))
            raise
        else:
            self.transaction_events.append(("commit", task_type))


class _ReconcileTransaction:
    """模拟同一行锁下的无状态检查与精确领取。"""

    def __init__(self, repository: _Repository, task_type: OutboxTaskTypeV1) -> None:
        self._repository = repository
        self._task_type = task_type
        self._inspected: OutboxTaskV1 | None = None

    async def inspect_due(self) -> OutboxTaskV1 | None:
        """返回服务器已判定数据库 deadline 到期的一项候选。"""

        self._repository.claim_calls.append((OutboxClaimActionV1.INSPECT_RECONCILE_DUE, self._task_type))
        queue = self._repository.inspect_results.get(self._task_type)
        self._inspected = None if not queue else queue.pop(0)
        return self._inspected

    async def claim_inspected(self, candidate: OutboxTaskV1) -> OutboxTaskV1:
        """只允许刚由本事务返回的对象进入 reconcile_next。"""

        assert candidate is self._inspected
        self._repository.claim_calls.append((OutboxClaimActionV1.RECONCILE_NEXT, self._task_type))
        queue = self._repository.reconcile_claims.get(self._task_type)
        assert queue
        return queue.pop(0)

    async def complete_inspected(self, task: OutboxTaskV1, completion: OutboxTaskCompletionV1) -> OutboxTaskV1:
        """对账只能在领取事务提交后完成，不允许采用普通删除事务的完成入口。"""
        raise AssertionError("对账任务必须在领取事务提交后完成")


class _NormalTransaction:
    """普通候选由后续真实领取样本还原，检查阶段不提前消费执行队列。"""

    def __init__(self, repository: _Repository, task_type: OutboxTaskTypeV1) -> None:
        self.repository, self.task_type = repository, task_type
        self.candidate: OutboxTaskV1 | None = None
        self.claimed: OutboxTaskV1 | None = None

    async def inspect_due(self) -> OutboxTaskV1 | None:
        self.repository.claim_calls.append((OutboxClaimActionV1.INSPECT_NEXT, self.task_type))
        queue = self.repository.claims.get((OutboxClaimActionV1.CLAIM_NEXT, self.task_type))
        claimed = queue[0] if queue else None
        if claimed is None:
            return None
        payload = claimed.payload_object()
        payload.pop("reconciliation", None)
        self.candidate = OutboxTaskV1(
            outbox_ref=claimed.outbox_ref, space_ref=claimed.space_ref, operation_ref=claimed.operation_ref,
            task_type=claimed.task_type, payload=payload, payload_canonical_bytes=None, payload_digest=None,
            state=OutboxTaskStateV1.PENDING, attempt_count=claimed.attempt_count - 1, next_attempt_at=None,
            external_result_digest=None, created_at=claimed.created_at, completed_at=None,
        )
        return self.candidate

    async def claim_inspected(self, candidate: OutboxTaskV1) -> OutboxTaskV1:
        assert candidate is self.candidate
        self.repository.claim_calls.append((OutboxClaimActionV1.CLAIM_INSPECTED, self.task_type))
        claimed = self.repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, self.task_type)].pop(0)
        assert claimed is not None
        self.claimed = claimed
        return claimed

    async def complete_inspected(self, task: OutboxTaskV1, completion: OutboxTaskCompletionV1) -> OutboxTaskV1:
        """只在原事务内完成刚领取的同一删除任务。"""
        assert task is self.claimed and task.task_type is OutboxTaskTypeV1.DELETION
        return await self.repository.complete(task, completion)


class _Runtime:
    """记录 profile 预检、普通执行和只读对账路径。"""

    async def inspect_task_residual(self, *, preflight: OneShotTaskPreflightV1) -> OneShotTaskInputV1 | None:
        """独立队列场景显式没有残留 owner；终态恢复用例自行注入其原任务。"""
        assert preflight.reconcile_only
        return None

    async def require_cas_producer_absent(self, producer: CasProducerIdentityV1) -> str | None:
        raise AssertionError("本夹具无 CAS 生产者")

    async def verify_completed_cas_reclaim_absent(self, inspection: CasReclaimTerminalInspectionV1) -> bool:
        raise AssertionError("本夹具无 CAS 删除执行者")

    def __init__(
        self,
        *,
        execute_error: Exception | None = None,
        reconcile_error: Exception | None = None,
        reconcile_result: OutboxTaskCompletionV1 | None = None,
        bind_error: Exception | None = None,
    ) -> None:
        self.execute_error = execute_error
        self.reconcile_error = reconcile_error
        self.reconcile_result = reconcile_result
        self.bind_error = bind_error
        self.profile_calls: list[tuple[OutboxTaskTypeV1, bool]] = []
        self.execute_calls: list[OutboxTaskV1] = []
        self.reconcile_calls: list[OutboxTaskV1] = []
        self.bind_calls: list[OutboxTaskV1] = []
        self.finalize_calls: list[
            tuple[OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1, OutboxTaskV1 | None, bool, bool]
        ] = []

    async def require_profile(
        self,
        task_type: OutboxTaskTypeV1,
        *,
        reconcile_only: bool,
    ) -> OneShotTaskPreflightV1:
        self.profile_calls.append((task_type, reconcile_only))
        runtime_seconds = task_profile_runtime_seconds_v1(task_type)
        deadline = _PRECLAIM_BOOTTIME_NS + (runtime_seconds + 300) * 1_000_000_000
        return OneShotTaskPreflightV1(
            task_type=task_type,
            reconcile_only=reconcile_only,
            sequence=len(self.profile_calls),
            profile_runtime_seconds=runtime_seconds,
            host_boot_id=None if reconcile_only else _HOST_BOOT_ID,
            preclaim_boottime_ns=None if reconcile_only else _PRECLAIM_BOOTTIME_NS,
            profile_deadline_boottime_ns=None if reconcile_only else deadline,
        )

    async def verify_deletion_claim(self, task: OutboxTaskV1, *, preflight: OneShotTaskPreflightV1) -> None:
        """显式模拟同行锁观察；新测试另行覆盖宿主拒绝与领取顺序。"""
        assert task.state is OutboxTaskStateV1.PENDING and task.task_type is preflight.task_type

    async def bind_reconcile_candidate(
        self,
        task: OutboxTaskV1,
        *,
        preflight: OneShotTaskPreflightV1,
    ) -> OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1:
        """模拟首次观察从旧实例恢复 host_boot_id、preclaim_boottime_ns、profile_deadline_boottime_ns。"""

        self.bind_calls.append(task)
        if self.bind_error is not None:
            raise self.bind_error
        deadline = _PRECLAIM_BOOTTIME_NS + (preflight.profile_runtime_seconds + 300) * 1_000_000_000
        return OneShotTaskPreflightV1(
            task_type=preflight.task_type,
            reconcile_only=True,
            sequence=preflight.sequence,
            profile_runtime_seconds=preflight.profile_runtime_seconds,
            host_boot_id=_HOST_BOOT_ID,
            preclaim_boottime_ns=_PRECLAIM_BOOTTIME_NS,
            profile_deadline_boottime_ns=deadline,
        )

    async def execute(
        self,
        task: OutboxTaskV1,
        *,
        preflight: OneShotTaskPreflightV1,
    ) -> OutboxTaskCompletionV1:
        assert preflight.task_type is task.task_type
        assert preflight.reconcile_only is False
        self.execute_calls.append(task)
        if self.execute_error is not None:
            raise self.execute_error
        return _succeeded_completion()

    async def reconcile(
        self,
        task: OutboxTaskV1,
        *,
        preflight: OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1,
    ) -> OutboxTaskCompletionV1:
        assert isinstance(preflight, OneShotTaskPreflightV1)
        assert preflight.task_type is task.task_type
        assert preflight.reconcile_only is True
        self.reconcile_calls.append(task)
        if self.reconcile_error is not None:
            raise self.reconcile_error
        return self.reconcile_result or _succeeded_completion()

    async def finalize_preflight(
        self,
        preflight: OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1,
        *,
        task: OutboxTaskV1 | None,
        result_persisted: bool,
        result_adopted: bool,
    ) -> None:
        self.finalize_calls.append((preflight, task, result_persisted, result_adopted))


def _succeeded_completion() -> OutboxTaskCompletionV1:
    """返回带独立结果摘要的成功建议。"""

    return OutboxTaskCompletionV1(
        terminal_state=OutboxTaskStateV1.SUCCEEDED,
        external_result_digest=_DIGEST,
        verified_result={"verified": True},
    )


class _Cursor:
    """记录 SQL，并逐次返回受控函数结果中的一行指定字段。"""

    def __init__(self, connection: _Connection) -> None:
        self._connection = connection

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> None:
        del exc_type, exc_value, traceback

    async def execute(
        self,
        query: str,
        params: tuple[object, ...] | None = None,
    ) -> None:
        self._connection.executions.append((query, params))

    async def fetchone(self) -> tuple[object, ...] | None:
        return self._connection.rows.pop(0)


class _Connection:
    """提供 adapter 所需的最小异步事务连接。"""

    def __init__(self, rows: list[tuple[object, ...] | None]) -> None:
        self.rows = rows
        self.executions: list[tuple[str, tuple[object, ...] | None]] = []

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield

    def cursor(self) -> _Cursor:
        return _Cursor(self)


def _install_postgres_open(
    monkeypatch: pytest.MonkeyPatch,
    connection: _Connection,
) -> list[PostgresCredentialProfileV1]:
    """以签名一致的上下文管理器替换真实 Secret/数据库连接。"""

    calls: list[PostgresCredentialProfileV1] = []

    @asynccontextmanager
    async def open_connection(
        profile: PostgresCredentialProfileV1,
        *, endpoints: KnowledgeServiceEndpointsV1 | None = None,
    ) -> AsyncIterator[_Connection]:
        assert endpoints is None
        calls.append(profile)
        yield connection

    monkeypatch.setattr(
        postgres_outbox,
        "open_postgres_async_transaction_connection",
        open_connection,
    )
    return calls
