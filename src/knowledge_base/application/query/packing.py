"""装入已授权且逐字验证的存储单元，标明须回读上下文的片段；不裁剪正文或伪造令牌数。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from agent_contracts.knowledge.evidence import (
    BusinessTimeContextV1,
    Evidence,
    EvidenceBundle,
    EvidenceRankingV1,
    evidence_fact_references_v1,
)
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan, KnowledgeQueryRoute
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.application.material_location import material_segment_locator_v1
from knowledge_base.application.query.authorization import query_utc_v1
from knowledge_base.application.query.relations import (
    QueryMaterialDecisionV1,
    QueryRelationsV1,
    query_hex_digest_v1,
    query_object_field_v1,
    query_text_field_v1,
)
from knowledge_base.application.query.retrieval import rrf_decimal_v1
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryIndexHitV1, QueryRankedCandidateV1
from knowledge_base.ports.query import QueryTokenizerPort


@dataclass(frozen=True, slots=True, repr=False)
class QueryPackedEvidenceV1:
    """实际唯一装包结果与明确受固定边界排除的标记，不代表充分性已经通过。"""

    bundle: EvidenceBundle | None
    boundary_excluded: bool


def pack_query_evidence_v1(
    *,
    plan: KnowledgeQueryPlan,
    ranked: tuple[QueryRankedCandidateV1, ...],
    decisions: tuple[QueryMaterialDecisionV1, ...],
    relations: QueryRelationsV1,
    content: Mapping[str, str],
    tokenizer: QueryTokenizerPort,
) -> QueryPackedEvidenceV1:
    """优先选取每来源前四条，再按原排名补足路由名额，装包不超过8192令牌。

    入选单元按原排名装入完整正文；表格定位片段同时携带回读上下文标记。

    参数:
        plan（KnowledgeQueryPlan）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。
        ranked（tuple[QueryRankedCandidateV1, ...]）表示按当前查询路由完成校验并确定顺序的候选排名。
        decisions（tuple[QueryMaterialDecisionV1, ...]）表示完整候选材料集合的权限裁决，不能用引用子集替代。
        relations（QueryRelationsV1）表示同一查询已完整取得并交叉核验的原目录关系集合。
        content（Mapping[str, str]）表示按证据单元引用对应的完整已授权且已验摘要正文。
        tokenizer（QueryTokenizerPort）表示已核冻结文件身份的本地 tokenizer，不访问远端或填充输入。

    返回:
        QueryPackedEvidenceV1: 严格上限内的完整证据包与实际打包完成信息。
    """
    candidates = tuple((candidate.hit, EvidenceRankingV1(
        exact_rank=candidate.exact_rank,
        lexical_rank=candidate.lexical_rank,
        dense_rank=candidate.dense_rank,
        fused_rank=candidate.fused_rank if candidate.exact_rank is None else None,
        rrf_score_decimal=rrf_decimal_v1(candidate.rrf_score) if candidate.exact_rank is None else None,
    )) for candidate in ranked)
    maximum_evidence = 20 if plan.route is KnowledgeQueryRoute.EXACT_IDENTIFIER else 12
    return _pack_evidence_v1(
        plan, candidates, decisions, relations, content, tokenizer,
        maximum_evidence=maximum_evidence,
    )


def pack_gold_evidence_v1(
    *, plan: KnowledgeQueryPlan, candidates: tuple[QueryIndexHitV1, ...],
    decisions: tuple[QueryMaterialDecisionV1, ...], relations: QueryRelationsV1,
    content: Mapping[str, str], tokenizer: QueryTokenizerPort,
) -> QueryPackedEvidenceV1:
    """金证据只使用原授权单元与同一装包循环，不伪造未执行的检索排名。

    参数:
        plan（KnowledgeQueryPlan）表示同次原请求与数据库时间形成的计划。
        candidates（tuple[QueryIndexHitV1, ...]）表示按冻结定位唯一匹配的原目录单元。
        decisions（tuple[QueryMaterialDecisionV1, ...]）表示同次全部目标材料的真实授权。
        relations（QueryRelationsV1）表示完整原目录关系。
        content（Mapping[str, str]）表示稳定 FD 已验摘要的完整正文。
        tokenizer（QueryTokenizerPort）表示同一锁定 tokenizer。

    返回:
        QueryPackedEvidenceV1: 沿同一来源分配规则和12条、8192令牌上限装包；上层拒绝任何目标被排除。
    """
    return _pack_evidence_v1(
        plan, tuple((item, None) for item in candidates), decisions, relations, content, tokenizer,
        maximum_evidence=12,
    )


def _pack_evidence_v1(
    plan: KnowledgeQueryPlan, candidates: tuple[tuple[QueryIndexHitV1, EvidenceRankingV1 | None], ...],
    decisions: tuple[QueryMaterialDecisionV1, ...], relations: QueryRelationsV1, content: Mapping[str, str],
    tokenizer: QueryTokenizerPort, *, maximum_evidence: int,
) -> QueryPackedEvidenceV1:
    """生产与 Gold 共用唯一正文、令牌、引用与来源界限处理，排名仅按原调用事实投影。"""
    allowed = {item.material_ref: item for item in decisions if item.allowed}
    preferred: list[int] = []
    remaining: list[int] = []
    sources: dict[str, int] = {}
    for index, candidate in enumerate(candidates):
        decision = allowed.get(candidate[0].material_ref)
        if decision is None:
            continue
        count = sources.get(decision.source_ref, 0)
        (preferred if count < 4 else remaining).append(index)
        sources[decision.source_ref] = count + 1
    # 两轮只分配名额；正文、引用及 Gold 对应关系均保留原候选顺序。
    selected = frozenset((preferred + remaining)[:maximum_evidence])
    packed: list[Evidence] = []
    total, excluded = 0, False
    for index, (hit, ranking) in enumerate(candidates):
        if hit.material_ref not in allowed:
            continue
        decision = allowed[hit.material_ref]
        body = content.get(hit.evidence_unit_ref)
        if not isinstance(body, str) or not body:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        unit = relations.get("evidence_unit", hit.evidence_unit_ref).to_object()
        content_digest = query_hex_digest_v1(unit, "content_digest_hex")
        token_count = tokenizer.count_tokens(body)
        if token_count != unit.get("token_count") or not 1 <= token_count <= 512:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if index not in selected or total + token_count > 8192:
            excluded = True
            continue
        material = decision.material_record.to_object()
        material_kind = query_text_field_v1(material, "material_kind")
        if material_kind not in {"prose", "table"}:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        version = decision.version_record.to_object()
        metadata = query_object_field_v1(material, "metadata")
        business_at = metadata.get("business_effective_at")
        business = BusinessTimeContextV1(
            None if business_at is None else query_utc_v1(business_at),
            query_text_field_v1(metadata, "business_timezone"),
            relations.material_expiry(decision.material_ref),
        )
        packed.append(
            Evidence(
                citation_id=f"CIT-{len(packed) + 1:02}",
                evidence_unit_ref=hit.evidence_unit_ref,
                source_ref=decision.source_ref,
                source_version_ref=decision.source_version_ref,
                source_label=query_text_field_v1(version, "citation_source_label"),
                version_label=query_text_field_v1(version, "citation_version_label"),
                material_ref=decision.material_ref,
                material_kind="prose" if material_kind == "prose" else "table",
                classification_ref=query_text_field_v1(metadata, "classification_ref"),
                business_time=business,
                locator=material_segment_locator_v1(
                    metadata, content_byte_range=query_object_field_v1(unit, "content_byte_range")),
                content=body,
                content_digest=content_digest,
                evidence_fact_refs=evidence_fact_references_v1(hit.evidence_unit_ref, content_digest),
                ranking=ranking,
                requires_context=unit.get("unit_kind") == "table_fragment",
            )
        )
        total += token_count
    return QueryPackedEvidenceV1(
        EvidenceBundle(plan.query_plan_digest, tuple(packed), total) if packed else None, excluded
    )
