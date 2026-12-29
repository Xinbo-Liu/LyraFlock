"""固定候选的资料目录与原文采用保护；共用资料服务，不解析活动或最新来源版本。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime

from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
)
from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.documents import DocumentSourceChoice
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from knowledge_base.adapters.postgres.analysis import (
    PostgresKnowledgeAnalysisCatalogV1,
    _AnalysisSession,
    _read_failure,
)
from knowledge_base.adapters.postgres.contract import (
    PostgresConnectionError,
    PostgresCredentialError,
    PostgresStatementExecutionError,
    PostgresStatementRejectedError,
)
from knowledge_base.adapters.postgres.evaluation_query import PostgresEvaluationQueryCatalogV1, _EvaluationSession
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryCatalogRecordV1
from knowledge_base.ports.analysis import AnalysisCatalogSessionPort, AnalysisMaterialCursorV1, DocumentPolicyPageV1
from knowledge_base.ports.query import QueryPreflightV1


def _bound_state(catalog: PostgresEvaluationQueryCatalogV1) -> dict[str, object]:
    """只读取初始化时从数据库取得且后续持续核对的采用身份，不用目标声明补造状态。"""
    catalog.require_valid()
    assert catalog._pinned_state is not None
    state: dict[str, object] = json.loads(catalog._pinned_state)
    return state


def _require_authority(
    catalog: PostgresEvaluationQueryCatalogV1, authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
) -> None:
    """冻结读取引用不能跨候选、尝试或清单；历史引用也没有切换版本的权力。"""
    state = _bound_state(catalog)
    if (authority.space_ref, authority.knowledge_version_ref, authority.attempt_ref,
        authority.retrieval_manifest_ref, authority.retrieval_manifest_digest,
        authority.freshness_snapshot_ref, authority.freshness_snapshot_digest) != (
        catalog.target.space_ref, catalog.target.knowledge_version_ref, state["accepted_attempt_ref"],
        state["retrieval_manifest_ref"], catalog.target.retrieval_manifest_digest,
        state["freshness_snapshot_ref"], state["freshness_snapshot_digest"],
    ):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)


class PostgresEvaluationAnalysisCatalogV1(PostgresKnowledgeAnalysisCatalogV1):
    """查询与资料读取持有同一候选失效状态，当前 ACL 仍由正式资料保护检查。"""

    def __init__(self, candidate: PostgresEvaluationQueryCatalogV1, *, endpoints: KnowledgeServiceEndpointsV1,
                 require_verification_valid: Callable[[], None]) -> None:
        """候选已由组合根初始化；相同端点只用于原资料保护，不注册业务选版本入口。"""
        super().__init__(endpoints=endpoints)
        self._candidate, self._verification = candidate, require_verification_valid

    @asynccontextmanager
    async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[AnalysisCatalogSessionPort]:
        """资料分页使用原候选的只读可重复读连接；查询和目录不会各自解析版本。"""
        self._candidate.require_valid()
        self._verification()
        try:
            async with self._candidate._session(deadline_boottime_ns=deadline_boottime_ns) as query:
                session = _EvaluationAnalysisSession(query)
                try:
                    yield session
                    self._candidate.require_valid()
                    self._verification()
                finally:
                    session.closed = True
        except (
            PostgresConnectionError, PostgresCredentialError, PostgresStatementExecutionError,
            PostgresStatementRejectedError, KnowledgeQueryFailure, TimeoutError,
        ) as error:
            raise _read_failure(error) from error

    @asynccontextmanager
    async def adoption_guard(
        self, *, authority: FrozenKnowledgeAnalysisAccessSnapshotV1, deadline_boottime_ns: int,
        report_material_refs: tuple[str, ...] | None = None,
    ) -> AsyncIterator[tuple[QueryCatalogRecordV1, ...]]:
        """在空间共享锁内沿候选只读连接复核原版本与验证状态，退出保护前再次确认有效性。"""
        _require_authority(self._candidate, authority)
        self._verification()
        async with super().adoption_guard(authority=authority, deadline_boottime_ns=deadline_boottime_ns,
                                          report_material_refs=report_material_refs) as records:
            # 正式 guard 已持有空间锁；另一个只读连接可核原候选，又不放宽目标函数的事务合同。
            scope = KnowledgeScopeV1.from_canonical_bytes(authority.scope_json.encode())
            async with self._candidate.session(deadline_boottime_ns=deadline_boottime_ns) as current:
                await current.preflight(scope)
            _require_authority(self._candidate, authority)
            self._verification()
            yield records
            self._candidate.require_valid()
            self._verification()


class _EvaluationAnalysisSession(_AnalysisSession):
    """共用有界资料 SQL 驱动，只替换目录和版本入口，原文身份检查保持在资料服务内。"""

    def __init__(self, query: _EvaluationSession) -> None:
        super().__init__(query._cursor, query._deadline)
        self._query = query
        self._bound: QueryPreflightV1 | None = None
        self._scope: KnowledgeScopeV1 | None = None
        self._source_by_version: dict[str, str] = {}

    async def _resolve_scope(self, scope: KnowledgeScopeV1) -> tuple[str | None, int, datetime]:
        """同一事务核精确候选采用事实；重复方法只能使用同一范围。"""
        self._query._owner.require_valid()
        if self._bound is None:
            bound = await self._query.preflight(scope)
            self._space, self._bound, self._scope = bound.space_ref, bound, scope
            freshness = next(row.to_object() for row in bound.records if row.record_kind == "freshness_snapshot")
            members = freshness.get("source_items")
            if not isinstance(members, list) or not members:
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            for member in members:
                if not isinstance(member, dict):
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                source, version = member.get("source_ref"), member.get("source_version_ref")
                source = require_uuidv7_v1(source, field_name="source_ref")
                version = require_uuidv7_v1(version, field_name="source_version_ref")
                if version in self._source_by_version:
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                self._source_by_version[version] = source
        elif scope != self._scope:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        return self._bound.knowledge_version_ref, self._bound.access_revision, self._bound.observed_at

    async def document_candidates(self, *, scope: KnowledgeScopeV1, name: str | None,
                                  source_refs: tuple[str, ...],
                                  source_version_refs: tuple[str, ...] = ()) -> tuple[DocumentSourceChoice, ...]:
        """按候选中固定的资料版本匹配名称，不采用来源当前指针或活动知识版本。"""
        version, _revision, _observed = await self._resolve_scope(scope)
        assert self._bound is not None
        for ref in source_refs:
            require_uuidv7_v1(ref, field_name="source_ref")
        for ref in source_version_refs:
            require_uuidv7_v1(ref, field_name="source_version_ref")
        prefix = None if name is None else name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        await self._execute(
            "WITH members AS MATERIALIZED ("
            "SELECT member.value->>'source_ref' AS source_ref,"
            "member.value->>'source_version_ref' AS source_version_ref "
            "FROM kb_catalog.query_retrieval_metadata_v1 f "
            "CROSS JOIN LATERAL jsonb_array_elements(f.record->'source_items') member(value) "
            "WHERE f.record_kind='freshness_snapshot' AND f.record_ref=%s "
            "AND f.record->>'knowledge_version_ref'=%s), "
            "objects AS MATERIALIZED (SELECT v.record,v.record->>'source_ref' AS source_ref,"
            "v.record_ref AS source_version_ref,v.record->>'source_object_ref' AS source_object_ref,"
            "v.record->>'canonical_document_ref' AS document_ref,v.record->>'original_filename' AS original_filename,"
            "lower(normalize(v.record->>'citation_source_label',NFC)) AS source_name,"
            "lower(normalize(v.record->>'original_filename',NFC)) AS file_name "
            "FROM kb_catalog.query_document_directory_v1 v JOIN members m "
            "ON m.source_ref=v.record->>'source_ref' AND m.source_version_ref=v.record_ref "
            "WHERE v.record_kind='source_version' "
            "AND (%s::uuid[]='{}'::uuid[] OR (v.record->>'source_ref')::uuid=ANY(%s::uuid[])) "
            "AND (%s::uuid[]='{}'::uuid[] OR v.record_ref::uuid=ANY(%s::uuid[]))), "
            "scored AS MATERIALIZED (SELECT objects.*,CASE "
            "WHEN %s::text IS NULL OR source_name=%s OR file_name=%s THEN 0 "
            "WHEN regexp_replace(source_name,'[.][^.]+$','')=%s OR regexp_replace(file_name,'[.][^.]+$','')=%s THEN 1 "
            "WHEN source_name LIKE %s OR file_name LIKE %s THEN 2 ELSE 3 END AS tier FROM objects), "
            "versions AS MATERIALIZED (SELECT source_ref,source_version_ref,tier,"
            '(jsonb_agg(record ORDER BY original_filename COLLATE "C" NULLS LAST,source_object_ref)->0) '
            "||jsonb_build_object('canonical_document_refs',"
            "coalesce(array_agg(DISTINCT document_ref ORDER BY document_ref) "
            "FILTER(WHERE document_ref IS NOT NULL),'{}'),"
            "'original_filenames',coalesce(array_agg(DISTINCT original_filename ORDER BY original_filename) "
            "FILTER(WHERE original_filename IS NOT NULL),'{}')) AS record "
            "FROM scored WHERE tier<3 GROUP BY source_ref,source_version_ref,tier) "
            'SELECT record,TRUE FROM versions ORDER BY tier,source_ref COLLATE "C",'
            'source_version_ref COLLATE "C" LIMIT 51',
            (self._bound.freshness_snapshot_ref, version, list(source_refs), list(source_refs),
             list(source_version_refs), list(source_version_refs),
             name, name, name, name, name, prefix, prefix),
        )
        choices = await self._document_choices()
        if any(self._source_by_version.get(item.source_version_ref) != item.source_ref for item in choices):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        return choices

    async def document_policies(self, *, scope: KnowledgeScopeV1, source_version_ref: str,
                                canonical_document_refs: tuple[str, ...] = ()) -> DocumentPolicyPageV1:
        """目录策略只能读取候选资料版本；拒绝名称定位后改用来源当前版本。"""
        await self._resolve_scope(scope)
        if source_version_ref not in self._source_by_version:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        return await super().document_policies(scope=scope, source_version_ref=source_version_ref,
                                                canonical_document_refs=canonical_document_refs)

    async def _header(self, scope: KnowledgeScopeV1, version: str,
                      source_refs: tuple[str, ...]) -> QueryCatalogRecordV1:
        """共用原清单 SQL，返回后必须仍等于数据库已核的候选尝试、清单和时效快照。"""
        await self._resolve_scope(scope)
        state = _bound_state(self._query._owner)
        if (version != self._query._target.knowledge_version_ref
                or not set(source_refs) <= set(self._source_by_version.values())):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        result = await super()._header(scope, version, source_refs)
        row = result.to_object()
        if (row.get("attempt_ref"), row.get("manifest_digest"), row.get("freshness_digest"),
            self._manifest_ref, self._freshness_ref) != (
            state["accepted_attempt_ref"], self._query._target.retrieval_manifest_digest,
            state["freshness_snapshot_digest"], state["retrieval_manifest_ref"], state["freshness_snapshot_ref"],
        ):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        selected = row.get("selected_source_versions")
        if not isinstance(selected, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("source_ref"), str)
            or not isinstance(item.get("source_version_ref"), str) for item in selected
        ):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        if sorted((item["source_ref"], item["source_version_ref"]) for item in selected) != sorted(
            (source, source_version) for source_version, source in self._source_by_version.items()
            if source in source_refs
        ):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        return result

    async def frozen_header(self, authority: FrozenKnowledgeAnalysisAccessSnapshotV1) -> QueryCatalogRecordV1:
        """先核冻结对象属于候选，再允许原资料服务读取清单和单元。"""
        _require_authority(self._query._owner, authority)
        return await super().frozen_header(authority)

    async def _materials(
        self, version: str, sources: tuple[str, ...], after: AnalysisMaterialCursorV1 | None,
        refs: tuple[str, ...] | None,
    ) -> tuple[QueryCatalogRecordV1, ...]:
        """原资料 SQL 仍需显式候选资料版本，不能把冻结知识版本配上候选范围外的资料版本。"""
        if self._bound is None or not set(sources) <= self._source_by_version.keys():
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        return await super()._materials(version, sources, after, refs)
