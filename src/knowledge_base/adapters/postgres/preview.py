"""预览只读取现有空间与目录安全视图；与业务控制写入使用不同数据库角色。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1, knowledge_scope_accessible_v1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.errors import postgres_read_errors_v1
from knowledge_base.adapters.postgres.protocol import AsyncPostgresCursorPort
from knowledge_base.application.preview import (
    PREVIEW_PAGE_SIZE,
    MaterialPreviewError,
)
from knowledge_base.application.query.authorization import query_utc_v1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.ports.preview import (
    MaterialPreviewPageV1,
    SourceFilesSnapshotV1,
)

_HEADER = """
WITH version AS MATERIALIZED (
 SELECT record FROM kb_catalog.query_evidence_metadata_v1
 WHERE record_kind='source_version' AND record_ref=%s
)
SELECT jsonb_build_object(
 'space', s.record, 'version', v.record, 'source', source.record, 'rights', rights.record,
 'declaration', declaration.record, 'lineage', lineage.record,
 'directories', COALESCE((
   SELECT jsonb_agg(DISTINCT jsonb_build_object(
     'canonical_document_ref', f.record->>'canonical_document_ref', 'policy', p.record))
   FROM kb_catalog.query_document_directory_v1 f
   LEFT JOIN kb_control.query_space_access_v1 p ON p.record_kind='acl_policy'
    AND p.record_ref=(f.record->>'directory_acl_policy_ref')||':'||(f.record->>'directory_acl_policy_version')
   WHERE f.record_kind='source_version' AND f.record_ref=v.record->>'source_version_ref'
 ), '[]'::jsonb))
FROM kb_control.query_space_access_v1 AS s CROSS JOIN version AS v
JOIN kb_catalog.query_evidence_metadata_v1 AS source
 ON source.record_kind='source' AND source.record_ref=v.record->>'source_ref'
LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS rights
 ON rights.record_kind='source_rights_basis' AND rights.record_ref=v.record->>'rights_basis_ref'
 AND rights.record->>'import_package_ref'=v.record->>'import_package_ref'
LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS declaration
 ON declaration.record_kind='source_rights_declaration'
 AND declaration.record_ref=v.record->>'rights_declaration_ref'
 AND declaration.record->>'source_version_ref'=v.record->>'source_version_ref'
LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS lineage
 ON lineage.record_kind='source_lineage' AND lineage.record_ref=v.record->>'source_lineage_ref'
WHERE s.record_kind='space'
LIMIT 2
"""
_MATERIALS = """
WITH ordered AS MATERIALIZED (
 SELECT record_ref,record,(record#>>'{metadata,parent_locator,node_ordinal}')::bigint AS ordinal
 FROM kb_catalog.query_evidence_metadata_v1
 WHERE record_kind='material' AND record->>'source_version_ref'=%s
), materials AS MATERIALIZED (
 SELECT record_ref,record FROM kb_catalog.query_evidence_metadata_v1
 WHERE record_kind='material' AND record_ref IN (
  SELECT record_ref FROM ordered
  WHERE (%s::text IS NULL OR (ordinal,record_ref COLLATE "C")>
         (SELECT ordinal,record_ref COLLATE "C" FROM ordered WHERE record_ref=%s))
    AND (%s::bigint IS NULL OR ordinal>=%s::bigint)
  ORDER BY ordinal,record_ref COLLATE "C" LIMIT 11)
)
SELECT m.record_ref, jsonb_build_object('material',m.record,'document',d.record,'binding',b.record,'policy',p.record)
FROM materials AS m
LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS d
 ON d.record_kind='canonical_document' AND d.record_ref=m.record->>'canonical_document_ref'
LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS b
 ON b.record_kind='material_acl_binding' AND b.record_ref=m.record_ref
LEFT JOIN kb_control.query_space_access_v1 AS p
 ON p.record_kind='acl_policy' AND p.record_ref=(b.record->>'acl_policy_ref')||':'||(b.record->>'acl_policy_version')
ORDER BY (m.record#>>'{metadata,parent_locator,node_ordinal}')::bigint,m.record_ref COLLATE "C" LIMIT 12
"""

_FILES = """
WITH files AS MATERIALIZED (
 SELECT record FROM kb_catalog.query_document_directory_v1
 WHERE record_kind='source_version' AND record_ref=%s
), bindings AS MATERIALIZED (
 SELECT DISTINCT f.record->>'source_object_ref' AS object_ref,
   (b.record->>'acl_policy_ref')||':'||(b.record->>'acl_policy_version') AS policy_ref,
   b.record->'effective_access_revision' AS revision
 FROM files f
 JOIN kb_catalog.query_evidence_metadata_v1 m ON m.record_kind='material'
   AND m.record->>'canonical_document_ref'=f.record->>'canonical_document_ref'
 LEFT JOIN kb_catalog.query_evidence_metadata_v1 b ON b.record_kind='material_acl_binding' AND b.record_ref=m.record_ref
)
SELECT jsonb_build_object('object',f.record,'policies',
 COALESCE((SELECT jsonb_agg(DISTINCT policy.record) FROM bindings b
           LEFT JOIN kb_control.query_space_access_v1 policy ON policy.record_kind='acl_policy'
             AND policy.record_ref=b.policy_ref
           WHERE b.object_ref=f.record->>'source_object_ref'),'[]'::jsonb),
 'binding_revisions',COALESCE((SELECT jsonb_agg(DISTINCT b.revision)
   FROM bindings b WHERE b.object_ref=f.record->>'source_object_ref'),'[]'::jsonb),
 'directory_policy',p.record)
FROM files f LEFT JOIN kb_control.query_space_access_v1 p ON p.record_kind='acl_policy'
 AND p.record_ref=(f.record->>'directory_acl_policy_ref')||':'||(f.record->>'directory_acl_policy_version')
ORDER BY f.record->>'original_filename',f.record->>'source_object_ref'
"""


async def _read_completed_at(cursor: AsyncPostgresCursorPort) -> datetime:
    """目录与策略读取完成后取得数据库时刻，授权到期不沿用事务开始时间。"""
    await cursor.execute("SELECT pg_catalog.clock_timestamp()")
    row = await cursor.fetchone()
    if not isinstance(row, list | tuple) or len(row) != 1 or await cursor.fetchone() is not None:
        raise MaterialPreviewError("source_preview_invalid")
    return query_utc_v1(row[0])


class PostgresMaterialPreviewCatalogV1:
    """各读取使用独立的可重复读事务；结构与切片有界分页，原件目录按文件聚合权限。"""

    def __init__(self, *, endpoints: KnowledgeServiceEndpointsV1 | None = None,
                 host_control: PostgresHostControlBindingV1 | None = None) -> None:
        self._endpoints, self._host_control = endpoints, host_control

    async def scope(self, *, space_ref: str, organization_context_ref: str,
                    effective_scope_refs: tuple[str, ...]) -> KnowledgeScopeV1:
        """复用空间映射查询；该读取不依赖来源版本或已发布的知识版本。"""
        with postgres_read_errors_v1():
            require_uuidv7_v1(space_ref, field_name="space_ref")
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.QUERY_READER, endpoints=self._endpoints,
                    host_control=self._host_control) as connection,
                connection.transaction(), connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                await cursor.execute("SELECT audience_kind,organization_context_ref,use_context "
                                     "FROM kb_control.resolve_message_knowledge_scope_v1(%s,%s,%s) LIMIT 2",
                                     (space_ref, organization_context_ref, list(effective_scope_refs)))
                row = await cursor.fetchone()
                if row is None or await cursor.fetchone() is not None:
                    raise MaterialPreviewError("space_unavailable")
                kind, organization, use_context = row
                if (not isinstance(kind, str) or not isinstance(use_context, str)
                        or (organization is not None and not isinstance(organization, str))):
                    raise MaterialPreviewError("space_unavailable")
                try:
                    scope = KnowledgeScopeV1(KnowledgeAudienceKind(kind), organization, use_context=use_context)
                except (TypeError, ValueError):
                    raise MaterialPreviewError("space_unavailable") from None
                if not knowledge_scope_accessible_v1(scope, organization_context_ref, effective_scope_refs):
                    raise MaterialPreviewError("space_unavailable")
                return scope

    async def source_version_for_material(self, *, space_ref: str, material_ref: str) -> str:
        """维护仅解析原材料所属资料版本；不读取正文，也不把缺失目录当作清理成功。"""
        with postgres_read_errors_v1():
            require_uuidv7_v1(space_ref, field_name="space_ref")
            require_uuidv7_v1(material_ref, field_name="material_ref")
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.QUERY_READER, endpoints=self._endpoints,
                    host_control=self._host_control) as connection,
                connection.transaction(), connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                await cursor.execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (space_ref,))
                await cursor.execute("SELECT record->>'source_version_ref' FROM kb_catalog.query_evidence_metadata_v1 "
                                     "WHERE record_kind='material' AND record_ref=%s LIMIT 2", (material_ref,))
                row = await cursor.fetchone()
                if row is None or await cursor.fetchone() is not None:
                    raise MaterialPreviewError("material_source_version_unavailable")
                return require_uuidv7_v1(row[0], field_name="source_version_ref")

    async def page(self, *, space_ref: str, source_version_ref: str,
                   after_ref: str | None = None, locate_node: int | None = None) -> MaterialPreviewPageV1:
        """按空间、资料版本、材料游标与节点下界读取结构页；正文路径和 ACL 来自数据库。"""
        with postgres_read_errors_v1():
            for name, value in (("space_ref", space_ref), ("source_version_ref", source_version_ref),
                                ("after_ref", after_ref)):
                if value is not None:
                    require_uuidv7_v1(value, field_name=name)
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.QUERY_READER, endpoints=self._endpoints,
                    host_control=self._host_control) as connection,
                connection.transaction(), connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                await cursor.execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (space_ref,))
                await cursor.execute(_HEADER, (source_version_ref,))
                header = await cursor.fetchone()
                if header is None:
                    raise MaterialPreviewError("source_preview_unavailable")
                if await cursor.fetchone() is not None:
                    raise MaterialPreviewError("source_preview_invalid")
                (header_value,) = header
                if not isinstance(header_value, Mapping):
                    raise MaterialPreviewError("source_preview_invalid")
                await cursor.execute(_MATERIALS, (source_version_ref, after_ref, after_ref, locate_node, locate_node))
                rows: list[tuple[str, Mapping[str, object]]] = []
                total_bytes = len(canonical_json_bytes_v1(header_value))
                if total_bytes > 1_048_576:
                    raise MaterialPreviewError("source_preview_invalid")
                while (row := await cursor.fetchone()) is not None:
                    reference, item = row
                    if not isinstance(reference, str) or not isinstance(item, Mapping):
                        raise MaterialPreviewError("source_preview_invalid")
                    total_bytes += len(canonical_json_bytes_v1(item))
                    rows.append((reference, item))
                    if len(rows) > PREVIEW_PAGE_SIZE + 1 or total_bytes > 1_048_576:
                        raise MaterialPreviewError("source_preview_invalid")
                selected = rows[:PREVIEW_PAGE_SIZE]
                return MaterialPreviewPageV1(
                    await _read_completed_at(cursor), header_value, tuple(item for _, item in selected),
                    selected[-1][0] if len(rows) > PREVIEW_PAGE_SIZE else None,
                )

    async def files(self, *, space_ref: str, source_version_ref: str) -> SourceFilesSnapshotV1:
        """原文件权限按不同策略聚合，续验不逐份载入材料或原文件。"""
        with postgres_read_errors_v1():
            require_uuidv7_v1(space_ref, field_name="space_ref")
            require_uuidv7_v1(source_version_ref, field_name="source_version_ref")
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.QUERY_READER, endpoints=self._endpoints, host_control=self._host_control
                ) as connection,
                connection.transaction(),
                connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                await cursor.execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (space_ref,))
                # 固定从已选版本进入来源、权利和策略视图，避免为每次短授权重复规划等价连接顺序。
                await cursor.execute("SET LOCAL join_collapse_limit=1")
                await cursor.execute(_HEADER, (source_version_ref,))
                header = await cursor.fetchone()
                if header is None or await cursor.fetchone() is not None or not isinstance(header[0], Mapping):
                    raise MaterialPreviewError("source_preview_unavailable")
                await cursor.execute(_FILES, (source_version_ref,))
                files: list[Mapping[str, object]] = []
                size = 0
                while (row := await cursor.fetchone()) is not None:
                    if not isinstance(row[0], Mapping):
                        raise MaterialPreviewError("source_preview_invalid")
                    size += len(canonical_json_bytes_v1(row[0]))
                    if size > 1_048_576:
                        raise MaterialPreviewError("source_preview_invalid")
                    files.append(row[0])
                return SourceFilesSnapshotV1(await _read_completed_at(cursor), header[0], tuple(files))

    async def slices(self, *, space_ref: str, source_version_ref: str, material_ref: str,
                     knowledge_version_ref: str | None = None, after_ref: str | None = None) -> MaterialPreviewPageV1:
        """切片来自已完成构建的实际记录，返回一页定位，不在阅读请求中重新分词。"""
        with postgres_read_errors_v1():
            for field, value in (("space_ref", space_ref), ("source_version_ref", source_version_ref),
                                 ("material_ref", material_ref), ("knowledge_version_ref", knowledge_version_ref),
                                 ("after_ref", after_ref)):
                if value is not None:
                    require_uuidv7_v1(value, field_name=field)
            async with (
                open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.QUERY_READER, endpoints=self._endpoints, host_control=self._host_control
                ) as connection,
                connection.transaction(),
                connection.cursor() as cursor,
            ):
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                await cursor.execute("SET LOCAL statement_timeout='3s'")
                await cursor.execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (space_ref,))
                await cursor.execute(_HEADER, (source_version_ref,))
                header = await cursor.fetchone()
                if header is None or await cursor.fetchone() is not None or not isinstance(header[0], dict):
                    raise MaterialPreviewError("source_preview_unavailable")
                await cursor.execute(
                    "SELECT jsonb_build_object('material',m.record,'document',d.record,"
                    "'binding',b.record,'policy',p.record) FROM kb_catalog.query_evidence_metadata_v1 m "
                    "LEFT JOIN kb_catalog.query_evidence_metadata_v1 d ON d.record_kind='canonical_document' "
                    "AND d.record_ref=m.record->>'canonical_document_ref' "
                    "LEFT JOIN kb_catalog.query_evidence_metadata_v1 b ON b.record_kind='material_acl_binding' "
                    "AND b.record_ref=m.record_ref LEFT JOIN kb_control.query_space_access_v1 p "
                    "ON p.record_kind='acl_policy' "
                    "AND p.record_ref=(b.record->>'acl_policy_ref')||':'||(b.record->>'acl_policy_version') "
                    "WHERE m.record_kind='material' AND m.record_ref=%s AND m.record->>'source_version_ref'=%s LIMIT 2",
                    (material_ref, source_version_ref),
                )
                material = await cursor.fetchone()
                if material is None or await cursor.fetchone() is not None or not isinstance(material[0], Mapping):
                    raise MaterialPreviewError("source_preview_unavailable")
                await cursor.execute("SELECT DISTINCT v.record_ref AS version "
                    "FROM kb_control.query_space_access_v1 v JOIN kb_catalog.query_retrieval_metadata_v1 f "
                    "ON f.record_kind='freshness_snapshot' AND f.record->>'knowledge_version_ref'=v.record_ref "
                    "WHERE v.record_kind='knowledge_version' AND v.record->>'state' IN ('ready','active','inactive') "
                    "AND EXISTS (SELECT 1 FROM jsonb_array_elements(f.record->'source_items') member(value) "
                    "WHERE member.value->>'source_version_ref'=%s) ORDER BY version DESC", (source_version_ref,))
                versions: list[str] = []
                while (version_row := await cursor.fetchone()) is not None:
                    versions.append(require_uuidv7_v1(version_row[0], field_name="knowledge_version_ref"))
                active = header[0]["space"].get("active_knowledge_version_ref")
                chosen = knowledge_version_ref or (active if active in versions else next(iter(versions), None))
                if knowledge_version_ref and knowledge_version_ref not in versions:
                    raise MaterialPreviewError("source_preview_unavailable")
                await cursor.execute(
                    "WITH units AS MATERIALIZED (SELECT e.record_ref,e.record FROM "
                    "kb_catalog.query_evidence_metadata_v1 e JOIN kb_control.query_space_access_v1 v "
                    "ON v.record_kind='knowledge_version' AND v.record_ref=e.record->>'knowledge_version_ref' "
                    "AND v.record->>'accepted_attempt_ref'=e.record->>'attempt_ref' "
                    "WHERE e.record_kind='evidence_unit' "
                    "AND e.record->>'material_ref'=%s AND e.record->>'knowledge_version_ref'=%s) "
                    "SELECT record FROM units WHERE (%s::text IS NULL OR (record->>'unit_ordinal')::bigint>"
                    "(SELECT (record->>'unit_ordinal')::bigint FROM units WHERE record_ref=%s)) "
                    "ORDER BY (record->>'unit_ordinal')::bigint LIMIT 11",
                    (material_ref, chosen, after_ref, after_ref),
                )
                units: list[dict[str, object]] = []
                while (unit_row := await cursor.fetchone()) is not None:
                    if not isinstance(unit_row[0], dict):
                        raise MaterialPreviewError("source_preview_invalid")
                    units.append(unit_row[0])
                facts = dict(header[0], slices=units[:PREVIEW_PAGE_SIZE], knowledge_versions=versions,
                             knowledge_version_ref=chosen)
                return MaterialPreviewPageV1(await _read_completed_at(cursor), facts, (material[0],),
                    require_uuidv7_v1(units[PREVIEW_PAGE_SIZE - 1]["evidence_unit_ref"], field_name="evidence_unit_ref")
                    if len(units) > PREVIEW_PAGE_SIZE else None)
