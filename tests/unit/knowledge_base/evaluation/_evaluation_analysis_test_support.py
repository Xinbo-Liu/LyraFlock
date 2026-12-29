"""候选资料能力的外部 PostgreSQL I/O 替身；正式适配器、资料服务和授权算法均实际执行。"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from unicodedata import normalize

import pytest

from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.postgres import evaluation_query, read_scope
from knowledge_base.adapters.postgres.evaluation_analysis import PostgresEvaluationAnalysisCatalogV1
from knowledge_base.adapters.postgres.evaluation_query import PostgresEvaluationQueryCatalogV1
from knowledge_base.application.analysis.service import KnowledgeAnalysisServiceV1
from knowledge_base.application.query.core import QueryExecutionCoreV1
from knowledge_base.application.query.evaluation import EvaluationQuerySessionV1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationTargetBindingV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.query.models import QueryCatalogRecordV1
from knowledge_base.ports.analysis import AnalysisMaterialCursorV1
from tests.unit.knowledge_base.analysis._knowledge_reading_support import _AnalysisWorld, _append_supplement
from tests.unit.knowledge_base.evaluation._evaluation_query_binding_test_support import _seal, _target
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _NOW, _ref, _request, _row, _World


def _records(rows: Sequence[QueryCatalogRecordV1]) -> list[object]:
    return [(row.record_kind, row.record_ref, row.to_object()) for row in rows]


def _object_fields(value: object) -> dict[str, object]:
    """窄化合成数据库行中的 JSON 对象；未知形状在 fixture 边界立即失败。"""
    if not isinstance(value, dict):
        raise AssertionError("candidate fixture JSON object is invalid")
    fields: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise AssertionError("candidate fixture JSON key is invalid")
        fields[key] = item
    return fields


class _CandidateIO:
    """只替换网络游标和文件字节；当前来源版本故意与候选版本不同。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, nodes: int = 1, supplements: bool = False) -> None:
        self.world = _AnalysisWorld(nodes=nodes)
        if supplements:
            _append_supplement(self.world)
        source_items = self.world.preflight_value.records[0].to_object()["source_items"]
        if not isinstance(source_items, list):
            raise AssertionError("candidate fixture source inventory is invalid")
        selected_source_versions = []
        for raw_item in source_items:
            item = _object_fields(raw_item)
            if item.get("source_ref") == _ref(100):
                selected_source_versions.append(item)
        self.world.header_value["selected_source_versions"] = selected_source_versions
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.guards = 0
        self.checked_under_guard = 0
        self.directory_version: str | None = None
        self.directory_source: str | None = None
        self.deny_directory = False
        self.scope_available = True
        target = json.loads(_target().canonical_bytes())
        target.pop("evaluation_target_identity_digest")
        target.update(space_ref=_ref(1), knowledge_version_ref=_ref(2), built_access_revision="1",
                      retrieval_manifest_digest=self.world.header_value["manifest_digest"])
        self.target = EvaluationTargetBindingV1.from_canonical_bytes(
            _seal(target, "evaluation_target_identity_digest"))
        self.context: dict[str, object] = {
            "space_ref": _ref(1), "knowledge_version_ref": _ref(2), "state_revision": 1,
            "access_revision": 1, "accepted_attempt_ref": _ref(3), "collection_ref": "kb_fixture",
            "retrieval_manifest_ref": _ref(6), "build_operation_ref": _ref(7),
            "writer_revoke_outbox_ref": _ref(8), "writer_revoke_result_digest": "sha256:" + "a" * 64,
            "index_finalization_record_digest": "sha256:" + "b" * 64,
            "freshness_snapshot_ref": _ref(4), "freshness_snapshot_digest": self.world.header_value["freshness_digest"],
            "observed_at": _NOW.isoformat(),
        }
        self.endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
        self.candidate = PostgresEvaluationQueryCatalogV1(self.target, endpoints=self.endpoints)
        self.analysis_catalog = PostgresEvaluationAnalysisCatalogV1(
            self.candidate, endpoints=self.endpoints, require_verification_valid=self.require_valid)
        self.analysis = KnowledgeAnalysisServiceV1(
            catalog=self.analysis_catalog, verification=self.world, content=self.world,
            boottime_ns=lambda: 0, utc_now=lambda: _NOW, use_policy=GENERAL_KNOWLEDGE_POLICY_V1)
        self.session = EvaluationQuerySessionV1(
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
            core=QueryExecutionCoreV1(
                catalog=self.candidate,
                index=self.world,
                verification=self.world,
                content=self.world,
                tokenizer=self.world,
                numeric=self.world,
                boottime_ns=lambda: 0,
                utc_now=lambda: _NOW,
                use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
            ),
            catalog=self.candidate,
            analysis=self.analysis,
            require_verification_valid=self.require_valid,
            boottime_ns=lambda: 0,
            utc_now=lambda: _NOW,
        )
        monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
        monkeypatch.setattr(time, "clock_gettime_ns", lambda _clock: 0, raising=False)
        monkeypatch.setattr(evaluation_query, "open_postgres_async_transaction_connection", self.connection)
        monkeypatch.setattr(read_scope, "open_postgres_async_transaction_connection", self.connection)
        monkeypatch.setattr(read_scope, "postgres_async_connection_idle_v1", lambda _connection: True)

    def require_valid(self) -> None:
        """安装证明属于外部 I/O；本合成 fixture 不签发或代表真实环境证明。"""

    async def initialize(self) -> None:
        await self.candidate.initialize(deadline_boottime_ns=20_000_000_000)

    @asynccontextmanager
    async def connection(self, *_args: object, **_kwargs: object) -> AsyncIterator[_Connection]:
        """模拟独立连接的退出，确保正文读取前所有元数据事务已释放。"""
        connection = _Connection(self)
        self.world.metadata_depth += 1
        try:
            yield connection
        finally:
            self.world.metadata_depth -= 1
            if connection.guarded:
                self.guards -= 1


class _Connection:
    def __init__(self, io: _CandidateIO) -> None:
        self.io = io
        self.guarded = False

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield

    @asynccontextmanager
    async def cursor(self) -> AsyncIterator[_Cursor]:
        yield _Cursor(self)


class _Cursor:
    """返回受控原始数据库行；未知 SQL 立即失败，不能暗中提供活动版本降级。"""

    def __init__(self, connection: _Connection) -> None:
        self.connection = connection
        self.io = connection.io
        self.rows: list[object] = []

    async def execute(self, query: str, params: Sequence[object] | None = None) -> None:
        arguments = tuple(params or ())
        self.io.calls.append((query, arguments))
        self.rows = []
        world = self.io.world
        if query.startswith("SET TRANSACTION") or "set_config(" in query or "set_query_space_v1" in query:
            return
        if "resolve_message_knowledge_scope_v1" in query:
            scope = _request().knowledge_scope
            if self.io.scope_available:
                self.rows = [(scope.audience_kind.value, scope.organization_context_ref, scope.use_context)]
        elif query.startswith("SELECT space_ref FROM kb_control.resolve_knowledge_scope_v1"):
            self.rows = [(_ref(1),)]
        elif query == "SELECT pg_catalog.jsonb_build_object('observed_at',pg_catalog.clock_timestamp())":
            self.rows = [({"observed_at": _NOW.isoformat()},)]
        elif "read_evaluation_target_v1" in query:
            if self.io.guards:
                self.io.checked_under_guard += 1
            self.rows = _records((
                _row("evaluation_target_context", _ref(1), deepcopy(self.io.context)),
                _row("space", _ref(1), {"space_ref": _ref(1)}),
                _row("knowledge_version", _ref(2), {
                    "knowledge_version_ref": _ref(2),
                    "vector_profile_digest": installed_embedding_profile_v1().vector_profile_digest,
                }),
                _row("retrieval_manifest", _ref(6), _object_fields(world.header_value["manifest"])),
                world.preflight_value.records[0],
            ))
        elif query.startswith("WITH members AS MATERIALIZED"):
            sources, versions, name = arguments[2], arguments[4], arguments[6]
            assert isinstance(sources, list) and isinstance(versions, list)
            assert name is None or isinstance(name, str)
            for row in await world.document_directory_records():
                record = row.to_object()
                filename, label = record["original_filename"], record["citation_source_label"]
                assert isinstance(filename, str) and isinstance(label, str)
                names = (normalize("NFC", filename).lower(), normalize("NFC", label).lower())
                if name and not any(value.startswith(name) for value in names):
                    continue
                record.update(source_version_ref=self.io.directory_version or record["source_version_ref"],
                              source_ref=self.io.directory_source or record["source_ref"],
                              current_source_version_ref=_ref(999), access_state="readable",
                              canonical_document_refs=[record["canonical_document_ref"]],
                              original_filenames=[filename])
                if sources and record["source_ref"] not in sources:
                    continue
                if versions and record["source_version_ref"] not in versions:
                    continue
                self.rows.append((record, True))
        elif query.startswith("WITH materials AS (SELECT m.record_ref"):
            version, documents = arguments[:2]
            assert isinstance(version, str) and isinstance(documents, list)
            policies = (await world.document_policies(
                source_version_ref=version, canonical_document_refs=tuple(documents),
            )).records
            if self.io.deny_directory:
                policies = tuple(row for row in _World(denied=(0,)).catalog if row.record_kind == "acl_policy")
            self.rows = _records(policies)
        elif query.startswith("SELECT m.record_kind,m.record_ref,pg_catalog.jsonb_build_object("):
            if (len(arguments) != 5 or not isinstance(arguments[0], str)
                    or not isinstance(arguments[1], list) or arguments[1] != arguments[2]):
                raise AssertionError("candidate fixture material identity arguments are invalid")
            after, limit = arguments[3:]
            if not isinstance(after, str) or type(limit) is not int or limit < 1:
                raise AssertionError("candidate fixture material identity cursor is invalid")
            material_identity_rows: list[tuple[str, str, dict[str, object]]] = []
            for row in world.materials:
                value = row.to_object()
                material, binding = _object_fields(value["material"]), _object_fields(value["binding"])
                if (material["source_version_ref"] == arguments[0] and row.record_ref > after
                        and (not arguments[1] or material["canonical_document_ref"] in arguments[1])):
                    material_identity_rows.append(("material", row.record_ref, {
                        "acl_policy_ref": binding["acl_policy_ref"],
                        "acl_policy_version": binding["acl_policy_version"],
                    }))
            material_identity_rows.sort(key=lambda row: row[1])
            self.rows.extend(material_identity_rows[:limit])
        elif "read_analysis_header_v1" in query:
            self.rows = [(deepcopy(world.header_value),)]
        elif "read_analysis_material_page_v1" in query:
            versions, raw_after, limit, material_refs = arguments[3:]
            assert isinstance(versions, list) and type(limit) is int
            assert raw_after is None or isinstance(raw_after, str)
            assert material_refs is None or isinstance(material_refs, list)
            after = None if raw_after is None else AnalysisMaterialCursorV1(**json.loads(raw_after))
            page = await world.material_page(
                source_version_refs=tuple(versions), after=after,
                material_refs=None if material_refs is None else tuple(material_refs),
            )
            self.rows = _records(page[:limit])
        elif "guard_analysis_authority_v1" in query:
            if not self.connection.guarded:
                self.connection.guarded = True
                self.io.guards += 1
            async with world.adoption_guard() as rows:
                self.rows = [(rows[0].to_object(),)]
        elif "read_evaluation_reauthorization_v1" in query:
            self.rows = _records([row async for row in world.reauthorization_records(None)])
        else:
            raise AssertionError(f"候选能力不应执行未登记 SQL: {query}")

    async def fetchone(self) -> object:
        return self.rows.pop(0) if self.rows else None
