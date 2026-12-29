"""查询角色只消费既有安全视图和固定治理函数；连接不持有 owner 表权限。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeScopeV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, KnowledgeReadUnavailable, require_uuidv7_v1
from agent_contracts.knowledge.query_request import MAX_SELECTED_SOURCE_REFS_V1, KnowledgeQueryPlan
from agent_contracts.knowledge.query_result import KnowledgeMissingActiveVersionV1, KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeHistoricalEvidenceBindingV1,
)
from agent_contracts.knowledge.sources import SourceDirectorySummaryV1, VisibleSourceVersionV1
from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.postgres.contract import (
    PostgresConnectionError,
    PostgresCredentialError,
    PostgresStatementExecutionError,
    PostgresStatementRejectedError,
)
from knowledge_base.adapters.postgres.query_session import PostgresQueryCursorPort, PostgresQuerySessionDriverV1
from knowledge_base.adapters.postgres.read_scope import PostgresKnowledgeReadScopeV1
from knowledge_base.application.query.authorization import query_utc_v1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.foundation.collection_identity import retrieval_collection_ref
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryCatalogRecordV1
from knowledge_base.ports.query import (
    QueryCatalogSessionPort,
    QueryPreflightV1,
    SpaceSourceInventoryV1,
)

_PREFLIGHT = """
SELECT record_kind, record_ref, record FROM kb_control.query_space_access_v1
WHERE record_kind = 'space' OR (record_kind = 'knowledge_version' AND record_ref = %s)
UNION ALL
SELECT record_kind, record_ref, record FROM kb_catalog.query_retrieval_metadata_v1
WHERE record ->> 'knowledge_version_ref' = %s
ORDER BY record_kind, record_ref LIMIT 6
"""
_RELATIONS = """
WITH selected_evidence AS MATERIALIZED (
 SELECT e.record_kind,e.record_ref,e.record FROM kb_catalog.query_file_evidence_v1 AS e
 WHERE e.space_ref=%s::uuid AND e.knowledge_version_ref=%s::uuid AND e.attempt_ref=%s::uuid
  AND e.evidence_unit_ref=ANY(%s::uuid[])
  AND (pg_catalog.cardinality(%s::uuid[])=0 OR e.material_ref=ANY(%s::uuid[]))
), selected_material AS MATERIALIZED (
 SELECT m.* FROM kb_catalog.query_evidence_metadata_v1 AS m WHERE m.record_kind='material'
 AND (m.record_ref=ANY(%s::text[]) OR m.record_ref IN(SELECT record->>'material_ref' FROM selected_evidence))
 AND (pg_catalog.cardinality(%s::text[])=0 OR m.record_ref=ANY(%s::text[]))
), selected_versions AS MATERIALIZED (
 SELECT v.* FROM kb_catalog.query_evidence_metadata_v1 AS v WHERE v.record_kind='source_version'
 AND v.record_ref IN(SELECT record->>'source_version_ref' FROM selected_material)
), selected_binding AS MATERIALIZED (
 SELECT b.* FROM kb_catalog.query_evidence_metadata_v1 AS b WHERE b.record_kind='material_acl_binding'
 AND b.record_ref IN(SELECT record_ref FROM selected_material)
), required AS (
 SELECT record_kind,record_ref,record FROM selected_evidence
 UNION ALL SELECT record_kind,record_ref,record FROM selected_material
 UNION ALL SELECT record_kind,record_ref,record FROM selected_binding
 UNION ALL SELECT p.record_kind,p.record_ref,p.record FROM kb_control.query_space_access_v1 AS p
  WHERE p.record_kind='acl_policy' AND EXISTS(SELECT 1 FROM selected_binding AS b
   WHERE p.record_ref=(b.record->>'acl_policy_ref')||':'||(b.record->>'acl_policy_version'))
 UNION ALL SELECT s.record_kind,s.record_ref,s.record FROM kb_catalog.query_evidence_metadata_v1 AS s
  WHERE s.record_kind='source' AND s.record_ref IN(SELECT record->>'source_ref' FROM selected_versions)
 UNION ALL SELECT d.record_kind,d.record_ref,d.record FROM kb_catalog.query_evidence_metadata_v1 AS d
  WHERE d.record_kind='canonical_document'
   AND d.record_ref IN(SELECT record->>'canonical_document_ref' FROM selected_material)
)
SELECT record_kind,record_ref,CASE WHEN octet_length(record::text)<=1048576 THEN record ELSE NULL END
FROM required ORDER BY record_kind COLLATE "C",record_ref COLLATE "C" LIMIT 257
"""
_DOCUMENT_MEMBERS = """
WITH selected_material AS MATERIALIZED (
 SELECT record->>'source_version_ref' AS source_version_ref,
        record->>'canonical_document_ref' AS canonical_document_ref
 FROM kb_catalog.query_evidence_metadata_v1
 WHERE space_ref=%s::uuid AND record_kind='material' AND record_ref=%s
  AND (pg_catalog.cardinality(%s::text[])=0 OR record_ref=ANY(%s::text[]))
), document_materials AS MATERIALIZED (
 SELECT material.record_kind,material.record_ref,material.record
 FROM kb_catalog.query_evidence_metadata_v1 AS material
 JOIN selected_material AS selected
  ON material.record->>'source_version_ref'=selected.source_version_ref
 AND material.record->>'canonical_document_ref'=selected.canonical_document_ref
 WHERE material.space_ref=%s::uuid AND material.record_kind='material'
  AND (pg_catalog.cardinality(%s::text[])=0 OR material.record_ref=ANY(%s::text[]))
 ORDER BY material.record_ref COLLATE "C" LIMIT 21
), selected_evidence AS MATERIALIZED (
 SELECT evidence.record_kind,evidence.record_ref,evidence.record
 FROM kb_catalog.query_file_evidence_v1 AS evidence
 WHERE evidence.space_ref=%s::uuid AND evidence.knowledge_version_ref=%s::uuid AND evidence.attempt_ref=%s::uuid
  AND evidence.material_ref IN(SELECT record_ref::uuid FROM document_materials)
 ORDER BY evidence.record_ref COLLATE "C" LIMIT 21
)
SELECT member.record_kind,member.record_ref,member.record FROM (
 SELECT record_kind,record_ref,record FROM document_materials
 UNION ALL SELECT record_kind,record_ref,record FROM selected_evidence
) AS member ORDER BY member.record_kind COLLATE "C",member.record_ref COLLATE "C"
"""


class PostgresKnowledgeQueryCatalogV1:
    """固定角色每次开启新只读事务；单次重核可复用连接，不复用现态快照。"""

    def __init__(
        self, *, endpoints: KnowledgeServiceEndpointsV1 | None = None,
        read_scope: PostgresKnowledgeReadScopeV1 | None = None,
    ) -> None:
        """端点只能由可信部署 profile 选择，调用请求没有端点字段。

        参数:
            endpoints（KnowledgeServiceEndpointsV1 | None）表示已验证部署选定的内部端点集合，不接受请求提供的地址。
            read_scope（PostgresKnowledgeReadScopeV1 | None）表示同端点的短连接范围；未提供时每次调用独立关闭。
        """
        self._reads = read_scope or PostgresKnowledgeReadScopeV1(endpoints=endpoints)
        self._reads.require_endpoints(endpoints)

    @asynccontextmanager
    async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[QueryCatalogSessionPort]:
        """退出时关闭事务和游标；短资源范围外关闭连接，范围内归还空闲连接。

        参数:
            deadline_boottime_ns（int）表示原调用在 BOOTTIME 时钟上的绝对截止，不在阶段切换时延长。

        返回:
            AsyncIterator[QueryCatalogSessionPort]: 退出时关闭事务和游标的查询会话，连接沿所属资源范围关闭。
        """
        try:
            async with (
                self._reads.connection() as connection,
                connection.transaction(),
                connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                session = _Session(cursor, deadline_boottime_ns)
                try:
                    yield session
                finally:
                    session.closed = True
        except KnowledgeReadUnavailable as error:
            reason = (KnowledgeResultReason.DEADLINE_EXHAUSTED if error.timed_out
                      else KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE)
            raise KnowledgeQueryFailure(reason) from error
        except (
            PostgresConnectionError,
            PostgresCredentialError,
            PostgresStatementExecutionError,
            PostgresStatementRejectedError,
        ) as error:
            if isinstance(error, PostgresStatementExecutionError) and error.sqlstate == "57014":
                reason = KnowledgeResultReason.DEADLINE_EXHAUSTED
            elif isinstance(error, PostgresConnectionError | PostgresStatementExecutionError) and error.retryable:
                reason = KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE
            else:
                reason = KnowledgeResultReason.INTEGRITY_FAILED
            raise KnowledgeQueryFailure(reason) from error

    async def require_unchanged(self, plan: KnowledgeQueryPlan) -> None:
        """新事务同时核当前空间、pending修订和活动版本，不复用初始事务快照。

        参数:
            plan（KnowledgeQueryPlan）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。
        """
        async with self.session(deadline_boottime_ns=plan.deadline_boottime_ns) as session:
            current = await session.preflight(plan.knowledge_scope)
        if (current.space_ref, current.access_revision) != (plan.space_ref, plan.access_revision):
            raise KnowledgeQueryFailure(KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE)
        if (current.knowledge_version_ref, current.freshness_snapshot_ref) != (
            plan.knowledge_version_ref,
            plan.freshness_snapshot_ref,
        ):
            raise KnowledgeQueryFailure(KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED)


class _Session(PostgresQuerySessionDriverV1):
    """只允许同一已绑定空间顺序使用游标，行数和字节上限由实际返回值证明。"""

    def __init__(self, cursor: PostgresQueryCursorPort, deadline_boottime_ns: int) -> None:
        super().__init__(cursor, deadline_boottime_ns)
        self._attempt: str | None = None

    async def _selected_source_summaries(self, source_refs: tuple[str, ...]) -> tuple[SourceDirectorySummaryV1, ...]:
        """当前空间内一次读取至多 50 份来源摘要；返回行数与字段由服务层再次核对。"""
        if self._space is None or self._reading or len(source_refs) > MAX_SELECTED_SOURCE_REFS_V1:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if not source_refs:
            return ()
        for ref in source_refs:
            require_uuidv7_v1(ref, field_name="source_ref")
        await self._execute(
            "SELECT origin.record_ref, origin.record->>'source_label', "
            "origin.record->>'current_source_version_ref', origin.record->>'access_state', "
            "current_version.record->>'rights_state' "
            "FROM kb_catalog.query_evidence_metadata_v1 AS origin "
            "LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS current_version "
            "ON current_version.space_ref=origin.space_ref AND current_version.record_kind='source_version' "
            "AND current_version.record_ref=origin.record->>'current_source_version_ref' "
            "WHERE origin.space_ref=%s::uuid AND origin.record_kind='source' "
            'AND origin.record_ref=ANY(%s::text[]) ORDER BY origin.record_ref COLLATE "C" LIMIT 51',
            (self._space, list(source_refs)),
        )
        result: list[SourceDirectorySummaryV1] = []
        while (row := await self._cursor.fetchone()) is not None:
            if not isinstance(row, list | tuple) or len(row) != 5 or len(result) >= MAX_SELECTED_SOURCE_REFS_V1:
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            ref, label, current_ref, state, rights = row
            if (
                not all(isinstance(value, str) for value in (ref, label, state))
                or (current_ref is not None and not isinstance(current_ref, str))
                or (rights is not None and not isinstance(rights, str))
            ):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            result.append(SourceDirectorySummaryV1(ref, label, current_ref, state, rights))
        return tuple(result)

    @staticmethod
    def _reauthorization_keys(
        request: FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
        related: tuple[HistoryReauthorizationRequestV1, ...],
    ) -> tuple[str, str, int, str, list[dict[str, object]], list[str], list[str]]:
        """提取固定 SQL 接受的原始键，两种角色的范围、访问入口和数据库角色仍各自核验。"""
        if related and type(request) is not HistoryReauthorizationRequestV1:
            raise ValueError("history authorization requires original bindings")
        materials: list[dict[str, object]]
        if type(request) is FinalizationReauthorizationRequestV1:
            space = request.basis.query_plan.space_ref
            version = request.basis.query_plan.knowledge_version_ref
            original_revision = request.basis.query_plan.access_revision
            purpose = "finalization"
            materials = [
                {"material_ref": ref, "source_ref": None, "source_version_ref": None}
                for ref in request.basis.bound_material_refs
            ]
            evidence = [item.evidence_unit_ref for item in request.basis.content_bindings]
            aliases = [item.identifier_alias_ref for item in request.basis.disambiguation_bindings]
        elif type(request) is HistoryReauthorizationRequestV1:
            space, version, purpose = request.space_ref, request.knowledge_version_ref, "history"
            original_revision = request.access_revision_at_commit
            # 并集只作为只读函数的键集合，每组的原始引用序号和授权结论仍分别核对。
            if any(group.space_ref != space or group.knowledge_version_ref != version
                   or group.access_revision_at_commit != original_revision
                   or group.knowledge_scope != request.knowledge_scope
                   for group in related):
                raise ValueError("history authorization partition mismatch")
            targets = [item for group in (request, *related) for item in group.targets]
            by_material = {item.material_binding.material_ref: item.material_binding for item in targets}
            if any(by_material[item.material_binding.material_ref] != item.material_binding for item in targets):
                raise ValueError("history material bindings disagree")
            materials = [
                {
                    "material_ref": ref,
                    "source_ref": by_material[ref].source_ref,
                    "source_version_ref": by_material[ref].source_version_ref,
                }
                for ref in sorted(by_material)
            ]
            evidence, aliases = [], []
            for target in targets:
                if isinstance(target, KnowledgeHistoricalEvidenceBindingV1):
                    evidence.append(target.evidence_unit_ref)
                else:
                    aliases.append(target.identifier_alias_ref)
            evidence = list(dict.fromkeys(evidence))
            aliases = list(dict.fromkeys(aliases))
        elif type(request) is CommitRecoveryReauthorizationRequestV1:
            space, version, purpose = request.space_ref, request.knowledge_version_ref, "commit_recovery"
            original_revision = request.access_revision_at_commit
            materials = [
                {
                    "material_ref": item.material_ref,
                    "source_ref": item.source_ref,
                    "source_version_ref": item.source_version_ref,
                }
                for item in request.authorization_bindings.materials
            ]
            evidence = [item.evidence_unit_ref for item in request.authorization_bindings.content_bindings]
            aliases = [item.identifier_alias_ref for item in request.authorization_bindings.disambiguation_bindings]
        else:
            raise TypeError("reauthorization requires an explicit neutral purpose")
        return space, version, original_revision, purpose, materials, evidence, aliases

    async def reauthorization_records(
        self,
        request: FinalizationReauthorizationRequestV1
        | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
        *, related: tuple[HistoryReauthorizationRequestV1, ...] = (),
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """按中立请求的明确用途形成闭集 SQL 输入；历史身份始终来自内部绑定。"""
        if self._space is not None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        space, version, revision, purpose, materials, evidence, aliases = self._reauthorization_keys(request, related)
        self._space = space
        await self._execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (self._space,))
        # 仅本次重核事务使用原连接顺序，避免为固定的有界键集枚举安全视图的无关连接次序。
        await self._execute("SET LOCAL join_collapse_limit=1", ())
        scope_bytes = request.knowledge_scope.canonical_bytes().decode("utf-8")
        async for record in self._rows(
            "SELECT record_kind,record_ref,record FROM kb_control.read_query_reauthorization_v1("
            "%s::uuid,%s::jsonb,%s::uuid,%s,%s::bigint,%s::jsonb,%s::uuid[],%s::uuid[])",
            (
                self._space,
                scope_bytes,
                version,
                purpose,
                revision,
                json.dumps(materials, separators=(",", ":"), sort_keys=True),
                evidence,
                aliases,
            ),
        ):
            yield record

    async def preflight(self, scope: KnowledgeScopeV1) -> QueryPreflightV1:
        """查询必须绑定完整活动版本；空间解析与目录查看共用同一事实入口。"""
        version_ref, revision, observed = await self._resolve_scope(scope)
        if version_ref is None:
            if self._space is None:
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            raise KnowledgeQueryFailure(KnowledgeResultReason.ACTIVE_VERSION_MISSING,
                missing_active_version=KnowledgeMissingActiveVersionV1(self._space, revision))
        return await self._read_active_preflight(version_ref, revision, observed)

    async def source_inventory(self, scope: KnowledgeScopeV1, selected_refs: tuple[str, ...]) -> SpaceSourceInventoryV1:
        """无活动版本时仍返回已授权空间的所选目录；有活动版本时执行同一严格预检。"""
        version_ref, revision, observed = await self._resolve_scope(scope)
        preflight = (
            await self._read_active_preflight(version_ref, revision, observed)
            if version_ref is not None
            else None
        )
        summaries = await self._selected_source_summaries(selected_refs) if selected_refs else ()
        if self._space is None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        return SpaceSourceInventoryV1(self._space, query_utc_v1(observed), preflight, summaries)

    async def visible_source_versions(
        self, source_version_refs: tuple[str, ...], snapshot: CurrentUserAccessSnapshotV1,
    ) -> tuple[VisibleSourceVersionV1, ...]:
        """只读取指定且目录 ACL 可见的版本，同时核对其当前使用条件。"""
        from dataclasses import asdict

        from agent_contracts.knowledge.analysis import AcceptedKnowledgeActorV1

        if self._space is None or self._reading or len(source_version_refs) > 1050:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if not source_version_refs:
            return ()
        for ref in source_version_refs:
            require_uuidv7_v1(ref, field_name="source_version_ref")
        actor = AcceptedKnowledgeActorV1(
            snapshot.identity_source,snapshot.user_account_ref,snapshot.organization_context_ref,
            snapshot.department_refs,snapshot.position_refs,snapshot.effective_scope_refs,
        )
        await self._execute(
            "SELECT visible.source_version_ref::text, version.record->>'source_ref', "
            "version.record->>'rights_state', "
            "COALESCE(version.record->>'rights_state'='confirmed' "
            "AND version.record->>'access_state'='readable' "
            "AND (version.record->>'rights_effective_at')::timestamptz<=pg_catalog.transaction_timestamp() "
            "AND (version.record->'rights_expires_at'='null'::jsonb OR pg_catalog.transaction_timestamp()<"
            "(version.record->>'rights_expires_at')::timestamptz),FALSE) "
            "FROM kb_control.read_visible_source_versions_v1(%s,%s::uuid[],%s::jsonb) AS visible "
            "LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS version "
            "ON version.space_ref=%s::uuid AND version.record_kind='source_version' "
            "AND version.record_ref=visible.source_version_ref::text",
            (self._space, list(source_version_refs), json.dumps(asdict(actor)), self._space),
        )
        result: dict[str, VisibleSourceVersionV1] = {}
        while (row := await self._cursor.fetchone()) is not None:
            if not isinstance(row, tuple | list) or len(row) != 4:
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            ref, source_ref, rights_state, rights_valid = row
            if (not isinstance(ref, str) or ref not in source_version_refs or ref in result
                    or not isinstance(source_ref, str) or not isinstance(rights_state, str)
                    or rights_state not in {"confirmed", "pending_confirmation"}
                    or type(rights_valid) is not bool):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            result[ref] = VisibleSourceVersionV1(source_ref, ref, rights_state, rights_valid)
        return tuple(result.values())

    @staticmethod
    def _require_compatible_index(record: QueryCatalogRecordV1) -> None:
        """线上和评测查询均须与采用尝试的向量配置配对，拒绝缺失及同维异模的旧索引。"""
        try:
            installed_embedding_profile_v1().require_index(record.to_object())
        except KnowledgeContractError as exc:
            raise KnowledgeQueryFailure(KnowledgeResultReason.SNAPSHOT_UNAVAILABLE) from exc

    async def _read_active_preflight(
        self,
        version_ref: str,
        revision: int,
        observed: datetime,
    ) -> QueryPreflightV1:
        """查询与目录共用活动版本、采用尝试和封存元数据的身份预检。"""
        records = tuple([record async for record in self._rows(_PREFLIGHT, (version_ref, version_ref))])
        by_kind: dict[str, QueryCatalogRecordV1] = {}
        for record in records:
            if record.record_kind in by_kind:
                raise KnowledgeQueryFailure(KnowledgeResultReason.SNAPSHOT_UNAVAILABLE)
            by_kind[record.record_kind] = record
        if set(by_kind) != {"space", "knowledge_version", "retrieval_manifest", "freshness_snapshot"}:
            raise KnowledgeQueryFailure(KnowledgeResultReason.SNAPSHOT_UNAVAILABLE)
        self._require_compatible_index(by_kind["knowledge_version"])
        version_row = by_kind["knowledge_version"].to_object()
        manifest = by_kind["retrieval_manifest"].to_object()
        freshness = by_kind["freshness_snapshot"].to_object()
        attempt = version_row.get("accepted_attempt_ref")
        built_revision = freshness.get("access_revision")
        if (
            version_row.get("state") != "active"
            or not isinstance(attempt, str)
            or manifest.get("attempt_ref") != attempt
            or manifest.get("collection_ref") != version_row.get("collection_ref")
            or manifest.get("knowledge_version_ref") != version_ref
            or freshness.get("knowledge_version_ref") != version_ref
            or type(built_revision) is not int
            or not 1 <= built_revision <= revision
        ):
            raise KnowledgeQueryFailure(KnowledgeResultReason.SNAPSHOT_UNAVAILABLE)
        require_uuidv7_v1(attempt, field_name="attempt_ref")
        self._attempt = attempt
        space = self._space
        if space is None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        collection = retrieval_collection_ref(space, attempt)
        if manifest.get("collection_ref") != collection:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        return QueryPreflightV1(
            space,
            revision,
            version_ref,
            by_kind["freshness_snapshot"].record_ref,
            attempt,
            collection,
            query_utc_v1(observed),
            records,
        )

    def _require_plan(self, plan: KnowledgeQueryPlan) -> None:
        """同一次查询读取事务不得换绑空间或原截止，也不能读取任意候选版本。"""
        if plan.space_ref != self._space or plan.deadline_boottime_ns != self._deadline:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)

    def governance(self, plan: KnowledgeQueryPlan) -> AsyncIterator[QueryCatalogRecordV1]:
        """治理记录读取已采用版本的固定成员，并附带本次实际来源状态。"""
        self._require_plan(plan)
        return self._rows("SELECT * FROM kb_control.read_query_governance_v1(%s::uuid)", (plan.knowledge_version_ref,))

    def aliases(
        self, plan: KnowledgeQueryPlan, identifier: str, snapshot: CurrentUserAccessSnapshotV1
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """标识只可使用同计划唯一规范值，不能用自由前缀或模式扫描。"""
        self._require_plan(plan)
        if plan.identifier_values != (identifier,) or snapshot.canonical_digest != plan.user_access_snapshot_digest:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        return self._rows(
            "SELECT * FROM kb_control.read_query_identifier_candidates_v1"
            "(%s::uuid,%s,%s,%s,%s,%s::text[],%s::text[],%s::text[],%s::uuid[],%s::uuid[])",
            (
                plan.knowledge_version_ref,
                identifier,
                snapshot.identity_source,
                snapshot.user_account_ref,
                snapshot.organization_context_ref,
                list(snapshot.department_refs),
                list(snapshot.position_refs),
                list(snapshot.effective_scope_refs),
                list(plan.source_refs),
                list(plan.material_refs_filter),
            ),
        )

    def relations(
        self, plan: KnowledgeQueryPlan, *, evidence_refs: tuple[str, ...], material_refs: tuple[str, ...]
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """UUID 参数只有固定候选集合，SQL 不接受表、列、策略或文件路径。"""
        self._require_plan(plan)
        for values in (evidence_refs, material_refs):
            if len(values) > 20 or len(set(values)) != len(values):
                raise KnowledgeQueryFailure(KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED)
            for value in values:
                require_uuidv7_v1(value, field_name="query_candidate_ref")
        if plan.material_refs_filter and any(value not in plan.material_refs_filter for value in material_refs):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        selected_materials = list(plan.material_refs_filter)
        return self._rows(
            _RELATIONS,
            (
                self._space,
                plan.knowledge_version_ref,
                self._attempt,
                list(evidence_refs),
                selected_materials,
                selected_materials,
                list(material_refs),
                selected_materials,
                selected_materials,
            ),
        )

    def material_evidence(self, plan: KnowledgeQueryPlan, material_ref: str) -> AsyncIterator[QueryCatalogRecordV1]:
        """离线 Gold 在材料授权后回读原单元；完整集合仍受 20 候选上限约束。"""
        self._require_plan(plan)
        require_uuidv7_v1(material_ref, field_name="material_ref")
        if plan.material_refs_filter and material_ref not in plan.material_refs_filter:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        return self._rows(
            "SELECT record_kind,record_ref,record FROM kb_catalog.query_file_evidence_v1 "
            "WHERE space_ref=%s::uuid AND knowledge_version_ref=%s::uuid AND attempt_ref=%s::uuid "
            'AND material_ref=%s::uuid ORDER BY record_ref COLLATE "C" LIMIT 21',
            (self._space, plan.knowledge_version_ref, self._attempt, material_ref),
        )

    def document_members(
        self, plan: KnowledgeQueryPlan, selected_material_ref: str
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """当前空间内以所选代表材料定位同文档；材料和证据均以第 21 条显式证明超限。"""
        self._require_plan(plan)
        if self._attempt is None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        require_uuidv7_v1(selected_material_ref, field_name="selected_material_ref")
        if plan.material_refs_filter and selected_material_ref not in plan.material_refs_filter:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        selected_materials = list(plan.material_refs_filter)
        return self._rows(
            _DOCUMENT_MEMBERS,
            (
                self._space,
                selected_material_ref,
                selected_materials,
                selected_materials,
                self._space,
                selected_materials,
                selected_materials,
                self._space,
                plan.knowledge_version_ref,
                self._attempt,
            ),
        )
