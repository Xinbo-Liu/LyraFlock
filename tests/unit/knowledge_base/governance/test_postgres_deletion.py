"""覆盖独立观察不能维护、残留不能成功，以及重复领取不能重新改写已清理关系。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.postgres import deletion
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)

_REF = "0199a005-0000-7000-8000-000000000001"
_OBLIGATION = "0199a005-0000-7000-8000-000000000002"
_PREPARATION = "0199a005-0000-7000-8000-000000000003"
_ENDPOINTS = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)


def _input() -> OneShotTaskInputV1:
    return OneShotTaskInputV1(
        outbox_ref=_REF,
        operation_ref=_REF,
        attempt_count=1,
        task_code="kb-deletion-once",
        candidate_lock_digest="sha256:" + "a" * 64,
        version_manifest_digest="sha256:" + "b" * 64,
        database_claimed_at=datetime(2026, 9, 7, tzinfo=UTC),
        host_boot_id="12345678-1234-4234-8234-123456789abc",
        preclaim_boottime_ns=1,
        profile_deadline_boottime_ns=(1 << 64) - 1,
        task_input={
            "obligation_ref": _OBLIGATION,
            "target_kind": "postgres_relation",
            "target_ref": "postgres_relation|build_attempt|" + _REF,
        },
    )


def _snapshot(*, remaining: bool) -> deletion._DeletionSnapshot:
    return deletion._DeletionSnapshot(
        _OBLIGATION,
        "postgres_relation",
        "postgres_relation|build_attempt|" + _REF,
        _PREPARATION,
        ("kb_catalog.evidence_unit",) if remaining else (),
        ("base/123/456",) if remaining else (),
        (),
        None if remaining else "000000010000000000000002",
        True,
        not remaining,
    )


@pytest.mark.parametrize("remaining", [False, True])
def test_independent_observer_never_opens_maintenance_connection(
    monkeypatch: pytest.MonkeyPatch,
    remaining: bool,
) -> None:
    """独立观察如实报告残留并生成可核对摘要，不能偷偷再次执行删除。"""
    monkeypatch.setattr(deletion, "_read_snapshot", lambda *_: _snapshot(remaining=remaining))
    monkeypatch.setattr(
        deletion, "open_postgres_maintenance_connection_v1", lambda **_: pytest.fail("observer maintained")
    )
    result = deletion.run_postgres_deletion_once_v1(_input(), observation_only=True, endpoints=_ENDPOINTS)
    assert result["target_absent"] is (not remaining)
    assert result["absence_probe_digest"] != _snapshot(remaining=not remaining).result()["absence_probe_digest"]


def test_resume_rechecks_after_lock_and_does_not_rewrite_already_removed_relation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """另一维护者在锁前已清除旧关系时，本次恢复不能再次执行昂贵的整表改写。"""
    snapshots = iter((_snapshot(remaining=True), _snapshot(remaining=False)))
    monkeypatch.setattr(deletion, "_read_snapshot", lambda *_: next(snapshots))
    monkeypatch.setattr(deletion, "_set_budget", lambda *_: None)
    commands: list[str] = []

    class Cursor:
        def __enter__(self) -> Cursor:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def execute(self, query: str, params: tuple[object, ...] | None = None) -> None:
            commands.append(query)

        def fetchone(self) -> tuple[object, ...]:
            return (True,)

    class Connection:
        def cursor(self) -> Cursor:
            return Cursor()

    @contextmanager
    def connect(**_: object) -> Iterator[Connection]:
        yield Connection()

    monkeypatch.setattr(deletion, "open_postgres_maintenance_connection_v1", connect)
    result = deletion.run_postgres_deletion_once_v1(_input(), observation_only=False, endpoints=_ENDPOINTS)
    assert result["target_absent"] is True
    assert commands == ["SELECT pg_catalog.pg_try_advisory_lock(1230263115,1112944691)"]


def test_retirement_is_recorded_under_same_lock_after_rewrite_before_wal_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """物理改写后才由持锁连接记录截止；原始任务载荷不能因维护发生变化。"""
    pending = _snapshot(remaining=True)
    snapshots = iter((pending, pending, pending, _snapshot(remaining=False)))
    monkeypatch.setattr(deletion, "_read_snapshot", lambda *_: next(snapshots))
    monkeypatch.setattr(deletion, "_set_budget", lambda *_: None)
    task = _input()
    original = task.task_input_object()
    calls: list[tuple[str, object]] = []

    class Cursor:
        def __enter__(self) -> Cursor:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def execute(self, query: str, params: tuple[object, ...] | None = None) -> None:
            calls.append((query, params))

        def fetchone(self) -> tuple[object, ...]:
            if "try_advisory_lock" in calls[-1][0]:
                return (True,)
            return ("000000010000000000000002",)

    class Connection:
        def cursor(self) -> Cursor:
            return Cursor()

    @contextmanager
    def connect(**_: object) -> Iterator[Connection]:
        yield Connection()

    monkeypatch.setattr(deletion, "open_postgres_maintenance_connection_v1", connect)
    result = deletion.run_postgres_deletion_once_v1(task, observation_only=False, endpoints=_ENDPOINTS)
    assert result["target_absent"] is True
    assert [query for query, _ in calls] == [
        "SELECT pg_catalog.pg_try_advisory_lock(1230263115,1112944691)",
        "VACUUM (FULL) kb_catalog.evidence_unit",
        "CHECKPOINT",
        "SELECT kb_control.record_postgres_deletion_retirement_v1(%s,%s,%s,%s::jsonb)",
        "SELECT pg_catalog.pg_switch_wal()",
        "CHECKPOINT",
    ]
    assert calls[3][1] == (
        task.outbox_ref,
        task.operation_ref,
        task.attempt_count,
        canonical_json_bytes_v1(original).decode("utf-8"),
    )
    assert task.task_input_object() == original
