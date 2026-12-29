"""验证构建领取、心跳和五种阶段完成的返回身份拒绝发生在提交之前。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.postgres import build_attempts as postgres_build
from knowledge_base.adapters.postgres.build_attempts import (
    PostgresBuildAttemptAuthority,
    PostgresBuildAttemptAuthorityError,
    PostgresBuildAttemptCompletion,
    PostgresBuildAttemptCompletionError,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.domain.build.build_attempts import (
    BuildAttemptClaimV1,
    BuildAttemptFailureStateV1,
    BuildAttemptPhaseResultV1,
)
from knowledge_base.domain.build.build_reuse import BuildReuseSummaryV1
from knowledge_base.domain.build.vector_build import BuildAttemptIdentityV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)

_PHASES = (
    "claim",
    "heartbeat",
    "append_evidence_batch",
    "request_success_revoke",
    "request_failure_revoke",
    "finalize_success",
    "finalize_failure",
)
_ENDPOINTS = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
_START = datetime(2026, 8, 30, tzinfo=UTC)
_HEARTBEAT = 1_000_000_000
_RENEWED = 31_000_000_000
_DIGEST = "a" * 64


def _ref(sequence: int) -> str:
    """形成独立、非敏感且稳定的 UUIDv7 测试引用。"""

    return f"018f0a12-3456-7001-8000-{sequence:012x}"


def _claim() -> BuildAttemptClaimV1:
    """由真实领域对象核对完整任务身份，不绕过其构造约束。"""

    return BuildAttemptClaimV1(
        identity=BuildAttemptIdentityV1(
            space_ref=_ref(1),
            attempt_ref=_ref(2),
            collection_ref=f"kb_{_ref(1).replace('-', '')}_{_ref(2).replace('-', '')}",
            writer_credential_ref=_ref(3),
            started_at=_START,
            credential_expires_at=_START + timedelta(hours=24),
            worker_start_ref=_ref(4),
            state="running",
        ),
        knowledge_version_ref=_ref(5),
        created_operation_ref=_ref(6),
        heartbeat_boottime_ns=_HEARTBEAT,
    )


def _row(phase: str) -> list[object]:
    """独立形成该公开动作应返回的十四列数据库样本。"""

    claim = _claim()
    state = {
        "request_success_revoke": "revoking",
        "request_failure_revoke": "revoking",
        "finalize_success": "succeeded",
        "finalize_failure": "failed",
    }.get(phase, "running")
    return [
        claim.identity.space_ref,
        claim.identity.attempt_ref,
        claim.knowledge_version_ref,
        state,
        claim.identity.collection_ref,
        claim.identity.writer_credential_ref,
        claim.identity.credential_expires_at,
        claim.identity.worker_start_ref,
        _RENEWED if phase == "heartbeat" else _HEARTBEAT,
        _ref(7) if phase == "finalize_success" else None,
        "build_test_failed" if phase == "finalize_failure" else None,
        claim.created_operation_ref,
        _START,
        _START + timedelta(hours=1) if phase.startswith("finalize_") else None,
    ]


def _evidence() -> tuple[dict[str, object], ...]:
    """只提供通过本地字段合同的一批独立证据样本，不模拟数据库摘要校验。"""

    return (
        {
            "content_byte_range": {"start_byte": 0, "end_byte_exclusive": 3},
            "content_digest_hex": _DIGEST,
            "content_object_ref": "sha256:" + _DIGEST,
            "evidence_unit_ref": _ref(8),
            "material_ref": _ref(9),
            "parent_stable_locator_ref": "document",
            "required_relations_digest_hex": _DIGEST,
            "stable_locator_ref": "document:0",
            "token_count": 1,
            "token_range": {"start_token": 0, "end_token_exclusive": 1},
            "unit_identity_digest_hex": _DIGEST,
            "point_write_digest_hex": _DIGEST,
            "retrieval_input_digest_hex": _DIGEST,
            "unit_kind": "prose",
            "unit_ordinal": 0,
        },
    )


def _finalization_inputs() -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    """声明三个独立协议样本；本专项只验证本地字段检查及事务提交时序。"""

    manifest: dict[str, object] = {
        "collection_ref": _claim().identity.collection_ref,
        "collection_schema_digest_hex": _DIGEST,
        "evidence_unit_count": 1,
        "manifest_digest_hex": _DIGEST,
        "manifest_digest_input_canonical_bytes_hex": "7b7d",
        "non_retrievable_segments_canonical_bytes_hex": b'{"schema_version":1,"segments":[]}'.hex(),
        "point_count": 1,
        "point_evidence_inventory_digest_hex": _DIGEST,
        "qdrant_record_inventory_digest_hex": _DIGEST,
        "retrieval_manifest_ref": _ref(7),
        "index_finalization_record_digest_hex": _DIGEST,
    }
    freshness: dict[str, object] = {
        "access_revision": 1,
        "evaluated_at": _START.isoformat(),
        "freshness_policy_digest_hex": _DIGEST,
        "freshness_snapshot_ref": _ref(10),
        "snapshot_digest_hex": _DIGEST,
        "snapshot_digest_input_canonical_bytes_hex": "7b7d",
        "source_items": [
            {
                "access_state": "readable",
                "business_effective_at": None,
                "business_timezone": "UTC",
                "conflict_group_ref": None,
                "currentness": "current",
                "rights_effective_at": _START.isoformat(),
                "rights_expires_at": (_START + timedelta(days=1)).isoformat(),
                "source_ref": _ref(11),
                "source_version_ref": _ref(12),
            }
        ],
        "source_version_universe_digest_hex": _DIGEST,
        "supersession_digest_hex": _DIGEST,
        "valid_through": (_START + timedelta(hours=2)).isoformat(),
    }
    finalization: dict[str, object] = {
        "expected_record_count": 1,
        "expected_record_inventory_digest_hex": _DIGEST,
        "postgres_evidence_inventory_digest_hex": _DIGEST,
        "qdrant_record_count": 1,
        "qdrant_record_inventory_digest_hex": _DIGEST,
        "index_finalization_record_canonical_bytes_hex": "7b7d",
        "temporary_attempt_resources_zero": True,
        "writer_credential_negative_probe_verified": True,
    }
    return manifest, freshness, finalization


class _Database:
    """只替换数据库边界，显式记录提交、回滚和资源退出次序。"""

    def __init__(self, row: Sequence[object] | None, *, fail_at: str = "none") -> None:
        self.row = row
        self.fail_at = fail_at
        self.events: list[str] = []
        self.statements: list[tuple[str, Sequence[object] | None]] = []

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """正常退出提交，任何异常包括取消都回滚，不吞掉受测适配器异常。"""

        self.events.append("begin")
        try:
            yield
        except BaseException:
            self.events.append("rollback")
            raise
        else:
            self.events.append("commit")

    @asynccontextmanager
    async def cursor(self) -> AsyncIterator[_Database]:
        """保留真实上下文顺序，使游标关闭失败同样进入事务回滚路径。"""

        try:
            yield self
        finally:
            self.events.append("cursor_closed")
            if self.fail_at == "close":
                raise OSError("test_cursor_close_failed")

    async def execute(self, query: str, params: Sequence[object] | None = None) -> None:
        """记录唯一固定 SQL；异常只在明确指定的外部动作发生。"""

        self.events.append("execute")
        self.statements.append((query, params))
        if self.fail_at == "execute":
            raise OSError("test_execute_failed")

    async def fetchone(self) -> Sequence[object] | None:
        """返回未替代领域解码的原始行，或模拟读取与取消失败。"""

        self.events.append("fetch")
        if self.fail_at == "fetch":
            raise OSError("test_fetch_failed")
        if self.fail_at == "cancel":
            raise asyncio.CancelledError()
        return self.row


def _install_connection(
    monkeypatch: pytest.MonkeyPatch, database: _Database, *, phase: str = "append_evidence_batch"
) -> None:
    """仅替换适配器导入的连接入口，保留全部 SQL、领域构造和身份检查。"""

    @asynccontextmanager
    async def open_connection(
        profile: PostgresCredentialProfileV1,
        *,
        endpoints: KnowledgeServiceEndpointsV1,
    ) -> AsyncIterator[_Database]:
        """核对未扩权的 profile 与同一端点，连接始终在事务之后关闭。"""

        expected_profile = (
            PostgresCredentialProfileV1.CONTROL_SERVICE
            if phase in {"finalize_success", "finalize_failure"}
            else PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE
        )
        assert profile is expected_profile
        assert endpoints is _ENDPOINTS
        try:
            yield database
        finally:
            database.events.append("connection_closed")

    monkeypatch.setattr(postgres_build, "open_postgres_async_transaction_connection", open_connection)


async def _invoke(phase: str) -> BuildAttemptClaimV1 | BuildAttemptPhaseResultV1:
    """从实际七个公开入口进入，不直接调用私有事务帮助函数。"""

    claim = _claim()
    authority = PostgresBuildAttemptAuthority(endpoints=_ENDPOINTS)
    completion = PostgresBuildAttemptCompletion(endpoints=_ENDPOINTS)
    if phase == "claim":
        return await authority.claim(
            space_ref=claim.identity.space_ref,
            attempt_ref=claim.identity.attempt_ref,
            worker_start_ref=claim.identity.worker_start_ref,
            heartbeat_boottime_ns=_HEARTBEAT,
        )
    if phase == "heartbeat":
        return await authority.heartbeat(claim=claim, heartbeat_boottime_ns=_RENEWED)
    if phase == "append_evidence_batch":
        return await completion.append_evidence_batch(
            claim=claim, publication_ref=claim.identity.attempt_ref, evidence_units=_evidence(),
            reuse_summary=BuildReuseSummaryV1(0, len(_evidence()), {"no_base": len(_evidence())}),
        )
    if phase == "request_success_revoke":
        return await completion.request_success_revoke(claim=claim)
    if phase == "request_failure_revoke":
        return await completion.request_failure_revoke(claim=claim, failure_code="build_test_failed")
    if phase == "finalize_success":
        manifest, freshness, record = _finalization_inputs()
        return await completion.finalize_success(
            claim=claim,
            retrieval_manifest=manifest,
            freshness_snapshot=freshness,
            index_finalization_record=record,
        )
    if phase == "finalize_failure":
        return await completion.finalize_failure(
            claim=claim, terminal_state=BuildAttemptFailureStateV1.FAILED, failure_code="build_test_failed"
        )
    raise AssertionError("unknown_test_phase")


@pytest.mark.parametrize("phase", _PHASES)
@pytest.mark.parametrize("mutation", ("missing", "columns", "worker", "heartbeat", "state", "time"))
def test_rejected_return_row_rolls_back_before_leaving_database(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    mutation: str,
) -> None:
    """七个公开动作的结构或身份拒绝都必须回滚，禁止已提交再向调用方报告拒绝。"""

    row = _row(phase)
    if mutation == "columns":
        row.pop()
    elif mutation == "worker":
        row[7] = _ref(99)
    elif mutation == "heartbeat":
        row[8] = 123
    elif mutation == "state":
        row[3] = "pending"
    elif mutation == "time":
        row[12] = _START.replace(tzinfo=None)
    database = _Database(None if mutation == "missing" else row)
    _install_connection(monkeypatch, database, phase=phase)
    error_type = (
        PostgresBuildAttemptAuthorityError if phase in {"claim", "heartbeat"} else PostgresBuildAttemptCompletionError
    )
    with pytest.raises(error_type):
        asyncio.run(_invoke(phase))
    assert database.events == ["begin", "execute", "fetch", "cursor_closed", "rollback", "connection_closed"]
    assert len(database.statements) == 1


@pytest.mark.parametrize("phase", _PHASES)
def test_valid_result_commits_once_after_all_checks(monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    """合法结果只提交一次；固定 SQL 参数、领取心跳与阶段投影保持原样。"""

    database = _Database(_row(phase))
    _install_connection(monkeypatch, database, phase=phase)
    result = asyncio.run(_invoke(phase))
    assert database.events == ["begin", "execute", "fetch", "cursor_closed", "commit", "connection_closed"]
    assert len(database.statements) == 1
    query, params = database.statements[0]
    assert params is not None
    if phase in {"claim", "heartbeat"}:
        assert isinstance(result, BuildAttemptClaimV1)
        assert "kb_control.claim_build_attempt" in query
        heartbeat = _RENEWED if phase == "heartbeat" else _HEARTBEAT
        assert params == (_ref(1), _ref(2), _ref(4), heartbeat)
        assert result.heartbeat_boottime_ns == heartbeat
    else:
        assert isinstance(result, BuildAttemptPhaseResultV1)
        assert "kb_control.complete_build_attempt" in query
        assert len(params) == 3
        payload = params[0]
        assert isinstance(payload, str)
        commit = json.loads(payload)
        assert commit["phase"] == phase
        assert commit["attempt_ref"] == _ref(2)
        assert commit["worker_start_ref"] == _ref(4)
        assert params[1] is (phase not in {"request_failure_revoke", "finalize_failure"})
        assert params[2] == ("build_test_failed" if "failure" in phase else None)


@pytest.mark.parametrize("phase", _PHASES)
@pytest.mark.parametrize("fail_at", ("execute", "fetch", "close", "cancel"))
def test_database_and_cancellation_failures_never_commit(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    fail_at: str,
) -> None:
    """外部动作失败和取消继续传播并回滚，不因上下文重排吞掉取消或漏关资源。"""

    database = _Database(_row(phase), fail_at=fail_at)
    _install_connection(monkeypatch, database, phase=phase)
    if fail_at == "cancel":
        error_type: type[BaseException] = asyncio.CancelledError
    elif phase in {"claim", "heartbeat"}:
        error_type = PostgresBuildAttemptAuthorityError
    else:
        error_type = PostgresBuildAttemptCompletionError
    with pytest.raises(error_type):
        asyncio.run(_invoke(phase))
    assert database.events[-3:] == ["cursor_closed", "rollback", "connection_closed"]
    assert "commit" not in database.events


@pytest.mark.parametrize("field_index", (2, 5, 11))
def test_heartbeat_keeps_previous_immutable_identity_inside_transaction(
    monkeypatch: pytest.MonkeyPatch,
    field_index: int,
) -> None:
    """续持返回的版本、凭据或创建操作即使自身合法，跨领取变化仍必须触发回滚。"""

    row = _row("heartbeat")
    row[field_index] = _ref(99)
    database = _Database(row)
    _install_connection(monkeypatch, database)
    with pytest.raises(PostgresBuildAttemptAuthorityError, match="build_heartbeat_identity_changed"):
        asyncio.run(_invoke("heartbeat"))
    assert database.events[-3:] == ["cursor_closed", "rollback", "connection_closed"]


@pytest.mark.parametrize("phase", ("finalize_success", "finalize_failure"))
def test_completion_expected_manifest_and_failure_are_checked_before_commit(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    """封存引用或失败代码自身合法但不等于本次建议时，同样不能先提交后报错。"""

    row = _row(phase)
    row[9 if phase == "finalize_success" else 10] = _ref(99) if phase == "finalize_success" else "other_failure"
    database = _Database(row)
    _install_connection(monkeypatch, database, phase=phase)
    with pytest.raises(PostgresBuildAttemptCompletionError):
        asyncio.run(_invoke(phase))
    assert database.events[-3:] == ["cursor_closed", "rollback", "connection_closed"]


@pytest.mark.parametrize("phase", ("append_evidence_batch", "request_success_revoke", "request_failure_revoke"))
def test_well_formed_wrong_phase_state_is_rejected_by_common_decoder(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    """状态自身合法但不属于本次动作时，由公共返回校验在提交前拒绝，不依赖追加动作的重复判断。"""

    row = _row(phase)
    other_state = "revoking" if phase == "append_evidence_batch" else "running"
    row[3] = other_state
    assert postgres_build._phase_result_from_row(row, claim=_claim(), expected_state=other_state).state == other_state
    database = _Database(row)
    _install_connection(monkeypatch, database)
    with pytest.raises(PostgresBuildAttemptCompletionError, match="build_attempt_completion_identity_changed"):
        asyncio.run(_invoke(phase))
    assert database.events[-3:] == ["cursor_closed", "rollback", "connection_closed"]
    assert "commit" not in database.events


def test_append_reuses_one_canonical_batch_for_digest_and_database_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    """证据数组只规范化一次，同一字节用于长度限制、摘要和固定 SQL 载荷，不改变任何输入字段。"""

    database = _Database(_row("append_evidence_batch"))
    _install_connection(monkeypatch, database)
    original_encoder = postgres_build._canonical_evidence_batch_bytes
    encoded_batches: list[bytes] = []

    def encode_batch(value: Sequence[Mapping[str, object]]) -> bytes:
        """计数真实编码结果，不替换 JSON 规范化或输入验证。"""

        encoded = original_encoder(value)
        encoded_batches.append(encoded)
        return encoded

    monkeypatch.setattr(postgres_build, "_canonical_evidence_batch_bytes", encode_batch)
    asyncio.run(_invoke("append_evidence_batch"))
    assert len(encoded_batches) == 1
    params = database.statements[0][1]
    assert params is not None and isinstance(params[0], str)
    commit = json.loads(params[0])
    expected = b"[" + b",".join(canonical_json_bytes_v1(item) for item in _evidence()) + b"]"
    assert encoded_batches[0] == bytes.fromhex(commit["batch_canonical_bytes_hex"]) == expected
    assert commit["batch_digest_hex"] == sha256(expected).hexdigest()
    assert commit["evidence_units"] == list(_evidence())
    assert database.events[-2:] == ["commit", "connection_closed"]
