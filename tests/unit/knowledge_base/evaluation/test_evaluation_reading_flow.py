"""完整评测可直接定位、读取并最终核验同一候选资料。"""

from __future__ import annotations

import asyncio
from hashlib import sha256

import pytest

from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1
from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.tasks.sources import CatalogSourceBinding, DocumentSourceBinding, EvidenceSourceBinding
from app.application.tasks.models import TaskState
from app.evaluation.flow import EvaluationEndToEndObservationV1
from app.infrastructure.postgres import PostgresDatabase
from tests.unit.knowledge_base.evaluation._evaluation_reading_test_support import (
    _CatalogReadGateway,
    _EvaluationReadingWorld,
    _reading_deadline,
    _reading_flow,
    _ReadingAuthority,
)
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _ref

pytestmark = pytest.mark.integration

_BODY = "评测固定候选的原始文字：设备按季度检查，并记录异常处理结果。"


def _run_reading_flow(
    database: PostgresDatabase, *, revoke_after_read: bool = False,
) -> tuple[
    EvaluationEndToEndObservationV1,
    _EvaluationReadingWorld,
    _CatalogReadGateway,
    _ReadingAuthority,
]:
    world = _EvaluationReadingWorld(body=_BODY)
    gateway = _CatalogReadGateway(world, revoke_after_read=revoke_after_read)
    flow, authority, _query = _reading_flow(world, gateway, database)
    result = asyncio.run(flow.execute_end_to_end(
        "读取部署说明并总结检查要求。",
        KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org-one", use_context="general_assistance"),
        _ref(80),
        _reading_deadline(),
        source_refs=(_ref(100),),
    ))
    return result, world, gateway, authority


def test_end_to_end_reads_catalog_candidate_without_search_and_reauthorizes_real_bindings(
    postgres_core_database: PostgresDatabase,
) -> None:
    result, world, gateway, authority = _run_reading_flow(postgres_core_database)

    assert result.validation.status == "validated"
    assert result.run.state is TaskState.COMPLETED and result.run.result is not None
    assert result.run.result.text == "原文确认了所需事实。[^1]"
    assert len(result.run.result.citations) == 1
    citation = result.run.result.citations[0]
    assert citation.source_ref == _ref(100)
    assert citation.quote == _BODY

    assert gateway.actions == ["knowledge.catalog", "knowledge.read", "finish"]
    assert [item.tool_ref for item in result.observations] == [
        "knowledge.catalog",
        "knowledge.read",
        "task.prepare_answer",
    ]
    assert all(item.status == "success" for item in result.observations)
    assert result.queries == ()
    assert "hybrid" not in world.calls
    assert world.calls.count("body") == 1

    material_ref = _ref(1000)
    catalog_binding = next(item for item in result.source_bindings if isinstance(item, CatalogSourceBinding))
    assert catalog_binding.source_versions == ((_ref(100), _ref(101)),)
    document_binding = next(item for item in result.source_bindings if isinstance(item, DocumentSourceBinding))
    authority_snapshot = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(
        document_binding.authority_json.encode("utf-8"))
    assert tuple(item.material_ref for item in authority_snapshot.materials) == (material_ref,)
    original, = document_binding.range_inventory
    assert original.material_ref == material_ref
    assert original.content_digest == citation.content_digest == "sha256:" + sha256(_BODY.encode()).hexdigest()
    assert original.content_size_bytes == len(_BODY.encode())
    # 全文依赖由原材料冻结授权承担，不能伪造检索证据单元或强迫执行一次 search。
    assert not any(isinstance(item, EvidenceSourceBinding) for item in result.source_bindings)
    assert world.authorized_read_material_refs
    assert set(world.authorized_read_material_refs) == {(material_ref,)}
    assert "reauthorization-metadata" not in world.calls
    assert authority.snapshots and all(
        item.user_account_ref == "user-one" and item.organization_context_ref == "org-one"
        for item in authority.snapshots
    )
    assert citation.source_version_ref == _ref(101)


def test_revoked_reading_candidate_is_rejected_without_search_fallback(
    postgres_core_database: PostgresDatabase,
) -> None:
    result, world, gateway, _authority = _run_reading_flow(postgres_core_database, revoke_after_read=True)

    assert world.policy_changes and world.policy_changes[0]["material_ref"] == _ref(1000)
    assert result.run.state is TaskState.REVOKED and result.run.result is None
    assert result.validation.status == "rejected"
    assert result.observations == ()
    assert gateway.actions == ["knowledge.catalog", "knowledge.read", "finish"]
    assert result.queries == ()
    assert "hybrid" not in world.calls
    assert world.calls.count("body") == 1
