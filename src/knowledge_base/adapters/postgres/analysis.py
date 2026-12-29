"""全文目录按固定 query-reader 入口读取；采用保护使用独立短 PG 空间共享锁。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime

from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
)
from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.documents import DocumentSourceChoice
from agent_contracts.knowledge.primitives import KnowledgeReadUnavailable, canonical_json_bytes_v1, require_uuidv7_v1
from agent_contracts.knowledge.query_request import MAX_SELECTED_SOURCE_REFS_V1
from agent_contracts.observability.knowledge_read import measure_knowledge_read
from knowledge_base.adapters.postgres.contract import (
    PostgresConnectionError,
    PostgresCredentialError,
    PostgresStatementExecutionError,
    PostgresStatementRejectedError,
)
from knowledge_base.adapters.postgres.query_session import PostgresQuerySessionDriverV1
from knowledge_base.adapters.postgres.read_scope import PostgresKnowledgeReadScopeV1
from knowledge_base.application.query.authorization import query_utc_v1
from knowledge_base.domain.analysis.models import analysis_query_failure_v1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryCatalogRecordV1
from knowledge_base.ports.analysis import AnalysisCatalogSessionPort, AnalysisMaterialCursorV1, DocumentPolicyPageV1


def _read_failure(error: Exception) -> KnowledgeAnalysisFailure:
    """只转换固定读取阶段错误；永久撤销从受控结果取得，不由外部异常文本推断。"""
    if isinstance(error, KnowledgeQueryFailure):
        return analysis_query_failure_v1(error)
    elif isinstance(error, KnowledgeReadUnavailable):
        code = (KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED if error.timed_out
                else KnowledgeAnalysisFailureCode.UNAVAILABLE)
    elif isinstance(error, TimeoutError) or (
        isinstance(error, PostgresStatementExecutionError) and error.sqlstate == "57014"
    ):
        code = KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED
    elif isinstance(error, PostgresStatementRejectedError):
        if error.failure_code == "analysis_version_retired":
            code = KnowledgeAnalysisFailureCode.REVOKED
        elif error.failure_code == "analysis_space_unavailable":
            code = KnowledgeAnalysisFailureCode.UNAVAILABLE
        elif error.failure_code == "analysis_selected_source_missing":
            code = KnowledgeAnalysisFailureCode.NOT_PUBLISHED
        else:
            code = KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
    elif isinstance(error, PostgresCredentialError) or (
        isinstance(error, PostgresConnectionError | PostgresStatementExecutionError) and not error.retryable
    ):
        code = KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
    else:
        code = KnowledgeAnalysisFailureCode.UNAVAILABLE
    return KnowledgeAnalysisFailure(code)


def _remaining(deadline: int) -> float:
    """固定 POSIX 时钟；连接及事务清理同样消费调用方原截止。"""
    remaining = (deadline - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) / 1_000_000_000
    if remaining <= 0:
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED)
    return remaining


class PostgresKnowledgeAnalysisCatalogV1:
    """可信安装端点及固定凭据决定连接；请求不能覆盖服务器、角色或任意 SQL。"""

    def __init__(
        self, *, endpoints: KnowledgeServiceEndpointsV1,
        read_scope: PostgresKnowledgeReadScopeV1 | None = None,
    ) -> None:
        """装配固定端点及单次重核可共用的连接资源。

        参数:
            endpoints（KnowledgeServiceEndpointsV1）表示已验证安装选择的固定端点。
            read_scope（PostgresKnowledgeReadScopeV1 | None）表示同端点的短连接范围；未提供时逐次关闭。
        """
        self._reads = read_scope or PostgresKnowledgeReadScopeV1(endpoints=endpoints)
        self._reads.require_endpoints(endpoints)

    @asynccontextmanager
    async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[AnalysisCatalogSessionPort]:
        """目录分页共享可重复读快照，原截止耗尽即结束，不循环续期。"""
        try:
            async with (
                asyncio.timeout(_remaining(deadline_boottime_ns)),
                self._reads.connection() as connection,
                connection.transaction(),
                connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                session = _AnalysisSession(cursor, deadline_boottime_ns)
                try:
                    yield session
                finally:
                    session.closed = True
        except (
            PostgresConnectionError,
            PostgresCredentialError,
            PostgresStatementExecutionError,
            PostgresStatementRejectedError,
            KnowledgeQueryFailure,
            KnowledgeReadUnavailable,
            TimeoutError,
        ) as error:
            raise _read_failure(error) from error

    @asynccontextmanager
    async def adoption_guard(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        deadline_boottime_ns: int,
        report_material_refs: tuple[str, ...] | None = None,
    ) -> AsyncIterator[tuple[QueryCatalogRecordV1, ...]]:
        """同一短事务只核一次完整授权，持空间锁分页读取权限；不复用跨事务的允许结论。"""
        if report_material_refs is not None and (
            type(report_material_refs) is not tuple
            or not report_material_refs
            or len(set(report_material_refs)) != len(report_material_refs)
            or not set(report_material_refs) <= {item.material_ref for item in authority.materials}
        ):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        deadline_boottime_ns = min(
            deadline_boottime_ns,
            time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 3_000_000_000,
        )
        try:
            async with (
                asyncio.timeout(_remaining(deadline_boottime_ns)),
                self._reads.connection() as connection,
                connection.transaction(),
                connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE")
                driver = PostgresQuerySessionDriverV1(cursor, deadline_boottime_ns)
                driver._space = authority.space_ref
                try:
                    with measure_knowledge_read("full_guard", materials=len(authority.materials)):
                        await driver._execute(
                            "SELECT kb_control.guard_analysis_authority_v1("
                            "%s::uuid,%s::jsonb,%s::uuid,%s::uuid,%s::uuid,%s::bytea,%s::uuid,%s::bytea,"
                            "%s,%s,%s,%s::uuid[],%s::uuid[],%s::uuid[],%s::uuid[])",
                            (
                                authority.space_ref,
                                authority.scope_json,
                                authority.knowledge_version_ref,
                                authority.attempt_ref,
                                authority.retrieval_manifest_ref,
                                bytes.fromhex(authority.retrieval_manifest_digest[7:]),
                                authority.freshness_snapshot_ref,
                                bytes.fromhex(authority.freshness_snapshot_digest[7:]),
                                authority.accepted_access_revision,
                                authority.authorized_at,
                                authority.license_expires_at,
                                sorted({item.source_ref for item in authority.materials}),
                                sorted({item.source_version_ref for item in authority.materials}),
                                [item.material_ref for item in authority.materials],
                                None,
                            ),
                        )
                        record = await _single_record(driver, "analysis_authority_context", authority.space_ref)
                    context = dict(record.to_object())
                    if report_material_refs is not None and context.get("status") == "guarded":
                        # 完整校验持有的空间 FOR SHARE 锁持续到调用方采用结束，
                        # 安全视图沿同一空间与修订分页读取，复用该事务内已经完成的完整授权核验。
                        context["report_policies"] = await _report_policies(driver, report_material_refs)
                        await driver._execute(
                            "SELECT pg_catalog.jsonb_build_object('observed_at',pg_catalog.clock_timestamp())"
                        )
                        observed = await _single_record(driver, "analysis_guard_observed", authority.space_ref)
                        context["observed_at"] = observed.to_object().get("observed_at")
                        record = QueryCatalogRecordV1(
                            "analysis_authority_context",
                            authority.space_ref,
                            canonical_json_bytes_v1(context),
                        )
                    yield (record,)
                finally:
                    driver.closed = True
        except (
            PostgresConnectionError,
            PostgresCredentialError,
            PostgresStatementExecutionError,
            PostgresStatementRejectedError,
            KnowledgeQueryFailure,
            KnowledgeReadUnavailable,
            TimeoutError,
        ) as error:
            raise _read_failure(error) from error


async def _report_policies(
    driver: PostgresQuerySessionDriverV1, material_refs: tuple[str, ...],
) -> list[object]:
    """只在完整授权的持锁事务内读取有界权限页；任何缺项或重复均拒绝整个报告。"""
    policies: list[object] = []
    for offset in range(0, len(material_refs), 20):
        page = material_refs[offset : offset + 20]
        seen: set[str] = set()
        with measure_knowledge_read("policy_page"):
            async for record in driver._rows(
                "SELECT 'analysis_report_policy',binding.record_ref,pg_catalog.jsonb_build_object("
                "'material_ref',binding.record_ref,'binding',binding.record,'policy',policy.record) "
                "FROM kb_catalog.query_evidence_metadata_v1 AS binding "
                "LEFT JOIN kb_control.query_space_access_v1 AS policy "
                "ON policy.record_kind='acl_policy' AND policy.record_ref="
                "(binding.record->>'acl_policy_ref')||':'||(binding.record->>'acl_policy_version') "
                "WHERE binding.record_kind='material_acl_binding' AND binding.record_ref=ANY(%s::text[]) "
                'ORDER BY binding.record_ref COLLATE "C"',
                (list(page),),
            ):
                if record.record_ref not in page or record.record_ref in seen:
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                seen.add(record.record_ref)
                policies.append(record.to_object())
        if seen != set(page):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    return policies


async def _single_record(
    driver: PostgresQuerySessionDriverV1,
    kind: str,
    reference: str,
) -> QueryCatalogRecordV1:
    """单结果必须存在、唯一且完整；返回值仍使用共同规范记录解析。"""
    row = await driver._cursor.fetchone()
    if not isinstance(row, list | tuple) or len(row) != 1 or not isinstance(row[0], Mapping):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    if await driver._cursor.fetchone() is not None:
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    return QueryCatalogRecordV1(kind, reference, canonical_json_bytes_v1(row[0]))


class _AnalysisSession(PostgresQuerySessionDriverV1):
    """固定空间和清单的读取会话；普通与全文查询共享驱动但不模拟彼此计划。"""

    _manifest_ref: str | None = None
    _freshness_ref: str | None = None
    _version_ref: str | None = None
    _directory_scope: bytes | None = None
    _directory_snapshot: tuple[str | None, int, datetime] | None = None

    async def _directory_context(self, scope: KnowledgeScopeV1) -> tuple[str | None, int, datetime]:
        """仅在本次只读快照复用相同范围的解析事实，不复用跨事务授权结论。"""
        canonical = scope.canonical_bytes()
        if self._directory_snapshot is None:
            self._directory_snapshot = await self._resolve_scope(scope)
            self._directory_scope = canonical
        elif self._directory_scope != canonical:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        return self._directory_snapshot

    async def document_candidates(
        self,
        *,
        scope: KnowledgeScopeV1,
        name: str | None,
        source_refs: tuple[str, ...],
        source_version_refs: tuple[str, ...] = (),
    ) -> tuple[DocumentSourceChoice, ...]:
        """有界返回各名称匹配层，最佳层由应用在当前 ACL 后决定，不读取正文。"""
        active_version, _revision, _observed = await self._directory_context(scope)
        if self._space is None:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        for ref in source_refs:
            require_uuidv7_v1(ref, field_name="source_ref")
        for ref in source_version_refs:
            require_uuidv7_v1(ref, field_name="source_version_ref")
        prefix = None if name is None else name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        if name is None and not source_refs:
            return ()
        await self._execute(
            "WITH published AS MATERIALIZED ("
            "SELECT DISTINCT member.value->>'source_ref' AS source_ref,"
            "member.value->>'source_version_ref' AS source_version_ref "
            "FROM kb_catalog.query_retrieval_metadata_v1 f "
            "CROSS JOIN LATERAL jsonb_array_elements(f.record->'source_items') member(value) "
            "WHERE f.record_kind='freshness_snapshot' AND f.record->>'knowledge_version_ref'=%s), "
            "objects AS MATERIALIZED (SELECT v.record,"
            "v.record->>'source_ref' AS source_ref,v.record_ref AS source_version_ref,"
            "v.record->>'source_object_ref' AS source_object_ref,"
            "v.record->>'canonical_document_ref' AS document_ref,"
            "v.record->>'original_filename' AS original_filename,"
            "lower(normalize(v.record->>'citation_source_label',NFC)) AS source_name,"
            "lower(normalize(v.record->>'original_filename',NFC)) AS file_name,"
            "(v.record_ref=p.source_version_ref) IS TRUE AS published "
            "FROM kb_catalog.query_document_directory_v1 AS v "
            "LEFT JOIN published p ON p.source_ref=v.record->>'source_ref' AND p.source_version_ref=v.record_ref "
            "WHERE v.record_kind='source_version' "
            "AND ((%s::uuid[]='{}'::uuid[] AND "
            "(v.record_ref=v.record->>'current_source_version_ref' OR v.record_ref=p.source_version_ref)) "
            "OR v.record_ref::uuid=ANY(%s::uuid[])) "
            "AND (%s::uuid[]='{}'::uuid[] OR (v.record->>'source_ref')::uuid=ANY(%s::uuid[])) "
            "), scored AS MATERIALIZED (SELECT objects.*,CASE "
            "WHEN %s::text IS NULL OR source_name=%s OR file_name=%s THEN 0 "
            "WHEN regexp_replace(source_name,'[.][^.]+$','')=%s "
            "OR regexp_replace(file_name,'[.][^.]+$','')=%s THEN 1 "
            "WHEN source_name LIKE %s OR file_name LIKE %s THEN 2 ELSE 3 END AS tier FROM objects), "
            "versions AS MATERIALIZED (SELECT source_ref,source_version_ref,tier,"
            "bool_or(published) AS published,"
            '(jsonb_agg(record ORDER BY original_filename COLLATE "C" NULLS LAST,source_object_ref)->0) '
            "||jsonb_build_object('canonical_document_refs',"
            "coalesce(array_agg(DISTINCT document_ref ORDER BY document_ref) "
            "FILTER(WHERE document_ref IS NOT NULL),'{}'),"
            "'original_filenames',coalesce(array_agg(DISTINCT original_filename ORDER BY original_filename) "
            "FILTER(WHERE original_filename IS NOT NULL),'{}')) AS record "
            "FROM scored WHERE tier<3 GROUP BY source_ref,source_version_ref,tier) "
            "SELECT record,published FROM versions "
            'ORDER BY tier,source_ref COLLATE "C",source_version_ref COLLATE "C" LIMIT 51',
            (active_version, list(source_version_refs), list(source_version_refs), list(source_refs), list(source_refs),
             name, name, name, name, name, prefix, prefix),
        )
        return await self._document_choices()

    async def _document_choices(self) -> tuple[DocumentSourceChoice, ...]:
        """正式与固定候选目录共用来源和文档投影，查询入口各自限定版本。"""
        items = []
        while (row := await self._cursor.fetchone()) is not None:
            if (
                not isinstance(row, list | tuple)
                or len(row) != 2
                or not isinstance(row[0], Mapping)
                or type(row[1]) is not bool
            ):
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            value = row[0]
            filename = value.get("original_filename")
            if filename is not None and not isinstance(filename, str):
                raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
            items.append(
                DocumentSourceChoice(
                    str(value["source_ref"]),
                    str(value["source_version_ref"]),
                    str(value["citation_source_label"]),
                    filename,
                    value.get("access_state") == "readable",
                    row[1],
                    tuple(sorted(value["canonical_document_refs"])),
                    tuple(sorted(value["original_filenames"])),
                    version_label=value.get("citation_version_label"),
                    business_effective_at=value.get("business_effective_at"),
                    business_timezone=value.get("business_timezone"),
                )
            )
        return tuple(items)

    async def header(self, *, scope: KnowledgeScopeV1, source_refs: tuple[str, ...]) -> QueryCatalogRecordV1:
        version, _revision, _observed = await self._resolve_scope(scope)
        if version is None:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.NOT_PUBLISHED)
        return await self._header(scope, version, source_refs)

    async def document_policies(
        self,
        *,
        scope: KnowledgeScopeV1,
        source_version_ref: str,
        canonical_document_refs: tuple[str, ...] = (),
    ) -> DocumentPolicyPageV1:
        """通过 query-reader 的固定视图核当前策略；空材料集合使用目录默认策略。"""
        version_ref, revision, _observed = await self._directory_context(scope)
        if self._space is None:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        require_uuidv7_v1(source_version_ref, field_name="source_version_ref")
        for ref in canonical_document_refs:
            require_uuidv7_v1(ref, field_name="canonical_document_ref")
        records = tuple(
            [
                row
                async for row in self._rows(
                    "WITH materials AS (SELECT m.record_ref FROM kb_catalog.query_evidence_metadata_v1 m "
                    "WHERE m.record_kind='material' AND m.record->>'source_version_ref'=%s "
                    "AND (%s::uuid[]='{}'::uuid[] OR (m.record->>'canonical_document_ref')::uuid=ANY(%s::uuid[]))), "
                    "bindings AS (SELECT DISTINCT b.record->>'acl_policy_ref' AS ref, "
                    "(b.record->>'acl_policy_version')::bigint AS version "
                    "FROM materials m JOIN kb_catalog.query_evidence_metadata_v1 b "
                    "ON b.record_kind='material_acl_binding' AND b.record_ref=m.record_ref "
                    "UNION SELECT v.record->>'directory_acl_policy_ref', "
                    "(v.record->>'directory_acl_policy_version')::bigint "
                    "FROM kb_catalog.query_document_directory_v1 v "
                    "WHERE v.record_kind='source_version' AND v.record_ref=%s AND NOT EXISTS(SELECT 1 FROM materials)) "
                    "SELECT p.record_kind,p.record_ref,p.record FROM kb_control.query_space_access_v1 p "
                    "JOIN bindings b ON p.record_ref=b.ref||':'||b.version::text "
                    "WHERE p.record_kind='acl_policy' ORDER BY p.record_ref COLLATE \"C\" LIMIT 51",
                    (
                        source_version_ref,
                        list(canonical_document_refs),
                        list(canonical_document_refs),
                        source_version_ref,
                    ),
                )
            ]
        )
        # 同一快照内分批核对完整材料身份与策略绑定，不读取正文或冻结阅读范围。
        policy_keys = {row.record_ref for row in records}
        materials: list[str] = []
        page_size, after = 256, ""
        while True:
            page = [row async for row in self._rows(
                "SELECT m.record_kind,m.record_ref,pg_catalog.jsonb_build_object("
                "'acl_policy_ref',b.record->>'acl_policy_ref','acl_policy_version',b.record->'acl_policy_version') "
                "FROM kb_catalog.query_evidence_metadata_v1 m "
                "LEFT JOIN kb_catalog.query_evidence_metadata_v1 b "
                "ON b.record_kind='material_acl_binding' AND b.record_ref=m.record_ref "
                "WHERE m.record_kind='material' AND m.record->>'source_version_ref'=%s "
                "AND (%s::uuid[]='{}'::uuid[] OR (m.record->>'canonical_document_ref')::uuid=ANY(%s::uuid[])) "
                "AND m.record_ref COLLATE \"C\" > %s ORDER BY m.record_ref COLLATE \"C\" LIMIT %s",
                (source_version_ref, list(canonical_document_refs), list(canonical_document_refs), after, page_size),
            )]
            for row in page:
                binding = row.to_object()
                reference, version = binding.get("acl_policy_ref"), binding.get("acl_policy_version")
                if not isinstance(reference, str) or type(version) is not int or version < 1:
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                require_uuidv7_v1(reference, field_name="acl_policy_ref")
                if f"{reference}:{version}" not in policy_keys:
                    raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
                materials.append(row.record_ref)
            if len(page) < page_size:
                break
            after = page[-1].record_ref
        await self._execute("SELECT pg_catalog.jsonb_build_object('observed_at',pg_catalog.clock_timestamp())")
        observed = await _single_record(self, "analysis_guard_observed", self._space)
        return DocumentPolicyPageV1(
            self._space, query_utc_v1(observed.to_object().get("observed_at")),
            records, tuple(materials), revision, version_ref,
        )

    async def frozen_header(self, authority: FrozenKnowledgeAnalysisAccessSnapshotV1) -> QueryCatalogRecordV1:
        self._space = authority.space_ref
        scope = KnowledgeScopeV1.from_canonical_bytes(authority.scope_json.encode("utf-8"))
        result = await self._header(
            scope,
            authority.knowledge_version_ref,
            tuple(sorted({item.source_ref for item in authority.materials})),
        )
        row = result.to_object()
        if (
            row.get("attempt_ref") != authority.attempt_ref
            or row.get("manifest_digest") != authority.retrieval_manifest_digest
            or row.get("freshness_digest") != authority.freshness_snapshot_digest
        ):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        return result

    async def _header(
        self,
        scope: KnowledgeScopeV1,
        version: str,
        source_refs: tuple[str, ...],
    ) -> QueryCatalogRecordV1:
        if (not 1 <= len(source_refs) <= MAX_SELECTED_SOURCE_REFS_V1
                or tuple(sorted(set(source_refs))) != source_refs or self._space is None):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        for ref in source_refs:
            require_uuidv7_v1(ref, field_name="source_ref")
        await self._execute(
            "SELECT kb_control.read_analysis_header_v1(%s::uuid,%s::jsonb,%s::uuid,%s::uuid[])",
            (self._space, scope.canonical_bytes().decode("utf-8"), version, list(source_refs)),
        )
        result = await _single_record(self, "analysis_header", version)
        row = result.to_object()
        manifest, freshness = row.get("manifest"), row.get("freshness")
        if not isinstance(manifest, Mapping) or not isinstance(freshness, Mapping):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        manifest_ref, freshness_ref = manifest.get("retrieval_manifest_ref"), freshness.get("freshness_snapshot_ref")
        self._manifest_ref = require_uuidv7_v1(manifest_ref, field_name="retrieval_manifest_ref")
        self._freshness_ref = require_uuidv7_v1(freshness_ref, field_name="freshness_snapshot_ref")
        self._version_ref = version
        return result

    async def material_page(
        self,
        *,
        knowledge_version_ref: str,
        source_version_refs: tuple[str, ...],
        after: AnalysisMaterialCursorV1 | None,
    ) -> tuple[QueryCatalogRecordV1, ...]:
        return await self._materials(knowledge_version_ref, source_version_refs, after, None)

    async def report_materials(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        material_refs: tuple[str, ...],
    ) -> tuple[QueryCatalogRecordV1, ...]:
        if not 1 <= len(material_refs) <= 20 or len(set(material_refs)) != len(material_refs):
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        if not set(material_refs) <= {item.material_ref for item in authority.materials}:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        return await self._materials(
            authority.knowledge_version_ref,
            tuple(sorted({item.source_version_ref for item in authority.materials})),
            None,
            material_refs,
        )

    async def _materials(
        self,
        version: str,
        sources: tuple[str, ...],
        after: AnalysisMaterialCursorV1 | None,
        refs: tuple[str, ...] | None,
    ) -> tuple[QueryCatalogRecordV1, ...]:
        if version != self._version_ref or self._freshness_ref is None:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        after_json = None if after is None else canonical_json_bytes_v1(asdict(after)).decode("utf-8")
        return tuple(
            [
                row
                async for row in self._rows(
                    "SELECT 'analysis_material',next_key->>'material_ref',record "
                    "FROM kb_control.read_analysis_material_page_v1("
                    "%s::uuid,%s::uuid,%s::uuid,%s::uuid[],%s::jsonb,%s,%s::uuid[])",
                    (
                        self._space,
                        version,
                        self._freshness_ref,
                        list(sources),
                        after_json,
                        20,
                        None if refs is None else list(refs),
                    ),
                )
            ]
        )
