"""由 PostgreSQL 18 生成资料包独占处理记录的引用与截止时间。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Final

from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.ports.imports import (
    ImportProcessingClaimV1,
    ImportProcessingClaimWindowV1,
)

_CLAIM_DURATION: Final = timedelta(seconds=300)
_ISSUE_CLAIM_SQL: Final = """
    WITH database_time AS MATERIALIZED (
        SELECT pg_catalog.clock_timestamp() AS issued_at
    )
    SELECT %s::uuid, %s::uuid, pg_catalog.uuidv7(),
           database_time.issued_at,
           database_time.issued_at + interval '300 seconds'
      FROM database_time
"""
_RENEW_CLAIM_SQL: Final = """
    WITH database_time AS MATERIALIZED (
        SELECT pg_catalog.clock_timestamp() AS issued_at
    )
    SELECT %s::uuid, %s::uuid, %s::uuid,
           database_time.issued_at,
           database_time.issued_at + interval '300 seconds'
      FROM database_time
"""


class PostgresImportClaimWindowAuthorityError(RuntimeError):
    """数据库没有返回精确的资料包独占处理记录。"""


class PostgresImportClaimWindowAuthority:
    """只用 PostgreSQL 18 的 UUIDv7 和当前时间生成五分钟独占处理记录。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1) -> None:
        """绑定父任务已重新读取并核对的唯一服务端点 profile。

        参数:
            endpoints（KnowledgeServiceEndpointsV1）表示当前部署 profile 解析出的固定 PostgreSQL 地址。
        """

        if not isinstance(endpoints, KnowledgeServiceEndpointsV1):
            raise TypeError("import_claim_window_service_endpoints_invalid")
        self._endpoints = endpoints

    async def issue(
        self,
        *,
        operation_ref: str,
        package_ref: str,
    ) -> ImportProcessingClaimWindowV1:
        """生成新独占记录引用，并验证数据库返回的请求身份与时间间隔。

        参数:
            operation_ref（str）表示数据库已受理的资料处理操作 UUIDv7。
            package_ref（str）表示该操作唯一绑定的不可变资料包 UUIDv7。

        返回:
            ImportProcessingClaimWindowV1: PostgreSQL 生成的全新领取 UUIDv7 与五分钟绝对截止。
        """

        operation_ref = _require_uuidv7(operation_ref, field_name="operation_ref")
        package_ref = _require_uuidv7(package_ref, field_name="package_ref")
        row = await _execute_claim_statement(
            _ISSUE_CLAIM_SQL,
            (operation_ref, package_ref),
            endpoints=self._endpoints,
        )
        return _claim_window_from_row(
            row,
            expected_operation_ref=operation_ref,
            expected_package_ref=package_ref,
            expected_claim_ref=None,
        )

    async def renew(
        self,
        *,
        claim: ImportProcessingClaimV1,
    ) -> ImportProcessingClaimWindowV1:
        """保持数据库已生成的引用不变，并用数据库当前时间计算新截止时间。

        参数:
            claim（ImportProcessingClaimV1）表示当前数据库确认且需要续持的资料处理领取。

        返回:
            ImportProcessingClaimWindowV1: 保留原领取引用并由 PostgreSQL 当前时间更新的五分钟窗口。
        """

        if not isinstance(claim, ImportProcessingClaimV1):
            raise PostgresImportClaimWindowAuthorityError("import_processing_claim_invalid")
        operation_ref = _require_uuidv7(
            claim.processing_operation_ref,
            field_name="operation_ref",
        )
        package_ref = _require_uuidv7(
            claim.import_package_ref,
            field_name="package_ref",
        )
        claim_ref = _require_uuidv7(
            claim.processing_claim_ref,
            field_name="claim_ref",
        )
        row = await _execute_claim_statement(
            _RENEW_CLAIM_SQL,
            (operation_ref, package_ref, claim_ref),
            endpoints=self._endpoints,
        )
        return _claim_window_from_row(
            row,
            expected_operation_ref=operation_ref,
            expected_package_ref=package_ref,
            expected_claim_ref=claim_ref,
        )


async def _execute_claim_statement(
    statement: str,
    parameters: Sequence[object],
    *,
    endpoints: KnowledgeServiceEndpointsV1,
) -> Sequence[object]:
    """使用资料处理登录角色执行一条固定的独占记录生成语句。"""

    async with (
        open_postgres_async_transaction_connection(
            PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE,
            endpoints=endpoints,
        ) as connection,
        connection.transaction(),
        connection.cursor() as cursor,
    ):
        await cursor.execute(statement, parameters)
        row = await cursor.fetchone()
    if row is None or len(row) != 5:
        raise PostgresImportClaimWindowAuthorityError("import_claim_window_database_row_invalid")
    return row


def _claim_window_from_row(
    row: Sequence[object],
    *,
    expected_operation_ref: str,
    expected_package_ref: str,
    expected_claim_ref: str | None,
) -> ImportProcessingClaimWindowV1:
    """验证请求身份、独占记录引用以及固定五分钟数据库时间间隔。"""

    operation_ref = str(row[0])
    package_ref = str(row[1])
    claim_ref = str(row[2])
    issued_at = _require_utc_datetime(row[3], field_name="issued_at")
    expires_at = _require_utc_datetime(row[4], field_name="claim_expires_at")
    if (
        operation_ref != expected_operation_ref
        or package_ref != expected_package_ref
        or (expected_claim_ref is not None and claim_ref != expected_claim_ref)
        or expires_at - issued_at != _CLAIM_DURATION
    ):
        raise PostgresImportClaimWindowAuthorityError("import_claim_window_identity_mismatch")
    _require_uuidv7(claim_ref, field_name="claim_ref")
    try:
        return ImportProcessingClaimWindowV1(
            claim_ref=claim_ref,
            claim_expires_at=expires_at,
        )
    except KnowledgeContractError:
        raise PostgresImportClaimWindowAuthorityError("import_claim_window_contract_invalid") from None


def _require_uuidv7(value: object, *, field_name: str) -> str:
    """只接受规范小写 RFC 9562 UUIDv7。"""

    try:
        return require_uuidv7_v1(value, field_name=field_name)
    except KnowledgeContractError:
        raise PostgresImportClaimWindowAuthorityError(f"{field_name}_invalid") from None


def _require_utc_datetime(value: object, *, field_name: str) -> datetime:
    """只接受带时区且 UTC 偏移为零的数据库时间。"""

    if not isinstance(value, datetime) or value.tzinfo is None:
        raise PostgresImportClaimWindowAuthorityError(f"{field_name}_invalid")
    if value.utcoffset() != UTC.utcoffset(value):
        raise PostgresImportClaimWindowAuthorityError(f"{field_name}_invalid")
    return value


__all__ = [
    "PostgresImportClaimWindowAuthority",
    "PostgresImportClaimWindowAuthorityError",
]
