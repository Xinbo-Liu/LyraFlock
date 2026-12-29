"""执行授权检索、原文读取与来源核验，返回资料证据和查询状态。"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Protocol

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeCallerDeadlineV1,
    knowledge_scope_accessible_v1,
)
from agent_contracts.knowledge.evidence import (
    AuthorizedDisambiguationOptionV1,
    EvidenceBundle,
    GroundedGenerationInputV1,
    KnowledgeConflictCandidateV1,
    KnowledgeContentBindingV1,
    KnowledgeDisambiguationBindingV1,
    KnowledgeFinalizationBasisV1,
    KnowledgeSourceConflictV1,
    NumericFactCandidateV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.purpose import KnowledgeUsePolicyV1
from agent_contracts.knowledge.query_request import (
    KNOWLEDGE_METADATA_DEADLINE_MS_V1,
    KNOWLEDGE_QUERY_RESOURCE_POLICY_V1,
    KnowledgeQueryBudgetsV1,
    KnowledgeQueryPlan,
    KnowledgeQueryRequest,
    KnowledgeQueryRoute,
)
from agent_contracts.knowledge.query_result import (
    KnowledgeMissingActiveVersionV1,
    KnowledgeQueryEnvelopeV1,
    KnowledgeQueryResult,
    KnowledgeResultReason,
    KnowledgeResultStatus,
)
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
)
from agent_contracts.observability.knowledge_read import measure_knowledge_read
from knowledge_base.application.material_location import material_segment_locator_v1
from knowledge_base.application.query.authorization import (
    QueryAuthorizationContextV1,
    require_query_snapshot_v1,
)
from knowledge_base.application.query.gold import GoldGenerationPreparationV1
from knowledge_base.application.query.observation import (
    QueryObservationCollectorV1,
    query_candidate_business_identity_v1,
)
from knowledge_base.application.query.packing import (
    QueryPackedEvidenceV1,
    pack_gold_evidence_v1,
    pack_query_evidence_v1,
)
from knowledge_base.application.query.reauthorization import (
    read_related_history_v1,
    reauthorization_denied_v1,
    reauthorize_query_metadata_v1,
)
from knowledge_base.application.query.relations import (
    QueryMaterialDecisionV1,
    QueryRelationsV1,
    evidence_hit_from_catalog_v1,
    query_hex_digest_v1,
    query_object_field_v1,
    query_text_field_v1,
)
from knowledge_base.application.query.retrieval import classify_query_route_v1, fuse_query_channels_v1
from knowledge_base.domain.query.models import (
    KnowledgeQueryFailure,
    QueryCatalogRecordV1,
    QueryIndexHitV1,
    QueryRankedCandidateV1,
    QuerySufficiencyThresholdsV1,
    query_records_digest_v1,
)
from knowledge_base.domain.query.observation import (
    QueryCandidateBusinessIdentityV1,
    QueryObservationEventV1,
    QueryObservationStageV1,
    QuerySufficiencyObservationV1,
)
from knowledge_base.domain.query.rules import (
    identifier_type_v1,
    qualified_identifier_text_v1,
    query_public_qualifiers_v1,
)
from knowledge_base.ports.query import (
    QueryCatalogPort,
    QueryCatalogSessionPort,
    QueryChannelsV1,
    QueryEntryVerificationPort,
    QueryIndexPort,
    QueryPreflightV1,
    QueryTokenizerPort,
)


class _ContentReader(Protocol):
    """实际固定路径 adapter 必须取得同次一次性授权上下文才可读取。"""

    def read(
        self,
        *,
        authorization: QueryAuthorizationContextV1,
        plan: KnowledgeQueryPlan,
        binding: KnowledgeContentBindingV1,
    ) -> str: ...


class _NumericExtractor(Protocol):
    """同一制品冻结的事实提取器，不接金标、模型结果或调用者注册表。"""

    def extract(
        self, bundle: EvidenceBundle, *, native_sources: Mapping[str, tuple[str, str]]
    ) -> tuple[NumericFactCandidateV1, ...]: ...


@dataclass(slots=True, repr=False)
class _Execution:
    """仅本次调用持有的计划、已核材料期限与离线观察，不提供后续读取许可。"""

    plan: KnowledgeQueryPlan | None = None
    authorization_expires_at: datetime | None = None
    observation: QueryObservationCollectorV1 | None = None


class QueryExecutionCoreV1:
    """唯一查询与授权算法；生产入口和固定离线候选装配共享，不调用生成模型或写会话；稠密检索由索引端口调用嵌入模型。"""

    def __init__(
        self,
        *,
        use_policy: KnowledgeUsePolicyV1,
        catalog: QueryCatalogPort,
        index: QueryIndexPort,
        verification: QueryEntryVerificationPort,
        tokenizer: QueryTokenizerPort,
        content: _ContentReader,
        numeric: _NumericExtractor,
        query_max_tokens: int = 256,
        boottime_ns: Callable[[], int] | None = None,
        utc_now: Callable[[], datetime] | None = None,
    ) -> None:
        """由组合根固定产品用途、目录、检索、安装核验及授权原文读取能力，业务请求不能替换。

        目录提供受控只读事务和当前元数据，索引返回同一版本的两通道结果。
        tokenizer 使用已核验的本地文件，不访问远端或填充输入；正文读取只消费本次完整授权对象。
        数值提取只定位授权原文，不推断业务元组。
        boottime_ns 默认使用系统 BOOTTIME，测试可控制其推进；utc_now 核对结果时限，不替代数据库事务时间。
        """
        if type(use_policy) is not KnowledgeUsePolicyV1:
            raise TypeError("knowledge query requires a trusted use policy")
        if type(query_max_tokens) is not int or not 1 <= query_max_tokens <= 8192:
            raise ValueError("invalid query token limit")
        self._use_policy = use_policy
        self._query_max_tokens = query_max_tokens
        self._catalog, self._index, self._verification = catalog, index, verification
        self._tokenizer, self._content, self._numeric = tokenizer, content, numeric
        self._boottime = boottime_ns or _boottime_ns
        self._utc = utc_now or (lambda: datetime.now(UTC))
        self._admission = _QueryAdmission(self._boottime)

    async def reauthorize_related_history(
        self, requests: tuple[HistoryReauthorizationRequestV1, ...],
    ) -> tuple[KnowledgeReauthorizationResultV1, ...]:
        """在同一原空间、版本、修订和期限内合读证据键，归属不明时交回原核验入口。"""
        if len(requests) < 2:
            return ()
        first = requests[0]
        evidence: set[str] = set()
        count = 0
        for request in requests:
            if (request.space_ref != first.space_ref or request.knowledge_version_ref != first.knowledge_version_ref
                    or request.knowledge_scope != first.knowledge_scope
                    or request.access_revision_at_commit != first.access_revision_at_commit
                    or request.caller_deadline != first.caller_deadline
                    or request.user_access_snapshot != first.user_access_snapshot
                    or not all(isinstance(item, KnowledgeHistoricalEvidenceBindingV1) for item in request.targets)):
                break
            evidence.update(item.evidence_unit_ref for item in request.targets
                            if isinstance(item, KnowledgeHistoricalEvidenceBindingV1))
            if len(evidence) > 20:
                break
            count += 1
        if count < 2 or not self._use_policy.allows(first.knowledge_scope.use_context):
            return ()
        budget_ms = KNOWLEDGE_METADATA_DEADLINE_MS_V1
        deadline = min(first.caller_deadline.deadline_boottime_ns, self._boottime() + budget_ms * 1_000_000)
        try:
            async with asyncio.timeout(self._remaining(deadline, budget_ms)):
                self._require_current_call(first.user_access_snapshot, first.caller_deadline, deadline)
                async with self._admission.acquire(first.knowledge_scope.canonical_bytes(), deadline=deadline):
                    results = await read_related_history_v1(
                        requests[:count], catalog=self._catalog, deadline_boottime_ns=deadline,
                    )
                now = self._require_current_call(first.user_access_snapshot, first.caller_deadline, deadline)
                if any(result.authorization_expiry is not None and now >= result.authorization_expiry
                       for result in results):
                    return ()
                return results
        except (KnowledgeQueryFailure, KnowledgeContractError, ValueError, TypeError, KeyError, TimeoutError):
            # 原入口按原截止区分容量、权限和完整性。一次集合故障不能生成任何组的允许结论。
            return ()

    async def reauthorize(
        self,
        request: FinalizationReauthorizationRequestV1
        | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
    ) -> KnowledgeReauthorizationResultV1:
        """同一端口的元数据复核，不复用查询许可，也不读取正文或调用模型。

        参数:
            request（FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1 |
                CommitRecoveryReauthorizationRequestV1）表示同一端口闭集中的完整本次请求，身份和原截止不得重写。

        返回:
            KnowledgeReauthorizationResultV1: 本次独立元数据复核后的完整中立授权结果。
        """
        if type(request) not in {
            FinalizationReauthorizationRequestV1,
            HistoryReauthorizationRequestV1,
            CommitRecoveryReauthorizationRequestV1,
        }:
            raise TypeError("reauthorization requires an explicit neutral request")
        deadline = min(
            request.caller_deadline.deadline_boottime_ns,
            self._boottime() + KNOWLEDGE_METADATA_DEADLINE_MS_V1 * 1_000_000,
        )
        failure_reason = None
        try:
            async with asyncio.timeout(
                self._remaining(deadline, KNOWLEDGE_METADATA_DEADLINE_MS_V1)
            ):
                if self._utc() >= request.caller_deadline.expires_at:
                    raise TimeoutError
                require_query_snapshot_v1(request.user_access_snapshot, self._utc())
                if not self._use_policy.allows(request.knowledge_scope.use_context):
                    result = reauthorization_denied_v1(
                        request, status=KnowledgeReauthorizationStatus.TEMPORARILY_DENIED, observed_at=self._utc(),
                    )
                else:
                    async with self._admission.acquire(request.knowledge_scope.canonical_bytes(), deadline=deadline):
                        result = await reauthorize_query_metadata_v1(
                            request, catalog=self._catalog, deadline_boottime_ns=deadline
                        )
                result.verify_for(request)
                # 历史读取只核当前元数据；允许新写时还须核对查询部署身份。
                if result.status is KnowledgeReauthorizationStatus.ALLOWED and (
                    type(request) is FinalizationReauthorizationRequestV1
                    or (type(request) is CommitRecoveryReauthorizationRequestV1 and self._utc() < request.commit_by)
                ):
                    await self._verification.verify(request.knowledge_scope, deadline_boottime_ns=deadline)
            # 已确认拒绝及完整性故障保留原结果，不因局部截止获得重试资格。
            if result.status in {
                KnowledgeReauthorizationStatus.TEMPORARILY_DENIED,
                KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE,
                KnowledgeReauthorizationStatus.INTEGRITY_ERROR,
            }:
                return result
            now = self._require_current_call(request.user_access_snapshot, request.caller_deadline, deadline)
            if result.authorization_expiry is not None and now >= result.authorization_expiry:
                raise TimeoutError
            return result
        except (KnowledgeContractError, ValueError, TypeError, KeyError):
            status = KnowledgeReauthorizationStatus.INTEGRITY_ERROR
        except KnowledgeQueryFailure as error:
            status = (KnowledgeReauthorizationStatus.INTEGRITY_ERROR
                      if error.reason is KnowledgeResultReason.INTEGRITY_FAILED
                      else KnowledgeReauthorizationStatus.UNAVAILABLE)
            if error.reason in {KnowledgeResultReason.RESOURCE_SATURATED, KnowledgeResultReason.DEADLINE_EXHAUSTED}:
                failure_reason = error.reason
        except TimeoutError:
            status = KnowledgeReauthorizationStatus.UNAVAILABLE
            failure_reason = KnowledgeResultReason.DEADLINE_EXHAUSTED
        except Exception:
            status = KnowledgeReauthorizationStatus.UNAVAILABLE
        if status is KnowledgeReauthorizationStatus.UNAVAILABLE:
            # 暂时失败仍核原时限和快照；完整性失败不转换为可重试结果。
            try:
                self._require_current_call(request.user_access_snapshot, request.caller_deadline, deadline)
            except KnowledgeQueryFailure as error:
                failure_reason = error.reason if error.reason is KnowledgeResultReason.DEADLINE_EXHAUSTED else None
        return reauthorization_denied_v1(
            request, status=status, observed_at=self._utc(), failure_reason=failure_reason,
        )

    async def query(
        self,
        request: KnowledgeQueryRequest,
        *,
        observation: QueryObservationCollectorV1 | None = None,
    ) -> KnowledgeQueryEnvelopeV1:
        """从进入函数即扣除原调用预算；按合同映射查询失败，不暴露内部命中。

        参数:
            request（KnowledgeQueryRequest）表示同一端口闭集中的完整本次请求，身份和原截止不得重写。
            observation（QueryObservationCollectorV1 | None）表示离线装配独占的进程内观察，生产包装不接此参数。

        返回:
            KnowledgeQueryEnvelopeV1: 六值查询结果及对应的完整材料、内容重核依据，不含存储副作用。
        """
        if type(request) is not KnowledgeQueryRequest:
            raise TypeError("knowledge query requires the immutable request")
        execution = _Execution(observation=observation)
        received = self._boottime()
        deadline = min(
            request.caller_deadline.deadline_boottime_ns,
            received + KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["total_deadline_milliseconds"] * 1_000_000,
        )
        try:
            if deadline <= received or self._utc() >= request.caller_deadline.expires_at:
                raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED)
            async with asyncio.timeout((deadline - received) / 1_000_000_000):
                thresholds = await self._require_entry(request, deadline)
                scope = request.knowledge_scope
                async with self._admission.acquire(scope.canonical_bytes(), deadline=deadline):
                    result = await self._execute(request, execution, thresholds, deadline)
        except TimeoutError:
            result = _result(request, execution.plan, KnowledgeResultReason.DEADLINE_EXHAUSTED)
        except KnowledgeQueryFailure as error:
            result = _result(request, execution.plan, error.reason, missing_active_version=error.missing_active_version)
        except (KnowledgeContractError, ValueError, OSError):
            result = _result(request, execution.plan, KnowledgeResultReason.INTEGRITY_FAILED)

        # 成功、证据及暂时不可用均核原时限；已确认拒绝或完整性故障不改写为可恢复超时。
        try:
            result.verify_request(request)
            if result.result.status is not KnowledgeResultStatus.POLICY_BLOCKED and result.result.reason not in {
                KnowledgeResultReason.INTEGRITY_FAILED, KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED,
            }:
                now = self._require_current_call(
                    request.current_user_access_snapshot, request.caller_deadline, deadline,
                )
                if (result.finalization_basis is not None and execution.authorization_expires_at is not None
                        and now >= execution.authorization_expires_at):
                    raise KnowledgeQueryFailure(KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE)
        except TimeoutError:
            result = _result(request, execution.plan, KnowledgeResultReason.DEADLINE_EXHAUSTED)
        except KnowledgeQueryFailure as error:
            result = _result(request, execution.plan, error.reason)
        except (KnowledgeContractError, ValueError, OSError):
            result = _result(request, execution.plan, KnowledgeResultReason.INTEGRITY_FAILED)
        return result

    async def _execute(
        self,
        request: KnowledgeQueryRequest,
        execution: _Execution,
        thresholds: QuerySufficiencyThresholdsV1 | None,
        deadline: int,
    ) -> KnowledgeQueryEnvelopeV1:
        """同一只读事务贯穿元数据读取，正文前和返回前各用新事务核现态。"""
        async with self._catalog.session(deadline_boottime_ns=deadline) as session:
            async with asyncio.timeout(
                self._remaining(deadline, KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["plan_preflight_milliseconds"])
            ):
                preflight = await session.preflight(request.knowledge_scope)
                plan = self._form_plan(request, preflight, deadline)
                route, identifiers = plan.route, plan.identifier_values
                execution.plan = plan
                if execution.observation is not None:
                    execution.observation.plan = plan
                    execution.observation.events.append(
                        QueryObservationEventV1(
                            QueryObservationStageV1.PLAN_FORMED,
                            self._boottime(),
                        )
                    )
                relations = QueryRelationsV1()
                relations.add(preflight.records)
            channels: QueryChannelsV1 | None = None
            aliases: tuple[QueryCatalogRecordV1, ...] = ()
            async with asyncio.timeout(self._remaining(deadline, plan.budgets.retrieval_milliseconds)):
                if route is KnowledgeQueryRoute.HYBRID:
                    channels = await self._index.retrieve(plan, collection_ref=preflight.collection_ref)
                    ranked = fuse_query_channels_v1(channels.lexical, channels.dense)
                    if execution.observation is not None:
                        execution.observation.ranked = ranked
                        execution.observation.events.append(
                            QueryObservationEventV1(
                                QueryObservationStageV1.RANKING_OBSERVED,
                                self._boottime(),
                            )
                        )
                else:
                    aliases = tuple(
                        [
                            row
                            async for row in session.aliases(plan, identifiers[0], request.current_user_access_snapshot)
                        ]
                    )
                    ranked = ()
            async with asyncio.timeout(self._remaining(deadline, plan.budgets.relations_acl_content_milliseconds)):
                relations.add(tuple([row async for row in session.governance(plan)]))
                relations.verify_freshness(plan)
                if execution.observation is not None:
                    execution.observation.sufficiency = replace(
                        execution.observation.sufficiency,
                        freshness_allowed=True,
                    )
                if route is KnowledgeQueryRoute.EXACT_IDENTIFIER:
                    exact = await self._exact(request, session, plan, aliases, relations, execution)
                    if isinstance(exact, KnowledgeQueryEnvelopeV1):
                        await self._catalog.require_unchanged(plan)
                        return exact
                    ranked, decisions = exact
                else:
                    evidence_refs = tuple(candidate.hit.evidence_unit_ref for candidate in ranked)
                    relations.add(
                        tuple(
                            [
                                row
                                async for row in session.relations(plan, evidence_refs=evidence_refs, material_refs=())
                            ]
                        )
                    )
                    decisions = relations.authorize_materials(
                        plan=plan,
                        snapshot=request.current_user_access_snapshot,
                        material_refs=tuple(sorted({candidate.hit.material_ref for candidate in ranked})),
                    )
                execution.authorization_expires_at = min(
                    (item.expires_at for item in decisions if item.allowed), default=None,
                )
                if execution.observation is not None:
                    execution.observation.records = relations.records
                    if route is KnowledgeQueryRoute.HYBRID:
                        execution.observation.events.append(
                            QueryObservationEventV1(
                                QueryObservationStageV1.MATERIALS_AUTHORIZED,
                                self._boottime(),
                                tuple(item.material_ref for item in decisions),
                                tuple(item.material_ref for item in decisions if item.allowed),
                            )
                        )
                relation_digest = query_records_digest_v1(relations.records)
                relevant_materials = {candidate.hit.material_ref for candidate in ranked}
                allowed = tuple(item for item in decisions if item.allowed and item.material_ref in relevant_materials)
                conflict_groups = _relevant_conflict_groups(allowed)
                conflict_present = bool(conflict_groups)
                authorization = relations.authorize_content(
                    plan=plan,
                    attempt_ref=preflight.attempt_ref,
                    snapshot=request.current_user_access_snapshot,
                    utc_now=self._utc,
                    decisions=decisions,
                    candidates=tuple(candidate.hit for candidate in ranked),
                )
                if execution.observation is not None:
                    execution.observation.sufficiency = replace(
                        execution.observation.sufficiency,
                        required_relations_complete=True,
                        conflict_absent=not conflict_present,
                    )
                    execution.observation.events.append(
                        QueryObservationEventV1(
                            QueryObservationStageV1.CONTENT_AUTHORIZED,
                            self._boottime(),
                            authorization.checked_material_refs,
                            tuple(item.material_ref for item in decisions if item.allowed),
                            authorization.content_bindings,
                        )
                    )
                try:
                    await self._catalog.require_unchanged(plan)
                    content: dict[str, str] = {}
                    # 全批许可已经产生；单元读取不会在过程中扩展授权集合。
                    for binding in authorization.content_bindings:
                        with measure_knowledge_read("body_read"):
                            content[binding.evidence_unit_ref] = self._content.read(
                                authorization=authorization, plan=plan, binding=binding
                            )
                        if execution.observation is not None:
                            execution.observation.events.append(
                                QueryObservationEventV1(
                                    QueryObservationStageV1.CONTENT_READ,
                                    self._boottime(),
                                    content_bindings=(binding,),
                                )
                            )
                        await asyncio.sleep(0)
                    bindings = authorization.content_bindings
                    checked = authorization.checked_material_refs
                finally:
                    authorization.invalidate()
            async with asyncio.timeout(self._remaining(deadline, plan.budgets.packing_milliseconds)):
                packed = pack_query_evidence_v1(
                    plan=plan,
                    ranked=ranked,
                    decisions=decisions,
                    relations=relations,
                    content=content,
                    tokenizer=self._tokenizer,
                )
                if execution.observation is not None:
                    execution.observation.events.append(
                        QueryObservationEventV1(
                            QueryObservationStageV1.PACKING_COMPLETED,
                            self._boottime(),
                        )
                    )
                packed_units = (
                    frozenset(item.evidence_unit_ref for item in packed.bundle.evidence)
                    if packed.bundle is not None
                    else frozenset()
                )
                source_conflicts = (
                    _source_conflicts(
                        conflict_groups,
                        ranked,
                        allowed,
                        relations,
                        bindings,
                        preferred_evidence_units=packed_units,
                    )
                    if conflict_present
                    else ()
                )
                packed_candidates = (
                    {(item.material_ref, item.evidence_unit_ref) for item in packed.bundle.evidence}
                    if packed.bundle is not None
                    else set()
                )
                conflict_evidence_complete = bool(packed.bundle) and all(
                    (candidate.material_ref, candidate.evidence_unit_ref) in packed_candidates
                    for group in source_conflicts
                    for candidate in group.candidates
                )
                features = _sufficiency_features(
                    ranked,
                    allowed,
                    packed,
                    route=route,
                    conflict_absent=not conflict_present,
                )
                if execution.observation is not None:
                    execution.observation.sufficiency = features
                sufficient = packed.bundle is not None and (
                    not packed.boundary_excluded and not conflict_present
                    if route is KnowledgeQueryRoute.EXACT_IDENTIFIER
                    else _hybrid_sufficient(features, thresholds)
                )
                if conflict_present:
                    if not conflict_evidence_complete or packed.bundle is None:
                        basis = KnowledgeFinalizationBasisV1(plan, checked, bindings, ())
                        await self._catalog.require_unchanged(plan)
                        return _result(
                            request,
                            plan,
                            KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED,
                            relations=relation_digest,
                            basis=basis,
                            source_conflicts=source_conflicts,
                            conflict_evidence_complete=False,
                        )
                elif not sufficient:
                    reason = KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE
                    allowed_materials = {decision.material_ref for decision in allowed}
                    available = tuple(item for item in ranked if item.hit.material_ref in allowed_materials)
                    if packed.boundary_excluded and (
                        route is KnowledgeQueryRoute.EXACT_IDENTIFIER
                        or thresholds is None
                        or thresholds.accepts_cosine(_candidate_scores(available)[1])
                    ):
                        reason = KnowledgeResultReason.PACKING_BUDGET_EXHAUSTED
                    elif (
                        channels is not None
                        and (channels.lexical_truncated or channels.dense_truncated)
                        and (
                            thresholds is None
                            or not channels.dense
                            or thresholds.accepts_cosine(
                                Decimal(str(max(hit.score for hit in channels.dense))),
                            )
                        )
                    ):
                        # 原始稠密窗口的最高分也不达标时，不能把数量截断误报为拒绝原因。
                        reason = KnowledgeResultReason.RETRIEVAL_BUDGET_EXHAUSTED
                    await self._catalog.require_unchanged(plan)
                    return _result(request, plan, reason, relations=relation_digest)
                assert packed.bundle is not None
                generation = GroundedGenerationInputV1(
                    plan.query_text,
                    packed.bundle,
                    self._numeric.extract(
                        packed.bundle, native_sources=_native_source_bindings(packed.bundle, relations)
                    ),
                )
                basis = KnowledgeFinalizationBasisV1(plan, checked, bindings, ())
                await self._catalog.require_unchanged(plan)
                return _result(
                    request,
                    plan,
                    KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED
                    if conflict_present else KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE,
                    relations=relation_digest,
                    bundle=packed.bundle,
                    generation=generation,
                    basis=basis,
                    source_conflicts=source_conflicts,
                    conflict_evidence_complete=conflict_present and conflict_evidence_complete,
                )

    async def _exact(
        self,
        request: KnowledgeQueryRequest,
        session: QueryCatalogSessionPort,
        plan: KnowledgeQueryPlan,
        aliases: tuple[QueryCatalogRecordV1, ...],
        relations: QueryRelationsV1,
        execution: _Execution,
    ) -> KnowledgeQueryEnvelopeV1 | tuple[tuple[QueryRankedCandidateV1, ...], tuple[QueryMaterialDecisionV1, ...]]:
        """预筛后逐材料独立授权，再按来源、版本与规范文档归组判定数量。"""
        if len(aliases) > 20:
            raise KnowledgeQueryFailure(KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED)
        relations.add(aliases)
        identifier_type = identifier_type_v1(plan.identifier_values[0])
        if identifier_type is None:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        alias_by_material: dict[str, QueryCatalogRecordV1] = {}
        for record in aliases:
            alias = record.to_object()
            if (
                alias.get("identifier_type") != identifier_type
                or alias.get("normalized_value") != plan.identifier_values[0]
            ):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            material = query_text_field_v1(alias, "material_ref")
            if material in alias_by_material:
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            alias_by_material[material] = record
        materials = tuple(sorted(alias_by_material))
        relations.add(tuple([row async for row in session.relations(plan, evidence_refs=(), material_refs=materials)]))
        decisions = relations.authorize_materials(
            plan=plan, snapshot=request.current_user_access_snapshot, material_refs=materials
        )
        material_event_index: int | None = None
        if execution.observation is not None:
            execution.observation.records = relations.records
            material_event_index = len(execution.observation.events)
            execution.observation.events.append(
                QueryObservationEventV1(
                    QueryObservationStageV1.MATERIALS_AUTHORIZED,
                    self._boottime(),
                    materials,
                    tuple(item.material_ref for item in decisions if item.allowed),
                )
            )
        if any(
            not item.allowed or (plan.source_refs and item.source_ref not in plan.source_refs) for item in decisions
        ):
            # SQL 预筛与规范 ACL 独立判定冲突，不把损坏的预筛解释为普通未命中。
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        qualifiers = query_public_qualifiers_v1(plan.query_text)
        selected = tuple(
            item
            for item in decisions
            if qualifiers is None
            or qualifiers
            == (
                query_text_field_v1(item.version_record.to_object(), "citation_source_label"),
                query_text_field_v1(item.version_record.to_object(), "citation_version_label"),
            )
        )
        # 同一规范文档可在多个材料重复出现编号；公开选项按真实文档身份去重。
        selected_by_document: dict[tuple[str, str, str], QueryMaterialDecisionV1] = {}
        for item in selected:
            document = query_text_field_v1(item.material_record.to_object(), "canonical_document_ref")
            selected_by_document.setdefault((item.source_ref, item.source_version_ref, document), item)
        selected_documents = tuple(selected_by_document.values())
        if not selected_documents:
            return _result(
                request,
                plan,
                KnowledgeResultReason.EXACT_IDENTIFIER_NOT_FOUND,
                relations=query_records_digest_v1(relations.records),
            )
        if len(selected_documents) > 1:
            options: list[AuthorizedDisambiguationOptionV1] = []
            bindings: list[KnowledgeDisambiguationBindingV1] = []
            submissions: set[str] = set()
            for index, item in enumerate(selected_documents, 1):
                version = item.version_record.to_object()
                alias_record = alias_by_material[item.material_ref]
                if alias_record.to_object().get("source_version_ref") != item.source_version_ref:
                    raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
                label = query_text_field_v1(version, "citation_source_label")
                qualifier = query_text_field_v1(version, "citation_version_label")
                submission = qualified_identifier_text_v1(
                    plan.identifier_values[0],
                    label,
                    qualifier,
                    question_text=plan.query_text,
                )
                if submission is None or submission in submissions:
                    return _result(
                        request,
                        plan,
                        KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE,
                        relations=query_records_digest_v1(relations.records),
                    )
                submissions.add(submission)
                options.append(AuthorizedDisambiguationOptionV1(index, f"choice-{index}", label, qualifier, submission))
                bindings.append(
                    KnowledgeDisambiguationBindingV1(
                        index,
                        f"choice-{index}",
                        item.source_ref,
                        item.source_version_ref,
                        item.material_ref,
                        alias_record.record_ref,
                    )
                )
            execution.authorization_expires_at = min(item.expires_at for item in decisions)
            return _result(
                request,
                plan,
                KnowledgeResultReason.AUTHORIZED_IDENTIFIER_AMBIGUOUS,
                relations=query_records_digest_v1(relations.records),
                options=tuple(options),
                basis=KnowledgeFinalizationBasisV1(plan, materials, (), tuple(bindings)),
            )
        # 所选文档的代表别名材料用于定位原文档；同文档其余材料的 ACL 须逐项独立核验。
        chosen = selected_documents[0]
        document_ref = query_text_field_v1(chosen.material_record.to_object(), "canonical_document_ref")
        document_rows = tuple([row async for row in session.document_members(plan, chosen.material_ref)])
        if any(row.record_kind not in {"material", "evidence_unit"} for row in document_rows):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        document_materials = tuple(row for row in document_rows if row.record_kind == "material")
        evidence = tuple(row for row in document_rows if row.record_kind == "evidence_unit")
        if len(document_materials) > 20 or len(evidence) > 20:
            raise KnowledgeQueryFailure(KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED)
        if not evidence:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if len({row.record_ref for row in document_materials}) != len(document_materials) or len(
            {row.record_ref for row in evidence}
        ) != len(evidence):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        document_material_refs = {row.record_ref for row in document_materials}
        evidence_materials = {query_text_field_v1(row.to_object(), "material_ref") for row in evidence}
        if (
            chosen.material_ref not in document_material_refs
            or chosen.material_ref not in evidence_materials
            or not evidence_materials <= document_material_refs
        ):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        all_materials = tuple(sorted(set(materials) | document_material_refs))
        if len(all_materials) > 20:
            raise KnowledgeQueryFailure(KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED)
        relations.add(document_rows)
        new_materials = tuple(sorted(document_material_refs - set(materials)))
        if new_materials:
            relations.add(
                tuple(
                    [
                        row
                        async for row in session.relations(
                            plan,
                            evidence_refs=(),
                            material_refs=new_materials,
                        )
                    ]
                )
            )
            decisions = tuple(sorted(
                (*decisions, *relations.authorize_materials(
                    plan=plan, snapshot=request.current_user_access_snapshot, material_refs=new_materials,
                )),
                key=lambda item: item.material_ref,
            ))
        if execution.observation is not None:
            assert material_event_index is not None
            # 早退保留别名阶段的真实事件；整文档判权后只观察完整材料范围一次。
            execution.observation.events[material_event_index] = QueryObservationEventV1(
                QueryObservationStageV1.MATERIALS_AUTHORIZED,
                self._boottime(),
                all_materials,
                tuple(item.material_ref for item in decisions if item.allowed),
            )
        for item in decisions:
            if item.material_ref in document_material_refs and (
                item.source_ref != chosen.source_ref
                or item.source_version_ref != chosen.source_version_ref
                or query_text_field_v1(item.material_record.to_object(), "canonical_document_ref") != document_ref
            ):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if any(not item.allowed for item in decisions if item.material_ref in document_material_refs):
            # 无法知道问题事实落在哪个被拒材料，整份文档不能以部分证据宣称充分。
            return _result(
                request,
                plan,
                KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE,
                relations=query_records_digest_v1(relations.records),
            )
        ranked = tuple(
            QueryRankedCandidateV1(evidence_hit_from_catalog_v1(row), None, None, index, exact_rank=1)
            for index, row in enumerate(evidence, 1)
        )
        if execution.observation is not None:
            execution.observation.ranked = ranked
            execution.observation.records = relations.records
            execution.observation.events.append(
                QueryObservationEventV1(
                    QueryObservationStageV1.RANKING_OBSERVED,
                    self._boottime(),
                )
            )
        return ranked, decisions

    async def prepare_gold_generation(
        self,
        request: KnowledgeQueryRequest,
        targets: tuple[QueryCandidateBusinessIdentityV1, ...],
        *,
        observation: QueryObservationCollectorV1 | None = None,
    ) -> GoldGenerationPreparationV1:
        """离线固定目标只读装配金证据，不检索、不接标准答案、不形成业务 QueryResult。

        参数:
            request（KnowledgeQueryRequest）表示当前真实快照、原问题、范围和截止。
            targets（tuple[QueryCandidateBusinessIdentityV1, ...]）表示冻结 fixture 指向的完整业务定位约束。
            observation（QueryObservationCollectorV1 | None）表示本次独占的原事件容器，失败也保留实际已发生阶段。

        返回:
            GoldGenerationPreparationV1: 全部目标真实获授权且完整装包后的原生成输入和非授权依据。
        """
        if type(request) is not KnowledgeQueryRequest:
            raise TypeError("gold preparation requires the immutable request")
        if (
            type(targets) is not tuple
            or not 1 <= len(targets) <= 20
            or any(type(item) is not QueryCandidateBusinessIdentityV1 for item in targets)
            or len(set(targets)) != len(targets)
        ):
            raise KnowledgeQueryFailure(KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED)
        received = self._boottime()
        deadline = min(
            request.caller_deadline.deadline_boottime_ns,
            received + KNOWLEDGE_METADATA_DEADLINE_MS_V1 * 1_000_000,
        )
        if deadline <= received or self._utc() >= request.caller_deadline.expires_at:
            raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED)
        async with asyncio.timeout(
            self._remaining(deadline, KNOWLEDGE_METADATA_DEADLINE_MS_V1)
        ):
            await self._require_entry(request, deadline)
            async with (
                self._admission.acquire(request.knowledge_scope.canonical_bytes(), deadline=deadline),
                self._catalog.session(deadline_boottime_ns=deadline) as session,
            ):
                async with asyncio.timeout(
                    self._remaining(deadline, KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["plan_preflight_milliseconds"])
                ):
                    preflight = await session.preflight(request.knowledge_scope)
                    plan = self._form_plan(request, preflight, deadline)
                    if any(item.space_ref != plan.space_ref for item in targets) or (
                        bool(plan.source_refs) and any(item.source_ref not in plan.source_refs for item in targets)
                    ):
                        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
                    events = [] if observation is None else observation.events
                    if observation is not None:
                        observation.plan = plan
                    events.append(QueryObservationEventV1(QueryObservationStageV1.PLAN_FORMED, self._boottime()))
                async with asyncio.timeout(
                    self._remaining(deadline, KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["relations_acl_content_milliseconds"])
                ):
                    relations = QueryRelationsV1()
                    relations.add(preflight.records)
                    relations.add(tuple([row async for row in session.governance(plan)]))
                    relations.verify_freshness(plan)
                    materials = tuple(sorted({item.material_ref for item in targets}))
                    relations.add(
                        tuple(
                            [
                                row
                                async for row in session.relations(
                                    plan,
                                    evidence_refs=(),
                                    material_refs=materials,
                                )
                            ]
                        )
                    )
                    decisions = relations.authorize_materials(
                        plan=plan,
                        snapshot=request.current_user_access_snapshot,
                        material_refs=materials,
                    )
                    events.append(
                        QueryObservationEventV1(
                            QueryObservationStageV1.MATERIALS_AUTHORIZED,
                            self._boottime(),
                            materials,
                            tuple(item.material_ref for item in decisions if item.allowed),
                        )
                    )
                    if any(not item.allowed for item in decisions):
                        raise KnowledgeQueryFailure(KnowledgeResultReason.NO_ACCEPTABLE_EVIDENCE_BUNDLE)
                    selected: dict[QueryCandidateBusinessIdentityV1, QueryIndexHitV1] = {}
                    for material in materials:
                        rows = tuple([row async for row in session.material_evidence(plan, material)])
                        if len(rows) > 20:
                            raise KnowledgeQueryFailure(KnowledgeResultReason.REQUIRED_RELATIONS_LIMIT_EXCEEDED)
                        relations.add(rows)
                        for row in rows:
                            hit = evidence_hit_from_catalog_v1(row)
                            identity = query_candidate_business_identity_v1(plan, hit, relations)
                            if identity in targets:
                                if identity in selected:
                                    raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
                                selected[identity] = hit
                    if len(selected) != len(targets):
                        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
                    hits = tuple(selected[item] for item in targets)
                    if len({item.evidence_unit_ref for item in hits}) != len(hits):
                        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
                    authorization = relations.authorize_content(
                        plan=plan,
                        attempt_ref=preflight.attempt_ref,
                        decisions=decisions,
                        candidates=hits,
                        snapshot=request.current_user_access_snapshot,
                        utc_now=self._utc,
                    )
                    events.append(
                        QueryObservationEventV1(
                            QueryObservationStageV1.CONTENT_AUTHORIZED,
                            self._boottime(),
                            authorization.checked_material_refs,
                            materials,
                            authorization.content_bindings,
                        )
                    )
                    try:
                        await self._catalog.require_unchanged(plan)
                        content = {}
                        for binding in authorization.content_bindings:
                            with measure_knowledge_read("body_read"):
                                content[binding.evidence_unit_ref] = self._content.read(
                                    authorization=authorization,
                                    plan=plan,
                                    binding=binding,
                                )
                            events.append(
                                QueryObservationEventV1(
                                    QueryObservationStageV1.CONTENT_READ,
                                    self._boottime(),
                                    content_bindings=(binding,),
                                )
                            )
                            await asyncio.sleep(0)
                        basis = KnowledgeFinalizationBasisV1(
                            plan,
                            authorization.checked_material_refs,
                            authorization.content_bindings,
                            (),
                        )
                    finally:
                        authorization.invalidate()
                async with asyncio.timeout(
                    self._remaining(deadline, KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["packing_milliseconds"])
                ):
                    packed = pack_gold_evidence_v1(
                        plan=plan,
                        candidates=hits,
                        decisions=decisions,
                        relations=relations,
                        content=content,
                        tokenizer=self._tokenizer,
                    )
                    if packed.bundle is None or packed.boundary_excluded or len(packed.bundle.evidence) != len(targets):
                        raise KnowledgeQueryFailure(KnowledgeResultReason.PACKING_BUDGET_EXHAUSTED)
                    events.append(QueryObservationEventV1(QueryObservationStageV1.PACKING_COMPLETED, self._boottime()))
                    generation = GroundedGenerationInputV1(
                        request.query_text,
                        packed.bundle,
                        self._numeric.extract(
                            packed.bundle,
                            native_sources=_native_source_bindings(
                                packed.bundle,
                                relations,
                            ),
                        ),
                    )
                    await self._catalog.require_unchanged(plan)
                    result = GoldGenerationPreparationV1(
                        request,
                        generation,
                        basis,
                        query_records_digest_v1(relations.records),
                        tuple(events),
                        tuple(query_candidate_business_identity_v1(plan, hit, relations) for hit in hits),
                    )

        now = self._require_current_call(request.current_user_access_snapshot, request.caller_deadline, deadline)
        if any(now >= decision.expires_at for decision in decisions):
            raise KnowledgeQueryFailure(KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE)
        return result

    def _require_current_call(
        self,
        snapshot: CurrentUserAccessSnapshotV1,
        caller_deadline: KnowledgeCallerDeadlineV1,
        deadline: int,
    ) -> datetime:
        """核原时限及快照，覆盖同步工作跨过异步计时器的情况。

        参数:
            snapshot（CurrentUserAccessSnapshotV1）表示本次原成员访问快照，不重新签发或延长有效期。
            caller_deadline（KnowledgeCallerDeadlineV1）表示原应用调用的 UTC 与单调截止。
            deadline（int）表示入口从原调用收紧后的 BOOTTIME 截止，不按出口重建预算。

        返回:
            datetime: 已通过原截止和成员访问快照检查的同一次 UTC 观测。
        """
        now = self._utc()
        if self._boottime() >= deadline or now >= caller_deadline.expires_at:
            raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED)
        require_query_snapshot_v1(snapshot, now)
        return now

    async def _require_entry(
        self,
        request: KnowledgeQueryRequest,
        deadline: int,
    ) -> QuerySufficiencyThresholdsV1 | None:
        """计划和正文访问前核用途、部署、当前身份与输入大小，不从问题措辞推断版本许可。"""
        if not self._use_policy.allows(request.knowledge_scope.use_context):
            raise KnowledgeQueryFailure(KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED)
        thresholds = await self._verification.verify(request.knowledge_scope, deadline_boottime_ns=deadline)
        snapshot = request.current_user_access_snapshot
        require_query_snapshot_v1(snapshot, self._utc())
        scope = request.knowledge_scope
        if not knowledge_scope_accessible_v1(scope, snapshot.organization_context_ref, snapshot.effective_scope_refs):
            raise KnowledgeQueryFailure(KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE)
        if self._tokenizer.count_tokens(request.query_text) > self._query_max_tokens:
            raise KnowledgeQueryFailure(KnowledgeResultReason.QUERY_TOO_LONG)
        return thresholds

    def _form_plan(
        self,
        request: KnowledgeQueryRequest,
        preflight: QueryPreflightV1,
        deadline: int,
    ) -> KnowledgeQueryPlan:
        """用原请求和真实数据库事务时间形成同一绑定计划，不从 Gold 资料指定路由或时间。"""
        route, identifiers = classify_query_route_v1(request.query_text)
        remaining_ms = max(0, (deadline - self._boottime()) // 1_000_000)
        plan = KnowledgeQueryPlan(
            request_digest=request.request_digest,
            query_text=request.query_text,
            knowledge_scope=request.knowledge_scope,
            user_access_snapshot_digest=request.current_user_access_snapshot.canonical_digest,
            space_ref=preflight.space_ref,
            access_revision=preflight.access_revision,
            route=route,
            identifier_values=identifiers,
            effective_time=preflight.observed_at,
            knowledge_version_ref=preflight.knowledge_version_ref,
            freshness_snapshot_ref=preflight.freshness_snapshot_ref,
            budgets=KnowledgeQueryBudgetsV1(
                **{
                    name: min(KNOWLEDGE_QUERY_RESOURCE_POLICY_V1[name], remaining_ms)
                    for name in KnowledgeQueryBudgetsV1.__dataclass_fields__
                },
            ),
            deadline_boottime_ns=deadline,
            source_refs=request.source_refs,
            material_refs_filter=request.material_refs_filter,
        )
        if (
            request.expected_knowledge_version_ref is not None
            and plan.knowledge_version_ref != request.expected_knowledge_version_ref
        ):
            raise KnowledgeQueryFailure(KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED)
        plan.verify_request(request)
        require_query_snapshot_v1(request.current_user_access_snapshot, plan.effective_time)
        return plan

    def _remaining(self, deadline: int, ceiling_ms: int) -> float:
        """阶段上限仅收紧原截止，不让重入或子操作重建一轮完整预算。"""
        remaining = min(deadline - self._boottime(), ceiling_ms * 1_000_000)
        if remaining <= 0:
            raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED)
        return remaining / 1_000_000_000


def _relevant_conflict_groups(
    decisions: tuple[QueryMaterialDecisionV1, ...],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """返回本次相关且获授权的冲突组引用与版本；无权和无关版本不进入结果。"""
    groups: dict[str, set[str]] = {}
    for item in decisions:
        group = item.version_record.to_object().get("conflict_group_ref")
        if group is not None:
            if not isinstance(group, str):
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            groups.setdefault(group, set()).add(item.source_version_ref)
    return tuple(
        (group_ref, tuple(sorted(versions))) for group_ref, versions in sorted(groups.items()) if len(versions) >= 2
    )


def _source_conflicts(
    groups: tuple[tuple[str, tuple[str, ...]], ...],
    ranked: tuple[QueryRankedCandidateV1, ...],
    allowed: tuple[QueryMaterialDecisionV1, ...],
    relations: QueryRelationsV1,
    content_bindings: tuple[KnowledgeContentBindingV1, ...],
    *,
    preferred_evidence_units: frozenset[str] = frozenset(),
) -> tuple[KnowledgeSourceConflictV1, ...]:
    """为每个有权冲突版本选取排名靠前的原文定位，保留同次授权绑定。"""
    decisions = {item.material_ref: item for item in allowed}
    authorized_units = {(item.material_ref, item.evidence_unit_ref) for item in content_bindings}
    result: list[KnowledgeSourceConflictV1] = []
    for group_ref, version_refs in groups:
        selected: dict[str, KnowledgeConflictCandidateV1] = {}
        selected_is_preferred: set[str] = set()
        for ranked_candidate in ranked:
            hit = ranked_candidate.hit
            decision = decisions.get(hit.material_ref)
            if (
                decision is None
                or decision.source_version_ref not in version_refs
                or (hit.material_ref, hit.evidence_unit_ref) not in authorized_units
            ):
                continue
            is_preferred = hit.evidence_unit_ref in preferred_evidence_units
            if decision.source_version_ref in selected and (
                not is_preferred or decision.source_version_ref in selected_is_preferred
            ):
                continue
            material = decision.material_record.to_object()
            version = decision.version_record.to_object()
            unit = relations.get("evidence_unit", hit.evidence_unit_ref).to_object()
            metadata = query_object_field_v1(material, "metadata")
            selected[decision.source_version_ref] = KnowledgeConflictCandidateV1(
                source_ref=decision.source_ref,
                source_version_ref=decision.source_version_ref,
                material_ref=hit.material_ref,
                evidence_unit_ref=hit.evidence_unit_ref,
                source_label=query_text_field_v1(version, "citation_source_label"),
                version_label=query_text_field_v1(version, "citation_version_label"),
                locator=material_segment_locator_v1(
                    metadata,
                    content_byte_range=query_object_field_v1(unit, "content_byte_range"),
                ),
            )
            if is_preferred:
                selected_is_preferred.add(decision.source_version_ref)
        if set(selected) != set(version_refs):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        result.append(
            KnowledgeSourceConflictV1(
                group_ref,
                tuple(selected[reference] for reference in version_refs),
            )
        )
    return tuple(result)


def _sufficiency_features(
    ranked: tuple[QueryRankedCandidateV1, ...],
    allowed: tuple[QueryMaterialDecisionV1, ...],
    packed: QueryPackedEvidenceV1,
    *,
    route: KnowledgeQueryRoute,
    conflict_absent: bool,
) -> QuerySufficiencyObservationV1:
    """原充分性节点一次计算真实特征；到此已完成关系、冲突及时效核验。"""
    if route is KnowledgeQueryRoute.EXACT_IDENTIFIER:
        return QuerySufficiencyObservationV1(
            required_relations_complete=True,
            packing_complete=packed.bundle is not None,
            conflict_absent=conflict_absent,
            freshness_allowed=True,
        )
    material_refs = {item.material_ref for item in allowed}
    candidates = tuple(item for item in ranked if item.hit.material_ref in material_refs)
    packed_refs = {item.evidence_unit_ref for item in packed.bundle.evidence} if packed.bundle is not None else set()
    scores = _candidate_scores(tuple(item for item in candidates if item.hit.evidence_unit_ref in packed_refs))
    return QuerySufficiencyObservationV1(
        len(candidates),
        sum(item.lexical_rank is not None and item.dense_rank is not None for item in candidates),
        *scores,
        packed.bundle.source_count if packed.bundle is not None else 0,
        True,
        packed.bundle is not None,
        conflict_absent,
        True,
    )


def _hybrid_sufficient(
    features: QuerySufficiencyObservationV1,
    thresholds: QuerySufficiencyThresholdsV1 | None,
) -> bool:
    """核对关系、装包、冲突和时效；提供评测阈值时同时核对最佳稠密相似度。"""
    return (
        features.required_relations_complete
        and features.packing_complete
        and features.conflict_absent
        and features.freshness_allowed
        and (thresholds is None or thresholds.accepts_cosine(features.best_dense_cosine))
    )


def _candidate_scores(
    candidates: tuple[QueryRankedCandidateV1, ...],
) -> tuple[Fraction | None, Decimal | None, int | None]:
    """计算融合名次分数与语义相关性；未装入的候选只用于判断装包是否导致拒绝。"""
    dense = tuple(item.hit.score for item in candidates if item.dense_rank is not None)
    lexical = tuple(item.lexical_rank for item in candidates if item.lexical_rank is not None)
    return (
        max((item.rrf_score for item in candidates), default=None),
        Decimal(str(max(dense))) if dense else None,
        min(lexical) if lexical else None,
    )


def _result(
    request: KnowledgeQueryRequest,
    plan: KnowledgeQueryPlan | None,
    reason: KnowledgeResultReason,
    *,
    relations: str | None = None,
    bundle: EvidenceBundle | None = None,
    generation: GroundedGenerationInputV1 | None = None,
    basis: KnowledgeFinalizationBasisV1 | None = None,
    options: tuple[AuthorizedDisambiguationOptionV1, ...] = (),
    source_conflicts: tuple[KnowledgeSourceConflictV1, ...] = (),
    conflict_evidence_complete: bool = False,
    missing_active_version: KnowledgeMissingActiveVersionV1 | None = None,
) -> KnowledgeQueryEnvelopeV1:
    """构造查询返回对象，核对原因、结果分类和可选证据的字段组合；公开内容不取自异常文本。"""
    return KnowledgeQueryEnvelopeV1(
        KnowledgeQueryResult(
            request.request_ref,
            plan.query_plan_digest if plan is not None else None,
            reason,
            options,
            relations,
            bundle,
            generation,
            source_conflict_groups=source_conflicts,
            conflict_evidence_complete=conflict_evidence_complete,
            missing_active_version=missing_active_version,
        ),
        basis,
    )


def _boottime_ns() -> int:
    """生产只使用含休眠时间的 Linux BOOTTIME，不以 wall clock 代替。"""
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


class _QueryAdmission:
    """每个查询核心最多四个活动调用、同范围两个；实例内等候最多十六个且不超过一秒。"""

    def __init__(self, boottime: Callable[[], int]) -> None:
        self._boottime = boottime
        self._condition = asyncio.Condition()
        self._waiting: deque[tuple[object, bytes]] = deque()
        self._active: dict[bytes, int] = {}

    @asynccontextmanager
    async def acquire(self, scope: bytes, *, deadline: int) -> AsyncIterator[None]:
        """范围到空间必须唯一；在任何数据库访问前用同一解析键执行等价的每空间限流。"""
        ticket = object()
        acquired = False
        try:
            async with self._condition:
                now = self._boottime()
                if now >= deadline:
                    raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED)
                if len(self._waiting) >= KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["queue_capacity"]:
                    raise KnowledgeQueryFailure(KnowledgeResultReason.RESOURCE_SATURATED)
                self._waiting.append((ticket, scope))
                queue_deadline = min(
                    deadline,
                    now + KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["queue_wait_milliseconds"] * 1_000_000,
                )
                remaining = (queue_deadline - self._boottime()) / 1_000_000_000
                try:
                    async with asyncio.timeout(remaining):
                        while True:
                            now = self._boottime()
                            if now >= queue_deadline:
                                raise KnowledgeQueryFailure(
                                    KnowledgeResultReason.DEADLINE_EXHAUSTED if now >= deadline
                                    else KnowledgeResultReason.RESOURCE_SATURATED,
                                )
                            eligible = next(
                                (
                                    item
                                    for item in self._waiting
                                    if self._active.get(item[1], 0)
                                    < KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["space_concurrency"]
                                ),
                                None,
                            )
                            if (
                                sum(self._active.values()) < KNOWLEDGE_QUERY_RESOURCE_POLICY_V1["global_concurrency"]
                                and eligible is not None
                                and eligible[0] is ticket
                            ):
                                self._waiting.remove((ticket, scope))
                                self._active[scope] = self._active.get(scope, 0) + 1
                                acquired = True
                                self._condition.notify_all()
                                break
                            await self._condition.wait()
                except TimeoutError as error:
                    reason = (
                        KnowledgeResultReason.DEADLINE_EXHAUSTED
                        if self._boottime() >= deadline
                        else KnowledgeResultReason.RESOURCE_SATURATED
                    )
                    raise KnowledgeQueryFailure(reason) from error
            yield
        finally:
            async with self._condition:
                if acquired:
                    remaining_active = self._active[scope] - 1
                    if remaining_active:
                        self._active[scope] = remaining_active
                    else:
                        del self._active[scope]
                elif (ticket, scope) in self._waiting:
                    self._waiting.remove((ticket, scope))
                self._condition.notify_all()


def _native_source_bindings(bundle: EvidenceBundle, relations: QueryRelationsV1) -> Mapping[str, tuple[str, str]]:
    """从已授权关系读取同材料的真实来源；正文不能自签媒体类型或文件身份。"""
    result: dict[str, tuple[str, str]] = {}
    for evidence in bundle.evidence:
        material = relations.get("material", evidence.material_ref).to_object()
        document = relations.get(
            "canonical_document", query_text_field_v1(material, "canonical_document_ref")
        ).to_object()
        identity = query_object_field_v1(document, "source_identity")
        if set(identity) != {"source_object_ref", "object_digest_hex", "media_type"}:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        result[evidence.material_ref] = (
            query_hex_digest_v1(identity, "object_digest_hex"),
            query_text_field_v1(identity, "media_type"),
        )
    return result
