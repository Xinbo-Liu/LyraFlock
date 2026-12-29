"""同一次实际查询的有界进程内观察；没有正文、真值或改变检索选择的回调。"""

from __future__ import annotations

from agent_contracts.knowledge.evidence import BusinessTimeContextV1
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan
from agent_contracts.knowledge.query_result import KnowledgeQueryEnvelopeV1
from knowledge_base.application.material_location import material_segment_locator_v1
from knowledge_base.application.query.authorization import query_utc_v1
from knowledge_base.application.query.relations import QueryRelationsV1, query_hex_digest_v1, query_object_field_v1
from knowledge_base.domain.query.models import QueryCatalogRecordV1, QueryIndexHitV1, QueryRankedCandidateV1
from knowledge_base.domain.query.observation import (
    EvaluationQueryObservationV1,
    QueryCandidateBusinessIdentityV1,
    QueryCandidateObservationV1,
    QueryObservationEventV1,
    QuerySufficiencyObservationV1,
)


class QueryObservationCollectorV1:
    """每次调用独占；核心只复制不可变元数据，业务结果不读取这里的任何值。"""

    def __init__(self) -> None:
        """初始化本次唯一观察容器；缺失阶段与通道保持未证明状态。"""
        self.plan: KnowledgeQueryPlan | None = None
        self.ranked: tuple[QueryRankedCandidateV1, ...] = ()
        self.records: tuple[QueryCatalogRecordV1, ...] = ()
        self.events: list[QueryObservationEventV1] = []
        self.sufficiency = QuerySufficiencyObservationV1()

    def finish(self, envelope: KnowledgeQueryEnvelopeV1) -> EvaluationQueryObservationV1:
        """在原查询结束后映射已有记录，映射失败不改原公开结果。

        参数:
            envelope（KnowledgeQueryEnvelopeV1）表示唯一查询核心已返回的原结果与材料、内容重核依据。

        返回:
            EvaluationQueryObservationV1: 完整实际序列和事件，元数据缺件逐项标记。
        """
        if len(self.ranked) > 20 or len(self.events) > 32:
            raise ValueError("evaluation observation bound exceeded")
        relations = QueryRelationsV1()
        relations.add(self.records)
        candidates: list[QueryCandidateObservationV1] = []
        for candidate in self.ranked:
            try:
                identity = self._business(candidate, relations)
            except (ValueError, RuntimeError, KeyError, TypeError):
                candidates.append(QueryCandidateObservationV1(candidate, None, "business_mapping_invalid"))
            else:
                candidates.append(QueryCandidateObservationV1(candidate, identity, None))
        return EvaluationQueryObservationV1(
            envelope, self.plan, tuple(candidates), tuple(self.events), self.sufficiency,
        )

    def _business(
        self, candidate: QueryRankedCandidateV1, relations: QueryRelationsV1,
    ) -> QueryCandidateBusinessIdentityV1:
        """只读取原调用的业务元数据，不新增数据库查询或推断缺失范围。"""
        if self.plan is None:
            raise ValueError("evaluation observation plan missing")
        return query_candidate_business_identity_v1(self.plan, candidate.hit, relations)


def query_candidate_business_identity_v1(
    plan: KnowledgeQueryPlan, candidate: QueryIndexHitV1, relations: QueryRelationsV1,
) -> QueryCandidateBusinessIdentityV1:
    """从同次完整目录取得原单元业务定位，不把金标对象本身当成来源证明。

    参数:
        plan（KnowledgeQueryPlan）表示当前原请求与空间、版本、时效绑定。
        candidate（QueryIndexHitV1）表示实际检索或受控目录取得的原单元负载。
        relations（QueryRelationsV1）表示同一次读取的完整原关系。

    返回:
        QueryCandidateBusinessIdentityV1: 原身份、完整定位、正文摘要、业务时间和实际 ACL 摘要。
    """
    unit = relations.get("evidence_unit", candidate.evidence_unit_ref).to_object()
    material = relations.get("material", candidate.material_ref).to_object()
    version_ref = material["source_version_ref"]
    if not isinstance(version_ref, str) or unit.get("material_ref") != candidate.material_ref:
        raise ValueError("evaluation observation material mismatch")
    version = relations.get("source_version", version_ref).to_object()
    source_ref = version["source_ref"]
    if not isinstance(source_ref, str):
        raise ValueError("evaluation observation source invalid")
    binding = relations.get("material_acl_binding", candidate.material_ref).to_object()
    policy = relations.get("acl_policy", f"{binding['acl_policy_ref']}:{binding['acl_policy_version']}").to_object()
    metadata = query_object_field_v1(material, "metadata")
    business_at = metadata.get("business_effective_at")
    timezone = metadata["business_timezone"]
    if not isinstance(timezone, str):
        raise ValueError("evaluation observation timezone invalid")
    return QueryCandidateBusinessIdentityV1(
        plan.space_ref, source_ref, version_ref, candidate.material_ref,
        material_segment_locator_v1(metadata, content_byte_range=query_object_field_v1(unit, "content_byte_range")),
        query_hex_digest_v1(unit, "content_digest_hex"),
        BusinessTimeContextV1(
            None if business_at is None else query_utc_v1(business_at), timezone,
            relations.material_expiry(candidate.material_ref),
        ),
        query_hex_digest_v1(policy, "canonical_digest_hex"),
    )
