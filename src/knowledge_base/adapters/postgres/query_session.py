"""PG query-reader 固定读取核心；每条语句消费原截止，页超限明确拒绝。"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import datetime
from typing import Protocol

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1, knowledge_scope_accessible_v1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from agent_contracts.knowledge.query_request import KNOWLEDGE_METADATA_DEADLINE_MS_V1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.application.query.authorization import query_utc_v1
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryCatalogRecordV1


class PostgresQueryCursorPort(Protocol):
    """固定 SQL 读取所需的最小驱动接口。"""

    async def execute(self, query: str, params: Sequence[object] | None = None) -> object:
        """在原事务游标执行固定语句及绑定参数。"""
        ...

    async def fetchone(self) -> object:
        """取得当前查询下一行，耗尽时返回驱动的空值。"""
        ...


class PostgresQuerySessionDriverV1:
    """仅掌握同一游标与有界读取，不决定活动版本、用户授权或业务采用。"""

    def __init__(self, cursor: PostgresQueryCursorPort, deadline_boottime_ns: int) -> None:
        self._cursor, self._deadline = cursor, deadline_boottime_ns
        self._space: str | None = None
        self._reading = False
        self.closed = False

    async def _execute(self, sql: str, arguments: Sequence[object] = ()) -> None:
        """每条 SQL 按原 BOOTTIME 剩余预算收紧服务器超时，零值不执行。"""
        if self.closed or not hasattr(time, "CLOCK_BOOTTIME"):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        remaining_ms = (self._deadline - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) // 1_000_000
        if remaining_ms <= 0:
            raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED)
        remaining_ms = min(remaining_ms, KNOWLEDGE_METADATA_DEADLINE_MS_V1)
        # 短查询的 JSON/安全视图估算会触发高成本 JIT；与原截止一并限定在本事务，
        # 避免逐次编译消耗授权预算，不改变服务端全局设置或后续事务。
        await self._cursor.execute(
            "SELECT pg_catalog.set_config('statement_timeout', %s, true), "
            "pg_catalog.set_config('jit', 'off', true)",
            (str(remaining_ms),),
        )
        if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= self._deadline:
            raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED)
        await self._cursor.execute(sql, arguments)

    async def _rows(self, sql: str, arguments: Sequence[object]) -> AsyncIterator[QueryCatalogRecordV1]:
        """固定投影最多 256 条、1 MiB；第 257 条明确预算失败，不静默截断。"""
        if self._reading or self._space is None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        self._reading = True
        try:
            await self._execute(sql, arguments)
            count, total = 0, 0
            while (raw := await self._cursor.fetchone()) is not None:
                count += 1
                if count > 256:
                    raise KnowledgeQueryFailure(KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED)
                if not isinstance(raw, list | tuple) or len(raw) != 3:
                    raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
                kind, reference, value = raw
                if value is None:
                    raise KnowledgeQueryFailure(KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED)
                if not isinstance(kind, str) or not isinstance(reference, str) or not isinstance(value, Mapping):
                    raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
                encoded = canonical_json_bytes_v1(value)
                total += len(encoded)
                if total > 1_048_576:
                    raise KnowledgeQueryFailure(KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED)
                yield QueryCatalogRecordV1(kind, reference, encoded)
        finally:
            self._reading = False

    async def _resolve_scope(self, scope: KnowledgeScopeV1) -> tuple[str | None, int, datetime]:
        """只解析一次空间并设置安全视图范围；无活动版本不是目录读取错误。"""
        if self._space is not None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        await self._execute(
            "SELECT space_ref,state,access_revision,pending_access_revision,pending_access_change_digest,"
            "pending_access_operation_ref,active_knowledge_version_ref,pg_catalog.transaction_timestamp() "
            "FROM kb_control.resolve_knowledge_scope_v1(%s,%s,%s) WHERE state IN ('active','closing') LIMIT 2",
            (scope.audience_kind.value, scope.organization_context_ref, scope.use_context),
        )
        row = await self._cursor.fetchone()
        if row is None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.SPACE_UNCONFIGURED)
        if await self._cursor.fetchone() is not None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.SPACE_MAPPING_NOT_UNIQUE)
        if not isinstance(row, list | tuple) or len(row) != 8:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        space, state, revision, pending, pending_digest, pending_operation, version, observed = row
        if state != "active" or any(value is not None for value in (pending, pending_digest, pending_operation)):
            raise KnowledgeQueryFailure(KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE)
        if type(revision) is not int or revision < 1:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        self._space = str(space)
        require_uuidv7_v1(self._space, field_name="space_ref")
        version_ref = str(version) if version is not None else None
        if version_ref is not None:
            require_uuidv7_v1(version_ref, field_name="knowledge_version_ref")
        await self._execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (self._space,))
        await self._execute("SELECT kb_control.application_deletion_pending_v1(%s::uuid)", (self._space,))
        application_gate = await self._cursor.fetchone()
        if (
            not isinstance(application_gate, list | tuple)
            or len(application_gate) != 1
            or type(application_gate[0]) is not bool
        ):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if application_gate[0]:
            raise KnowledgeQueryFailure(KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE)
        return version_ref, revision, query_utc_v1(observed)

    async def resolve_space(self, scope: KnowledgeScopeV1) -> str:
        """复用唯一映射与删除闭环检查，允许未发布空间但不返回任何资料。"""
        await self._resolve_scope(scope)
        if self._space is None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        return self._space

    async def selected_scope(self, space_ref: str, organization_context_ref: str,
                             *, effective_scope_refs: tuple[str, ...] = ()) -> KnowledgeScopeV1:
        """只读指定空间的组织映射；活动状态、材料许可和 ACL 仍由资料执行链核对。"""
        if self._space is not None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        require_uuidv7_v1(space_ref, field_name="space_ref")
        await self._execute(
            "SELECT audience_kind,organization_context_ref,use_context "
            "FROM kb_control.resolve_message_knowledge_scope_v1(%s::uuid,%s,%s::text[]) LIMIT 2",
            (space_ref, organization_context_ref, list(effective_scope_refs)),
        )
        row = await self._cursor.fetchone()
        if row is None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.SPACE_UNCONFIGURED)
        if await self._cursor.fetchone() is not None or not isinstance(row, list | tuple) or len(row) != 3:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        audience, organization, use_context = row
        try:
            scope = KnowledgeScopeV1(KnowledgeAudienceKind(audience), organization, use_context=use_context)
        except (TypeError, ValueError):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from None
        if not knowledge_scope_accessible_v1(scope, organization_context_ref, effective_scope_refs):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        return scope
