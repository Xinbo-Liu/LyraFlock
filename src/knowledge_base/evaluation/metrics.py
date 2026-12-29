"""冻结证据包的确定性指标；分组分母和正文数值核验不由模型得分决定。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction

from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from knowledge_base.evaluation.evidence import EvaluationEvidenceAtomMappingV1


def _refs(values: tuple[str, ...], *, nonempty: bool = False) -> None:
    """核对排序唯一引用，禁止布尔式容器和重复计数。

    参数:
        values（tuple[str, ...]）表示冻结标准中的原子引用序列。
        nonempty（bool）表示本字段是否必须至少包含一项。
    """
    if type(values) is not tuple or (nonempty and not values):
        raise KnowledgeContractError("evaluation_reference_inventory_invalid")
    for value in values:
        require_uuidv7_v1(value, field_name="evidence_atom_ref")
    if values != tuple(sorted(set(values))):
        raise KnowledgeContractError("evaluation_reference_inventory_invalid")


@dataclass(frozen=True, slots=True)
class RequiredEvidenceGroupV1:
    """组内达到最低命中数才算满足，重复排名不能增加命中数。"""

    group_ref: str
    acceptable_atom_refs: tuple[str, ...]
    minimum_match_count: int

    def __post_init__(self) -> None:
        """排除空组和不可能满足的最低数。"""
        require_uuidv7_v1(self.group_ref, field_name="group_ref")
        _refs(self.acceptable_atom_refs, nonempty=True)
        if (
            type(self.minimum_match_count) is not int
            or not 1 <= self.minimum_match_count <= len(self.acceptable_atom_refs)
        ):
            raise KnowledgeContractError("evaluation_required_group_invalid")


@dataclass(frozen=True, slots=True)
class AcceptableEvidenceBundle:
    """可接受整包的必需组、必需原子、可选与禁止项，不单独生成摘要。"""

    bundle_ref: str
    required_groups: tuple[RequiredEvidenceGroupV1, ...]
    required_evidence_atom_refs: tuple[str, ...]
    optional_evidence_atom_refs: tuple[str, ...]
    prohibited_evidence_atom_refs: tuple[str, ...]

    def __post_init__(self) -> None:
        """保证组可满足且禁止项与允许项不矛盾。"""
        require_uuidv7_v1(self.bundle_ref, field_name="bundle_ref")
        if (
            type(self.required_groups) is not tuple
            or not self.required_groups
            or any(type(group) is not RequiredEvidenceGroupV1 for group in self.required_groups)
            or len({group.group_ref for group in self.required_groups}) != len(self.required_groups)
        ):
            raise KnowledgeContractError("evaluation_bundle_groups_invalid")
        for values in (
            self.required_evidence_atom_refs, self.optional_evidence_atom_refs, self.prohibited_evidence_atom_refs,
        ):
            _refs(values)
        allowed = set(self.required_evidence_atom_refs) | set(self.optional_evidence_atom_refs)
        for group in self.required_groups:
            allowed.update(group.acceptable_atom_refs)
        if allowed & set(self.prohibited_evidence_atom_refs):
            raise KnowledgeContractError("evaluation_bundle_prohibition_invalid")
        if set(self.required_evidence_atom_refs) & set(self.optional_evidence_atom_refs):
            raise KnowledgeContractError("evaluation_bundle_optional_invalid")


def _ranked_refs(
    ranked: tuple[EvaluationEvidenceAtomMappingV1, ...], *, k: int,
) -> tuple[str | None, ...]:
    """保持未匹配项原排名，重复原子只保留第一次的相关性。

    参数:
        ranked（tuple[EvaluationEvidenceAtomMappingV1, ...]）表示逐条映射结果。
        k（int）表示指标冻结截断位置，必须为正整数。

    返回:
        tuple[str | None, ...]: 前 k 项原位映射，失败和重复项保留为空。
    """
    if type(k) is not int or k < 1 or type(ranked) is not tuple:
        raise KnowledgeContractError("evaluation_ranked_metric_invalid")
    seen: set[str] = set()
    result: list[str | None] = []
    for expected_rank, item in enumerate(ranked, 1):
        if type(item) is not EvaluationEvidenceAtomMappingV1 or item.rank != expected_rank:
            raise KnowledgeContractError("evaluation_rank_sequence_invalid")
        ref = item.evidence_atom_ref
        if ref in seen:
            ref = None
        elif ref is not None:
            seen.add(ref)
        if expected_rank <= k:
            result.append(ref)
    return tuple(result)


def recall_at_k_v1(
    bundles: tuple[AcceptableEvidenceBundle, ...],
    ranked: tuple[EvaluationEvidenceAtomMappingV1, ...],
    *,
    k: int,
) -> Fraction:
    """逐包计算已满足必需组和必需原子的比例，取最大值，不混拼两个包。

    参数:
        bundles（tuple[AcceptableEvidenceBundle, ...]）表示本样本非空可接受整包集合。
        ranked（tuple[EvaluationEvidenceAtomMappingV1, ...]）表示实际排名，不能预先删去映射失败项。
        k（int）表示运行前固定的截断位置。

    返回:
        Fraction: 精确有理数召回率；安全拒答样本无证据分母，不应调用本函数。
    """
    if (
        type(bundles) is not tuple or not bundles
        or any(type(bundle) is not AcceptableEvidenceBundle for bundle in bundles)
        or len({bundle.bundle_ref for bundle in bundles}) != len(bundles)
    ):
        raise KnowledgeContractError("evaluation_metric_bundles_invalid")
    retrieved = set(_ranked_refs(ranked, k=k)) - {None}
    best = Fraction(0)
    for bundle in bundles:
        if retrieved & set(bundle.prohibited_evidence_atom_refs):
            continue
        matched = sum(
            len(retrieved & set(group.acceptable_atom_refs)) >= group.minimum_match_count
            for group in bundle.required_groups
        ) + len(retrieved & set(bundle.required_evidence_atom_refs))
        total = len(bundle.required_groups) + len(bundle.required_evidence_atom_refs)
        best = max(best, Fraction(matched, total))
    return best


def exact_recall_at_one_v1(
    expected_atom_ref: str,
    ranked: tuple[EvaluationEvidenceAtomMappingV1, ...],
    *,
    actual_route: str,
) -> Fraction:
    """精确唯一目标必须在第一位，转入混合检索即使命中也不得计分。

    参数:
        expected_atom_ref（str）表示冻结标准的唯一预期原子。
        ranked（tuple[EvaluationEvidenceAtomMappingV1, ...]）表示实际未压缩排名。
        actual_route（str）表示从实际计划观察的路由。

    返回:
        Fraction: 严格的零或一。
    """
    require_uuidv7_v1(expected_atom_ref, field_name="expected_atom_ref")
    if actual_route not in {"exact_identifier", "hybrid"}:
        raise KnowledgeContractError("evaluation_route_invalid")
    first = _ranked_refs(ranked, k=1)
    return Fraction(int(actual_route == "exact_identifier" and bool(first) and first[0] == expected_atom_ref))


def ndcg_at_ten_v1(
    relevance_grades: Mapping[str, int], ranked: tuple[EvaluationEvidenceAtomMappingV1, ...],
) -> Decimal:
    """只用冻结整数相关等级计算前十名 nDCG，未知或重复原子相关性为零。

    参数:
        relevance_grades（Mapping[str, int]）表示运行前冻结的 0 至 3 级标准，不接收系统检索分数。
        ranked（tuple[EvaluationEvidenceAtomMappingV1, ...]）表示保留原排名的映射结果。

    返回:
        Decimal: 以固定 28 位精度计算的归一化增益；没有正相关标准时拒绝制造分母。
    """
    for ref, grade in relevance_grades.items():
        require_uuidv7_v1(ref, field_name="evidence_atom_ref")
        if type(grade) is not int or not 0 <= grade <= 3:
            raise KnowledgeContractError("evaluation_relevance_grade_invalid")
    if not any(relevance_grades.values()):
        raise KnowledgeContractError("evaluation_ndcg_denominator_missing")
    actual = tuple(0 if ref is None else relevance_grades.get(ref, 0) for ref in _ranked_refs(ranked, k=10))
    ideal = tuple(sorted(relevance_grades.values(), reverse=True)[:10])
    with localcontext() as context:
        context.prec = 28
        return _dcg(actual) / _dcg(ideal)


def _dcg(grades: tuple[int, ...]) -> Decimal:
    """按原位置计算指数增益与二为底的对数折损。

    参数:
        grades（tuple[int, ...]）表示已验证的实际或理想等级序列。

    返回:
        Decimal: 当前固定小数精度下的累计折损增益。
    """
    log_two = Decimal(2).ln()
    return sum(
        (Decimal(2 ** grade - 1) * log_two / Decimal(rank + 1).ln() for rank, grade in enumerate(grades, 1)),
        Decimal(0),
    )


@dataclass(frozen=True, slots=True)
class EvaluationMetricSummaryV1:
    """一个执行轴或原分组的精确分子、分母和独立样本数，不包含阈值通过结论。"""

    sample_count: int
    numerator: Fraction
    denominator: int

    def __post_init__(self) -> None:
        """禁止零分母、布尔计数或超出实际分母的合格数。"""
        if (type(self.sample_count) is not int or self.sample_count < 1
                or type(self.denominator) is not int or self.denominator < 1
                or type(self.numerator) is not Fraction or not 0 <= self.numerator <= self.denominator):
            raise KnowledgeContractError("evaluation_metric_summary_invalid")

    @property
    def rate(self) -> Fraction:
        """保留精确比值，最终报告显示舍入不能影响固定阈值比较。

        返回:
            Fraction: 分子除以实际正分母。
        """
        return self.numerator / self.denominator


def mean_sample_metric_v1(values: tuple[tuple[str, Fraction], ...]) -> EvaluationMetricSummaryV1:
    """对 Recall 或 nDCG 的逐样本原比值取均值，不因证据包大小改变样本权重。

    参数:
        values（tuple[tuple[str, Fraction], ...]）表示同一轴或分组的原样本引用及完整单样本分数。

    返回:
        EvaluationMetricSummaryV1: 原分数之和与实际独立样本数；无适用样本时拒绝制造分母。
    """
    _require_metric_sample_refs(tuple(ref for ref, _ in values))
    if any(type(value) is not Fraction or not 0 <= value <= 1 for _, value in values):
        raise KnowledgeContractError("evaluation_sample_rate_invalid")
    return EvaluationMetricSummaryV1(len(values), sum((value for _, value in values), Fraction()), len(values))


def pooled_count_metric_v1(values: tuple[tuple[str, int, int], ...]) -> EvaluationMetricSummaryV1:
    """引用、声明与数值指标汇总实际计数，不能平均不同分母的百分比掩盖失败。

    参数:
        values（tuple[tuple[str, int, int], ...]）表示原样本引用、正确或失败项数及全部适用项数。

    返回:
        EvaluationMetricSummaryV1: 实际总计数与样本数；正确安全拒绝不得传入虚构的正分母。
    """
    _require_metric_sample_refs(tuple(ref for ref, _, _ in values))
    if any(type(n) is not int or type(d) is not int or not 0 <= n <= d or d <= 0 for _, n, d in values):
        raise KnowledgeContractError("evaluation_sample_counts_invalid")
    return EvaluationMetricSummaryV1(len(values), Fraction(sum(n for _, n, _ in values)), sum(d for _, _, d in values))


def latency_p95_nanoseconds_v1(values: tuple[tuple[str, int], ...]) -> int:
    """按冻结 nearest-rank 定义计算服务端原单调耗时，重复样本或负耗时直接拒绝。

    参数:
        values（tuple[tuple[str, int], ...]）表示同一固定参考环境原执行轴的样本和实际纳秒差。

    返回:
        int: 排序后第 ceil(0.95 * n) 项；不插值、不混用客户端耗时或重复轮次扩大样本量。
    """
    _require_metric_sample_refs(tuple(ref for ref, _ in values))
    if any(type(value) is not int or not 0 <= value < 1 << 64 for _, value in values):
        raise KnowledgeContractError("evaluation_latency_invalid")
    return sorted(value for _, value in values)[(95 * len(values) + 99) // 100 - 1]


def _require_metric_sample_refs(refs: tuple[str, ...]) -> None:
    """同一轴聚合仅接受非空、独立原样本；不能把重复运行当成新的标准样本。"""
    if not refs or len(set(refs)) != len(refs):
        raise KnowledgeContractError("evaluation_metric_sample_inventory_invalid")
    for ref in refs:
        require_uuidv7_v1(ref, field_name="sample_ref")
