"""控制角色经固定函数读取构建收尾快照，禁止直接读取 owner 表。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Protocol
from uuid import UUID

from agent_contracts.knowledge.primitives import require_uuidv7_v1
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.ports.build_finalization import BuildFinalizationInvalidated, BuildFinalizationSnapshotPort

_SELECT = (
    "SELECT record_kind, record_ref, record FROM "
    "kb_control.read_build_finalization_v1(%s::uuid,%s::uuid,%s::text,%s::uuid,%s::uuid)"
)


class _Cursor(Protocol):
    """仅声明固定读函数需要的异步游标动作。"""

    async def execute(self, query: str, params: Sequence[object] | None = None) -> object: ...
    async def fetchone(self) -> object: ...


class PostgresBuildFinalizationReader:
    """一个事务内按固定 256 项页持续读取，退出前不放弃可重复读快照。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1 | None = None) -> None:
        """接收当前可信部署已核定的服务端点。

        参数:
            endpoints（KnowledgeServiceEndpointsV1 | None）表示受信部署注入的服务端点；为空时沿既有正式固定端点。
        """

        self._endpoints = endpoints

    @asynccontextmanager
    async def open_snapshot(
        self, *, operation_ref: str, attempt_ref: str
    ) -> AsyncIterator[BuildFinalizationSnapshotPort]:
        """使用 control secret 取得同操作上下文，异常和取消都退出事务。

        参数:
            operation_ref（str）表示持久操作记录中的构建操作 UUIDv7 引用。
            attempt_ref（str）表示已领取并须完整匹配的构建尝试 UUIDv7 引用。

        返回:
            AsyncIterator[BuildFinalizationSnapshotPort]: 在上下文退出前保持打开的同一只读数据库快照。
        """

        require_uuidv7_v1(operation_ref, field_name="operation_ref")
        require_uuidv7_v1(attempt_ref, field_name="attempt_ref")
        async with (
            open_postgres_async_transaction_connection(
                PostgresCredentialProfileV1.CONTROL_SERVICE, endpoints=self._endpoints
            ) as connection,
            connection.transaction(),
            connection.cursor() as cursor,
        ):
            await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            await cursor.execute(_SELECT, (operation_ref, attempt_ref, "context", None, None))
            context = _decode_row(await cursor.fetchone(), expected_kind="context", expected_ref=attempt_ref)
            if await cursor.fetchone() is not None:
                raise RuntimeError("build_finalization_context_ambiguous")
            snapshot = _Snapshot(cursor, operation_ref, attempt_ref, context)
            try:
                yield snapshot
            finally:
                snapshot.closed = True


class _Snapshot:
    """只在创建它的数据库上下文仍存活时允许固定页读取。"""

    def __init__(self, cursor: _Cursor, operation_ref: str, attempt_ref: str, context: Mapping[str, object]) -> None:
        self._cursor, self._operation_ref, self._attempt_ref, self._context = (
            cursor,
            operation_ref,
            attempt_ref,
            context,
        )
        self.closed = False
        self._reading = False

    @property
    def context(self) -> Mapping[str, object]:
        return self._context

    def evidence(self) -> AsyncIterator[Mapping[str, object]]:
        return self._iterate("evidence", "evidence_unit")

    def coverage_evidence(self) -> AsyncIterator[Mapping[str, object]]:
        return self._iterate("coverage_evidence", "evidence_unit")

    def materials(self) -> AsyncIterator[Mapping[str, object]]:
        return self._iterate("material", "build_input_material")

    def documents(self) -> AsyncIterator[Mapping[str, object]]:
        return self._iterate("document", "canonical_document")

    def sources(self) -> AsyncIterator[Mapping[str, object]]:
        return self._iterate("source", "source_version")

    def lineages(self) -> AsyncIterator[Mapping[str, object]]:
        return self._iterate("lineage", "source_lineage")

    async def _iterate(self, selector: str, record_kind: str) -> AsyncIterator[Mapping[str, object]]:
        """显式拒绝并行遍历同一游标，逐页复核有序且身份正确的记录。"""

        after: str | None = None
        after_material: str | None = None
        previous_key: tuple[bytes, ...] | None = None
        while True:
            if self.closed or self._reading:
                raise RuntimeError("build_finalization_snapshot_not_available")
            self._reading = True
            try:
                try:
                    await self._cursor.execute(
                        _SELECT, (self._operation_ref, self._attempt_ref, selector, after, after_material),
                    )
                except Exception as error:
                    code = getattr(getattr(error, "diag", None), "message_primary", None)
                    if code in {
                        "build_governance_review_missing",
                        "build_governance_review_universe_changed",
                        "build_coverage_material_missing",
                    }:
                        raise BuildFinalizationInvalidated(code) from error
                    raise
                page: list[Mapping[str, object]] = []
                while (row := await self._cursor.fetchone()) is not None:
                    record = _decode_row(row, expected_kind=record_kind)
                    ref_key = {"evidence": "evidence_unit_ref", "coverage_evidence": "evidence_unit_ref",
                               "material": "material_ref",
                               "document": "canonical_document_ref"}.get(
                        selector, "source_version_ref",
                    )
                    ref = record[ref_key]
                    if not isinstance(ref, str):
                        raise RuntimeError("build_finalization_page_order_invalid")
                    require_uuidv7_v1(ref, field_name=ref_key)
                    key: tuple[bytes, ...] = (UUID(ref).bytes,)
                    if selector == "coverage_evidence":
                        material_ref = record.get("material_ref")
                        if not isinstance(material_ref, str):
                            raise RuntimeError("build_finalization_page_material_invalid")
                        require_uuidv7_v1(material_ref, field_name="material_ref")
                        after_material = material_ref
                        key = (UUID(material_ref).bytes, *key)
                    if previous_key is not None and key <= previous_key:
                        raise RuntimeError("build_finalization_page_order_invalid")
                    if record_kind == "evidence_unit" and record.get("attempt_ref") != self._attempt_ref:
                        raise RuntimeError("build_finalization_page_attempt_invalid")
                    previous_key = key
                    after = ref
                    page.append(record)
                    if len(page) > 256:
                        raise RuntimeError("build_finalization_page_size_invalid")
            finally:
                self._reading = False
            # 页先完整离开游标；材料流与分组证据流可以交替读取，各自只保留一页。
            for record in page:
                if self.closed:
                    raise RuntimeError("build_finalization_snapshot_closed")
                yield record
            if len(page) < 256:
                return


def _decode_row(row: object, *, expected_kind: str, expected_ref: str | None = None) -> Mapping[str, object]:
    """收窄驱动返回值并拒绝跨种类或跨身份数据。"""

    if not isinstance(row, list | tuple) or len(row) != 3:
        raise RuntimeError("build_finalization_row_invalid")
    kind, reference, value = row
    if kind != expected_kind or not isinstance(reference, str) or not isinstance(value, dict):
        raise RuntimeError("build_finalization_row_invalid")
    require_uuidv7_v1(reference, field_name="record_ref")
    if expected_ref is not None and reference != expected_ref:
        raise RuntimeError("build_finalization_row_identity_invalid")
    key = {
        "evidence_unit": "evidence_unit_ref",
        "source_version": "source_version_ref",
        "source_lineage": "source_version_ref",
        "build_input_material": "material_ref",
        "canonical_document": "canonical_document_ref",
    }.get(kind)
    if key is not None and value.get(key) != reference:
        raise RuntimeError("build_finalization_row_identity_invalid")
    return value
