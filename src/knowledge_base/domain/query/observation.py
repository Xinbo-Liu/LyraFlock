"""一次查询产生的不可变观察值；不采集数据、不调用应用或宿主适配器。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction

from agent_contracts.knowledge.evidence import (
    BusinessTimeContextV1,
    EvidenceLocatorV1,
    KnowledgeContentBindingV1,
)
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan
from agent_contracts.knowledge.query_result import KnowledgeQueryEnvelopeV1
from knowledge_base.domain.query.models import QueryRankedCandidateV1


class QueryObservationStageV1(StrEnum):
    """仅由原算法对应的实际阶段产生，不以最终结果倒推此前事件。"""

    PLAN_FORMED = "plan_formed"
    RANKING_OBSERVED = "ranking_observed"
    MATERIALS_AUTHORIZED = "materials_authorized"
    CONTENT_AUTHORIZED = "content_authorized"
    CONTENT_READ = "content_read"
    PACKING_COMPLETED = "packing_completed"


@dataclass(frozen=True, slots=True, repr=False)
class QueryObservationEventV1:
    """实际 BOOTTIME 点、完整材料集合与原证据读取范围；不保存任何正文。"""

    stage: QueryObservationStageV1
    observed_boottime_ns: int
    material_refs: tuple[str, ...] = ()
    allowed_material_refs: tuple[str, ...] = ()
    content_bindings: tuple[KnowledgeContentBindingV1, ...] = ()


@dataclass(frozen=True, slots=True, repr=False)
class QueryCandidateBusinessIdentityV1:
    """从本次已取得目录映射的业务定位，不制造数据集 atom UUID 或金标身份。"""

    space_ref: str
    source_ref: str
    source_version_ref: str
    material_ref: str
    locator: EvidenceLocatorV1
    content_identity_digest: str
    business_time: BusinessTimeContextV1
    acl_policy_digest: str


@dataclass(frozen=True, slots=True, repr=False)
class QueryCandidateObservationV1:
    """原融合或精确序列的位置与映射；缺件明确失败，绝不从最终证据包补排名。"""

    candidate: QueryRankedCandidateV1
    business_identity: QueryCandidateBusinessIdentityV1 | None
    mapping_error: str | None


@dataclass(frozen=True, slots=True, repr=False)
class QuerySufficiencyObservationV1:
    """核心实际十特征；缺失通道保持空值，RRF 保留精确分数而不暗中舍入。"""

    authorized_candidate_count: int | None = None
    lexical_dense_intersection_count: int | None = None
    best_rrf_score: Fraction | None = None
    best_dense_cosine: Decimal | None = None
    best_lexical_rank: int | None = None
    source_diversity_count: int | None = None
    required_relations_complete: bool = False
    packing_complete: bool = False
    conflict_absent: bool = False
    freshness_allowed: bool = False


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationQueryObservationV1:
    """一次离线执行的原查询返回对象及有界真实观察，不是业务查询端口的返回类型。"""

    envelope: KnowledgeQueryEnvelopeV1
    plan: KnowledgeQueryPlan | None
    candidates: tuple[QueryCandidateObservationV1, ...]
    events: tuple[QueryObservationEventV1, ...]
    sufficiency: QuerySufficiencyObservationV1
