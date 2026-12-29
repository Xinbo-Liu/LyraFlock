"""应用删除门槛只前置新查询；历史重授权保留数据库先判断 T0 的顺序。"""

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.evidence import ByteRangeV1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeAclPolicyIdentityV1,
    KnowledgeCommitAuthorizationBindingsV1,
    KnowledgeCommitContentBindingV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
)
from knowledge_base.adapters.postgres import query, query_session
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryCatalogRecordV1
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _request, _World

_NOW = datetime(2026, 9, 8, tzinfo=UTC)
_SPACE = "01940000-0000-7000-8000-000000000001"
_VERSION = "01940000-0000-7000-8000-000000000002"
_SCOPE = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org-one", use_context="general_assistance")


class _Cursor:
    """记录实际 adapter 的 SQL 顺序，并提供未完成义务和永久撤权的独立原始行。"""

    def __init__(self) -> None:
        self.queries: list[str] = []
        self.parameters: list[Sequence[object] | None] = []
        self.rows: list[object] = []
        self.version: str | None = _VERSION
        self.deletion_pending = True
        self.permanent: dict[str, object] = {
            "status": "permanently_unavailable",
            "permanent_revocation": {"revocation_operation_ref": _SPACE},
        }

    async def execute(self, sql: str, params: Sequence[object] | None = None) -> None:
        """仅模拟固定 SQL 的返回行，不替换 adapter 的门槛或元数据转换。"""
        self.queries.append(sql)
        self.parameters.append(params)
        if "resolve_knowledge_scope_v1" in sql:
            self.rows = [(_SPACE, "active", 1, None, None, None, self.version, _NOW)]
        elif "application_deletion_pending_v1" in sql:
            self.rows = [(self.deletion_pending,)]
        elif "read_query_reauthorization_v1" in sql:
            self.rows = [("reauthorization_context", _SPACE, self.permanent)]
        elif sql == query._PREFLIGHT:
            raise AssertionError("pending application deletion must precede metadata reads")

    async def fetchone(self) -> object:
        """逐条返回当前固定语句的实际形状，耗尽后返回驱动的空行值。"""
        return self.rows.pop(0) if self.rows else None


def _session(cursor: _Cursor, monkeypatch: pytest.MonkeyPatch) -> query._Session:
    """为无 Linux BOOTTIME 的便携测试提供固定时钟，SQL 预算代码保持原样。"""
    monkeypatch.setattr(
        query_session, "time", SimpleNamespace(CLOCK_BOOTTIME=7, clock_gettime_ns=lambda _: 1_000_000_000),
    )
    return query._Session(cursor, 30_000_000_000)


def test_application_pending_gate_blocks_preflight_before_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """新查询在绑定空间后读取真实应用义务门槛，未完成时不继续读取版本元数据。"""
    cursor = _Cursor()
    session = _session(cursor, monkeypatch)
    with pytest.raises(KnowledgeQueryFailure) as failure:
        asyncio.run(session.preflight(_SCOPE))
    assert failure.value.reason is KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE
    assert any("application_deletion_pending_v1" in sql for sql in cursor.queries)
    assert query._PREFLIGHT not in cursor.queries


@pytest.mark.parametrize("pending", [False, True])
def test_missing_active_version_requires_resolved_scope_without_pending_deletion(
    monkeypatch: pytest.MonkeyPatch, pending: bool,
) -> None:
    """原始目录行确认为空才带出缺失事实；删除门槛优先失败，不能混作尚未发布。"""
    cursor = _Cursor()
    cursor.version, cursor.deletion_pending = None, pending
    with pytest.raises(KnowledgeQueryFailure) as failure:
        asyncio.run(_session(cursor, monkeypatch).preflight(_SCOPE))
    if pending:
        assert failure.value.reason is KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE
        assert failure.value.missing_active_version is None
    else:
        assert failure.value.reason is KnowledgeResultReason.ACTIVE_VERSION_MISSING
        missing = failure.value.missing_active_version
        assert missing is not None and (missing.space_ref, missing.access_revision) == (_SPACE, 1)
    assert query._PREFLIGHT not in cursor.queries


@pytest.mark.parametrize("purpose", ("history", "commit_recovery"))
def test_application_pending_gate_preserves_history_t0_record(
    monkeypatch: pytest.MonkeyPatch, purpose: str,
) -> None:
    """历史和恢复保留原修订号及 SQL 的 T0 优先顺序，不用当前修订号替代。"""
    cursor = _Cursor()
    session = _session(cursor, monkeypatch)
    request = HistoryReauthorizationRequestV1(
        _SCOPE,
        CurrentUserAccessSnapshotV1(
            "user-one", "org-one", (), (), (), "session-one", _NOW, _NOW + timedelta(minutes=1),
            identity_source="workbench",
        ),
        KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=30), 30_000_000_000),
        _SPACE,
        _VERSION,
        7,
        (KnowledgeHistoricalEvidenceBindingV1(
            KnowledgeHistoricalMaterialBindingV1(
                _SPACE, _VERSION, _SPACE, KnowledgeAclPolicyIdentityV1(_SPACE, 1, "sha256:" + "a" * 64),
            ),
            1, "CIT-01", _VERSION, "sha256:" + "b" * 64,
        ),),
    )

    selected: HistoryReauthorizationRequestV1 | CommitRecoveryReauthorizationRequestV1 = request
    if purpose == "commit_recovery":
        selected = CommitRecoveryReauthorizationRequestV1(
            request.knowledge_scope, request.user_access_snapshot, request.caller_deadline,
            _SPACE, _VERSION, 7, _NOW, KnowledgeCommitAuthorizationBindingsV1(
                (request.targets[0].material_binding,),
                (KnowledgeCommitContentBindingV1(
                    _SPACE, _VERSION, "sha256:" + "b" * 64, "sha256:" + "c" * 64, ByteRangeV1(0, 1),
                ),), (),
            ),
        )

    async def read() -> list[QueryCatalogRecordV1]:
        """完整消费正式 adapter 的有界异步记录读取。"""
        return [row async for row in session.reauthorization_records(selected)]

    records = asyncio.run(read())
    assert len(records) == 1 and records[0].to_object() == cursor.permanent
    assert not any("application_deletion_pending_v1" in sql for sql in cursor.queries)
    args = next(params for sql, params in zip(cursor.queries, cursor.parameters, strict=True)
                if "read_query_reauthorization_v1" in sql)
    assert args is not None and args[3:5] == (purpose, 7)


def test_finalization_sql_reads_every_bound_material_but_not_denied_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 PostgreSQL 适配器不得把原查询已拒绝且未读的候选送入提交重授权。"""
    world = _World(count=2, denied=(1,))
    original = _request("当前资料")
    basis = asyncio.run(world.service().query(original)).finalization_basis
    assert basis is not None and len(basis.checked_material_refs) == 2
    cursor = _Cursor()
    session = _session(cursor, monkeypatch)
    request = FinalizationReauthorizationRequestV1(
        original.knowledge_scope, original.current_user_access_snapshot, original.caller_deadline, basis,
    )
    asyncio.run(_collect_records(session, request))
    inputs = [params for sql, params in zip(cursor.queries, cursor.parameters, strict=True)
              if "read_query_reauthorization_v1" in sql]
    assert len(inputs) == 1 and inputs[0] is not None
    assert inputs[0][4] == basis.query_plan.access_revision
    materials_json = inputs[0][5]
    assert isinstance(materials_json, str)
    materials = json.loads(materials_json)
    assert tuple(item["material_ref"] for item in materials) == basis.bound_material_refs


async def _collect_records(
    session: query._Session, request: FinalizationReauthorizationRequestV1,
) -> list[QueryCatalogRecordV1]:
    """把真实 adapter 的异步结果完整消费后再检查其 SQL 参数。"""
    return [row async for row in session.reauthorization_records(request)]
