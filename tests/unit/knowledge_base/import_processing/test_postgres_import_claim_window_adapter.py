"""验证资料包独占处理窗口只由 PostgreSQL 18 的时钟和 UUIDv7 生成。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Self, cast

import pytest

import knowledge_base.adapters.postgres.import_claim_window as adapter_module
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.import_claim_window import (
    PostgresImportClaimWindowAuthority,
    PostgresImportClaimWindowAuthorityError,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.ports.imports import ImportProcessingClaimV1

_UUID7_TIMESTAMP = 0x018F0A123456


def _uuid7(sequence: int) -> str:
    """生成规范且确定的 UUIDv7 测试值。"""

    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64) | (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


_OPERATION_REF = _uuid7(1)
_PACKAGE_REF = _uuid7(2)
_CLAIM_REF = _uuid7(3)
_ISSUED_AT = datetime(2026, 8, 30, 8, 0, tzinfo=UTC)
_EXPIRES_AT = _ISSUED_AT + timedelta(seconds=300)
_ENDPOINTS = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)


def _claim_window_authority() -> PostgresImportClaimWindowAuthority:
    """构造绑定隔离联调端点的资料独占处理记录生成器。"""

    return PostgresImportClaimWindowAuthority(endpoints=_ENDPOINTS)


class _AsyncUnitOfWork:
    """提供事务和游标所需的异步上下文形状。"""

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
    """记录固定 SQL 和参数并返回预设结果。"""

    def __init__(self, row: Sequence[object] | None) -> None:
        self.row = row
        self.calls: list[tuple[str, Sequence[object] | None]] = []

    async def execute(self, query: str, params: Sequence[object] | None = None) -> object:
        self.calls.append((query, params))
        return object()

    async def fetchone(self) -> Sequence[object] | None:
        return self.row


class _Connection:
    """提供生成适配器需要的事务连接。"""

    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    def transaction(self) -> AbstractAsyncContextManager[object]:
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        return cast(AbstractAsyncContextManager[object], _AsyncUnitOfWork())

    def cursor(self) -> _Cursor:
        return self._cursor


def _install_connection(
    monkeypatch: pytest.MonkeyPatch,
    row: Sequence[object] | None,
) -> tuple[_Cursor, list[PostgresCredentialProfileV1]]:
    """安装仅记录资料处理登录角色的连接替身。"""

    cursor = _Cursor(row)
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

    monkeypatch.setattr(
        adapter_module,
        "open_postgres_async_transaction_connection",
        open_connection,
    )
    return cursor, profiles


def _claim() -> ImportProcessingClaimV1:
    """形成续期所需的数据库处理身份。"""

    return ImportProcessingClaimV1(
        space_ref=_uuid7(4),
        import_package_ref=_PACKAGE_REF,
        processing_stage="identity_check",
        processing_revision=1,
        processing_claim_ref=_CLAIM_REF,
        processing_claim_expires_at=_EXPIRES_AT,
        processing_operation_ref=_OPERATION_REF,
    )


def test_issue_uses_database_uuidv7_clock_and_fixed_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次生成只传两个数据库身份，时间和新 UUID 均不由应用产生。"""

    cursor, profiles = _install_connection(
        monkeypatch,
        (
            uuid.UUID(_OPERATION_REF),
            uuid.UUID(_PACKAGE_REF),
            uuid.UUID(_CLAIM_REF),
            _ISSUED_AT,
            _EXPIRES_AT,
        ),
    )

    claim_window = asyncio.run(
        _claim_window_authority().issue(
            operation_ref=_OPERATION_REF,
            package_ref=_PACKAGE_REF,
        )
    )

    assert claim_window.claim_ref == _CLAIM_REF
    assert claim_window.claim_expires_at == _EXPIRES_AT
    assert profiles == [PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE]
    statement, parameters = cursor.calls[0]
    assert "pg_catalog.uuidv7()" in statement
    assert "pg_catalog.clock_timestamp()" in statement
    assert "interval '300 seconds'" in statement
    assert parameters == (_OPERATION_REF, _PACKAGE_REF)


def test_renew_keeps_database_claim_ref_and_uses_new_database_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """续期只沿用原引用，新的截止时间仍来自数据库。"""

    renewed_at = _ISSUED_AT + timedelta(seconds=30)
    renewed_expires_at = renewed_at + timedelta(seconds=300)
    cursor, profiles = _install_connection(
        monkeypatch,
        (
            uuid.UUID(_OPERATION_REF),
            uuid.UUID(_PACKAGE_REF),
            uuid.UUID(_CLAIM_REF),
            renewed_at,
            renewed_expires_at,
        ),
    )

    claim_window = asyncio.run(_claim_window_authority().renew(claim=_claim()))

    assert claim_window.claim_ref == _CLAIM_REF
    assert claim_window.claim_expires_at == renewed_expires_at
    assert profiles == [PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE]
    statement, parameters = cursor.calls[0]
    assert "pg_catalog.uuidv7()" not in statement
    assert "pg_catalog.clock_timestamp()" in statement
    assert parameters == (_OPERATION_REF, _PACKAGE_REF, _CLAIM_REF)


@pytest.mark.parametrize(
    "row",
    (
        None,
        (
            uuid.UUID(_OPERATION_REF),
            uuid.UUID(_PACKAGE_REF),
            uuid.UUID(_CLAIM_REF),
            _ISSUED_AT,
            _ISSUED_AT + timedelta(seconds=299),
        ),
        (
            uuid.UUID(_OPERATION_REF),
            uuid.UUID(_uuid7(9)),
            uuid.UUID(_CLAIM_REF),
            _ISSUED_AT,
            _EXPIRES_AT,
        ),
    ),
)
def test_issue_rejects_missing_wrong_duration_or_wrong_identity(
    monkeypatch: pytest.MonkeyPatch,
    row: Sequence[object] | None,
) -> None:
    """缺行、时间间隔变化或请求身份变化均不得产生有效独占处理记录。"""

    _cursor, _profiles = _install_connection(monkeypatch, row)
    with pytest.raises(PostgresImportClaimWindowAuthorityError):
        asyncio.run(
            _claim_window_authority().issue(
                operation_ref=_OPERATION_REF,
                package_ref=_PACKAGE_REF,
            )
        )


def test_invalid_request_identity_is_rejected_before_database_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非 UUIDv7 请求不得触达数据库。"""

    cursor, profiles = _install_connection(monkeypatch, None)
    with pytest.raises(PostgresImportClaimWindowAuthorityError, match="operation_ref_invalid"):
        asyncio.run(
            _claim_window_authority().issue(
                operation_ref="550e8400-e29b-41d4-a716-446655440000",
                package_ref=_PACKAGE_REF,
            )
        )
    assert cursor.calls == []
    assert profiles == []
