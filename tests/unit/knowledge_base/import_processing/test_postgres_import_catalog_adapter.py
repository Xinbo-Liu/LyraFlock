"""验证资料导入 PostgreSQL 适配器只调用四个固定受控函数。"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace, TracebackType
from typing import Self, cast

import pytest

import knowledge_base.adapters.postgres.cas_publication as publication_module
import knowledge_base.adapters.postgres.import_catalog as adapter_module
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.import_catalog import (
    PostgresImportCatalog,
    PostgresImportCatalogError,
)
from knowledge_base.domain.build.cas_publication import CasPublicationObjectV1, cas_publication_collection_digest_v1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.import_processing.diagnostics import DocumentIssueV1, ImportDiagnosticV1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1
from knowledge_base.ports.imports import (
    ImportCatalogRejected,
    ImportProcessingClaimLostError,
    ImportProcessingClaimV1,
    ImportProcessingStageV1,
    ImportTerminalStateV1,
)

_UUID7_TIMESTAMP = 0x018F0A123456


def _uuid7(sequence: int) -> str:
    """生成规范、可排序的确定性 UUIDv7。"""

    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64) | (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


_SPACE_REF = _uuid7(1)
_PACKAGE_REF = _uuid7(2)
_OPERATION_REF = _uuid7(3)
_CLAIM_REF = _uuid7(4)
_SOURCE_REF = _uuid7(5)
_VERSION_REF = _uuid7(6)
_CLAIM_EXPIRES_AT = datetime(2026, 8, 30, 12, 0, tzinfo=UTC)
_ENDPOINTS = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)


def _catalog() -> PostgresImportCatalog:
    """构造绑定隔离联调端点的资料目录适配器。"""

    return PostgresImportCatalog(endpoints=_ENDPOINTS)


class _AsyncUnitOfWork:
    """供事务和游标共用的无副作用异步上下文。"""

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
    """记录固定 SQL 与参数并返回预设单行。"""

    def __init__(
        self,
        row: Sequence[object] | None,
        *,
        execute_error: Exception | None = None,
    ) -> None:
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
    """提供适配器所需的最小事务连接形状。"""

    autocommit = False

    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def transaction(self) -> AbstractAsyncContextManager[object]:
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        return cast(AbstractAsyncContextManager[object], _AsyncUnitOfWork())

    def cursor(self) -> _Cursor:
        return self._cursor


def _package() -> ImmutableImportPackageV1:
    """构造适配器边界已经接收的不可变领域包。"""

    digest_input = b'{"schema_version":1}'
    return ImmutableImportPackageV1(
        package_ref=_PACKAGE_REF,
        space_ref=_SPACE_REF,
        producer_identity_source="workbench",
        producer_ref="system:test",
        produced_at="2026-08-30T08:00:00.000000Z",
        manifest_digest="sha256:" + sha256(digest_input).hexdigest(),
        manifest_canonical_bytes=b'{"manifest_digest":"test","schema_version":1}',
        manifest_digest_input_canonical_bytes=digest_input,
        objects=(),
        acl_policies=(),
        total_size_bytes=1,
    )


def _processing_row(
    *,
    stage: str = "identity_check",
    revision: int = 1,
    expires_at: datetime = _CLAIM_EXPIRES_AT,
) -> tuple[object, ...]:
    """形成受控函数返回的八列 processing 记录。"""

    return (
        uuid.UUID(_SPACE_REF),
        uuid.UUID(_PACKAGE_REF),
        "processing",
        stage,
        revision,
        uuid.UUID(_CLAIM_REF),
        expires_at,
        uuid.UUID(_OPERATION_REF),
    )


def _claim(*, stage: str = "identity_check", revision: int = 1) -> ImportProcessingClaimV1:
    """形成后续数据库调用使用的类型化领取记录。"""

    return ImportProcessingClaimV1(
        space_ref=_SPACE_REF,
        import_package_ref=_PACKAGE_REF,
        processing_stage=stage,
        processing_revision=revision,
        processing_claim_ref=_CLAIM_REF,
        processing_claim_expires_at=_CLAIM_EXPIRES_AT,
        processing_operation_ref=_OPERATION_REF,
    )


def _install_connection(
    monkeypatch: pytest.MonkeyPatch,
    row: Sequence[object] | None,
    *,
    execute_error: Exception | None = None,
) -> tuple[_Cursor, list[PostgresCredentialProfileV1]]:
    """安装只接受固定 profile 的异步连接替身。"""

    cursor = _Cursor(row, execute_error=execute_error)
    profiles: list[PostgresCredentialProfileV1] = []

    @asynccontextmanager
    async def open_connection(
        profile: PostgresCredentialProfileV1,
        *,
        endpoints: KnowledgeServiceEndpointsV1,
    ) -> AsyncIterator[_Connection]:
        assert endpoints is _ENDPOINTS
        profiles.append(profile)
        yield _Connection(cursor)

    monkeypatch.setattr(adapter_module, "open_postgres_async_transaction_connection", open_connection)
    return cursor, profiles


def test_claim_binds_exact_manifest_bytes_and_import_build_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """领取只调用八参数函数，并传递完整清单与自身摘要输入字节。"""

    cursor, profiles = _install_connection(monkeypatch, _processing_row())
    package = _package()

    result = asyncio.run(
        _catalog().claim(
            package=package,
            operation_ref=_OPERATION_REF,
            claim_ref=_CLAIM_REF,
            claim_expires_at=_CLAIM_EXPIRES_AT,
        )
    )

    assert result == _claim()
    assert profiles == [PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE]
    statement, parameters = cursor.calls[0]
    assert "kb_control.claim_import_package" in statement
    assert "kb_catalog." not in statement
    assert parameters is not None
    assert parameters[2:5] == (
        package.manifest_canonical_bytes,
        package.manifest_digest_input_canonical_bytes,
        bytes.fromhex(package.manifest_digest.removeprefix("sha256:")),
    )


def test_claim_none_preserves_busy_or_terminal_validation_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """函数无返回行是显式未领取，不由适配器补查基础表。"""

    cursor, _profiles = _install_connection(monkeypatch, None)
    result = asyncio.run(
        _catalog().claim(
            package=_package(),
            operation_ref=_OPERATION_REF,
            claim_ref=_CLAIM_REF,
            claim_expires_at=_CLAIM_EXPIRES_AT,
        )
    )
    assert result is None
    assert len(cursor.calls) == 1


def test_heartbeat_restores_exact_revision_and_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """续期要求修订加一、阶段不变且时间精确回显。"""

    renewed_at = _CLAIM_EXPIRES_AT + timedelta(minutes=1)
    cursor, profiles = _install_connection(
        monkeypatch,
        _processing_row(revision=2, expires_at=renewed_at),
    )
    result = asyncio.run(
        _catalog().heartbeat(
            claim=_claim(),
            claim_expires_at=renewed_at,
        )
    )
    assert result.processing_revision == 2
    assert result.processing_stage == "identity_check"
    assert profiles == [PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE]
    assert "kb_control.heartbeat_import_package" in cursor.calls[0][0]


@pytest.mark.parametrize(
    "message",
    (
        "import_processing_revision_or_claim_conflict",
        "import_processing_claim_expired",
        "import_heartbeat_operation_state_conflict",
    ),
)
def test_heartbeat_converts_only_explicit_database_claim_conflicts(
    monkeypatch: pytest.MonkeyPatch,
    message: str,
) -> None:
    """数据库明确报告修订号、占用或操作冲突时返回固定异常。"""

    database_error = RuntimeError(message)
    # 故障注入替身：为 psycopg 异常注入仅含主消息的诊断对象。
    database_error.diag = SimpleNamespace(message_primary=message)  # type: ignore[attr-defined]
    _cursor, _profiles = _install_connection(
        monkeypatch,
        None,
        execute_error=database_error,
    )

    with pytest.raises(ImportProcessingClaimLostError, match=message):
        asyncio.run(
            _catalog().heartbeat(
                claim=_claim(),
                claim_expires_at=_CLAIM_EXPIRES_AT + timedelta(seconds=30),
            )
        )


def test_heartbeat_preserves_unrelated_database_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未登记的数据库故障保持原始异常类型和原因。"""

    database_error = RuntimeError("database_unavailable")
    _cursor, _profiles = _install_connection(
        monkeypatch,
        None,
        execute_error=database_error,
    )

    with pytest.raises(RuntimeError, match="database_unavailable") as captured:
        asyncio.run(
            _catalog().heartbeat(
                claim=_claim(),
                claim_expires_at=_CLAIM_EXPIRES_AT + timedelta(seconds=30),
            )
        )
    assert captured.value is database_error


@pytest.mark.parametrize(("message", "expected_error"), [
    ("import_package_commit_revision_or_claim_conflict", ImportProcessingClaimLostError),
    ("import_content_already_exists", ImportCatalogRejected),
    ("visual_backfill_source_changed", ImportCatalogRejected),
    ("visual_backfill_coverage_incomplete", ImportCatalogRejected),
])
def test_commit_converts_database_claim_conflict(
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    expected_error: type[RuntimeError],
) -> None:
    """最终提交区分领取失效与已存在内容；后者不能作为基础设施错误重试。"""

    database_error = RuntimeError(message)
    # 故障注入替身：为 psycopg 异常注入仅含主消息的诊断对象。
    database_error.diag = SimpleNamespace(message_primary=message)  # type: ignore[attr-defined]
    _cursor, _profiles = _install_connection(monkeypatch, None, execute_error=database_error)

    with pytest.raises(expected_error, match=message):
        asyncio.run(
            _catalog().commit(
                claim=_claim(stage="catalog_commit", revision=5),
                manifest_digest_input_canonical_bytes=b"manifest-input",
                acl_policy_validation_bytes=({"acl_policy_ref": _uuid7(8)},),
                object_results=({"source_object_ref": _uuid7(9)},),
            )
        )


def test_advance_uses_fixed_function_and_validates_next_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """阶段推进不接受数据库返回旧阶段或跳跃修订。"""

    renewed_at = _CLAIM_EXPIRES_AT + timedelta(minutes=1)
    cursor, _profiles = _install_connection(
        monkeypatch,
        _processing_row(stage="malware_scan", revision=2, expires_at=renewed_at),
    )
    result = asyncio.run(
        _catalog().advance(
            claim=_claim(),
            next_stage=ImportProcessingStageV1.MALWARE_SCAN,
            claim_expires_at=renewed_at,
        )
    )
    assert result.processing_stage == "malware_scan"
    assert "kb_control.advance_import_package" in cursor.calls[0][0]


@pytest.mark.parametrize("with_diagnostic", [False, True])
def test_fail_uses_advance_terminal_form_and_checks_returned_codes(
    monkeypatch: pytest.MonkeyPatch,
    with_diagnostic: bool,
) -> None:
    """失败状态及部件诊断经同一受控函数提交，返回仍核对六列终态事实。"""

    row = (
        uuid.UUID(_SPACE_REF),
        uuid.UUID(_PACKAGE_REF),
        "failed_terminal",
        2,
        ["canonical_content_rejected", "malware_detected"],
        uuid.UUID(_OPERATION_REF),
    )
    cursor, profiles = _install_connection(monkeypatch, row)
    diagnostics = (
        (ImportDiagnosticV1("parsing", "document.docx",
                            DocumentIssueV1("workbook_structure_invalid", "word/embeddings/table.xlsx",
                                            "embedded_workbook")),)
        if with_diagnostic else ()
    )
    asyncio.run(
        _catalog().fail(
            claim=_claim(),
            terminal_state=ImportTerminalStateV1.FAILED_TERMINAL,
            failure_codes=("canonical_content_rejected", "malware_detected"),
            diagnostics=diagnostics,
        )
    )
    assert profiles == [PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE]
    statement, parameters = cursor.calls[0]
    assert "kb_control.advance_import_package" in statement
    assert parameters is not None
    assert parameters[-3:-1] == (
        "failed_terminal",
        ["canonical_content_rejected", "malware_detected"],
    )
    assert isinstance(parameters[-1], str)
    assert json.loads(parameters[-1]) == ([{
        "stage": "parsing", "file": "document.docx", "reason_code": "workbook_structure_invalid",
        "part": "word/embeddings/table.xlsx", "object_type": "embedded_workbook",
    }] if with_diagnostic else [])


def test_fail_rejects_noncanonical_failure_codes_without_database_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """失败代码必须按 UTF-8 字节排序、去重且符合数据库允许形状。"""

    cursor, profiles = _install_connection(monkeypatch, None)
    with pytest.raises(PostgresImportCatalogError, match="import_failure_codes_invalid"):
        asyncio.run(
            _catalog().fail(
                claim=_claim(),
                terminal_state=ImportTerminalStateV1.REJECTED,
                failure_codes=("z_code", "a_code"),
            )
        )
    assert cursor.calls == []
    assert profiles == []


def test_commit_sends_exact_ten_field_document_and_validates_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """最终提交仅把固定十字段 JSONB 交给单一提交函数。"""

    object_results = (
        {
            "raw_malware_scan_result": {
                "single_postgresql_observed_at": "2026-08-30T08:00:01.000000Z",
            },
            "source_object_ref": _uuid7(9),
        },
    )
    graph_digest = "sha256:" + "a" * 64
    database_result = {
        "catalog_graph_digest": graph_digest,
        "commit_kind": "import_package",
        "import_package_ref": _PACKAGE_REF,
        "source_refs": [_SOURCE_REF],
        "source_version_refs": [_VERSION_REF],
        "space_ref": _SPACE_REF,
        "state": "accepted",
    }
    cursor, profiles = _install_connection(monkeypatch, (database_result,))
    result = asyncio.run(
        _catalog().commit(
            claim=_claim(stage="catalog_commit", revision=5),
            manifest_digest_input_canonical_bytes=b"manifest-input",
            acl_policy_validation_bytes=({"acl_policy_ref": _uuid7(8)},),
            object_results=object_results,
        )
    )
    assert result == database_result
    assert profiles == [PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE]
    statement, parameters = cursor.calls[0]
    assert statement.strip() == "SELECT kb_control.commit_import_package(%s::jsonb)"
    assert parameters is not None and isinstance(parameters[0], str)
    document = json.loads(parameters[0])
    assert set(document) == {
        "cas_publication_ref",
        "acl_policy_validation_bytes",
        "commit_kind",
        "expected_revision",
        "import_package_ref",
        "processing_claim_ref",
        "manifest_digest_input_canonical_bytes_hex",
        "object_results",
        "operation_ref",
        "space_ref",
    }
    assert document["manifest_digest_input_canonical_bytes_hex"] == b"manifest-input".hex()
    assert document["object_results"] == list(object_results)


def test_processing_database_row_mismatch_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受控函数返回错误列数或错误身份时不得形成领域领取记录。"""

    _cursor, _profiles = _install_connection(monkeypatch, _processing_row()[:-1])
    with pytest.raises(PostgresImportCatalogError, match="column_count_invalid"):
        asyncio.run(
            _catalog().claim(
                package=_package(),
                operation_ref=_OPERATION_REF,
                claim_ref=_CLAIM_REF,
                claim_expires_at=_CLAIM_EXPIRES_AT,
            )
        )


def test_commit_result_extra_field_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """数据库 JSONB 返回增加未登记字段时拒绝继续。"""

    result = {
        "catalog_graph_digest": "sha256:" + "a" * 64,
        "commit_kind": "import_package",
        "extra": True,
        "import_package_ref": _PACKAGE_REF,
        "source_refs": [_SOURCE_REF],
        "source_version_refs": [_VERSION_REF],
        "space_ref": _SPACE_REF,
        "state": "accepted",
    }
    _cursor, _profiles = _install_connection(monkeypatch, (result,))
    with pytest.raises(PostgresImportCatalogError, match="fields_invalid"):
        asyncio.run(
            _catalog().commit(
                claim=_claim(stage="catalog_commit", revision=5),
                manifest_digest_input_canonical_bytes=b"manifest-input",
                acl_policy_validation_bytes=({"acl_policy_ref": _uuid7(8)},),
                object_results=({"source_object_ref": _uuid7(9)},),
            )
        )


@pytest.mark.parametrize(
    "failure",
    [None, "missing", "mismatch", "commit_unknown", "waiting_cleanup", "cleanup_requires_attention", "wrong_wait"],
)
def test_publication_receipt_is_bound_to_committed_original_claim(
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
) -> None:
    """完整回执在短事务提交后核验；提交未知和错配均不能授权物理写。"""
    objects = (CasPublicationObjectV1("sha256:" + "aa" * 32, 17),)
    receipt = {
        "publication_ref": _CLAIM_REF,
        "collection_digest": cas_publication_collection_digest_v1(objects),
        "object_count": 1,
    }
    if failure == "mismatch":
        receipt["publication_ref"] = _uuid7(99)
    if failure in {"waiting_cleanup", "cleanup_requires_attention", "wrong_wait"}:
        del receipt["object_count"]
        receipt["state"] = "waiting_cleanup" if failure == "wrong_wait" else failure
        if failure == "wrong_wait":
            receipt["collection_digest"] = "sha256:" + "00" * 32
    cursor = _Cursor(None if failure == "missing" else (receipt,))
    events: list[str] = []

    class Connection(_Connection):
        @asynccontextmanager
        async def transaction(self) -> AsyncIterator[None]:
            events.append("begin")
            try:
                yield
            except BaseException:
                events.append("rollback")
                raise
            else:
                events.append("commit")
                if failure == "commit_unknown":
                    raise ConnectionError("original commit response lost")

    @asynccontextmanager
    async def connect(profile: PostgresCredentialProfileV1, **kwargs: object) -> AsyncIterator[Connection]:
        assert profile is PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE
        yield Connection(cursor)

    monkeypatch.setattr(publication_module, "open_postgres_async_transaction_connection", connect)
    if failure in {None, "waiting_cleanup", "cleanup_requires_attention"}:
        registration = _catalog().register_publication(claim=_claim(stage="catalog_commit"), objects=objects)
        assert asyncio.run(registration) == failure
    else:
        with pytest.raises((ValueError, KnowledgeContractError, ConnectionError)):
            asyncio.run(_catalog().register_publication(claim=_claim(stage="catalog_commit"), objects=objects))
    assert events == ["begin", "rollback" if failure == "missing" else "commit"]
    statement, parameters = cursor.calls[0]
    assert statement == "SELECT kb_control.register_cas_publication_v1(%s::jsonb)"
    assert parameters is not None
    document = json.loads(str(parameters[0]))
    assert document["publication_ref"] == document["producer_claim_ref"] == _CLAIM_REF
    assert document["operation_ref"] == _OPERATION_REF
