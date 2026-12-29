"""离线固定候选会话共享查询核心；不能注册为应用 KnowledgeQueryPort。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from agent_contracts.knowledge.purpose import KnowledgeUsePolicyV1
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeReauthorizationResultV1,
)
from agent_contracts.knowledge.selection import KnowledgeScopeResolutionV1
from knowledge_base.application.analysis.service import KnowledgeAnalysisServiceV1
from knowledge_base.application.query.core import QueryExecutionCoreV1, _boottime_ns
from knowledge_base.application.query.gold import GoldGenerationPreparationV1, GoldPreparationRejectedV1
from knowledge_base.application.query.observation import QueryObservationCollectorV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from knowledge_base.domain.query.observation import (
    EvaluationQueryObservationV1,
    QueryCandidateBusinessIdentityV1,
)
from knowledge_base.ports.evaluation import EvaluationQueryCatalogPortV1


class EvaluationQuerySessionV1:
    """一个离线运行钉住一个候选；资料与检索共用原目标和资源生命周期。"""

    def __init__(
        self, *, core: QueryExecutionCoreV1, catalog: EvaluationQueryCatalogPortV1,
        use_policy: KnowledgeUsePolicyV1,
        analysis: KnowledgeAnalysisServiceV1,
        require_verification_valid: Callable[[], None],
        boottime_ns: Callable[[], int] = _boottime_ns,
        utc_now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """由唯一组合根注入已初始化的目录能力和实际安装有效性检查。

        参数:
            core（QueryExecutionCoreV1）表示与生产共用且没有第二检索实现的查询核心。
            catalog（EvaluationQueryCatalogPortV1）表示启动已核对封存版本和采用事实的只读目录能力。
            use_policy（KnowledgeUsePolicyV1）表示与查询核心和资料服务相同的产品用途规则。
            analysis（KnowledgeAnalysisServiceV1）表示同固定候选装配的正式资料服务。
            require_verification_valid（Callable[[], None]）表示同安装记录及实际执行能力的原有效性检查。
            boottime_ns（Callable[[], int]）表示原消息使用的单调时钟。
            utc_now（Callable[[], datetime]）表示原消息使用的 UTC 观测时钟。
        """
        if type(use_policy) is not KnowledgeUsePolicyV1:
            raise TypeError("evaluation query requires a trusted use policy")
        self._use_policy = use_policy
        self._core, self._catalog = core, catalog
        self._analysis = analysis
        self._require_verification_valid = require_verification_valid
        self._boottime, self._utc_now = boottime_ns, utc_now
        self._closed = False

    @property
    def analysis(self) -> KnowledgeAnalysisServiceV1:
        """正式资料服务覆盖目录、原文读取和采用保护，不能从活动版本临时补装。"""
        self._require_open()
        return self._analysis

    async def resolve_message_scope(
        self, *, space_ref: str, organization_context_ref: str, deadline: KnowledgeCallerDeadlineV1,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeScopeResolutionV1:
        """原消息截止内读取真实空间映射；候选目录同时核原目标，不解析活动指针。"""
        self._require_open()
        require_uuidv7_v1(space_ref, field_name="space_ref")
        remaining = min(
            (deadline.deadline_boottime_ns - self._boottime()) / 1_000_000_000,
            (deadline.expires_at - self._utc_now()).total_seconds(),
        )
        if remaining <= 0:
            return KnowledgeScopeResolutionV1(None, KnowledgeResultReason.DEADLINE_EXHAUSTED)
        try:
            async with asyncio.timeout(remaining):
                async with self._catalog.session(deadline_boottime_ns=deadline.deadline_boottime_ns) as session:
                    scope = await session.selected_scope(space_ref, organization_context_ref,
                                                         effective_scope_refs=effective_scope_refs)
                self._require_open()
                if self._boottime() >= deadline.deadline_boottime_ns or self._utc_now() >= deadline.expires_at:
                    return KnowledgeScopeResolutionV1(None, KnowledgeResultReason.DEADLINE_EXHAUSTED)
                if not self._use_policy.allows(scope.use_context):
                    return KnowledgeScopeResolutionV1(None, KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED)
                return KnowledgeScopeResolutionV1(scope)
        except TimeoutError:
            return KnowledgeScopeResolutionV1(None, KnowledgeResultReason.DEADLINE_EXHAUSTED)
        except KnowledgeQueryFailure as error:
            return KnowledgeScopeResolutionV1(None, error.reason)

    async def evaluate_query(self, request: KnowledgeQueryRequest) -> EvaluationQueryObservationV1:
        """一次调用执行一次原查询，同时保留前二十候选与实际授权事件。

        参数:
            request（KnowledgeQueryRequest）表示真实查询、成员访问快照和本次截止，不接任何金标。

        返回:
            EvaluationQueryObservationV1: 原查询返回对象及本次有界、无正文的观察。
        """
        self._require_open()
        observation = QueryObservationCollectorV1()
        envelope = await self._core.query(request, observation=observation)
        self._catalog.require_valid()
        self._require_verification_valid()
        return observation.finish(envelope)

    async def reauthorize_candidate(
        self, request: FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
    ) -> KnowledgeReauthorizationResultV1:
        """资料采用或已读来源再次使用前，按当前身份复核固定候选的完整原元数据。

        不提交 PostgreSQL，也不沿用原查询的允许结论。

        参数:
            request（FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1 |
                CommitRecoveryReauthorizationRequestV1）表示当前真实认证快照与原查询、历史或提交恢复依赖。

        返回:
            KnowledgeReauthorizationResultV1: 同一授权核心返回的当前真实允许或拒绝结果。
        """
        self._require_open()
        if type(request) not in {
            FinalizationReauthorizationRequestV1, HistoryReauthorizationRequestV1,
            CommitRecoveryReauthorizationRequestV1,
        }:
            raise TypeError("evaluation requires finalization, history or commit recovery reauthorization")
        result = await self._core.reauthorize(request)
        self._catalog.require_valid()
        self._require_verification_valid()
        return result

    async def prepare_gold_generation(
        self, request: KnowledgeQueryRequest, targets: tuple[QueryCandidateBusinessIdentityV1, ...],
    ) -> GoldGenerationPreparationV1 | GoldPreparationRejectedV1:
        """只为生成轴从固定候选读取真实授权原单元，不执行检索或接收金标答案。

        参数:
            request（KnowledgeQueryRequest）表示本次已核验的成员访问快照、原问题与截止。
            targets（tuple[QueryCandidateBusinessIdentityV1, ...]）表示 fixture 原子解析后的完整业务定位。

        返回:
            GoldGenerationPreparationV1 | GoldPreparationRejectedV1: 原完整装配或原拒绝及失败前实际事件。
        """
        self._require_open()
        observation = QueryObservationCollectorV1()
        try:
            result = await self._core.prepare_gold_generation(request, targets, observation=observation)
        except (KnowledgeQueryFailure, TimeoutError) as error:
            self._catalog.require_valid()
            self._require_verification_valid()
            reason = (error.reason if isinstance(error, KnowledgeQueryFailure)
                      else KnowledgeResultReason.DEADLINE_EXHAUSTED)
            return GoldPreparationRejectedV1(request, observation.plan, reason, tuple(observation.events))
        self._catalog.require_valid()
        self._require_verification_valid()
        return result

    def _require_open(self) -> None:
        if self._closed:
            raise ValueError("evaluation query session closed")
        self._catalog.require_valid()
        self._require_verification_valid()

    def close(self) -> None:
        """由持有资源的组合根在退出时封闭会话；底层客户端仍由原资源上下文关闭。"""
        self._closed = True
        self._catalog.close()
