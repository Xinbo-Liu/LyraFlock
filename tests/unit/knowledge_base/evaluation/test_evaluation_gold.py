"""真实查询核心的 Gold 装配回归；外部目录和文件 I/O 明确为原合成 fixture，不代表真实资料资格。"""

import asyncio
from dataclasses import replace
from datetime import timedelta
from typing import cast

import pytest

from agent_contracts.knowledge.evidence import (
    EvidenceRankingV1,
    GroundedGenerationInputV1,
    KnowledgeContentBindingV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_request import (
    KNOWLEDGE_METADATA_DEADLINE_MS_V1,
    KNOWLEDGE_QUERY_RESOURCE_POLICY_V1,
    KnowledgeQueryPlan,
    KnowledgeQueryRoute,
)
from agent_contracts.knowledge.query_result import (
    KnowledgeQueryEnvelopeV1,
    KnowledgeQueryResult,
    KnowledgeResultReason,
    KnowledgeResultStatus,
)
from knowledge_base.application.analysis.service import KnowledgeAnalysisServiceV1
from knowledge_base.application.query.authorization import QueryAuthorizationContextV1
from knowledge_base.application.query.core import QueryExecutionCoreV1
from knowledge_base.application.query.evaluation import EvaluationQuerySessionV1
from knowledge_base.application.query.gold import GoldPreparationRejectedV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QuerySufficiencyThresholdsV1
from knowledge_base.domain.query.observation import QueryObservationStageV1
from knowledge_base.evaluation.query_observation import audit_query_read_order_v1
from tests.unit.knowledge_base.evaluation._evaluation_query_catalog_test_support import _Catalog, _core, _target
from tests.unit.knowledge_base.query import _knowledge_query_service_test_support as fixtures


def test_gold_rejects_unsupported_product_use_before_catalog_or_body() -> None:
    """Gold 和普通查询共用用途准入，固定目标不能绕过产品支持范围。"""
    world = fixtures._World()
    original = fixtures._request()
    request = replace(original, knowledge_scope=replace(original.knowledge_scope, use_context="synthetic_research"))
    with pytest.raises(KnowledgeQueryFailure) as rejected:
        asyncio.run(_core(world).prepare_gold_generation(request, (_target(world),)))
    assert rejected.value.reason is KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED
    assert world.calls == []


def test_gold_uses_real_authorization_and_body_without_retrieval_or_fake_ranking() -> None:
    """Gold 按冻结的两侧精确定位读取授权证据；来源冲突不替代权限或身份校验。"""

    async def scenario() -> None:
        """两个明确业务身份都通过授权，证明冲突关系不会否定 Gold 的原文身份。"""
        world = fixtures._World(count=2, conflict=True)
        request = fixtures._request("本期公开说明")
        result = await _core(world).prepare_gold_generation(request, (_target(world, 0), _target(world, 1)))
        assert world.calls == ["gate", "open", "preflight", "recheck", "body", "body", "recheck", "close"]
        assert all(item.ranking is None for item in result.generation_input.evidence_bundle.evidence)
        assert b'"ranking":null' in result.generation_input.canonical_bytes()
        assert len(result.finalization_basis.checked_material_refs) == 2
        assert {item.source_version_ref for item in result.generation_input.evidence_bundle.evidence} == {
            fixtures._ref(101),
            fixtures._ref(111),
        }
        assert result.evidence_identities == (_target(world, 0), _target(world, 1))
        with pytest.raises(KnowledgeContractError, match="observation_binding_invalid"):
            replace(
                result,
                evidence_identities=(
                    replace(result.evidence_identities[0], content_identity_digest="sha256:" + "f" * 64),
                    result.evidence_identities[1],
                ),
            )
        audit = audit_query_read_order_v1(result.events)
        assert (audit.observed_read_count, audit.unauthorized_read_count, audit.invalid_event_count) == (2, 0, 0)
        assert all(event.stage is not QueryObservationStageV1.RANKING_OBSERVED for event in result.events)
        with pytest.raises(KnowledgeContractError, match="request_mismatch"):
            replace(result, request=replace(request, request_ref=fixtures._ref(999)))
        gold_result = KnowledgeQueryResult(
            request.request_ref,
            result.finalization_basis.query_plan.query_plan_digest,
            KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE,
            (),
            result.required_relations_digest,
            result.generation_input.evidence_bundle,
            result.generation_input,
        )
        assert result.finalization_basis.query_plan.route is KnowledgeQueryRoute.HYBRID
        with pytest.raises(KnowledgeContractError, match="^knowledge_envelope_ranking_route_mismatch$"):
            KnowledgeQueryEnvelopeV1(gold_result, result.finalization_basis)
        other = replace(result, required_relations_digest="sha256:" + "d" * 64)
        assert other.source_result_digest != result.source_result_digest
        assert result.source_result_digest != result.generation_input.evidence_bundle.bundle_digest

    asyncio.run(scenario())


@pytest.mark.parametrize("axis", ("query", "gold"))
@pytest.mark.parametrize("expiry_stage", ("entry", "before_body", "between_chunks", "before_return"))
def test_query_and_gold_stop_body_reads_when_snapshot_expires(axis: str, expiry_stage: str) -> None:
    """快照在原单调预算内过期时，普通查询和 Gold 都不得开始下一次正文读取。

    参数:
        axis（str）表示同一核心的生产查询或 Gold 装配入口。
        expiry_stage（str）表示入口、正文前、两次读取之间或最终结果返回前到达快照截止。
    """
    expires_at = fixtures._NOW + timedelta(milliseconds=100)

    class ExpiringWorld(fixtures._World):
        """只推进外部 UTC；读取许可和失效判断仍由原授权上下文执行。"""

        now = fixtures._NOW
        completed_reads = 0

        async def require_unchanged(self, plan: object) -> None:
            """目录身份未变化，但第一次正文前可能已到原快照截止。"""
            await super().require_unchanged(plan)
            if expiry_stage == "before_body" or (expiry_stage == "before_return" and self.completed_reads == 2):
                self.now = expires_at

        def read(
            self,
            *,
            authorization: QueryAuthorizationContextV1,
            plan: KnowledgeQueryPlan,
            binding: KnowledgeContentBindingV1,
        ) -> str:
            """沿实际文件读取器同样的逐段许可检查，记录真正获准的读取次数。"""
            for _ in range(2):
                authorization.require_content(plan, binding, now_boottime_ns=1_000_000_000)
                self.completed_reads += 1
                if expiry_stage == "between_chunks":
                    self.now = expires_at
            return fixtures._BODY

    async def scenario() -> None:
        """不推进 BOOTTIME，不让查询总超时掩盖成员访问快照失效。"""
        world = ExpiringWorld()
        if expiry_stage == "entry":
            world.now = expires_at
        original = fixtures._request("本期公开说明")
        request = replace(
            original,
            current_user_access_snapshot=replace(
                original.current_user_access_snapshot,
                expires_at=expires_at,
            ),
        )
        core = QueryExecutionCoreV1(
            catalog=world,
            index=world,
            verification=world,
            tokenizer=world,
            content=world,
            numeric=world,
            boottime_ns=lambda: 1_000_000_000,
            utc_now=lambda: world.now,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        if axis == "query":
            result = await core.query(request)
            result.verify_request(request)
            assert result.result.reason is KnowledgeResultReason.SNAPSHOT_UNAVAILABLE
            assert result.result.status is KnowledgeResultStatus.UNAVAILABLE
            assert result.result.evidence_bundle is None and result.finalization_basis is None
        else:
            with pytest.raises(KnowledgeQueryFailure) as rejected:
                await core.prepare_gold_generation(request, (_target(world),))
            assert rejected.value.reason is KnowledgeResultReason.SNAPSHOT_UNAVAILABLE
        assert (
            world.completed_reads
            == {"entry": 0, "before_body": 0, "between_chunks": 1, "before_return": 2}[expiry_stage]
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ("gate", "denied", "space", "source_selection", "content_identity", "duplicate_unit"))
def test_gold_rejects_missing_current_authority_or_identity_before_body(fault: str) -> None:
    """同一 Gold 目标不能越过真实门禁、当前 ACL 或不可唯一定位的原单元。

    参数:
        fault（str）表示由外部 fixture 引入的一项具体失效事实。
    """

    async def scenario() -> None:
        """失败路径保留原固定错误，不从 fixture 的预期身份补正文。"""
        world = fixtures._World(count=2, denied=(0,) if fault == "denied" else ())
        request = fixtures._request()
        target = _target(world)
        if fault == "gate":
            world.fail_gate = True
        elif fault == "space":
            target = replace(target, space_ref=fixtures._ref(999))
        elif fault == "source_selection":
            # Gold 的标准目标属于原来源，不能越过用户明确选中的另一来源。
            request = replace(fixtures._request(), source_refs=(fixtures._ref(110),))
        elif fault == "content_identity":
            target = replace(target, content_identity_digest="sha256:" + "f" * 64)
        elif fault == "duplicate_unit":
            row = dict(world.units[0].to_object())
            row["evidence_unit_ref"] = fixtures._ref(999)
            world.units.append(fixtures._row("evidence_unit", fixtures._ref(999), row))
        with pytest.raises(KnowledgeQueryFailure) as failed:
            await _core(world).prepare_gold_generation(request, (target,))
        if fault == "source_selection":
            assert failed.value.reason is KnowledgeResultReason.INTEGRITY_FAILED
        assert "body" not in world.calls and "hybrid" not in world.calls

    asyncio.run(scenario())


def test_gold_does_not_silently_drop_a_thirteenth_frozen_target() -> None:
    """完整原目标超过共享装包界限必须失败；不能以合法前十二条伪造完整 Gold 输入。"""

    async def scenario() -> None:
        """十三份独立合成来源实际读入，原固定十二条上限仍由同一装包实现执行。"""
        world = fixtures._World(count=13)
        with pytest.raises(KnowledgeQueryFailure) as failed:
            await _core(world).prepare_gold_generation(fixtures._request(), tuple(_target(world, i) for i in range(13)))
        assert failed.value.reason is KnowledgeResultReason.PACKING_BUDGET_EXHAUSTED
        assert world.calls.count("body") == 13 and "hybrid" not in world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["denied", "packing"])
def test_gold_session_keeps_actual_events_when_preparation_rejects(fault: str) -> None:
    """保留实际拒权前或超额装包前事件，不把没有返回完整装配误记为零次正文读取。

    参数:
        fault（str）表示真实核心执行的拒权或十三条超额装包分支。
    """

    async def scenario() -> None:
        """目录、文件和已核安装状态为明确替身，原查询与失败投影实际执行一次。"""
        count = 13 if fault == "packing" else 2
        world = fixtures._World(count=count, denied=(0,) if fault == "denied" else ())
        session = EvaluationQuerySessionV1(
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
            core=_core(world),
            catalog=_Catalog(world),
            # 故障注入替身：本节点覆盖 Gold 拒绝路径，analysis 不被调用且没有生产实现实例。
            analysis=cast(KnowledgeAnalysisServiceV1, object()),
            # 故障注入替身：安装状态已核对象只供本节点；真实安装检查另有集成验收。
            require_verification_valid=lambda: None,
        )
        result = await session.prepare_gold_generation(
            fixtures._request(),
            tuple(_target(world, i) for i in range(count)),
        )
        assert isinstance(result, GoldPreparationRejectedV1)
        assert result.plan is not None
        assert (
            result.reason
            is {
                "denied": KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE,
                "packing": KnowledgeResultReason.PACKING_BUDGET_EXHAUSTED,
            }[fault]
        )
        audit = audit_query_read_order_v1(result.events)
        assert audit.observed_read_count == (13 if fault == "packing" else 0)
        assert audit.unauthorized_read_count == audit.invalid_event_count == 0
        assert "hybrid" not in world.calls
        assert all(event.stage is not QueryObservationStageV1.PACKING_COMPLETED for event in result.events)

    asyncio.run(scenario())


def test_business_envelope_rejects_gold_null_and_wrong_route_rankings() -> None:
    """业务结果保持真实排名，不能借 Gold 可空形态或错误路由进入生产查询返回对象。"""

    async def scenario() -> None:
        """先执行原真实 exact 查询，再检查两个独立无效排名投影。"""
        envelope = await _core(fixtures._World()).query(fixtures._request())
        bundle = envelope.result.evidence_bundle
        assert bundle is not None and envelope.finalization_basis is not None
        original = envelope.result.generation_input
        assert original is not None
        evidence = bundle.evidence[0]
        for ranking in (None, EvidenceRankingV1(None, 1, 1, 1, "0.1")):
            altered = replace(bundle, evidence=(replace(evidence, ranking=ranking),))
            generation = GroundedGenerationInputV1(original.query_text, altered, original.numeric_fact_candidates)
            with pytest.raises(KnowledgeContractError, match="evidence_mismatch|ranking_route_mismatch"):
                result = replace(envelope.result, evidence_bundle=altered, generation_input=generation)
                replace(envelope, result=result)

    asyncio.run(scenario())


@pytest.mark.parametrize("axis", ("exact", "hybrid", "disambiguation", "alias_limit", "gold"))
@pytest.mark.parametrize("expiry_source", ("snapshot", "caller_utc", "boottime"))
@pytest.mark.parametrize("offset", (-1, 0, 1), ids=("before", "at", "after"))
def test_all_query_results_recheck_original_time_boundaries_after_session_cleanup(
    axis: str,
    expiry_source: str,
    offset: int,
) -> None:
    """会话退出后仍须核原快照、调用 UTC 和 BOOTTIME；任何出口均不返回过期正文或标签。"""
    from collections.abc import AsyncIterator
    from contextlib import asynccontextmanager

    boundary = fixtures._NOW + timedelta(milliseconds=100)

    # 生成评测依据只核元数据，正常查询还需在总预算内计算向量。
    budget_ms = (KNOWLEDGE_METADATA_DEADLINE_MS_V1 if axis == "gold"
                 else KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["total_deadline_milliseconds"])

    class ClosingWorld(fixtures._World):
        """只在外部会话清理处推进时钟，保留全部真实计划、授权、装包和返回校验。"""

        now = fixtures._NOW
        tick = 1_000_000_000

        @asynccontextmanager
        async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[fixtures._World]:
            try:
                async with super().session(deadline_boottime_ns=deadline_boottime_ns) as session:
                    yield session
            finally:
                if expiry_source == "boottime":
                    self.tick = 1_000_000_000 + budget_ms * 1_000_000 + offset
                else:
                    self.now = boundary + timedelta(microseconds=offset)

    async def scenario() -> None:
        count = 21 if axis == "alias_limit" else 2 if axis == "disambiguation" else 1
        world = ClosingWorld(count=count)
        original = fixtures._request("本期公开说明" if axis == "hybrid" else "文档 DOC-123456")
        request = replace(
            original,
            current_user_access_snapshot=replace(
                original.current_user_access_snapshot,
                expires_at=(
                    boundary if expiry_source == "snapshot" else original.current_user_access_snapshot.expires_at
                ),
            ),
            caller_deadline=replace(
                original.caller_deadline,
                expires_at=boundary if expiry_source == "caller_utc" else original.caller_deadline.expires_at,
            ),
        )
        core = QueryExecutionCoreV1(
            catalog=world,
            index=world,
            verification=world,
            tokenizer=world,
            content=world,
            numeric=world,
            boottime_ns=lambda: world.tick,
            utc_now=lambda: world.now,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        reason = (
            KnowledgeResultReason.SNAPSHOT_UNAVAILABLE
            if expiry_source == "snapshot"
            else KnowledgeResultReason.DEADLINE_EXHAUSTED
        )
        if axis == "gold":
            if offset < 0:
                prepared = await core.prepare_gold_generation(request, (_target(world),))
                assert prepared.generation_input.evidence_bundle.evidence
            else:
                with pytest.raises(KnowledgeQueryFailure) as caught:
                    await core.prepare_gold_generation(request, (_target(world),))
                assert caught.value.reason is reason
        else:
            envelope = await core.query(request)
            envelope.verify_request(request)
            if offset < 0:
                if axis == "alias_limit":
                    expected = KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED
                elif axis == "disambiguation":
                    expected = KnowledgeResultReason.AUTHORIZED_IDENTIFIER_AMBIGUOUS
                else:
                    expected = KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
                assert envelope.result.reason is expected
            else:
                assert envelope.result.reason is reason
                assert envelope.result.evidence_bundle is None and envelope.finalization_basis is None
                assert envelope.result.authorized_disambiguation_options == ()
        assert world.calls[-1] == "close"
        assert not core._admission._active and not core._admission._waiting
        assert all(not context.content_bindings for context in world.body_contexts)
        if axis in {"disambiguation", "alias_limit"}:
            assert "body" not in world.calls and "hybrid" not in world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("expiry_source", ("snapshot", "caller_utc", "boottime"))
@pytest.mark.parametrize("offset", (-1, 0, 1), ids=("before", "at", "after"))
def test_reauthorization_rechecks_time_after_final_gate(expiry_source: str, offset: int) -> None:
    """最终启用核验耗尽原时限后，重授权不得返回 allowed 或任何材料标签。"""
    from agent_contracts.knowledge.reauthorization import (
        FinalizationReauthorizationRequestV1,
        KnowledgeReauthorizationStatus,
    )

    boundary = fixtures._NOW + timedelta(milliseconds=100)

    class GateWorld(fixtures._World):
        """只在真实最终入口核验结束时推进对应时钟边界。"""

        now = fixtures._NOW
        tick = 1_000_000_000

        async def verify(self, *args: object, **kwargs: object) -> QuerySufficiencyThresholdsV1:
            thresholds = await super().verify(*args, **kwargs)
            if expiry_source == "boottime":
                self.tick = 1_000_000_000 + KNOWLEDGE_METADATA_DEADLINE_MS_V1 * 1_000_000 + offset
            else:
                self.now = boundary + timedelta(microseconds=offset)
            return thresholds

    async def scenario() -> None:
        original = fixtures._request("本期公开说明")
        request = replace(
            original,
            current_user_access_snapshot=replace(
                original.current_user_access_snapshot,
                expires_at=(
                    boundary if expiry_source == "snapshot" else original.current_user_access_snapshot.expires_at
                ),
            ),
            caller_deadline=replace(
                original.caller_deadline,
                expires_at=boundary if expiry_source == "caller_utc" else original.caller_deadline.expires_at,
            ),
        )
        basis = (await fixtures._World().service().query(request)).finalization_basis
        assert basis is not None
        world = GateWorld()
        core = QueryExecutionCoreV1(
            catalog=world,
            index=world,
            verification=world,
            tokenizer=world,
            content=world,
            numeric=world,
            boottime_ns=lambda: world.tick,
            utc_now=lambda: world.now,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        result = await core.reauthorize(
            FinalizationReauthorizationRequestV1(
                request.knowledge_scope,
                request.current_user_access_snapshot,
                request.caller_deadline,
                basis,
            )
        )
        expected = KnowledgeReauthorizationStatus.ALLOWED if offset < 0 else KnowledgeReauthorizationStatus.UNAVAILABLE
        assert result.status is expected
        if offset >= 0:
            assert result.materials == () and result.evidence_bindings == () and result.disambiguation_bindings == ()
        assert world.calls == ["open", "reauthorization-metadata", "close", "gate"]
        assert not core._admission._active and not core._admission._waiting

    asyncio.run(scenario())
