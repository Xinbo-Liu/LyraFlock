"""同文档材料与证据 SQL 仅使用已绑定空间、版本和采用尝试的固定查询。"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.adapters.postgres import evaluation_query, query, query_session
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryCatalogRecordV1
from tests.unit.knowledge_base.evaluation._evaluation_query_binding_test_support import _target
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _ref, _request, _World


class _Cursor:
    """保留实际 adapter 发出的固定 SQL 与参数，并返回材料和证据原记录。"""

    def __init__(self, rows: tuple[tuple[str, str, dict[str, object]], ...]) -> None:
        self.original_rows = rows
        self.queries: list[tuple[str, Sequence[object] | None]] = []
        self.rows: list[tuple[str, str, dict[str, object]]] = []

    async def execute(self, sql: str, params: Sequence[object] | None = None) -> None:
        self.queries.append((sql, params))
        self.rows = list(self.original_rows) if sql == query._DOCUMENT_MEMBERS else []

    async def fetchone(self) -> tuple[str, str, dict[str, object]] | None:
        return self.rows.pop(0) if self.rows else None


@pytest.mark.parametrize("scoped", [False, True])
def test_document_members_sql_binds_space_version_attempt_and_selected_material(
    monkeypatch: pytest.MonkeyPatch,
    scoped: bool,
) -> None:
    """来源扩展必须沿已选材料关联同文档，并保留第 21 条超限哨兵。"""
    world = _World()
    envelope = asyncio.run(world.service().query(_request()))
    assert envelope.finalization_basis is not None
    plan = replace(envelope.finalization_basis.query_plan, material_refs_filter=(_ref(102),) if scoped else ())
    material = next(row for row in world.catalog if row.record_kind == "material")
    evidence = world.units[0]
    cursor = _Cursor(
        (
            (material.record_kind, material.record_ref, material.to_object()),
            (evidence.record_kind, evidence.record_ref, evidence.to_object()),
        )
    )
    monkeypatch.setattr(
        query_session,
        "time",
        SimpleNamespace(
            CLOCK_BOOTTIME=7,
            clock_gettime_ns=lambda _: 1_000_000_000,
        ),
    )
    session = query._Session(cursor, plan.deadline_boottime_ns)
    session._space = plan.space_ref
    session._attempt = world.preflight_value.attempt_ref

    async def collect() -> tuple[QueryCatalogRecordV1, ...]:
        return tuple([item async for item in session.document_members(plan, _ref(102))])

    records = asyncio.run(collect())
    assert {(row.record_kind, row.record_ref) for row in records} == {
        ("material", material.record_ref),
        ("evidence_unit", evidence.record_ref),
    }
    sql, params = cursor.queries[-1]
    assert sql == query._DOCUMENT_MEMBERS
    assert params == (
        plan.space_ref,
        _ref(102),
        list(plan.material_refs_filter),
        list(plan.material_refs_filter),
        plan.space_ref,
        list(plan.material_refs_filter),
        list(plan.material_refs_filter),
        plan.space_ref,
        plan.knowledge_version_ref,
        world.preflight_value.attempt_ref,
    )
    assert "selected_material" in sql and "canonical_document_ref" in sql
    assert "source_version_ref" in sql and sql.count("LIMIT 21") == 2
    assert "material.record_ref=ANY(%s::text[])" in sql.split("ORDER BY material.record_ref")[0]


@pytest.mark.parametrize("operation", ["document_members", "material_evidence", "relations"])
def test_scoped_catalog_rejects_material_outside_frozen_document_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """已冻结文件的内部候选入口不能扩展到同来源的其他文件，也不发出越界 SQL。"""
    world = _World()
    envelope = asyncio.run(world.service().query(_request()))
    assert envelope.finalization_basis is not None
    plan = replace(envelope.finalization_basis.query_plan, material_refs_filter=(_ref(102),))
    monkeypatch.setattr(
        query_session,
        "time",
        SimpleNamespace(
            CLOCK_BOOTTIME=7,
            clock_gettime_ns=lambda _: 1_000_000_000,
        ),
    )
    cursor = _Cursor(())
    session = query._Session(cursor, plan.deadline_boottime_ns)
    session._space = plan.space_ref
    session._attempt = world.preflight_value.attempt_ref
    with pytest.raises(KnowledgeQueryFailure) as caught:
        if operation == "document_members":
            session.document_members(plan, _ref(999))
        elif operation == "material_evidence":
            session.material_evidence(plan, _ref(999))
        else:
            session.relations(plan, evidence_refs=(), material_refs=(_ref(999),))
    assert caught.value.reason is KnowledgeResultReason.INTEGRITY_FAILED
    assert cursor.queries == []


@pytest.mark.parametrize("purpose", ["query", "evaluation"])
def test_identifier_adapter_passes_material_closed_set_into_candidate_function(
    monkeypatch: pytest.MonkeyPatch,
    purpose: str,
) -> None:
    """精确标识候选从 SQL 函数内收窄，不在已有第 21 条窗口外再筛选。"""
    world = _World()
    request = _request()
    envelope = asyncio.run(world.service().query(request))
    assert envelope.finalization_basis is not None
    plan = replace(envelope.finalization_basis.query_plan, source_refs=(_ref(101),), material_refs_filter=(_ref(102),))
    monkeypatch.setattr(
        query_session,
        "time",
        SimpleNamespace(
            CLOCK_BOOTTIME=7,
            clock_gettime_ns=lambda _: 1_000_000_000,
        ),
    )
    cursor = _Cursor(())
    if purpose == "query":
        session = query._Session(cursor, plan.deadline_boottime_ns)
    else:
        target = _target()
        plan = replace(
            plan,
            space_ref=target.space_ref,
            knowledge_version_ref=target.knowledge_version_ref,
            access_revision=target.built_access_revision,
        )
        owner = evaluation_query.PostgresEvaluationQueryCatalogV1(
            target,
            endpoints=KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION),
        )
        evaluation_session = evaluation_query._EvaluationSession(cursor, plan.deadline_boottime_ns, owner)
        evaluation_session._access_revision = target.built_access_revision
        session = evaluation_session
    session._space = plan.space_ref
    session._attempt = world.preflight_value.attempt_ref

    async def collect() -> tuple[QueryCatalogRecordV1, ...]:
        return tuple(
            [
                item
                async for item in session.aliases(
                    plan,
                    plan.identifier_values[0],
                    request.current_user_access_snapshot,
                )
            ]
        )

    assert asyncio.run(collect()) == ()
    sql, params = cursor.queries[-1]
    assert sql.endswith("%s::uuid[],%s::uuid[])")
    assert params is not None and params[-2:] == ([_ref(101)], [_ref(102)])
