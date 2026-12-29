"""验证索引构建任务只经 PostgreSQL 领取、更新心跳并提交固定阶段。"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Self, cast

import pytest

import knowledge_base.adapters.postgres.build_attempts as adapter_module
from knowledge_base.adapters.postgres.build_attempts import (
    PostgresBuildAttemptAuthority,
    PostgresBuildAttemptAuthorityError,
    PostgresBuildAttemptCompletion,
    PostgresBuildAttemptCompletionError,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1, PostgresStatementExecutionError
from knowledge_base.domain.build.build_attempts import (
    BuildAttemptClaimV1,
    BuildAttemptFailureStateV1,
)
from knowledge_base.domain.build.build_reuse import BuildReuseSummaryV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.ports.build_attempts import BuildAttemptWriteRejected

_UUID7_TIMESTAMP = 0x018F0A123456


def _uuid7(sequence: int) -> str:
    """生成规范且确定的 UUIDv7 测试值。"""

    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64) | (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


_SPACE_REF = _uuid7(1)
_ATTEMPT_REF = _uuid7(2)
_KNOWLEDGE_VERSION_REF = _uuid7(3)
_WRITER_CREDENTIAL_REF = _uuid7(4)
_WORKER_START_REF = _uuid7(5)
_OPERATION_REF = _uuid7(6)
_RETRIEVAL_MANIFEST_REF = _uuid7(7)
_FRESHNESS_SNAPSHOT_REF = _uuid7(8)
_SOURCE_REF = _uuid7(9)
_SOURCE_VERSION_REF = _uuid7(10)
_MATERIAL_REF = _uuid7(11)
_EVIDENCE_UNIT_REF = _uuid7(12)
_STARTED_AT = datetime(2026, 8, 30, 8, 0, tzinfo=UTC)
_COLLECTION_REF = f"kb_{_SPACE_REF.replace('-', '')}_{_ATTEMPT_REF.replace('-', '')}"
_ENDPOINTS = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)


class _AsyncUnitOfWork:
    """提供事务和游标需要的异步上下文。"""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        return None


class _Cursor(_AsyncUnitOfWork):
    """记录固定 SQL 和参数并返回预设单行。"""

    def __init__(self, row: Sequence[object] | None, execute_error: Exception | None = None) -> None:
        self.row = row
        self.execute_error = execute_error
        self.calls: list[tuple[str, Sequence[object] | None]] = []

    async def execute(self, query: str, params: Sequence[object] | None = None) -> object:
        self.calls.append((query, params))
        if self.execute_error is not None:
            raise self.execute_error
        return object()

    async def fetchone(self) -> Sequence[object] | None:
        return self.row


class _Connection:
    """提供适配器需要的最小异步事务连接。"""

    autocommit = False

    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def transaction(self) -> AbstractAsyncContextManager[object]:
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        return cast(AbstractAsyncContextManager[object], _AsyncUnitOfWork())

    def cursor(self) -> _Cursor:
        return self._cursor


def _row(
    *,
    heartbeat: int,
    state: str = "running",
    retrieval_manifest_ref: str | None = None,
    failure_code: str | None = None,
    finished_at: datetime | None = None,
) -> tuple[object, ...]:
    """形成领取和完成函数共用表类型返回的十四列记录。"""

    return (
        uuid.UUID(_SPACE_REF),
        uuid.UUID(_ATTEMPT_REF),
        uuid.UUID(_KNOWLEDGE_VERSION_REF),
        state,
        _COLLECTION_REF,
        uuid.UUID(_WRITER_CREDENTIAL_REF),
        _STARTED_AT + timedelta(hours=24),
        uuid.UUID(_WORKER_START_REF),
        heartbeat,
        None if retrieval_manifest_ref is None else uuid.UUID(retrieval_manifest_ref),
        failure_code,
        uuid.UUID(_OPERATION_REF),
        _STARTED_AT,
        finished_at,
    )


def _install_connection(
    monkeypatch: pytest.MonkeyPatch,
    row: Sequence[object] | None,
    *,
    execute_error: Exception | None = None,
) -> tuple[_Cursor, list[tuple[PostgresCredentialProfileV1, KnowledgeServiceEndpointsV1]]]:
    """安装只记录固定资料处理角色的连接替身。"""

    cursor = _Cursor(row, execute_error)
    profiles: list[tuple[PostgresCredentialProfileV1, KnowledgeServiceEndpointsV1]] = []

    @asynccontextmanager
    async def open_connection(
        profile: PostgresCredentialProfileV1,
        *,
        endpoints: KnowledgeServiceEndpointsV1,
    ) -> AsyncIterator[_Connection]:
        profiles.append((profile, endpoints))
        yield _Connection(cursor)

    monkeypatch.setattr(adapter_module, "open_postgres_async_transaction_connection", open_connection)
    return cursor, profiles


def _claim(monkeypatch: pytest.MonkeyPatch, *, heartbeat: int = 100_000_000_000) -> BuildAttemptClaimV1:
    """通过真实适配器转换形成后续心跳使用的领取结果。"""

    _install_connection(monkeypatch, _row(heartbeat=heartbeat))
    return asyncio.run(
        PostgresBuildAttemptAuthority(endpoints=_ENDPOINTS).claim(
            space_ref=_SPACE_REF,
            attempt_ref=_ATTEMPT_REF,
            worker_start_ref=_WORKER_START_REF,
            heartbeat_boottime_ns=heartbeat,
        )
    )


def test_control_finalizer_requests_existing_failure_phase_with_control_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """控制收口复用失败相位但使用自身凭据，完整领取身份仍由数据库核对。"""

    claim = _claim(monkeypatch)
    cursor, profiles = _install_connection(monkeypatch, _row(heartbeat=claim.heartbeat_boottime_ns, state="revoking"))
    result = asyncio.run(
        PostgresBuildAttemptCompletion(endpoints=_ENDPOINTS).request_finalization_failure(
            claim=claim,
            failure_code="build_finalization_access_changed",
        )
    )
    assert result.state == "revoking"
    assert profiles == [(PostgresCredentialProfileV1.CONTROL_SERVICE, _ENDPOINTS)]
    params = cursor.calls[0][1]
    assert params is not None and params[1:] == (False, "build_finalization_access_changed")
    assert '"phase":"request_failure_revoke"' in str(params[0])
    assert _WORKER_START_REF in str(params[0])


def _evidence_units() -> list[dict[str, object]]:
    """形成完成适配器接受的一项证据单元固定字段。"""

    return [
        {
            "content_byte_range": {"end_byte_exclusive": 8, "start_byte": 0},
            "content_digest_hex": "11" * 32,
            "content_object_ref": "sha256:" + "11" * 32,
            "evidence_unit_ref": _EVIDENCE_UNIT_REF,
            "material_ref": _MATERIAL_REF,
            "parent_stable_locator_ref": "page:1",
            "required_relations_digest_hex": "12" * 32,
            "stable_locator_ref": "page:1:block:1",
            "token_count": 8,
            "token_range": {"end_token_exclusive": 8, "start_token": 0},
            "unit_identity_digest_hex": "22" * 32,
            "point_write_digest_hex": "23" * 32,
            "retrieval_input_digest_hex": "24" * 32,
            "unit_kind": "paragraph",
            "unit_ordinal": 0,
        }
    ]


def _retrieval_manifest() -> dict[str, object]:
    """形成成功封存使用的检索清单，显式声明没有超长不可检索结构。"""

    return {
        "collection_ref": _COLLECTION_REF,
        "collection_schema_digest_hex": "31" * 32,
        "evidence_unit_count": 1,
        "manifest_digest_hex": "32" * 32,
        "manifest_digest_input_canonical_bytes_hex": b"{}".hex(),
        "non_retrievable_segments_canonical_bytes_hex": b'{"schema_version":1,"segments":[]}'.hex(),
        "point_count": 1,
        "point_evidence_inventory_digest_hex": "33" * 32,
        "qdrant_record_inventory_digest_hex": "34" * 32,
        "retrieval_manifest_ref": _RETRIEVAL_MANIFEST_REF,
        "index_finalization_record_digest_hex": "35" * 32,
    }


def _freshness_snapshot() -> dict[str, object]:
    """形成成功封存使用的时效快照及唯一来源项。"""

    return {
        "access_revision": 4,
        "evaluated_at": "2026-08-30T08:01:00Z",
        "freshness_policy_digest_hex": "41" * 32,
        "freshness_snapshot_ref": _FRESHNESS_SNAPSHOT_REF,
        "snapshot_digest_hex": "42" * 32,
        "snapshot_digest_input_canonical_bytes_hex": b"{}".hex(),
        "source_items": [
            {
                "access_state": "readable",
                "business_effective_at": None,
                "business_timezone": "Asia/Shanghai",
                "conflict_group_ref": None,
                "currentness": "current",
                "rights_effective_at": "2026-08-30T08:00:00Z",
                "rights_expires_at": "2026-08-30T10:00:00Z",
                "source_ref": _SOURCE_REF,
                "source_version_ref": _SOURCE_VERSION_REF,
            }
        ],
        "source_version_universe_digest_hex": "43" * 32,
        "supersession_digest_hex": "44" * 32,
        "valid_through": "2026-08-30T09:01:00Z",
    }


def _index_finalization_record() -> dict[str, object]:
    """形成成功封存前的临时资源清理与索引记录对账证据。"""

    return {
        "expected_record_count": 1,
        "expected_record_inventory_digest_hex": "51" * 32,
        "postgres_evidence_inventory_digest_hex": "51" * 32,
        "qdrant_record_count": 1,
        "qdrant_record_inventory_digest_hex": "51" * 32,
        "index_finalization_record_canonical_bytes_hex": b"{}".hex(),
        "temporary_attempt_resources_zero": True,
        "writer_credential_negative_probe_verified": True,
    }


def test_claim_uses_fixed_function_import_build_role_and_restores_all_identities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次领取只调用固定函数，并把数据库身份转换为不可变领域结果。"""

    heartbeat = 100_000_000_000
    cursor, profiles = _install_connection(monkeypatch, _row(heartbeat=heartbeat))

    claim = asyncio.run(
        PostgresBuildAttemptAuthority(endpoints=_ENDPOINTS).claim(
            space_ref=_SPACE_REF,
            attempt_ref=_ATTEMPT_REF,
            worker_start_ref=_WORKER_START_REF,
            heartbeat_boottime_ns=heartbeat,
        )
    )

    assert claim.knowledge_version_ref == _KNOWLEDGE_VERSION_REF
    assert claim.created_operation_ref == _OPERATION_REF
    assert claim.identity.writer_credential_ref == _WRITER_CREDENTIAL_REF
    assert claim.heartbeat_boottime_ns == heartbeat
    assert profiles == [(PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE, _ENDPOINTS)]
    statement, parameters = cursor.calls[0]
    assert "kb_control.claim_build_attempt" in statement
    assert parameters == (_SPACE_REF, _ATTEMPT_REF, _WORKER_START_REF, heartbeat)


def test_heartbeat_requires_fixed_interval_and_preserves_database_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """30 秒后的心跳使用同一任务和工作器，并只改变单调时钟值。"""

    first_heartbeat = 100_000_000_000
    claim = _claim(monkeypatch, heartbeat=first_heartbeat)
    next_heartbeat = first_heartbeat + 30_000_000_000
    cursor, profiles = _install_connection(monkeypatch, _row(heartbeat=next_heartbeat))

    renewed = asyncio.run(
        PostgresBuildAttemptAuthority(endpoints=_ENDPOINTS).heartbeat(
            claim=claim,
            heartbeat_boottime_ns=next_heartbeat,
        )
    )

    assert renewed.identity == claim.identity
    assert renewed.heartbeat_boottime_ns == next_heartbeat
    assert profiles == [(PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE, _ENDPOINTS)]
    assert cursor.calls[0][1] == (
        _SPACE_REF,
        _ATTEMPT_REF,
        _WORKER_START_REF,
        next_heartbeat,
    )


@pytest.mark.parametrize("elapsed_ns", [29_999_999_999, 300_000_000_000])
def test_heartbeat_rejects_early_or_stale_update_before_database(
    monkeypatch: pytest.MonkeyPatch,
    elapsed_ns: int,
) -> None:
    """过早更新和已经失效的任务都不触达数据库。"""

    first_heartbeat = 100_000_000_000
    claim = _claim(monkeypatch, heartbeat=first_heartbeat)
    cursor, profiles = _install_connection(monkeypatch, None)

    with pytest.raises(PostgresBuildAttemptAuthorityError, match="build_heartbeat_interval_invalid"):
        asyncio.run(
            PostgresBuildAttemptAuthority(endpoints=_ENDPOINTS).heartbeat(
                claim=claim,
                heartbeat_boottime_ns=first_heartbeat + elapsed_ns,
            )
        )

    assert cursor.calls == []
    assert profiles == []


@pytest.mark.parametrize(
    "row",
    [None, _row(heartbeat=100_000_000_000, state="revoking"), _row(heartbeat=100_000_000_001)],
)
def test_claim_rejects_missing_nonrunning_or_changed_database_result(
    monkeypatch: pytest.MonkeyPatch,
    row: Sequence[object] | None,
) -> None:
    """缺行、非运行状态或心跳值变化均不能形成领取结果。"""

    _install_connection(monkeypatch, row)
    with pytest.raises(PostgresBuildAttemptAuthorityError):
        asyncio.run(
            PostgresBuildAttemptAuthority(endpoints=_ENDPOINTS).claim(
                space_ref=_SPACE_REF,
                attempt_ref=_ATTEMPT_REF,
                worker_start_ref=_WORKER_START_REF,
                heartbeat_boottime_ns=100_000_000_000,
            )
        )


def test_invalid_uuid_is_rejected_before_database_access(monkeypatch: pytest.MonkeyPatch) -> None:
    """非 UUIDv7 任务身份不得触达数据库。"""

    cursor, profiles = _install_connection(monkeypatch, None)
    with pytest.raises(PostgresBuildAttemptAuthorityError, match="attempt_ref_invalid"):
        asyncio.run(
            PostgresBuildAttemptAuthority(endpoints=_ENDPOINTS).claim(
                space_ref=_SPACE_REF,
                attempt_ref="550e8400-e29b-41d4-a716-446655440000",
                worker_start_ref=_WORKER_START_REF,
                heartbeat_boottime_ns=100_000_000_000,
            )
        )
    assert cursor.calls == []
    assert profiles == []


@pytest.mark.parametrize(
    ("phase", "expected_state", "expected_succeeded", "expected_failure_code", "expected_fields"),
    [
        (
            "append_evidence_batch",
            "running",
            True,
            None,
            frozenset(
                {
                    "attempt_ref",
                    "batch_canonical_bytes_hex",
                    "batch_digest_hex",
                    "cas_publication_ref",
                    "commit_kind",
                    "evidence_units",
                    "reuse_summary",
                    "knowledge_version_ref",
                    "phase",
                    "space_ref",
                    "worker_start_ref",
                }
            ),
        ),
        (
            "request_success_revoke",
            "revoking",
            True,
            None,
            frozenset(
                {
                    "attempt_ref",
                    "commit_kind",
                    "knowledge_version_ref",
                    "non_retrievable_segments_canonical_bytes_hex",
                    "phase",
                    "space_ref",
                    "worker_start_ref",
                }
            ),
        ),
        (
            "request_failure_revoke",
            "revoking",
            False,
            "index_build_failed",
            frozenset(
                {
                    "attempt_ref",
                    "commit_kind",
                    "knowledge_version_ref",
                    "phase",
                    "space_ref",
                    "worker_start_ref",
                }
            ),
        ),
        (
            "finalize_success",
            "succeeded",
            True,
            None,
            frozenset(
                {
                    "attempt_ref",
                    "commit_kind",
                    "freshness_snapshot",
                    "knowledge_version_ref",
                    "phase",
                    "retrieval_manifest",
                    "index_finalization_record",
                    "space_ref",
                    "worker_start_ref",
                }
            ),
        ),
        (
            "finalize_failure",
            "failed",
            False,
            "index_build_failed",
            frozenset(
                {
                    "attempt_ref",
                    "commit_kind",
                    "knowledge_version_ref",
                    "phase",
                    "space_ref",
                    "terminal_state",
                    "worker_start_ref",
                }
            ),
        ),
    ],
)
def test_completion_uses_only_five_b_phases_three_parameters_and_exact_payloads(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    expected_state: str,
    expected_succeeded: bool,
    expected_failure_code: str | None,
    expected_fields: frozenset[str],
) -> None:
    """五个公开动作固定角色、三参数、精确字段集和重新读取的十四列结果。"""

    claim = _claim(monkeypatch)
    retrieval_manifest_ref = _RETRIEVAL_MANIFEST_REF if phase == "finalize_success" else None
    finished_at = _STARTED_AT + timedelta(minutes=5) if phase.startswith("finalize_") else None
    row_failure_code = expected_failure_code if phase == "finalize_failure" else None
    cursor, profiles = _install_connection(
        monkeypatch,
        _row(
            heartbeat=claim.heartbeat_boottime_ns,
            state=expected_state,
            retrieval_manifest_ref=retrieval_manifest_ref,
            failure_code=row_failure_code,
            finished_at=finished_at,
        ),
    )
    adapter = PostgresBuildAttemptCompletion(endpoints=_ENDPOINTS)

    if phase == "append_evidence_batch":
        result = asyncio.run(
            adapter.append_evidence_batch(
                claim=claim, publication_ref=claim.identity.attempt_ref, evidence_units=_evidence_units(),
                reuse_summary=BuildReuseSummaryV1(0, len(_evidence_units()), {"no_base": len(_evidence_units())}),
            )
        )
    elif phase == "request_success_revoke":
        result = asyncio.run(adapter.request_success_revoke(claim=claim))
    elif phase == "request_failure_revoke":
        result = asyncio.run(adapter.request_failure_revoke(claim=claim, failure_code="index_build_failed"))
    elif phase == "finalize_success":
        result = asyncio.run(
            adapter.finalize_success(
                claim=claim,
                retrieval_manifest=_retrieval_manifest(),
                freshness_snapshot=_freshness_snapshot(),
                index_finalization_record=_index_finalization_record(),
            )
        )
    else:
        result = asyncio.run(
            adapter.finalize_failure(
                claim=claim,
                terminal_state=BuildAttemptFailureStateV1.FAILED,
                failure_code="index_build_failed",
            )
        )

    assert result.state == expected_state
    assert result.retrieval_manifest_ref == retrieval_manifest_ref
    assert result.failure_code == row_failure_code
    expected_profile = (
        PostgresCredentialProfileV1.CONTROL_SERVICE
        if phase in {"finalize_success", "finalize_failure"}
        else PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE
    )
    assert profiles == [(expected_profile, _ENDPOINTS)]
    statement, parameters = cursor.calls[0]
    assert "kb_control.complete_build_attempt" in statement
    assert parameters is not None
    assert len(parameters) == 3
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    commit = cast(dict[str, object], json.loads(cast(str, parameters[0])))
    assert set(commit) == expected_fields
    assert commit["phase"] == phase
    assert commit["commit_kind"] == "build"
    assert parameters[1:] == (expected_succeeded, expected_failure_code)
    if phase == "request_success_revoke":
        assert commit["non_retrievable_segments_canonical_bytes_hex"] == b'{"schema_version":1,"segments":[]}'.hex()
    if phase == "append_evidence_batch":
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        evidence_units = cast(list[Mapping[str, object]], commit["evidence_units"])
        assert set(evidence_units[0]) == {
            "content_byte_range",
            "content_digest_hex",
            "content_object_ref",
            "evidence_unit_ref",
            "material_ref",
            "parent_stable_locator_ref",
            "required_relations_digest_hex",
            "stable_locator_ref",
            "token_count",
            "token_range",
            "unit_identity_digest_hex",
            "point_write_digest_hex",
            "retrieval_input_digest_hex",
            "unit_kind",
            "unit_ordinal",
        }
    if phase == "finalize_success":
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        assert set(cast(Mapping[str, object], commit["retrieval_manifest"])) == set(_retrieval_manifest())
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        freshness_snapshot = cast(Mapping[str, object], commit["freshness_snapshot"])
        assert set(freshness_snapshot) == set(_freshness_snapshot())
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        source_items = cast(list[Mapping[str, object]], freshness_snapshot["source_items"])
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        assert set(source_items[0]) == set(cast(list[Mapping[str, object]], _freshness_snapshot()["source_items"])[0])
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        assert set(cast(Mapping[str, object], commit["index_finalization_record"])) == set(_index_finalization_record())


def test_finalize_success_preserves_reviewed_conflict_group_in_source_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已评审的双来源冲突组进入同一封存提交，不能在适配边界被改成空值。"""

    claim = _claim(monkeypatch)
    conflict_group_ref = _uuid7(15)
    freshness_snapshot = _freshness_snapshot()
    source_items = freshness_snapshot["source_items"]
    assert isinstance(source_items, list) and all(isinstance(item, dict) for item in source_items)
    source_items[0]["conflict_group_ref"] = conflict_group_ref
    source_items.append({
        **source_items[0],
        "source_ref": _uuid7(13),
        "source_version_ref": _uuid7(14),
    })
    cursor, _profiles = _install_connection(
        monkeypatch,
        _row(
            heartbeat=claim.heartbeat_boottime_ns,
            state="succeeded",
            retrieval_manifest_ref=_RETRIEVAL_MANIFEST_REF,
            finished_at=_STARTED_AT + timedelta(minutes=5),
        ),
    )

    asyncio.run(PostgresBuildAttemptCompletion(endpoints=_ENDPOINTS).finalize_success(
        claim=claim,
        retrieval_manifest=_retrieval_manifest(),
        freshness_snapshot=freshness_snapshot,
        index_finalization_record=_index_finalization_record(),
    ))

    _statement, parameters = cursor.calls[0]
    assert parameters is not None
    raw_commit = parameters[0]
    assert isinstance(raw_commit, str)
    commit = json.loads(raw_commit)
    assert isinstance(commit, dict)
    sealed = commit["freshness_snapshot"]
    assert isinstance(sealed, dict)
    sealed_items = sealed["source_items"]
    assert isinstance(sealed_items, list) and all(isinstance(item, dict) for item in sealed_items)
    assert [item["conflict_group_ref"] for item in sealed_items] == [
        conflict_group_ref,
        conflict_group_ref,
    ]


@pytest.mark.parametrize(
    "row",
    [
        _row(heartbeat=100_000_000_000, state="revoking")[:-1],
        _row(heartbeat=100_000_000_000, state="revoking") + (None,),
    ],
)
def test_completion_rejects_any_non_fourteen_column_database_result(
    monkeypatch: pytest.MonkeyPatch,
    row: Sequence[object],
) -> None:
    """函数返回少列或多列都转换为完成适配器错误。"""

    claim = _claim(monkeypatch)
    _install_connection(monkeypatch, row)

    with pytest.raises(
        PostgresBuildAttemptCompletionError,
        match="build_attempt_completion_column_count_invalid",
    ):
        asyncio.run(PostgresBuildAttemptCompletion(endpoints=_ENDPOINTS).request_success_revoke(claim=claim))


def test_completion_rejects_payload_field_mismatch_before_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """证据单元出现 SQL 未冻结字段时不建立数据库连接。"""

    claim = _claim(monkeypatch)
    evidence_units = _evidence_units()
    evidence_units[0]["unfrozen_field"] = "forbidden"
    cursor, profiles = _install_connection(monkeypatch, None)

    with pytest.raises(PostgresBuildAttemptCompletionError, match="build_evidence_unit_fields_invalid"):
        asyncio.run(
            PostgresBuildAttemptCompletion(endpoints=_ENDPOINTS).append_evidence_batch(
                publication_ref=claim.identity.attempt_ref,
                claim=claim,
                evidence_units=evidence_units,
                reuse_summary=BuildReuseSummaryV1(0, len(evidence_units), {"no_base": len(evidence_units)}),
            )
        )

    assert cursor.calls == []
    assert profiles == []


@pytest.mark.parametrize(
    ("case", "error_code"),
    [
        ("negative_ordinal", "unit_ordinal_invalid"),
        ("bigint_overflow", "content_byte_range_invalid"),
        ("empty_token_range", "token_range_invalid"),
        ("empty_byte_range", "content_byte_range_invalid"),
        ("token_count_mismatch", "token_range_invalid"),
        ("content_identity_mismatch", "content_object_ref_invalid"),
        ("relations_digest_mismatch", "required_relations_digest_hex_invalid"),
        ("retrieval_digest_invalid", "retrieval_input_digest_hex_invalid"),
    ],
)
def test_completion_rejects_evidence_relation_mismatch_before_database(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    error_code: str,
) -> None:
    """范围、序号、正文对象和关系摘要均在打开数据库前收紧到持久化合同。"""

    claim = _claim(monkeypatch)
    units = _evidence_units()
    unit = units[0]
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    token_range = cast(dict[str, object], unit["token_range"])
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    byte_range = cast(dict[str, object], unit["content_byte_range"])
    if case == "negative_ordinal":
        unit["unit_ordinal"] = -1
    elif case == "bigint_overflow":
        byte_range["end_byte_exclusive"] = 1 << 63
    elif case == "empty_token_range":
        token_range["end_token_exclusive"] = token_range["start_token"]
    elif case == "empty_byte_range":
        byte_range["end_byte_exclusive"] = byte_range["start_byte"]
    elif case == "token_count_mismatch":
        unit["token_count"] = 7
    elif case == "content_identity_mismatch":
        unit["content_object_ref"] = "sha256:" + "ff" * 32
    elif case == "retrieval_digest_invalid":
        unit["retrieval_input_digest_hex"] = "a" * 63
    else:
        unit["required_relations_digest_hex"] = "AA" * 32
    cursor, profiles = _install_connection(monkeypatch, None)

    with pytest.raises(PostgresBuildAttemptCompletionError, match=error_code):
        asyncio.run(
            PostgresBuildAttemptCompletion(endpoints=_ENDPOINTS).append_evidence_batch(
                publication_ref=claim.identity.attempt_ref,
                claim=claim,
                evidence_units=units,
                reuse_summary=BuildReuseSummaryV1(0, len(units), {"no_base": len(units)}),
            )
        )

    assert cursor.calls == []
    assert profiles == []


def test_completion_rejects_more_than_sixteen_evidence_units_before_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一批最多十六项，使数据库可在单次提交内完整检查父图。"""

    claim = _claim(monkeypatch)
    units: list[dict[str, object]] = []
    for ordinal in range(17):
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        unit = cast(dict[str, object], json.loads(json.dumps(_evidence_units()[0])))
        unit["evidence_unit_ref"] = _uuid7(100 + ordinal)
        unit["stable_locator_ref"] = f"page:1:block:{ordinal + 1}"
        unit["unit_ordinal"] = ordinal
        units.append(unit)
    cursor, profiles = _install_connection(monkeypatch, None)

    with pytest.raises(PostgresBuildAttemptCompletionError, match="build_evidence_units_invalid"):
        asyncio.run(
            PostgresBuildAttemptCompletion(endpoints=_ENDPOINTS).append_evidence_batch(
                publication_ref=claim.identity.attempt_ref,
                claim=claim,
                evidence_units=units,
                reuse_summary=BuildReuseSummaryV1(0, len(units), {"no_base": len(units)}),
            )
        )

    assert cursor.calls == []
    assert profiles == []


@pytest.mark.parametrize(
    ("field_name", "invalid_value", "error_code"),
    [
        ("access_state", "blocked", "freshness_source_item_state_invalid"),
        ("conflict_group_ref", "550e8400-e29b-41d4-a716-446655440000", "freshness_conflict_group_ref_invalid"),
        ("conflict_group_ref", "0199a005-0000-7000-8000-00000000000A", "freshness_conflict_group_ref_invalid"),
        ("conflict_group_ref", 42, "freshness_conflict_group_ref_invalid"),
        ("rights_expires_at", 42, "rights_expires_at_invalid"),
    ],
)
def test_finalize_success_rejects_source_item_contract_mismatch_before_database(
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
    invalid_value: object,
    error_code: str,
) -> None:
    """来源项状态、冲突组 UUIDv7 或权利截止类型无效时不触达数据库。"""

    claim = _claim(monkeypatch)
    freshness_snapshot = _freshness_snapshot()
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    source_items = cast(list[dict[str, object]], freshness_snapshot["source_items"])
    source_items[0][field_name] = invalid_value
    cursor, profiles = _install_connection(monkeypatch, None)

    with pytest.raises(PostgresBuildAttemptCompletionError, match=error_code):
        asyncio.run(
            PostgresBuildAttemptCompletion(endpoints=_ENDPOINTS).finalize_success(
                claim=claim,
                retrieval_manifest=_retrieval_manifest(),
                freshness_snapshot=freshness_snapshot,
                index_finalization_record=_index_finalization_record(),
            )
        )

    assert cursor.calls == []
    assert profiles == []


def test_authority_maps_database_exception_without_leaking_driver_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """领取数据库异常只以领取适配器错误离开边界。"""

    _install_connection(monkeypatch, None, execute_error=ValueError("driver detail"))
    with pytest.raises(
        PostgresBuildAttemptAuthorityError,
        match="build_attempt_database_operation_failed",
    ) as raised:
        asyncio.run(
            PostgresBuildAttemptAuthority(endpoints=_ENDPOINTS).claim(
                space_ref=_SPACE_REF,
                attempt_ref=_ATTEMPT_REF,
                worker_start_ref=_WORKER_START_REF,
                heartbeat_boottime_ns=100_000_000_000,
            )
        )

    assert isinstance(raised.value.__cause__, ValueError)


def test_completion_maps_database_exception_without_leaking_driver_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完成函数数据库异常只以完成适配器错误离开边界。"""

    claim = _claim(monkeypatch)
    _install_connection(monkeypatch, None, execute_error=ValueError("driver detail"))
    with pytest.raises(
        PostgresBuildAttemptCompletionError,
        match="build_attempt_completion_database_failed",
    ) as raised:
        asyncio.run(PostgresBuildAttemptCompletion(endpoints=_ENDPOINTS).request_success_revoke(claim=claim))

    assert isinstance(raised.value.__cause__, ValueError)


@pytest.mark.parametrize("sqlstate,expected", [
    ("P0001", BuildAttemptWriteRejected), ("08006", PostgresBuildAttemptCompletionError),
])
def test_completion_distinguishes_confirmed_rejection_from_connection_loss(
    monkeypatch: pytest.MonkeyPatch, sqlstate: str, expected: type[Exception],
) -> None:
    """已退出事务的明确业务拒绝可清理；连接丢失继续保持结果未知语义。"""

    claim = _claim(monkeypatch)
    _install_connection(monkeypatch, None, execute_error=PostgresStatementExecutionError(sqlstate))
    with pytest.raises(expected):
        asyncio.run(PostgresBuildAttemptCompletion(endpoints=_ENDPOINTS).request_success_revoke(claim=claim))
