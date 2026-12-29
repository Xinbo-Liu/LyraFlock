"""冻结精确标识分类及精确有理数融合，不访问目录、正文或模型。"""

from __future__ import annotations

from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
)
from fractions import Fraction

from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryIndexHitV1, QueryRankedCandidateV1
from knowledge_base.domain.query.rules import extract_exact_identifiers_v1


def classify_query_route_v1(text: str) -> tuple[KnowledgeQueryRoute, tuple[str, ...]]:
    """恰一个唯一规范标识走精确路径；多个标识与普通文本都不猜测选择。

    参数:
        text（str）表示原始 NFC 查询文本，只识别冻结精确标识闭集。

    返回:
        tuple[KnowledgeQueryRoute, tuple[str, ...]]: 固定查询路由及其规范代码集合。
    """
    values = extract_exact_identifiers_v1(text)
    return (KnowledgeQueryRoute.EXACT_IDENTIFIER, values) if len(values) == 1 else (KnowledgeQueryRoute.HYBRID, ())


def fuse_query_channels_v1(
    lexical: tuple[QueryIndexHitV1, ...], dense: tuple[QueryIndexHitV1, ...]
) -> tuple[QueryRankedCandidateV1, ...]:
    """完整检查两个各至多50项通道，再按合同四层排序取前20项。

    参数:
        lexical（tuple[QueryIndexHitV1, ...]）表示实际词法通道返回的完整有限窗口。
        dense（tuple[QueryIndexHitV1, ...]）表示实际稠密通道返回的完整有限窗口。

    返回:
        tuple[QueryRankedCandidateV1, ...]: 按精确 RRF 和固定平局规则确定的至多二十个候选。
    """
    hits: dict[str, QueryIndexHitV1] = {}
    ranks: dict[str, list[int | None]] = {}
    for channel_index, channel in enumerate((lexical, dense)):
        if type(channel) is not tuple or len(channel) > 50:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        seen: set[str] = set()
        for rank, hit in enumerate(channel, 1):
            if type(hit) is not QueryIndexHitV1 or hit.evidence_unit_ref in seen:
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            seen.add(hit.evidence_unit_ref)
            prior = hits.get(hit.evidence_unit_ref)
            if prior is not None and prior.payload_identity != hit.payload_identity:
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            if channel_index == 1 and not -1 <= hit.score <= 1:
                raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
            # 同一候选保留实际稠密分数，不能让词法分数进入 cosine 特征。
            hits[hit.evidence_unit_ref] = hit
            ranks.setdefault(hit.evidence_unit_ref, [None, None])[channel_index] = rank

    def sort_key(ref: str) -> tuple[Fraction, int, int, bytes]:
        """精确RRF、最佳排名、词法优先、UUID字节构成唯一可比较键。"""
        positions = ranks[ref]
        present = [(value, index) for index, value in enumerate(positions) if value is not None]
        score = sum((Fraction(1, 60 + value) for value, _ in present), Fraction())
        best_rank, preferred_channel = min(present)
        return -score, best_rank, preferred_channel, bytes.fromhex(ref.replace("-", ""))

    return tuple(
        QueryRankedCandidateV1(hits[ref], ranks[ref][0], ranks[ref][1], rank)
        for rank, ref in enumerate(sorted(hits, key=sort_key)[:20], 1)
    )


def rrf_decimal_v1(value: Fraction) -> str:
    """仅在排名已由有理数确定后按34位half-even规则生成规范文本。

    参数:
        value（Fraction）表示已经用于排序的精确 RRF 有理数分值。

    返回:
        str: 按冻结精度规则形成的规范十进制展示值，不参与替代排序。
    """
    # 全部算术语义在本次调用内固定；不得继承调用方或 DefaultContext 的 traps、指数范围与 clamp。
    context = Context(
        prec=34,
        rounding=ROUND_HALF_EVEN,
        Emin=MIN_EMIN,
        Emax=MAX_EMAX,
        capitals=1,
        clamp=0,
        flags=[],
        traps=[InvalidOperation, DivisionByZero, Overflow],
    )
    result = format(context.divide(Decimal(value.numerator), Decimal(value.denominator)), "f")
    return result.rstrip("0").rstrip(".") if "." in result else result
