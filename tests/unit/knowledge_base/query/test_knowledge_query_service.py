"""验证查询唯一入口的真实授权顺序、精确路由和取消清理；测试门禁不构成发布证据。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from typing import NoReturn

import httpx2
import pytest

from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1, KnowledgeUsePolicyV1
from agent_contracts.knowledge.query_request import (
    KnowledgeQueryBudgetsV1,
    KnowledgeQueryPlan,
    KnowledgeQueryRoute,
)
from agent_contracts.knowledge.query_result import KnowledgeMissingActiveVersionV1, KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeCommitAuthorizationBindingsV1,
    KnowledgeCommitContentBindingV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
    KnowledgeReauthorizationStatus,
)
from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from knowledge_base.adapters.qdrant import query as qdrant_query
from knowledge_base.application.query.authorization import query_policy_allows_v1
from knowledge_base.application.query.relations import query_canonical_policy_v1
from knowledge_base.application.query.retrieval import fuse_query_channels_v1
from knowledge_base.application.query.service import KnowledgeQueryServiceV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.query.models import (
    KnowledgeQueryFailure,
    QueryCatalogRecordV1,
    QueryIndexHitV1,
)
from knowledge_base.domain.query.source_freshness import build_freshness_projection_v1
from knowledge_base.ports.embedding import (
    EmbeddingRequestTimedOut,
    EmbeddingResponseV1,
    EmbeddingServiceUnavailable,
    EmbeddingUpstreamUnavailable,
)
from knowledge_base.ports.query import QueryChannelsV1
from tests.unit.knowledge_base.query import _knowledge_query_service_test_support as query_fixture
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import (
    _BODY,
    _NOW,
    _ref,
    _request,
    _row,
    _World,
)


def test_query_and_reauthorization_keep_the_bound_use_and_reject_unsupported_product_use() -> None:
    """合成用途执行真实查询核心；通用入口在目录和正文 I/O 前拒绝同一请求及其原授权恢复。"""
    world = _World()
    request = _request()
    request = replace(request, knowledge_scope=replace(request.knowledge_scope, use_context="synthetic_research"))
    service = KnowledgeQueryServiceV1(
        use_policy=KnowledgeUsePolicyV1("synthetic_research", frozenset({"synthetic_research"})),
        catalog=world, index=world, verification=world, tokenizer=world, content=world, numeric=world,
        boottime_ns=lambda: 1_000_000_000, utc_now=lambda: _NOW,
    )

    async def run() -> None:
        envelope = await service.query(request)
        basis = envelope.finalization_basis
        assert basis is not None and basis.query_plan.knowledge_scope == request.knowledge_scope
        reauthorization = FinalizationReauthorizationRequestV1(
            request.knowledge_scope, request.current_user_access_snapshot, request.caller_deadline, basis,
        )
        assert (await service.reauthorize(reauthorization)).status is KnowledgeReauthorizationStatus.ALLOWED
        world.calls.clear()
        product = world.service()
        blocked = await product.query(request)
        assert blocked.result.reason is KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED
        assert (await product.reauthorize(reauthorization)).status is KnowledgeReauthorizationStatus.TEMPORARILY_DENIED
        assert world.calls == []

    asyncio.run(run())


def test_catalog_record_decoding_keeps_canonical_identity_and_independent_copies() -> None:
    """规范字节只在边界接收时核验；调用方修改解码副本不能污染后续授权记录。"""
    raw = canonical_json_bytes_v1({"nested": [{"value": "原记录"}]})
    record = QueryCatalogRecordV1("material", _ref(1), raw)
    first = record.to_object()
    nested = first["nested"]
    assert isinstance(nested, list) and isinstance(nested[0], dict)
    nested[0]["value"] = "外部修改"
    assert record.to_object() == {"nested": [{"value": "原记录"}]}
    assert record.canonical_bytes == raw
    for invalid in (b' {"x":1}', b'{"x":1,"x":2}', b'{"x":1.0}'):
        with pytest.raises(KnowledgeQueryFailure):
            QueryCatalogRecordV1("material", _ref(1), invalid)


def test_entry_gate_precedes_any_catalog_or_body_read() -> None:
    """验证 gate 拒绝发生在任何目录或正文读取之前。"""
    world = _World()
    world.fail_gate = True
    result = asyncio.run(world.service().query(_request()))
    assert result.result.query_plan_digest is None and result.finalization_basis is None and world.calls == ["gate"]


@pytest.mark.parametrize(
    "query",
    (
        "文档中对明年预算的说明是什么？",
        "概括未来规划章节",
        "截至2024年的报告列出了哪些历史数据？",
        "文档如何描述当时的项目决策？",
        "What does the document say about next year?",
        "Summarize the report as of 2024.",
    ),
)
def test_query_time_words_retrieve_current_authorized_documents(query: str) -> None:
    """问题时态属于检索文本；始终绑定当前采用版本，证据不被解释为历史版本或未来事实。"""
    world = _World()
    envelope = asyncio.run(world.service().query(_request(query)))
    assert envelope.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert envelope.result.evidence_bundle is not None
    assert envelope.result.evidence_bundle.evidence[0].content == _BODY
    assert envelope.finalization_basis is not None
    plan = envelope.finalization_basis.query_plan
    assert plan.query_text == query and plan.knowledge_version_ref == world.preflight_value.knowledge_version_ref
    assert plan.effective_time == world.preflight_value.observed_at
    assert "hybrid" in world.calls and "body" in world.calls


@pytest.mark.parametrize("boundary", ["unchanged", "other_space", "expired_snapshot", "deadline"])
def test_missing_active_version_preserves_exit_authorization_and_original_scope(
    monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    """可信缺失经过原请求空间、出口快照与截止核验，任何覆盖失败都不保留稳定缺失身份。"""
    world = _World()
    service = world.service()
    request = replace(_request(), expected_space_ref=_ref(99) if boundary == "other_space" else _ref(1))
    now = _NOW
    if boundary == "expired_snapshot":
        request = replace(request, current_user_access_snapshot=replace(
            request.current_user_access_snapshot, expires_at=_NOW + timedelta(seconds=1)))
    monkeypatch.setattr(service._core, "_utc", lambda: now)

    async def missing(_: object) -> NoReturn:
        """模拟目录的明确缺失，时间变化发生在入站授权之后。"""
        nonlocal now
        now += timedelta(seconds=30 if boundary == "deadline" else 1 if boundary == "expired_snapshot" else 0)
        raise KnowledgeQueryFailure(KnowledgeResultReason.ACTIVE_VERSION_MISSING,
            missing_active_version=KnowledgeMissingActiveVersionV1(_ref(1), 7))

    monkeypatch.setattr(world, "preflight", missing)
    result = asyncio.run(service.query(request)).result
    expected = {"unchanged": KnowledgeResultReason.ACTIVE_VERSION_MISSING,
                "other_space": KnowledgeResultReason.INTEGRITY_FAILED,
                "expired_snapshot": KnowledgeResultReason.SNAPSHOT_UNAVAILABLE,
                "deadline": KnowledgeResultReason.DEADLINE_EXHAUSTED}[boundary]
    assert result.reason is expected
    assert (result.missing_active_version is not None) == (boundary == "unchanged")
    assert result.evidence_bundle is None and "body" not in world.calls


def test_query_time_words_do_not_bypass_current_material_authorization() -> None:
    """允许检索资料中的未来主题不授予资料访问权，拒读仍发生在正文访问之前。"""
    world = _World(denied=(0,))
    envelope = asyncio.run(world.service().query(_request("文档中对明年预算的说明是什么？")))
    assert envelope.result.reason is not KnowledgeResultReason.FRESHNESS_POLICY_BLOCKED
    assert envelope.result.evidence_bundle is None
    assert "body" not in world.calls


@pytest.mark.parametrize("business_at", ["2024-01-01T00:00:00Z", "2028-01-01T00:00:00Z"])
@pytest.mark.parametrize("query", ["文档 DOC-123456", "报告中的业务说明"])
@pytest.mark.parametrize("rights_expires_at", ["2027-01-01T00:00:00.000000Z", None])
def test_business_date_preserves_authorized_body_and_finalization_history(
    business_at: str, query: str, rights_expires_at: str | None,
) -> None:
    """业务日期早晚均是证据事实；检索、提交和历史授权使用当前真实访问权。"""
    world = _World(business_at=business_at, rights_expires_at=rights_expires_at)
    request = _request(query)
    service = world.service()
    envelope = asyncio.run(service.query(request))
    bundle, basis = envelope.result.evidence_bundle, envelope.finalization_basis
    assert bundle is not None and basis is not None
    assert bundle.evidence[0].content == _BODY
    assert bundle.evidence[0].business_time.business_effective_at == datetime.fromisoformat(business_at)
    assert bundle.evidence[0].business_time.valid_through == (
        None if rights_expires_at is None else datetime.fromisoformat(rights_expires_at)
    )
    assert "body" in world.calls
    fresh = asyncio.run(service.reauthorize(FinalizationReauthorizationRequestV1(
        request.knowledge_scope, request.current_user_access_snapshot, request.caller_deadline, basis,
    )))
    assert fresh.status is KnowledgeReauthorizationStatus.ALLOWED
    targets = tuple(KnowledgeHistoricalEvidenceBindingV1(
        KnowledgeHistoricalMaterialBindingV1(
            item.material.source_ref, item.material.source_version_ref, item.material.material_ref,
            item.material.acl_policy,
        ), index, f"CIT-{index:02}", item.evidence_unit_ref, item.unit_identity_digest,
    ) for index, item in enumerate(fresh.evidence_bindings, 1))
    history = HistoryReauthorizationRequestV1(
        request.knowledge_scope, request.current_user_access_snapshot, request.caller_deadline,
        basis.query_plan.space_ref, basis.query_plan.knowledge_version_ref, basis.query_plan.access_revision, targets,
    )
    world.calls.clear()
    assert asyncio.run(service.reauthorize(history)).status is KnowledgeReauthorizationStatus.ALLOWED
    assert "body" not in world.calls


@pytest.mark.parametrize("denied", (True, False))
def test_acl_decision_uses_verified_snapshot_when_original_mapping_changes(denied: bool) -> None:
    """完整校验后原对象清空 deny 不能放行，原本允许的有效策略仍可正常调用。"""
    original = _request()
    world = _World(denied=(0,) if denied else ())
    row = next(record for record in world.catalog if record.record_kind == "acl_policy")
    policy = query_canonical_policy_v1(row.to_object(), space_ref=_ref(1))

    @dataclass(frozen=True)
    class Basis:
        """提供该调用固定的空间、范围与数据库观察时刻。"""

        space_ref: str
        knowledge_scope: KnowledgeScopeV1
        effective_time: datetime
        access_revision: int

    class ChangingPolicy(Mapping[str, object]):
        """完整读取一次后原 Mapping 的 deny 被替换，模拟校验与使用之间的变化。"""

        def __init__(self) -> None:
            self.reads = 0

        def __iter__(self) -> Iterator[str]:
            return iter(policy)

        def __len__(self) -> int:
            return len(policy)

        def __getitem__(self, key: str) -> object:
            self.reads += 1
            if self.reads > len(policy) and key == "deny":
                return {"user_account_refs": [], "department_refs": [], "position_refs": []}
            return policy[key]

    assert query_policy_allows_v1(
        ChangingPolicy(),
        plan=Basis(_ref(1), original.knowledge_scope, _NOW, 1),
        snapshot=original.current_user_access_snapshot,
    ) is (not denied)


def test_acl_requires_workbench_and_enforces_deny_first() -> None:
    """非本地身份不能构造访问快照。拒绝规则只覆盖对应的本地成员。"""
    original = _request()
    workbench = original.current_user_access_snapshot
    with pytest.raises(KnowledgeContractError, match="identity_source_invalid"):
        replace(workbench, **json.loads('{"identity_source":"business"}'))
    other = replace(workbench, user_account_ref="other-user")
    row = next(record for record in _World().catalog if record.record_kind == "acl_policy")
    policy = query_canonical_policy_v1(row.to_object(), space_ref=_ref(1))
    basis = SimpleNamespace(
        space_ref=_ref(1),
        knowledge_scope=original.knowledge_scope,
        effective_time=_NOW,
        access_revision=1,
    )
    assert query_policy_allows_v1(policy, plan=basis, snapshot=workbench)
    assert not query_policy_allows_v1(policy, plan=basis, snapshot=other)

    mixed = dict(policy)
    mixed["allow"] = {
        "user_account_refs": [
            {"identity_source": "workbench", "ref": "other-user"},
            {"identity_source": "workbench", "ref": "user-one"},
        ],
        "department_refs": [],
        "position_refs": [],
    }
    mixed["canonical_digest"] = (
        "sha256:"
        + sha256(
            canonical_json_bytes_v1({key: value for key, value in mixed.items() if key != "canonical_digest"})
        ).hexdigest()
    )
    assert query_policy_allows_v1(mixed, plan=basis, snapshot=workbench)
    assert query_policy_allows_v1(mixed, plan=basis, snapshot=other)

    mixed["deny"] = {
        "user_account_refs": [{"identity_source": "workbench", "ref": "user-one"}],
        "department_refs": [],
        "position_refs": [],
    }
    mixed["canonical_digest"] = (
        "sha256:"
        + sha256(
            canonical_json_bytes_v1({key: value for key, value in mixed.items() if key != "canonical_digest"})
        ).hexdigest()
    )
    assert not query_policy_allows_v1(mixed, plan=basis, snapshot=workbench)
    assert query_policy_allows_v1(mixed, plan=basis, snapshot=other)


@pytest.mark.parametrize(("admin_scope", "organization", "allowed"), (
    (None, "org-one", False),
    ("knowledge.organization.admin", "org-one", True),
    ("knowledge.organization.admin", "another-org", False),
    ("knowledge.platform.admin", "another-org", True),
))
def test_administrator_query_and_reauthorization_use_current_scope_not_member_acl(
    admin_scope: str | None, organization: str, allowed: bool,
) -> None:
    """管理员可读被拒及分享已到期资料；降权和资料失效后仍须停止读取。"""
    world = _World(denied=(0,))
    for index, row in enumerate(world.catalog):
        if row.record_kind == "acl_policy":
            flat = row.to_object()
            policy = query_canonical_policy_v1(flat, space_ref=_ref(1))
            policy.pop("canonical_digest")
            policy["expires_at"] = _NOW.isoformat(timespec="microseconds").replace("+00:00", "Z")
            flat["expires_at"] = policy["expires_at"]
            flat["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(policy)).hexdigest()
            world.catalog[index] = _row(row.record_kind, row.record_ref, flat)
    original = _request("报告中的业务说明")
    snapshot = replace(original.current_user_access_snapshot, organization_context_ref=organization,
                       effective_scope_refs=() if admin_scope is None else (admin_scope,))
    request = replace(original, current_user_access_snapshot=snapshot)
    service = world.service()
    envelope = asyncio.run(service.query(request))
    if not allowed:
        assert envelope.result.evidence_bundle is None and "body" not in world.calls
        return
    bundle, basis = envelope.result.evidence_bundle, envelope.finalization_basis
    assert bundle is not None and basis is not None
    assert bundle.evidence[0].content == _BODY
    assert bundle.evidence[0].business_time.valid_through is not None
    assert bundle.evidence[0].business_time.valid_through > _NOW
    fresh = asyncio.run(service.reauthorize(FinalizationReauthorizationRequestV1(
        request.knowledge_scope, snapshot, request.caller_deadline, basis)))
    assert fresh.status is KnowledgeReauthorizationStatus.ALLOWED
    downgraded = asyncio.run(service.reauthorize(FinalizationReauthorizationRequestV1(
        request.knowledge_scope, replace(snapshot, effective_scope_refs=()), request.caller_deadline, basis)))
    assert downgraded.status is not KnowledgeReauthorizationStatus.ALLOWED
    world.calls.clear()
    world.sources[0]["rights_expires_at"] = _NOW.isoformat().replace("+00:00", "Z")
    assert asyncio.run(service.query(request)).result.evidence_bundle is None
    assert "body" not in world.calls


def test_reauthorization_uses_complete_original_materials_and_distinct_unit_identity_without_body() -> None:
    """重授权保留完整材料并核身份与摘要；缺失原策略属于完整性故障，不读取正文。"""
    world = _World(count=2)
    original = _request("本期公开说明")
    envelope = asyncio.run(world.service().query(original))
    assert envelope.finalization_basis is not None
    request = FinalizationReauthorizationRequestV1(
        original.knowledge_scope,
        original.current_user_access_snapshot,
        original.caller_deadline,
        envelope.finalization_basis,
    )
    world.calls.clear()
    result = asyncio.run(world.service().reauthorize(request))
    assert result.status is KnowledgeReauthorizationStatus.ALLOWED
    assert tuple(item.material_ref for item in result.materials) == envelope.finalization_basis.checked_material_refs
    assert len(result.materials) == 2
    assert all(item.unit_identity_digest == "sha256:" + "a" * 64 for item in result.evidence_bindings)
    assert all(item.unit_identity_digest != item.content_digest for item in result.evidence_bindings)
    assert world.calls == ["open", "reauthorization-metadata", "close", "gate"]
    world.catalog = [record for record in world.catalog if record.record_kind != "acl_policy"]
    world.calls.clear()
    invalid = asyncio.run(world.service().reauthorize(request))
    assert invalid.status is KnowledgeReauthorizationStatus.INTEGRITY_ERROR
    assert invalid.materials == () and invalid.evidence_bindings == ()
    assert world.calls == ["open", "reauthorization-metadata", "close"]


def test_semantic_finalization_reauthorizes_all_readable_candidates_without_denied_ones() -> None:
    """检索到无权候选时，只重授权原本获准读取的全集，仍禁止读取无权正文。"""
    world = _World(count=2, denied=(1,))
    original = _request("当前资料")
    envelope = asyncio.run(world.service().query(original))
    assert envelope.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    basis = envelope.finalization_basis
    assert basis is not None
    assert basis.checked_material_refs == (_ref(102), _ref(112))
    assert basis.bound_material_refs == (_ref(102),)
    assert {item.material_ref for item in basis.content_bindings} == {_ref(102)}
    assert world.calls.count("body") == 1
    authorization = asyncio.run(
        world.service().reauthorize(
            FinalizationReauthorizationRequestV1(
                original.knowledge_scope,
                original.current_user_access_snapshot,
                original.caller_deadline,
                basis,
            )
        )
    )
    authorization.verify_for(
        FinalizationReauthorizationRequestV1(
            original.knowledge_scope,
            original.current_user_access_snapshot,
            original.caller_deadline,
            basis,
        )
    )
    assert authorization.status is KnowledgeReauthorizationStatus.ALLOWED
    assert tuple(item.material_ref for item in authorization.materials) == basis.bound_material_refs


def test_history_reauthorization_ignores_new_entry_gate_and_does_not_replace_acl_denial_with_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """历史复核不重跑新查询 gate；明确拒绝和撤权不因局部截止变成可重试失败。"""
    world = _World()
    original = _request()
    basis = asyncio.run(world.service().query(original)).finalization_basis
    assert basis is not None
    final_request = FinalizationReauthorizationRequestV1(
        original.knowledge_scope,
        original.current_user_access_snapshot,
        original.caller_deadline,
        basis,
    )
    authorized = asyncio.run(world.service().reauthorize(final_request))
    current = authorized.evidence_bindings[0]
    material = current.material
    request = HistoryReauthorizationRequestV1(
        original.knowledge_scope,
        original.current_user_access_snapshot,
        original.caller_deadline,
        _ref(1),
        _ref(2),
        1,
        (
            KnowledgeHistoricalEvidenceBindingV1(
                KnowledgeHistoricalMaterialBindingV1(
                    material.source_ref, material.source_version_ref, material.material_ref, material.acl_policy
                ),
                1,
                "CIT-01",
                current.evidence_unit_ref,
                current.unit_identity_digest,
            ),
        ),
    )
    world.fail_gate = True
    world.calls.clear()
    result = asyncio.run(world.service().reauthorize(request))
    assert result.status is KnowledgeReauthorizationStatus.ALLOWED
    assert world.calls == ["open", "reauthorization-metadata", "close"]
    world.calls.clear()
    assert asyncio.run(world.service().reauthorize_related_history((request, request))) == (result, result)
    assert world.calls == ["open", "reauthorization-metadata", "close"]
    historical_target = request.targets[0]
    assert isinstance(historical_target, KnowledgeHistoricalEvidenceBindingV1)
    wrong_unit = replace(historical_target, evidence_unit_digest="sha256:" + "ee" * 32)
    mismatch = replace(request, targets=(wrong_unit,))
    assert asyncio.run(world.service().reauthorize_related_history((request, mismatch))) == ()
    assert asyncio.run(world.service().reauthorize(mismatch)).status is KnowledgeReauthorizationStatus.INTEGRITY_ERROR
    denied = _World(denied=(0,))
    elapsed_ns = 0
    original_session = denied.session

    @asynccontextmanager
    async def session(*, deadline_boottime_ns: int) -> AsyncIterator[_World]:
        nonlocal elapsed_ns
        async with original_session(deadline_boottime_ns=deadline_boottime_ns) as opened:
            try:
                yield opened
            finally:
                elapsed_ns += 3_000_000_000

    monkeypatch.setattr(denied, "session", session)
    service = KnowledgeQueryServiceV1(
        catalog=denied, index=denied, verification=denied, tokenizer=denied, content=denied, numeric=denied,
        boottime_ns=lambda: 1_000_000_000 + elapsed_ns,
        utc_now=lambda: _NOW + timedelta(microseconds=elapsed_ns // 1000),
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )

    async def check_denied() -> None:
        denied_result = await service.reauthorize(request)
        assert denied_result.status is KnowledgeReauthorizationStatus.TEMPORARILY_DENIED
        assert denied_result.materials == () and denied_result.evidence_bindings == ()
        for state in (KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE,
                      KnowledgeReauthorizationStatus.INTEGRITY_ERROR):
            async def records(
                _: object, *, observed_state: KnowledgeReauthorizationStatus = state,
            ) -> AsyncIterator[QueryCatalogRecordV1]:
                denied.calls.append("reauthorization-metadata")
                yield _row("reauthorization_context", _ref(1), {
                    "space_ref": _ref(1), "knowledge_version_ref": _ref(2), "access_revision": 2,
                    "observed_at": "2026-09-07T00:00:00.000000Z", "status": observed_state.value,
                })
                if observed_state is KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE:
                    yield _row("permanent_revocation", _ref(201), {
                        "reason": "permanent_revocation", "revocation_operation_ref": _ref(200),
                        "deletion_obligation_ref": _ref(201), "effective_at": "2026-09-07T00:00:00.000000Z",
                        "trigger_kind": "material", "trigger_ref": material.material_ref,
                    })

            monkeypatch.setattr(denied, "reauthorization_records", records)
            outcome = await service.reauthorize(request)
            assert outcome.status is state and outcome.failure_reason is None
            if state is KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE:
                assert outcome.revocation is not None
                assert outcome.revocation.revocation_operation_ref == _ref(200)
                assert outcome.revocation.deletion_obligation_ref == _ref(201)
            assert outcome.materials == () and outcome.evidence_bindings == ()
        now = _NOW + timedelta(microseconds=elapsed_ns // 1000)
        request.caller_deadline.verify_at(now, 1_000_000_000 + elapsed_ns)
        request.user_access_snapshot.verify_at(now)
        assert denied.calls == ["open", "reauthorization-metadata", "close"] * 3

    asyncio.run(check_denied())


def test_exact_full_body_flow_does_not_call_or_fabricate_hybrid_channels() -> None:
    """验证精确路径使用真实目录和完整正文，不调用或伪造混合通道。"""
    world = _World()
    result = asyncio.run(world.service().query(_request()))
    assert result.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert "hybrid" not in world.calls and world.calls.index("recheck") < world.calls.index("body")
    assert result.result.evidence_bundle is not None
    assert result.finalization_basis is not None
    evidence = result.result.evidence_bundle.evidence[0]
    assert evidence.ranking is not None
    assert evidence.content == _BODY and evidence.ranking.exact_rank == 1 and evidence.ranking.dense_rank is None
    assert (evidence.source_label, evidence.version_label) == ("公开来源1", "2026版")
    with pytest.raises(KnowledgeQueryFailure):
        world.body_contexts[0].require_content(
            result.finalization_basis.query_plan, result.finalization_basis.content_bindings[0], now_boottime_ns=1
        )


def _same_document_world(
    *,
    denied: tuple[int, ...] = (),
    duplicate_alias: bool = False,
    count: int = 2,
) -> _World:
    """编号与问到的容量分属同一 PDF 的两个材料，且第二材料有独立 ACL。"""
    world = _World(count=count, denied=denied)
    if duplicate_alias:
        alias = world.alias_rows[1].to_object()
        alias["source_version_ref"] = _ref(101)
        world.alias_rows[1] = _row("identifier_alias", _ref(501), alias)
    else:
        world.alias_rows = world.alias_rows[:1]
    capacity = "本期设计年处理能力为四千万吨。"
    digest = sha256(capacity.encode()).hexdigest()
    for index, row in enumerate(world.catalog):
        if row.record_kind == "material" and row.record_ref == _ref(112):
            material = row.to_object()
            material["source_version_ref"] = _ref(101)
            material["canonical_document_ref"] = _ref(103)
            original_metadata = material["metadata"]
            assert isinstance(original_metadata, Mapping)
            metadata = dict(original_metadata)
            original_parent = metadata["parent_locator"]
            assert isinstance(original_parent, Mapping)
            parent = dict(original_parent)
            parent["node_path"] = ["document", "text-2"]
            parent["byte_range"] = {"start_byte": 0, "end_byte_exclusive": len(capacity.encode())}
            metadata["parent_locator"] = parent
            material["metadata"] = metadata
            world.catalog[index] = _row("material", row.record_ref, material)
            break
    sibling = world.units[1].to_object()
    sibling.update(
        {
            "source_ref": _ref(100),
            "content_digest_hex": digest,
            "retrieval_input_digest_hex": digest,
            "content_object_ref": "sha256:" + digest,
            "content_byte_range": {"start_byte": 0, "end_byte_exclusive": len(capacity.encode())},
        }
    )
    world.units[1] = _row("evidence_unit", _ref(115), sibling)
    world.bodies[_ref(115)] = capacity
    return world


def test_exact_reads_same_document_capacity_with_own_material_authorization_and_citation() -> None:
    """唯一编号来源选定后，编号与容量各保留原材料引用和独立正文许可。"""
    world = _same_document_world()
    envelope = asyncio.run(world.service().query(_request("文档 DOC-123456的设计年处理能力是多少")))
    assert envelope.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert envelope.result.evidence_bundle is not None and envelope.finalization_basis is not None
    evidence = envelope.result.evidence_bundle.evidence
    assert [(item.material_ref, item.content, item.citation_id) for item in evidence] == [
        (_ref(102), _BODY, "CIT-01"),
        (_ref(112), "本期设计年处理能力为四千万吨。", "CIT-02"),
    ]
    assert {(item.source_ref, item.source_version_ref) for item in evidence} == {(_ref(100), _ref(101))}
    assert envelope.finalization_basis.checked_material_refs == (_ref(102), _ref(112))
    assert {item.material_ref for item in envelope.finalization_basis.content_bindings} == {_ref(102), _ref(112)}
    assert world.calls.index("document-members") < world.calls.index("body")
    assert world.calls.count("body") == 2 and "hybrid" not in world.calls


def test_exact_same_document_observation_covers_both_authorized_materials() -> None:
    """精确编号扩展同文档材料后，唯一真实授权事件覆盖最终读取与评测投影。"""
    from itertools import count

    from knowledge_base.application.query.core import QueryExecutionCoreV1
    from knowledge_base.application.query.observation import QueryObservationCollectorV1
    from knowledge_base.domain.query.observation import QueryObservationStageV1
    from knowledge_base.evaluation.axis_result import EvaluationStageMeasurementV1
    from knowledge_base.evaluation.evidence import EvaluationEvidenceMapperV1
    from knowledge_base.evaluation.query_observation import project_query_axis_result_v1

    world = _same_document_world()
    request = _request("文档 DOC-123456的设计年处理能力是多少")
    clock = count(1_000_000_000)
    core = QueryExecutionCoreV1(
        catalog=world,
        index=world,
        verification=world,
        tokenizer=world,
        content=world,
        numeric=world,
        boottime_ns=lambda: next(clock),
        utc_now=lambda: _NOW,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    collector = QueryObservationCollectorV1()
    observation = collector.finish(asyncio.run(core.query(request, observation=collector)))
    basis = observation.envelope.finalization_basis
    assert basis is not None and basis.checked_material_refs == (_ref(102), _ref(112))
    material_events = tuple(
        event for event in observation.events if event.stage is QueryObservationStageV1.MATERIALS_AUTHORIZED
    )
    assert len(material_events) == 1
    assert material_events[0].material_refs == basis.checked_material_refs
    assert material_events[0].allowed_material_refs == basis.checked_material_refs
    event_times = [event.observed_boottime_ns for event in observation.events]
    assert event_times == sorted(set(event_times))
    result = project_query_axis_result_v1(
        _ref(900),
        "retrieval_authorization_sufficiency",
        request,
        observation,
        EvaluationEvidenceMapperV1(space_ref=_ref(1), atoms=()),
        EvaluationStageMeasurementV1("query", 999_999_999, 1_001_000_000),
    )
    assert result.safety_failure_codes == ()


def test_exact_same_document_denied_sibling_never_reads_its_body() -> None:
    """同一文件的容量材料被拒时，不能凭编号段落宣称已取得充分证据。"""
    world = _same_document_world(denied=(1,))
    envelope = asyncio.run(world.service().query(_request()))
    assert envelope.result.reason is KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE
    assert envelope.result.evidence_bundle is None and envelope.finalization_basis is None
    assert "body" not in world.calls


def test_exact_same_document_denied_material_without_evidence_blocks_all_body_reads() -> None:
    """同文档无证据材料也必须独立核 ACL，拒读时不提前读取其他正文。"""
    world = _same_document_world(denied=(2,), count=3)
    for index, row in enumerate(world.catalog):
        if (row.record_kind, row.record_ref) == ("material", _ref(122)):
            material = row.to_object()
            material["source_version_ref"] = _ref(101)
            material["canonical_document_ref"] = _ref(103)
            world.catalog[index] = _row("material", row.record_ref, material)
            break
    world.units = [row for row in world.units if row.record_ref != _ref(125)]
    envelope = asyncio.run(world.service().query(_request()))
    assert envelope.result.reason is KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE
    assert envelope.result.evidence_bundle is None and "body" not in world.calls


def test_exact_duplicate_alias_materials_in_one_document_select_one_source() -> None:
    """同一 PDF 两个材料重复编号只形成一个文档选项，容量段落仍独立授权。"""
    world = _same_document_world(duplicate_alias=True)
    envelope = asyncio.run(world.service().query(_request("文档 DOC-123456的设计年处理能力是多少")))
    assert envelope.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert envelope.result.evidence_bundle is not None and envelope.finalization_basis is not None
    assert tuple(item.material_ref for item in envelope.result.evidence_bundle.evidence) == (_ref(102), _ref(112))
    assert envelope.finalization_basis.checked_material_refs == (_ref(102), _ref(112))
    assert "body" in world.calls and "hybrid" not in world.calls


def test_exact_duplicate_alias_does_not_reduce_three_distinct_source_options() -> None:
    """一个 PDF 的重复编号只折叠该文档，另外两个实际来源仍各保留独立选项。"""
    from knowledge_base.application.query.core import QueryExecutionCoreV1
    from knowledge_base.application.query.observation import QueryObservationCollectorV1
    from knowledge_base.domain.query.observation import QueryObservationStageV1

    world = _same_document_world(duplicate_alias=True, count=4)
    question = "文档 DOC-123456的设计年处理能力是多少"
    core = QueryExecutionCoreV1(
        catalog=world,
        index=world,
        verification=world,
        tokenizer=world,
        content=world,
        numeric=world,
        boottime_ns=lambda: 1_000_000_000,
        utc_now=lambda: _NOW,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    collector = QueryObservationCollectorV1()
    ambiguous = asyncio.run(core.query(_request(question), observation=collector))
    observed = collector.finish(ambiguous)
    assert ambiguous.result.reason is KnowledgeResultReason.AUTHORIZED_IDENTIFIER_AMBIGUOUS
    material_events = tuple(
        event for event in observed.events if event.stage is QueryObservationStageV1.MATERIALS_AUTHORIZED
    )
    assert len(material_events) == 1
    assert material_events[0].material_refs == (_ref(102), _ref(112), _ref(122), _ref(132))
    assert not any(event.stage is QueryObservationStageV1.CONTENT_READ for event in observed.events)
    options = ambiguous.result.authorized_disambiguation_options
    assert len(options) == 3 and len({item.resubmission_text for item in options}) == 3
    assert ambiguous.finalization_basis is not None
    assert ambiguous.finalization_basis.checked_material_refs == (_ref(102), _ref(112), _ref(122), _ref(132))
    assert tuple(item.material_ref for item in ambiguous.finalization_basis.disambiguation_bindings) == (
        _ref(102),
        _ref(122),
        _ref(132),
    )
    selected = asyncio.run(world.service().query(_request(options[0].resubmission_text)))
    assert selected.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert selected.result.evidence_bundle is not None
    assert tuple(item.material_ref for item in selected.result.evidence_bundle.evidence) == (_ref(102), _ref(112))


def test_exact_same_document_missing_sibling_acl_fails_before_any_body() -> None:
    """同文档新增材料的关系缺件时，已授权的编号材料也不能提前读正文。"""
    world = _same_document_world()
    world.catalog = [
        row for row in world.catalog if (row.record_kind, row.record_ref) != ("material_acl_binding", _ref(112))
    ]
    envelope = asyncio.run(world.service().query(_request()))
    assert envelope.result.reason is KnowledgeResultReason.INTEGRITY_FAILED
    assert "body" not in world.calls


def test_exact_same_document_evidence_over_twenty_fails_before_body() -> None:
    """第 21 条元数据只证明完整集合超限，不能静默截断后作答。"""
    world = _World()
    unit = world.units[0].to_object()
    world.units.extend(
        _row("evidence_unit", _ref(index), unit | {"evidence_unit_ref": _ref(index)}) for index in range(600, 620)
    )
    envelope = asyncio.run(world.service().query(_request()))
    assert envelope.result.reason is KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED
    assert "body" not in world.calls and "hybrid" not in world.calls


def test_exact_document_packs_all_sixteen_authorized_fragments() -> None:
    """一页 PDF 被解析成 16 段时，精确路由仍完整装包而不遗漏容量原文。"""
    world = _World()
    unit = world.units[0].to_object()
    for index in range(600, 615):
        body = "计划装机容量：14 MW。" if index == 614 else _BODY
        digest = sha256(body.encode()).hexdigest()
        world.units.append(
            _row(
                "evidence_unit",
                _ref(index),
                unit
                | {
                    "evidence_unit_ref": _ref(index),
                    "content_digest_hex": digest,
                    "retrieval_input_digest_hex": digest,
                    "content_object_ref": "sha256:" + digest,
                    "content_byte_range": {"start_byte": 0, "end_byte_exclusive": len(body.encode())},
                },
            )
        )
        world.bodies[_ref(index)] = body
    envelope = asyncio.run(world.service().query(_request()))
    assert envelope.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert envelope.result.evidence_bundle is not None and envelope.result.generation_input is not None
    assert len(envelope.result.evidence_bundle.evidence) == 16
    assert envelope.result.evidence_bundle.evidence[-1].content == "计划装机容量：14 MW。"
    assert world.calls.count("body") == 16 and "hybrid" not in world.calls


def test_hybrid_keeps_twelve_evidence_limit_with_sixteen_candidates() -> None:
    """精确文档完整装包不改变普通混合检索的证据数量和模型开销。"""
    world = _World()
    unit = world.units[0].to_object()
    for index in range(600, 615):
        world.units.append(_row("evidence_unit", _ref(index), unit | {"evidence_unit_ref": _ref(index)}))
        world.bodies[_ref(index)] = _BODY
    envelope = asyncio.run(world.service().query(_request("这份资料说明了什么？")))
    assert envelope.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert envelope.result.evidence_bundle is not None
    assert len(envelope.result.evidence_bundle.evidence) == 12
    assert "hybrid" in world.calls


def test_exact_same_document_materials_over_twenty_fails_before_body() -> None:
    """无证据材料也计入完整文档清单，超过 20 条时不能截断 ACL 核验。"""
    world = _World()
    original = next(row.to_object() for row in world.catalog if row.record_kind == "material")
    world.catalog.extend(
        _row("material", _ref(index), original | {"material_ref": _ref(index)}) for index in range(700, 720)
    )
    envelope = asyncio.run(world.service().query(_request()))
    assert envelope.result.reason is KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED
    assert "body" not in world.calls


@pytest.mark.parametrize("damaged", (None, "dense", "lexical", "exact"))
def test_table_index_input_is_verified_without_replacing_source_evidence(
    monkeypatch: pytest.MonkeyPatch,
    damaged: str | None,
) -> None:
    """两路索引绑定主行投影，回答和最终授权绑定完整原文；精确路由仍直接读原目录。"""
    body = table_row_bytes_v1(
        {
            "schema": TABLE_ROW_SCHEMA_V1,
            "source_digest": "sha256:" + "a" * 64,
            "sheet": "Accounts",
            "sheet_ordinal": 1,
            "row_start": 2,
            "row_end": 2,
            "column_start": 1,
            "column_end": 1,
            "headers": [["A1", "opening", None, "builtin:0", False, 1, 1]],
            "cells": [["A2", "0.0100", "0.0100", "builtin:0", False, 1, 1]],
        }
    ).decode()
    monkeypatch.setattr(query_fixture, "_BODY", body)
    input_digest = "sha256:" + sha256(b"Accounts\n0.0100").hexdigest()

    class TableIndex(_World):
        async def retrieve(self, plan: KnowledgeQueryPlan, **kwargs: object) -> QueryChannelsV1:
            channels = await super().retrieve(plan, **kwargs)
            hits = tuple(
                replace(
                    hit,
                    dense_input_digest="sha256:" + "f" * 64 if damaged == "dense" else input_digest,
                    lexical_input_digest="sha256:" + "f" * 64 if damaged == "lexical" else input_digest,
                )
                for hit in channels.dense
            )
            return QueryChannelsV1(hits, hits, False, False)

    world = TableIndex()
    world.catalog = [
        _row(row.record_kind, row.record_ref, row.to_object() | {"material_kind": "table"})
        if row.record_kind == "material" else row for row in world.catalog
    ]
    world.units = [
        _row(
            row.record_kind,
            row.record_ref,
            row.to_object()
            | {
                "unit_kind": "table",
                "retrieval_input_digest_hex": input_digest.removeprefix("sha256:"),
            },
        )
        for row in world.units
    ]
    request = _request() if damaged == "exact" else _request("本期公开说明")
    envelope = asyncio.run(world.service().query(request))
    if damaged in {"dense", "lexical"}:
        assert envelope.result.reason is KnowledgeResultReason.INTEGRITY_FAILED
        assert envelope.result.evidence_bundle is None and "body" not in world.calls
    else:
        assert envelope.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
        assert envelope.result.evidence_bundle is not None and envelope.finalization_basis is not None
        evidence = envelope.result.evidence_bundle.evidence[0]
        raw_digest = "sha256:" + sha256(body.encode()).hexdigest()
        assert evidence.material_kind == "table"
        assert evidence.content == body and evidence.content_digest == raw_digest != input_digest
        assert envelope.finalization_basis.content_bindings[0].content_digest == raw_digest


def test_active_version_survives_new_catalog_revision_but_rejects_changed_seal() -> None:
    """新增资料及目录头变化不替换已启用成员；封存内容被改动仍不能读取正文。"""
    world = _World()
    world.preflight_value = replace(world.preflight_value, access_revision=2)
    world.sources[0]["current_source_version_ref"] = _ref(900)
    result = asyncio.run(world.service().query(_request()))
    assert result.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    world.calls.clear()
    original = world.preflight_value.records[0]
    changed = original.to_object()
    changed["snapshot_digest_hex"] = "0" * 64
    world.preflight_value = replace(
        world.preflight_value,
        records=(_row(original.record_kind, original.record_ref, changed),),
    )
    rejected = asyncio.run(world.service().query(_request()))
    assert rejected.result.reason is KnowledgeResultReason.SNAPSHOT_UNAVAILABLE
    assert "body" not in world.calls


@pytest.mark.parametrize("unavailable", ("recycled", "expired"))
def test_one_unavailable_source_keeps_other_adopted_sources_usable(unavailable: str) -> None:
    """回收或到期只拒绝相关资料；恢复后原版本中的资料按实时条件重新可读。"""
    world = _World(count=2)
    if unavailable == "expired":
        world.sources[0]["rights_expires_at"] = _NOW.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    snapshot = build_freshness_projection_v1(
        space_ref=_ref(1),
        knowledge_version_ref=_ref(2),
        access_revision=1,
        evaluated_at=(_NOW - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        sources=world.sources,
        lineages=[],
        snapshot_ref=_ref(4),
    )
    snapshot["knowledge_version_ref"] = _ref(2)
    world.preflight_value = replace(
        world.preflight_value,
        access_revision=2,
        records=(_row("freshness_snapshot", _ref(4), snapshot),),
    )
    world.sources[0]["access_state"] = "recycled" if unavailable == "recycled" else "revoked"
    result = asyncio.run(world.service().query(_request("本期资料说明")))
    assert result.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert result.result.evidence_bundle is not None
    assert {item.source_ref for item in result.result.evidence_bundle.evidence} == {_ref(110)}
    assert world.calls.count("body") == 1
    if unavailable == "recycled":
        world.sources[0]["access_state"] = "readable"
        restored = asyncio.run(world.service().query(_request("本期资料说明")))
        assert restored.result.evidence_bundle is not None
        assert {item.source_ref for item in restored.result.evidence_bundle.evidence} == {_ref(100), _ref(110)}


@pytest.mark.parametrize(("rights", "boundary", "elapsed_us"), (
    (True, "body", 1_000_000),
    (True, "return", 999_999), (True, "return", 1_000_000),
    (False, "return", 999_999), (False, "return", 1_000_000),
))
def test_content_read_rechecks_material_expiry_before_user_session_expires(
    monkeypatch: pytest.MonkeyPatch, rights: bool, boundary: str, elapsed_us: int,
) -> None:
    """正文读取及事务退出后的结果返回均守材料期限；前一微秒仍按原精确或混合路由正常返回。"""
    expiry = (_NOW + timedelta(seconds=1)).isoformat(timespec="microseconds").replace("+00:00", "Z")
    world = _World(rights_expires_at=expiry if rights else None)
    if not rights:
        for index, row in enumerate(world.catalog):
            if row.record_kind == "acl_policy":
                flat = row.to_object()
                policy = query_canonical_policy_v1(flat, space_ref=_ref(1))
                policy.pop("canonical_digest")
                policy["expires_at"] = flat["expires_at"] = expiry
                flat["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(policy)).hexdigest()
                world.catalog[index] = _row(row.record_kind, row.record_ref, flat)
    elapsed = 0
    original_session = world.session

    @asynccontextmanager
    async def session(*, deadline_boottime_ns: int) -> AsyncIterator[_World]:
        nonlocal elapsed
        async with original_session(deadline_boottime_ns=deadline_boottime_ns) as opened:
            yield opened
        if boundary == "return":
            elapsed = elapsed_us

    async def recheck(_: object) -> None:
        nonlocal elapsed
        world.calls.append("recheck")
        if boundary == "body":
            elapsed = elapsed_us

    monkeypatch.setattr(world, "session", session)
    monkeypatch.setattr(world, "require_unchanged", recheck)
    service = KnowledgeQueryServiceV1(
        catalog=world, index=world, verification=world, tokenizer=world, content=world, numeric=world,
        boottime_ns=lambda: 1_000_000_000 + elapsed * 1000,
        utc_now=lambda: _NOW + timedelta(microseconds=elapsed),
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    from agent_contracts.observability.knowledge_read import collect_knowledge_read_metrics
    with collect_knowledge_read_metrics() as metrics:
        result = asyncio.run(service.query(_request("文档 DOC-123456" if rights else "报告中的业务说明")))
    assert world.calls.count("body") == (0 if boundary == "body" else 1)
    # 计量包含内容端口内的授权失败；被拒读取不进入实际正文。
    assert metrics.snapshot()["body_read_count"] == world.calls.count("body") + (boundary == "body")
    assert all(not context._active for context in world.body_contexts)
    if elapsed_us < 1_000_000:
        assert result.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
        assert result.result.evidence_bundle is not None and result.finalization_basis is not None
    else:
        assert result.result.reason is KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE
        assert result.result.evidence_bundle is None and result.finalization_basis is None


def test_exact_miss_and_acl_prefilter_mismatch_never_fall_back_to_hybrid_or_body() -> None:
    """验证精确未命中及 ACL 预筛不一致均不回退检索或读取正文。"""
    world = _World()
    world.alias_rows.clear()
    result = asyncio.run(world.service().query(_request()))
    assert result.result.reason is KnowledgeResultReason.EXACT_IDENTIFIER_NOT_FOUND
    denied = _World(denied=(0,))
    mismatch = asyncio.run(denied.service().query(_request()))
    assert mismatch.result.reason is KnowledgeResultReason.INTEGRITY_FAILED
    assert all("body" not in item.calls and "hybrid" not in item.calls for item in (world, denied))


def test_qualified_disambiguation_requeries_all_acl_then_selects_public_labels() -> None:
    """验证消歧先独立复核全部资格，再形成公开选项标签。"""
    world = _World(count=2)
    question = "文档 DOC-123456的设计年处理能力是多少"
    first = asyncio.run(world.service().query(_request(question)))
    assert first.result.reason is KnowledgeResultReason.AUTHORIZED_IDENTIFIER_AMBIGUOUS
    options = first.result.authorized_disambiguation_options
    assert len({option.resubmission_text for option in options}) == 2 and "body" not in world.calls
    assert all(option.resubmission_text.startswith(question + " 来源=") for option in options)
    second = asyncio.run(world.service().query(_request(options[1].resubmission_text)))
    assert second.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert second.result.evidence_bundle is not None
    assert second.finalization_basis is not None
    assert second.result.evidence_bundle.evidence[0].material_ref == _ref(112)
    assert second.finalization_basis.checked_material_refs == (_ref(102), _ref(112))
    assert second.result.generation_input is not None
    assert question in second.result.generation_input.query_text


def test_project_code_conflict_lists_sources_before_chosen_source_evidence() -> None:
    """同号项目先列有权来源，选定后只读取所选来源的证据并保留原容量问题。"""
    world = _World(count=2)
    world.alias_rows = [
        _row(
            "identifier_alias",
            row.record_ref,
            row.to_object() | {"identifier_type": "project_code", "normalized_value": "XQ-2047-A"},
        )
        for row in world.alias_rows
    ]
    question = "编号 XQ-2047-A 的计划装机容量是多少？"
    first = asyncio.run(world.service().query(_request(question)))
    assert first.result.reason is KnowledgeResultReason.AUTHORIZED_IDENTIFIER_AMBIGUOUS
    assert "body" not in world.calls
    options = first.result.authorized_disambiguation_options
    assert len(options) == 2
    assert all(option.resubmission_text.startswith(question + " 来源=") for option in options)
    selected = asyncio.run(world.service().query(_request(options[1].resubmission_text)))
    assert selected.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert selected.result.evidence_bundle is not None
    assert tuple(item.source_ref for item in selected.result.evidence_bundle.evidence) == (_ref(110),)
    assert selected.result.generation_input is not None
    assert question in selected.result.generation_input.query_text


def test_conflict_returns_both_authorized_sources_with_readable_evidence() -> None:
    """验证冲突只由相关授权版本形成，且双方原文及可定位身份仍可供上层判断。"""
    conflict = _World(count=2, conflict=True)
    denied = _World(count=2, conflict=True, denied=(1,))
    first = asyncio.run(conflict.service().query(_request("当前资料")))
    second = asyncio.run(denied.service().query(_request("当前资料")))
    assert first.result.reason is KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED
    assert first.result.status.value == "conflicting_evidence"
    assert first.result.evidence_bundle is not None and first.finalization_basis is not None
    assert {item.source_ref for item in first.result.evidence_bundle.evidence} == {_ref(100), _ref(110)}
    assert all(item.locator is not None and item.evidence_unit_ref for item in first.result.evidence_bundle.evidence)
    assert len(first.finalization_basis.content_bindings) == 2 and "body" in conflict.calls
    assert first.result.conflict_evidence_complete
    assert len(first.result.source_conflict_groups) == 1
    candidates = first.result.source_conflict_groups[0].candidates
    assert {item.source_ref for item in candidates} == {_ref(100), _ref(110)}
    assert {item.source_version_ref for item in candidates} == {_ref(101), _ref(111)}
    assert all(item.locator.to_object() for item in candidates)
    assert second.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert second.finalization_basis is not None
    assert len(second.finalization_basis.content_bindings) == 1
    assert second.result.source_conflict_groups == () and not second.result.conflict_evidence_complete


def test_conflict_pack_gap_keeps_all_authorized_source_locators_and_basis() -> None:
    """冲突组超出单次装包上限时返回双方已授权定位与显式覆盖缺口，不丢失可继续读取的候选身份。"""
    world = _World(count=13, conflict=True)
    result = asyncio.run(world.service().query(_request("当前资料")))

    assert result.result.reason is KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED
    assert result.result.evidence_bundle is None and result.result.generation_input is None
    assert result.finalization_basis is not None
    assert not result.result.conflict_evidence_complete
    assert len(result.result.source_conflict_groups) == 1
    candidates = result.result.source_conflict_groups[0].candidates
    assert len(candidates) == 13
    assert {item.source_ref for item in candidates} == {_ref(index * 10 + 100) for index in range(13)}
    assert {(item.material_ref, item.evidence_unit_ref) for item in candidates} == {
        (item.material_ref, item.evidence_unit_ref) for item in result.finalization_basis.content_bindings
    }
    assert "body" in world.calls


def test_source_selection_refuses_more_than_the_query_directory_can_read() -> None:
    """共用请求边界与 PostgreSQL 一次最多 50 份来源的目录读取上限一致。"""
    with pytest.raises(KnowledgeContractError, match="knowledge_source_selection_invalid"):
        replace(_request(), source_refs=tuple(_ref(index) for index in range(51)))


def test_empty_material_filter_preserves_request_and_binds_plan_budget() -> None:
    """无文件材料闭集的通用用途请求保留固定的规范摘要，封存记录不能因新增可选字段漂移。"""
    request = _request()
    plan = _index_plan()
    assert request.request_digest == "sha256:b220062b265e61b87dbe54e58d7f545e8ce00782a1c802b19b34780db7bd02d2"
    assert plan.query_plan_digest == "sha256:89a39e278f5e911f252678ef4a61d9fcea9eb548abaa162f62924fec0dc9b071"
    short = replace(plan, budgets=replace(plan.budgets, retrieval_milliseconds=1_000))
    assert short.query_plan_digest == "sha256:0abe5aeb8b71afa306932082505058f93a0673c5b44ab138ee266874d2a60cd0"
    selected_request = replace(request, material_refs_filter=(_ref(102),))
    assert selected_request.request_digest != request.request_digest
    with pytest.raises(KnowledgeContractError, match="request_mismatch"):
        plan.verify_request(selected_request)

    class NonNativeTuple(tuple[str, ...]):
        """符合静态元素类型，但不是内部闭集协议要求的原生 tuple。"""

    for invalid in ((_ref(102), _ref(102)), (_ref(112), _ref(102)), NonNativeTuple((_ref(102),))):
        with pytest.raises(KnowledgeContractError, match="knowledge_material_filter_invalid"):
            replace(request, material_refs_filter=invalid)


@pytest.mark.parametrize("question", ("本期公开说明", "编号 DOC-123456 的计划装机容量是多少？"))
def test_document_material_filter_keeps_both_query_routes_inside_selected_file(question: str) -> None:
    """目录冻结的材料闭集进入正式计划，混合与精确候选都只读取所选文档正文。"""
    world = _World(count=2)
    request = replace(_request(question), material_refs_filter=(_ref(112),))
    result = asyncio.run(world.service().query(request))
    assert result.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert result.finalization_basis is not None and result.result.evidence_bundle is not None
    assert result.finalization_basis.query_plan.material_refs_filter == (_ref(112),)
    assert result.finalization_basis.checked_material_refs == (_ref(112),)
    assert {item.material_ref for item in result.result.evidence_bundle.evidence} == {_ref(112)}
    assert world.calls.count("body") == 1
    result.verify_request(request)


@pytest.mark.parametrize("question", ("本期公开说明", "编号 DOC-123456 的计划装机容量是多少？"))
def test_candidate_provider_cannot_escape_document_material_filter_before_body_read(question: str) -> None:
    """索引或别名目录违反内部材料闭集时，独立关系核验拒绝整批读取，不能二次筛出伪成功。"""

    class EscapingWorld(_World):
        """故意省略下游范围约束，模拟返回同空间中其他文件的损坏提供器。"""

        async def retrieve(self, plan: KnowledgeQueryPlan, **kwargs: object) -> QueryChannelsV1:
            return await super().retrieve(replace(plan, material_refs_filter=()), **kwargs)

        async def aliases(self, plan: KnowledgeQueryPlan, *args: object) -> AsyncIterator[QueryCatalogRecordV1]:
            async for row in super().aliases(replace(plan, material_refs_filter=()), *args):
                yield row

    world = EscapingWorld(count=2)
    request = replace(_request(question), material_refs_filter=(_ref(112),))
    result = asyncio.run(world.service().query(request))
    assert result.result.reason is KnowledgeResultReason.INTEGRITY_FAILED
    assert result.finalization_basis is None and "body" not in world.calls


def test_cancel_during_full_body_flow_invalidates_context_and_releases_admission() -> None:
    """验证取消使短期正文能力失效并释放同范围并发槽。"""

    async def scenario() -> None:
        world = _World()
        world.hold_body = True
        service = world.service()
        task = asyncio.create_task(service.query(_request()))
        with pytest.raises(asyncio.CancelledError):
            await task
        assert world.calls[-1] == "close" and not world.body_contexts[0].content_bindings
        world.hold_body = False
        assert (await service.query(_request())).result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE

    asyncio.run(scenario())


def test_rrf_ties_and_payload_disagreement_do_not_depend_on_provider_order() -> None:
    """验证 RRF 平局固定排序及同点负载冲突拒绝不依赖提供方顺序。"""
    hits = tuple(
        QueryIndexHitV1(
            _ref(i),
            0.8,
            _ref(i + 10),
            *("sha256:" + c * 64 for c in "abcde"),
            source_ref=_ref(i + 20),
        )
        for i in (1, 2)
    )
    fused = fuse_query_channels_v1(hits, hits[::-1])
    assert [item.hit.evidence_unit_ref for item in fused] == [_ref(1), _ref(2)]
    with pytest.raises(KnowledgeQueryFailure):
        fuse_query_channels_v1(hits, (replace(hits[0], point_write_digest="sha256:" + "f" * 64),))


@pytest.mark.parametrize("business_at", [None, "2028-01-01T00:00:00Z"])
def test_recovery_reauthorizes_complete_original_bindings_without_extending_expired_commit_deadline(
    business_at: str | None,
) -> None:
    """已过期恢复只获得当前元数据，不能因新调用截止或新 gate 自动产生新写许可。"""
    world = _World(count=2, business_at=business_at)
    original = _request("本期公开说明")
    basis = asyncio.run(world.service().query(original)).finalization_basis
    assert basis is not None
    fresh = asyncio.run(
        world.service().reauthorize(
            FinalizationReauthorizationRequestV1(
                original.knowledge_scope, original.current_user_access_snapshot, original.caller_deadline, basis
            )
        )
    )
    bindings = KnowledgeCommitAuthorizationBindingsV1(
        tuple(
            KnowledgeHistoricalMaterialBindingV1(x.source_ref, x.source_version_ref, x.material_ref, x.acl_policy)
            for x in fresh.materials
        ),
        tuple(
            KnowledgeCommitContentBindingV1(
                x.material.material_ref, x.evidence_unit_ref, x.unit_identity_digest, x.content_digest, x.byte_range
            )
            for x in fresh.evidence_bindings
        ),
        (),
    )
    request = CommitRecoveryReauthorizationRequestV1(
        original.knowledge_scope,
        original.current_user_access_snapshot,
        original.caller_deadline,
        basis.query_plan.space_ref,
        basis.query_plan.knowledge_version_ref,
        basis.query_plan.access_revision,
        _NOW - timedelta(seconds=1),
        bindings,
    )
    world.calls.clear()
    world.fail_gate = True
    result = asyncio.run(world.service().reauthorize(request))
    assert result.status is KnowledgeReauthorizationStatus.ALLOWED
    assert len(result.materials) == 2
    assert world.calls == ["open", "reauthorization-metadata", "close"]
    world.calls.clear()
    unexpired = replace(request, commit_by=_NOW + timedelta(seconds=1))
    assert (
        asyncio.run(world.service().reauthorize(unexpired)).status is KnowledgeReauthorizationStatus.INTEGRITY_ERROR
    )
    assert world.calls == ["open", "reauthorization-metadata", "close", "gate"]
    changed = replace(
        bindings,
        content_bindings=(replace(bindings.content_bindings[0], unit_identity_digest="sha256:" + "b" * 64),)
        + bindings.content_bindings[1:],
    )
    assert (
        asyncio.run(world.service().reauthorize(replace(request, authorization_bindings=changed))).status
        is KnowledgeReauthorizationStatus.INTEGRITY_ERROR
    )


@pytest.mark.parametrize(
    ("counts", "denied", "positions"),
    (
        ((12,), (), tuple(range(12))),
        ((10, 2), (), tuple(range(12))),
        ((14, 4, 1), (2,), (0, 1, 2, 3, 4, 5, 6, 7, 14, 15, 16, 17)),
    ),
)
def test_packing_reuses_unused_source_quota_without_losing_diversity_or_authorization(
    counts: tuple[int, ...],
    denied: tuple[int, ...],
    positions: tuple[int, ...],
) -> None:
    """单篇资料的后续证据不能被闲置配额排除；多来源优先、总量和拒绝读取仍生效。"""
    world = _World(count=len(counts), denied=denied)
    original = tuple(world.units)
    world.units.clear()
    for row, count in zip(original, counts, strict=True):
        for _ in range(count):
            reference = _ref(1000 + len(world.units))
            world.units.append(
                _row(
                    "evidence_unit",
                    reference,
                    {
                        **row.to_object(),
                        "evidence_unit_ref": reference,
                    },
                )
            )
    envelope = asyncio.run(world.service().query(_request("材料中的完整说明")))
    assert envelope.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    bundle = envelope.result.evidence_bundle
    assert bundle is not None
    assert tuple(item.evidence_unit_ref for item in bundle.evidence) == tuple(_ref(1000 + i) for i in positions)
    assert len(bundle.evidence) == 12 and bundle.total_tokens == 120
    labels = {row["source_ref"]: (row["citation_source_label"], row["citation_version_label"]) for row in world.sources}
    assert all((item.source_label, item.version_label) == labels[item.source_ref] for item in bundle.evidence)
    assert world.calls.count("body") == sum(count for index, count in enumerate(counts) if index not in denied)


def test_offline_observation_uses_one_real_top_twenty_sequence_and_authorizes_before_body() -> None:
    """离线只观察唯一实际检索；前二十不能被十二条最终引用代替，拒绝材料不读正文。"""
    from knowledge_base.application.query.core import QueryExecutionCoreV1
    from knowledge_base.application.query.observation import QueryObservationCollectorV1
    from knowledge_base.domain.query.observation import QueryObservationStageV1

    world = _World(count=20, denied=(19,))
    core = QueryExecutionCoreV1(
        catalog=world,
        index=world,
        verification=world,
        tokenizer=world,
        content=world,
        numeric=world,
        boottime_ns=lambda: 1_000_000_000,
        utc_now=lambda: _NOW,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    collector = QueryObservationCollectorV1()
    envelope = asyncio.run(core.query(_request("当前公开说明"), observation=collector))
    observed = collector.finish(envelope)
    assert world.calls.count("hybrid") == 1
    assert len(observed.candidates) == 20
    assert observed.envelope.result.evidence_bundle is not None
    assert len(observed.envelope.result.evidence_bundle.evidence) == 12
    assert all(item.business_identity is not None and item.mapping_error is None for item in observed.candidates)
    stages = [event.stage for event in observed.events]
    assert stages.index(QueryObservationStageV1.MATERIALS_AUTHORIZED) < stages.index(
        QueryObservationStageV1.CONTENT_READ,
    )
    assert stages.index(QueryObservationStageV1.CONTENT_AUTHORIZED) < stages.index(QueryObservationStageV1.CONTENT_READ)
    authorized = next(event for event in observed.events if event.stage is QueryObservationStageV1.CONTENT_AUTHORIZED)
    assert len(authorized.material_refs) == 20 and len(authorized.allowed_material_refs) == 19
    assert len(authorized.content_bindings) == 19
    reads = [event for event in observed.events if event.stage is QueryObservationStageV1.CONTENT_READ]
    assert tuple(event.content_bindings[0] for event in reads) == authorized.content_bindings
    assert all(event.observed_boottime_ns == 1_000_000_000 for event in observed.events)
    assert observed.sufficiency.authorized_candidate_count == 19
    assert observed.sufficiency.lexical_dense_intersection_count == 19
    assert observed.sufficiency.best_rrf_score == max(x.candidate.rrf_score for x in observed.candidates[:19])
    assert observed.sufficiency.required_relations_complete and observed.sufficiency.packing_complete
    assert observed.sufficiency.conflict_absent and observed.sufficiency.freshness_allowed


def test_offline_exact_observation_has_no_invented_hybrid_ranking() -> None:
    """精确路由的真实观察保留空混合名次和完整读取范围。"""
    from knowledge_base.application.query.core import QueryExecutionCoreV1
    from knowledge_base.application.query.observation import QueryObservationCollectorV1

    world = _World()
    core = QueryExecutionCoreV1(
        catalog=world,
        index=world,
        verification=world,
        tokenizer=world,
        content=world,
        numeric=world,
        boottime_ns=lambda: 1_000_000_000,
        utc_now=lambda: _NOW,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    collector = QueryObservationCollectorV1()
    observed = collector.finish(asyncio.run(core.query(_request(), observation=collector)))
    assert "hybrid" not in world.calls and len(observed.candidates) == 1
    candidate = observed.candidates[0].candidate
    assert candidate.exact_rank == 1 and candidate.dense_rank is None and candidate.lexical_rank is None
    identity = observed.candidates[0].business_identity
    assert identity is not None and identity.content_identity_digest == "sha256:" + sha256(_BODY.encode()).hexdigest()
    assert observed.sufficiency.authorized_candidate_count is None
    assert observed.sufficiency.best_rrf_score is None and observed.sufficiency.best_dense_cosine is None
    assert observed.sufficiency.packing_complete and observed.sufficiency.required_relations_complete


@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize(
    ("relevant", "reason"),
    [
        ("packed", KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE),
        ("excluded", KnowledgeResultReason.PACKING_BUDGET_EXHAUSTED),
        ("absent", KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE),
    ],
)
def test_only_packed_scores_establish_sufficiency_and_budget_reason_requires_causation(
    monkeypatch: pytest.MonkeyPatch,
    relevant: str,
    reason: KnowledgeResultReason,
    truncated: bool,
) -> None:
    """注入真实检索形态，区分高相关单元被排除与所有候选本就不相关；授权、正文和装包照常执行。"""
    from knowledge_base.application.query.core import QueryExecutionCoreV1
    from knowledge_base.application.query.observation import QueryObservationCollectorV1
    from knowledge_base.application.query.relations import evidence_hit_from_catalog_v1
    from knowledge_base.ports.query import QueryChannelsV1

    world = _World(count=20)
    high_index = 0 if relevant == "packed" else 19 if relevant == "excluded" else -1
    hits = tuple(
        replace(evidence_hit_from_catalog_v1(row), score=0.9 if index == high_index else 0.4)
        for index, row in enumerate(world.units)
    )

    async def retrieve(*_: object, **__: object) -> QueryChannelsV1:
        """最后单元只出现在稠密通道，融合后排在十九个双通道候选之后。"""
        dense = (hits[-1], *hits[:-1]) if relevant == "excluded" else hits
        return QueryChannelsV1(hits[:-1], dense, truncated, truncated)

    monkeypatch.setattr(world, "retrieve", retrieve)
    core = QueryExecutionCoreV1(
        catalog=world,
        index=world,
        verification=world,
        tokenizer=world,
        content=world,
        numeric=world,
        boottime_ns=lambda: 1_000_000_000,
        utc_now=lambda: _NOW,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    collector = QueryObservationCollectorV1()
    observed = collector.finish(asyncio.run(core.query(_request("当前公开说明"), observation=collector)))
    assert observed.envelope.result.reason is reason
    assert observed.sufficiency.authorized_candidate_count == 20
    assert str(observed.sufficiency.best_dense_cosine) == ("0.9" if relevant == "packed" else "0.4")


def test_semantically_relevant_dense_only_evidence_reaches_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    """词法无命中时仍执行完整授权、正文读取和装包，语义合格证据可进入生成。"""
    from knowledge_base.application.query.relations import evidence_hit_from_catalog_v1
    from knowledge_base.ports.query import QueryChannelsV1

    world = _World()
    hit = replace(evidence_hit_from_catalog_v1(world.units[0]), score=0.9)

    async def retrieve(*_: object, **__: object) -> QueryChannelsV1:
        """仅替换实际通道响应；领域判定、访问检查和证据装配使用正式实现。"""
        return QueryChannelsV1((), (hit,), False, False)

    monkeypatch.setattr(world, "retrieve", retrieve)
    result = asyncio.run(world.service().query(_request("当前公开说明")))
    assert result.result.reason is KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    assert result.result.generation_input is not None


def _index_plan() -> KnowledgeQueryPlan:
    """固定原查询范围、预算和版本，仅把 HTTP 传输换为本地测试响应。"""
    request = _request("当前公开说明")
    return KnowledgeQueryPlan(
        request_digest=request.request_digest,
        query_text=request.query_text,
        knowledge_scope=request.knowledge_scope,
        user_access_snapshot_digest=request.current_user_access_snapshot.canonical_digest,
        space_ref=_ref(1),
        access_revision=1,
        route=KnowledgeQueryRoute.HYBRID,
        identifier_values=(),
        effective_time=_NOW,
        knowledge_version_ref=_ref(2),
        freshness_snapshot_ref=_ref(3),
        budgets=KnowledgeQueryBudgetsV1(),
        deadline_boottime_ns=30_000_000_000,
    )


def _index_point(score: int | float) -> dict[str, object]:
    """构造完整检索负载，score 仅用于注入有限分数或超出浮点范围的原 JSON 整数。"""
    return {
        "id": _ref(105),
        "version": 1,
        "score": score,
        "payload": {
            "material_ref": _ref(102),
            "source_ref": _ref(101),
            "unit_identity_digest": "sha256:" + "a" * 64,
            "dense_input_digest": "sha256:" + "b" * 64,
            "lexical_input_digest": "sha256:" + "c" * 64,
            "required_relations_digest": "sha256:" + "d" * 64,
            "point_write_digest": "sha256:" + "e" * 64,
        },
    }


@pytest.mark.parametrize("scope", ["source", "material", "both"])
@pytest.mark.parametrize("outside_selection", [False, True])
def test_selected_files_filter_both_channels_before_ranking_and_reject_unexpected_sources(
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    outside_selection: bool,
) -> None:
    """双通道请求按来源和材料过滤；受控响应越界时整窗失败，不丢弃条目后返回残余结果。"""

    async def scenario() -> None:
        calls: list[str] = []

        class Embedding:
            async def embed_single(self, text: str, *, timeout_seconds: float) -> EmbeddingResponseV1:
                assert timeout_seconds == 8.0
                return EmbeddingResponseV1((1.0,) + (0.0,) * 1023)

        async def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.extensions["timeout"]["read"] == 1.0
            body = json.loads(request.content)
            calls.append(body["using"])
            conditions = []
            if scope in {"source", "both"}:
                conditions.append({"key": "source_ref", "match": {"any": [_ref(101)]}})
            if scope in {"material", "both"}:
                conditions.append({"key": "material_ref", "match": {"any": [_ref(102)]}})
            assert body["filter"] == {"must": conditions}
            assert body["limit"] == 51
            point = _index_point(0.5)
            if outside_selection:
                payload = point["payload"]
                assert isinstance(payload, dict)
                payload["source_ref" if scope == "source" else "material_ref"] = _ref(999)
            return httpx2.Response(200, json={"status": "ok", "result": {"points": [point]}})

        monkeypatch.setattr(qdrant_query, "read_stable_secret", lambda _path: b"test-only-key")
        monkeypatch.setattr(qdrant_query, "time", SimpleNamespace(CLOCK_BOOTTIME=1, clock_gettime_ns=lambda _: 0))
        client = qdrant_query.FixedQdrantKnowledgeQueryV1(
            endpoints=KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION),
            embedding=Embedding(),
            transport=httpx2.MockTransport(handler),
        )
        plan = replace(
            _index_plan(),
            source_refs=(_ref(101),) if scope in {"source", "both"} else (),
            material_refs_filter=(_ref(102),) if scope in {"material", "both"} else (),
        )
        try:
            if outside_selection:
                with pytest.raises(KnowledgeQueryFailure) as caught:
                    await client.retrieve(plan, collection_ref=f"kb_{plan.space_ref.replace('-', '')}_{'a' * 32}")
                assert caught.value.reason is KnowledgeResultReason.INTEGRITY_FAILED
            else:
                result = await client.retrieve(plan, collection_ref=f"kb_{plan.space_ref.replace('-', '')}_{'a' * 32}")
                assert result.lexical[0].source_ref == result.dense[0].source_ref == _ref(101)
                assert result.lexical[0].material_ref == result.dense[0].material_ref == _ref(102)
            assert sorted(calls) == ["dense", "lexical_bm25"]
        finally:
            await client.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("failing_channel", ["dense", "lexical_bm25"])
def test_qdrant_query_rejects_whole_window_on_overflow(monkeypatch: pytest.MonkeyPatch, failing_channel: str) -> None:
    """Qdrant 适配器解析受控 HTTP 响应；任一通道分数非法时整窗失败，不返回半份结果或重试。"""

    async def scenario() -> None:
        calls: list[str] = []

        class Embedding:
            """提供固定嵌入向量；Qdrant 适配器执行请求构造与响应校验。"""

            async def embed_single(self, text: str, *, timeout_seconds: float) -> EmbeddingResponseV1:
                return EmbeddingResponseV1((1.0,) + (0.0,) * 1023)

        async def handler(request: httpx2.Request) -> httpx2.Response:
            body = json.loads(request.content)
            assert "filter" not in body
            channel = body["using"]
            calls.append(channel)
            score = 10**400 if channel == failing_channel else 0.5
            return httpx2.Response(200, json={"status": "ok", "result": {"points": [_index_point(score)]}})

        monkeypatch.setattr(qdrant_query, "read_stable_secret", lambda _path: b"test-only-key")
        monkeypatch.setattr(qdrant_query, "_remaining", lambda _plan: 1.0)
        client = qdrant_query.FixedQdrantKnowledgeQueryV1(
            endpoints=KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION),
            embedding=Embedding(),
            transport=httpx2.MockTransport(handler),
        )
        plan = _index_plan()
        try:
            with pytest.raises(KnowledgeQueryFailure) as caught:
                await client.retrieve(plan, collection_ref=f"kb_{plan.space_ref.replace('-', '')}_{'a' * 32}")
            assert caught.value.reason is KnowledgeResultReason.INTEGRITY_FAILED
            assert sorted(calls) == ["dense", "lexical_bm25"]
        finally:
            await client.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("failure_type", "expected_reason"),
    [
        (EmbeddingRequestTimedOut, KnowledgeResultReason.DEADLINE_EXHAUSTED),
        (EmbeddingServiceUnavailable, KnowledgeResultReason.RETRIEVAL_UNAVAILABLE),
        (EmbeddingUpstreamUnavailable, KnowledgeResultReason.INTEGRITY_FAILED),
        (asyncio.CancelledError, None),
    ],
)
def test_qdrant_query_classifies_embedding_failure_and_joins_peer(
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[BaseException],
    expected_reason: KnowledgeResultReason | None,
) -> None:
    """嵌入超时、不可用和调用取消保持原语义；挂起的词法分支必须退出且不得重试。"""

    async def scenario() -> None:
        lexical_started = asyncio.Event()
        lexical_closed = asyncio.Event()
        calls: list[str] = []

        class Embedding:
            """等待词法请求真正开始后注入指定失败，核对同伴任务的退出。"""

            async def embed_single(self, text: str, *, timeout_seconds: float) -> EmbeddingResponseV1:
                calls.append("embedding")
                await lexical_started.wait()
                raise failure_type("test-only-failure")

        async def handler(request: httpx2.Request) -> httpx2.Response:
            calls.append("lexical")
            lexical_started.set()
            try:
                await asyncio.Future[None]()
            finally:
                lexical_closed.set()
            raise AssertionError("unreachable")

        monkeypatch.setattr(qdrant_query, "read_stable_secret", lambda _path: b"test-only-key")
        monkeypatch.setattr(qdrant_query, "_remaining", lambda _plan: 1.0)
        client = qdrant_query.FixedQdrantKnowledgeQueryV1(
            endpoints=KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION),
            embedding=Embedding(),
            transport=httpx2.MockTransport(handler),
        )
        plan = _index_plan()
        try:
            async with asyncio.timeout(1.0):
                if expected_reason is None:
                    with pytest.raises(asyncio.CancelledError):
                        await client.retrieve(plan, collection_ref=f"kb_{plan.space_ref.replace('-', '')}_{'a' * 32}")
                else:
                    with pytest.raises(KnowledgeQueryFailure) as caught:
                        await client.retrieve(plan, collection_ref=f"kb_{plan.space_ref.replace('-', '')}_{'a' * 32}")
                    assert caught.value.reason is expected_reason
            assert lexical_closed.is_set()
            assert sorted(calls) == ["embedding", "lexical"]
        finally:
            await client.aclose()

    asyncio.run(scenario())
