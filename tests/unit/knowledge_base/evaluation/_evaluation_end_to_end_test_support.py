"""共享评测执行的授权、查询、真值与网关替身。"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import count

from pydantic import TypeAdapter

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.evidence import EvidenceBundle, GroundedGenerationInputV1
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
)
from agent_contracts.runtime.native_model import MessageRole, ModelRequest
from agent_contracts.tasks.models import TaskFinish
from app.application.conversation.commands import UuidReferenceFactory
from app.application.tasks.observation_projection import ModelObservation
from app.composition.knowledge_evaluation_runtime import open_evaluation_conversation_resources_v1
from app.composition.knowledge_tools import build_knowledge_task_tools
from app.evaluation.conversation import EvaluationConversationResources
from app.evaluation.flow import EvaluationApplicationFlowV1
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.time_calibration import TimeCalibrationConfiguration, TimeCalibrationSnapshot
from knowledge_base.application.analysis.service import KnowledgeAnalysisServiceV1
from knowledge_base.application.query.evaluation import EvaluationQuerySessionV1
from knowledge_base.application.query.gold import (
    GoldGenerationPreparationV1,
)
from knowledge_base.domain.query.models import QueryIndexHitV1, QueryRankedCandidateV1
from knowledge_base.domain.query.observation import (
    EvaluationQueryObservationV1,
    QueryCandidateBusinessIdentityV1,
    QueryCandidateObservationV1,
    QueryObservationEventV1,
    QueryObservationStageV1,
    QuerySufficiencyObservationV1,
)
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _Query, _uuid
from tests.unit.knowledge_base.agent_tools.reading_support import _ReadingWorld
from tests.unit.tasks.support import ScriptModel, ScriptResult, native_tool_turn, task_answer_turns

_OBSERVATION = TypeAdapter(ModelObservation)


def _model_observations(request: ModelRequest) -> tuple[ModelObservation, ...]:
    """从模型实际收到的原生工具消息恢复知识观察，不暴露评测标签。"""

    return tuple(
        _OBSERVATION.validate_json(message.content_text)
        for message in request.messages
        if (
            message.role is MessageRole.TOOL
            and message.tool_ref is not None
            and message.tool_ref.startswith("knowledge.")
        )
    )


class _EvaluationQuery(EvaluationQuerySessionV1):
    """仅替换本测试外部查询来源，应用的生成、最终验证和原子计划类型保持真实。"""

    def __init__(self, *, deny: bool) -> None:
        self.source = _Query(change_before_write=False)
        self.calls = 0
        self.deny = deny
        self._closed = False
        self._analysis = _ReadingWorld().analysis_service()

    @property
    def analysis(self) -> KnowledgeAnalysisServiceV1:
        """替身只替外部目录，全文阅读仍装配正式知识应用服务。"""
        return self._analysis

    async def evaluate_query(self, request: KnowledgeQueryRequest) -> EvaluationQueryObservationV1:
        self.calls += 1
        envelope = await self.source.query(request)
        assert envelope.finalization_basis is not None
        identities = tuple(
            QueryCandidateBusinessIdentityV1(
                _uuid(1),
                item.source_ref,
                item.source_version_ref,
                item.material_ref,
                item.locator,
                item.content_digest,
                item.business_time,
                material.acl_policy.acl_policy_digest,
            )
            for item, material in zip(self.source.evidence, self.source.materials[:2], strict=True)
        )
        candidates = tuple(
            QueryCandidateObservationV1(
                QueryRankedCandidateV1(
                    QueryIndexHitV1(
                        item.evidence_unit_ref,
                        1.0,
                        item.material_ref,
                        "sha256:" + str(index + 3) * 64,
                        *("sha256:" + "b" * 64,) * 4,
                        source_ref=item.source_ref,
                    ),
                    index + 1,
                    None,
                    index + 1,
                ),
                identity,
                None,
            )
            for index, (item, identity) in enumerate(zip(self.source.evidence, identities, strict=True))
        )
        return EvaluationQueryObservationV1(
            envelope,
            envelope.finalization_basis.query_plan,
            candidates,
            (),
            QuerySufficiencyObservationV1(),
        )

    async def reauthorize_candidate(
        self,
        request: FinalizationReauthorizationRequestV1
        | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
    ) -> KnowledgeReauthorizationResultV1:
        if self.deny:
            self.source.checks.append(request)
            return KnowledgeReauthorizationResultV1(
                KnowledgeReauthorizationStatus.TEMPORARILY_DENIED,
                _uuid(1),
                _uuid(6),
                1,
                _NOW,
                None,
                (),
                (),
                (),
                None,
            )
        return await self.source.reauthorize(request)


class _Authority:
    """每次创建新测试快照，不能把一次读取对象直接回给提交前复核。"""

    def __init__(self) -> None:
        self.snapshots: list[CurrentUserAccessSnapshotV1] = []

    async def current_snapshot(
        self,
        scenario_ref: str,
        *,
        caller_deadline: KnowledgeCallerDeadlineV1,
    ) -> CurrentUserAccessSnapshotV1:
        assert scenario_ref == _uuid(80)
        snapshot = CurrentUserAccessSnapshotV1(
            "user_test",
            "org_test",
            (),
            (),
            ("chat",),
            "session_test",
            _NOW,
            _NOW + timedelta(seconds=60),
            identity_source="workbench",
        )
        self.snapshots.append(snapshot)
        return snapshot


class _GoldQuery(_EvaluationQuery):
    """提供明确的 Gold 外部 fixture；本例只验证应用装配，不把替身事件作为真实授权证明。"""

    def __init__(self, *, deny: bool) -> None:
        super().__init__(deny=deny)
        self.source.materials = self.source.materials[:2]
        self.gold_calls = 0
        self.preparation: GoldGenerationPreparationV1 | None = None
        self.targets = tuple(
            QueryCandidateBusinessIdentityV1(
                _uuid(1),
                item.source_ref,
                item.source_version_ref,
                item.material_ref,
                item.locator,
                item.content_digest,
                item.business_time,
                material.acl_policy.acl_policy_digest,
            )
            for item, material in zip(self.source.evidence, self.source.materials, strict=True)
        )

    async def prepare_gold_generation(
        self,
        request: KnowledgeQueryRequest,
        targets: tuple[QueryCandidateBusinessIdentityV1, ...],
    ) -> GoldGenerationPreparationV1:
        """只在测试内从原合成证据形成合法 Gold 形状，完整正文和来源摘要由原中立类型计算。"""
        assert targets == self.targets
        self.gold_calls += 1
        fixture = await self.source.query(request)
        basis = fixture.finalization_basis
        assert basis is not None
        assert fixture.result.required_relations_digest is not None
        bundle = EvidenceBundle(
            basis.query_plan.query_plan_digest,
            tuple(replace(item, ranking=None) for item in self.source.evidence),
            10,
        )
        event = QueryObservationEventV1
        stage = QueryObservationStageV1
        events = (
            event(stage.PLAN_FORMED, 1_000_000_010),
            event(stage.MATERIALS_AUTHORIZED, 1_000_000_011, basis.checked_material_refs, basis.checked_material_refs),
            event(
                stage.CONTENT_AUTHORIZED,
                1_000_000_012,
                basis.checked_material_refs,
                basis.checked_material_refs,
                basis.content_bindings,
            ),
            *(
                event(stage.CONTENT_READ, 1_000_000_013 + index, content_bindings=(binding,))
                for index, binding in enumerate(basis.content_bindings)
            ),
            event(stage.PACKING_COMPLETED, 1_000_000_015),
        )
        self.preparation = GoldGenerationPreparationV1(
            request,
            GroundedGenerationInputV1(request.query_text, bundle, ()),
            basis,
            fixture.result.required_relations_digest,
            events,
            self.targets,
        )
        return self.preparation


class _TaskGateway(ScriptModel):
    """原生工具轮次替身自主补查后给出自然综合，不生成 A/F 草稿。"""

    def __init__(self, *, searches: int = 2) -> None:
        if type(searches) is not int or searches < 0:
            raise ValueError("评测模型搜索脚本数量非法")
        self.searches = searches
        super().__init__(*(self._next_turn for _ in range(searches + 1)))
        self.inputs = self.requests

    def _next_turn(self, request: ModelRequest) -> ScriptResult:
        """决策只依据该轮完整原生历史，不查看评测标签或任务私有上下文。"""

        observations = _model_observations(request)
        if len(observations) < self.searches:
            return native_tool_turn((
                "knowledge.search",
                {"query": "资料线索" + "补充" * len(observations)},
            ))
        citations = tuple(
            citation.citation_id
            for observation in observations[-1:]
            for citation in observation.citations
        )
        return task_answer_turns(TaskFinish(
            answer="两份资料需要结合理解：事实甲与事实乙分别说明了不同方面。"
                   + "".join(f"[^{reference}]" for reference in citations),
            citation_ids=citations,
        ))


@asynccontextmanager
async def _open_test_conversations(
    database: PostgresDatabase, clock: Callable[[], tuple[datetime, int]],
) -> AsyncIterator[EvaluationConversationResources]:
    """本次异步调用独占一个真实 PG 池，资源退出后关闭，不跨事件循环复用连接。"""
    pool = PostgresDatabase(database.profile)
    try:
        await pool.astart()
        async with open_evaluation_conversation_resources_v1(database=pool, clock=clock) as resources:
            yield resources
    finally:
        await pool.aclose()


async def _time_configuration() -> TimeCalibrationSnapshot:
    """显式提供非默认时间策略，执行轮持久化和模型上下文仍由正式核心处理。"""
    return TimeCalibrationSnapshot(revision=7, configuration=TimeCalibrationConfiguration(timezone="UTC"))


def _task_flow(
    query: _EvaluationQuery, gateway: _TaskGateway, database: PostgresDatabase,
) -> EvaluationApplicationFlowV1:
    """真实任务 PostgreSQL 与应用循环，仅外部目录、时钟和模型为显式替身。"""
    ticks, references = count(1_000_000_000, 100), count(90)
    return EvaluationApplicationFlowV1(
        query,
        _Authority(),
        gateway,
        space_ref=_uuid(1),
        clock=lambda: (_NOW, next(ticks)),
        time_configuration=_time_configuration,
        new_uuidv7=lambda: _uuid(next(references)),
        new_ref=UuidReferenceFactory.new_ref,
        as_of_label=lambda material: None,
        run_ref=_uuid(81),
        target_digest="sha256:" + "e" * 64,
        display_timezone="UTC",
        knowledge_tool_factory=build_knowledge_task_tools,
        open_conversations=lambda: _open_test_conversations(database, lambda: (_NOW, next(ticks))),
    )
