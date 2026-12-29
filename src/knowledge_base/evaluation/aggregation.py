"""汇总同一次运行的查询计划、检索与访问、依据标准证据生成回答和端到端问答评测结果；缺输出、评阅或标准时拒绝通过。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from agent_contracts.knowledge.query_result import KnowledgeResultStatus
from knowledge_base.evaluation.axis_result import EvaluationAxisResultV1, require_complete_axis_inventory_v1
from knowledge_base.evaluation.dataset import EvaluationSampleV1, FrozenEvaluationDatasetV1
from knowledge_base.evaluation.metrics import (
    exact_recall_at_one_v1,
    latency_p95_nanoseconds_v1,
    mean_sample_metric_v1,
    ndcg_at_ten_v1,
    pooled_count_metric_v1,
    recall_at_k_v1,
)
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1, require_frozen_evaluation_policy_v1

_GENERATION_AXES = frozenset({"generation_with_gold_evidence", "end_to_end"})


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationAggregationV1:
    """评测结束报告内嵌的指标、阈值、覆盖缺口与安全观察的规范字节。"""

    canonical_bytes: bytes

    def to_object(self) -> Mapping[str, object]:
        """返回原结束字段的独立副本，不允许调用方原位修改已形成的结果。

        返回:
            Mapping[str, object]: 指标、阈值、安全事实和覆盖缺口。
        """
        return decode_canonical_json_object_v1(self.canonical_bytes, field_name="evaluation aggregation")


def _ratio(value: Fraction) -> str:
    """有理数固定写为最简 p/q，零为 0/1；不用舍入结果比较阈值。"""
    return f"{value.numerator}/{value.denominator}"


def _metric(
    axis: str | None,
    code: str,
    *,
    values: tuple[tuple[str, Fraction], ...] = (),
    counts: tuple[tuple[str, int, int], ...] = (),
    missing: tuple[str, ...] = (),
    failures: tuple[str, ...] = (),
    latency: tuple[tuple[str, int], ...] = (),
) -> dict[str, object]:
    """有观察才形成真实分母；缺项保留可见并使整项 missing，而不是平均已完成子集后通过。"""
    if sum(bool(item) for item in (values, counts, latency)) > 1:
        raise KnowledgeContractError("evaluation_metric_aggregation_kind_invalid")
    numerator: str | None = None
    denominator: int | None = None
    result: str | None = None
    if values or counts:
        summary = mean_sample_metric_v1(values) if values else pooled_count_metric_v1(counts)
        numerator, denominator = _ratio(summary.numerator), summary.denominator
        result = _ratio(summary.rate)
    elif latency:
        result = str(latency_p95_nanoseconds_v1(latency))
    observed_refs = {item[0] for item in (*values, *counts, *latency)}
    sample_count = len(observed_refs | set(missing))
    return {
        "axis_code": axis,
        "metric_code": code,
        "sample_count": sample_count,
        "numerator": numerator,
        "denominator": denominator,
        "value": result,
        "status": "missing" if missing or failures else "observed" if result is not None else "not_applicable",
        "missing_sample_refs": sorted(set(missing)),
        "failure_codes": sorted(set(failures)),
    }


def _axis_metrics(
    axis: str,
    pairs: tuple[tuple[EvaluationSampleV1, EvaluationAxisResultV1], ...],
    *,
    concurrency: int | None,
) -> list[dict[str, object]]:
    """按原样本适用性聚合；检索核状态原因，自然答复计数必须来自实际独立全文评阅。"""
    result: list[dict[str, object]] = []
    if axis in EVALUATION_AXES_V1[:2]:
        # 回答质量依据任务验证和独立全文评阅，检索状态与规划指标只用于检索轴。
        status_scores = tuple((sample.sample_ref, Fraction(int(
            row.actual_status is sample.expected_retrieval_status
            and row.actual_reason_code is sample.expected_retrieval_reason_code
            and not row.required_output_missing))) for sample, row in pairs)
        result.append(_metric(axis, "status_reason_accuracy", values=status_scores))
        planned = tuple(
            (s, r) for s, r in pairs
            if r.actual_route is not None or s.expected_retrieval_status is KnowledgeResultStatus.SUFFICIENT
        )
        for code, scores in (
            (
                "route_accuracy",
                tuple((s.sample_ref, Fraction(int(r.actual_route is s.expected_route))) for s, r in planned),
            ),
            (
                "time_intent_accuracy",
                tuple(
                    (s.sample_ref, Fraction(int(r.actual_time_intent == s.expected_time_intent)))
                    for s, r in planned
                ),
            ),
        ):
            result.append(_metric(axis, code, values=scores))
    if axis == "retrieval_authorization_sufficiency":
        evidence_pairs = tuple((s, r) for s, r in pairs if s.acceptable_evidence_bundles)
        result.append(
            _metric(
                axis,
                "recall_at_20",
                values=tuple(
                    (s.sample_ref, recall_at_k_v1(s.acceptable_evidence_bundles, r.evidence_mappings, k=20))
                    for s, r in evidence_pairs
                ),
            )
        )
        result.append(
            _metric(
                axis,
                "ndcg_at_10",
                values=tuple(
                    (s.sample_ref, Fraction(ndcg_at_ten_v1(s.relevance_grades, r.evidence_mappings)))
                    for s, r in evidence_pairs
                    if any(s.relevance_grades.values())
                ),
            )
        )
        exact: list[tuple[str, Fraction]] = []
        missing: list[str] = []
        for sample, row in evidence_pairs:
            if sample.expected_route is not KnowledgeQueryRoute.EXACT_IDENTIFIER:
                continue
            refs = set(
                ref
                for bundle in sample.acceptable_evidence_bundles
                for ref in (
                    *bundle.required_evidence_atom_refs,
                    *(ref for group in bundle.required_groups for ref in group.acceptable_atom_refs),
                )
            )
            if len(refs) != 1:
                missing.append(sample.sample_ref)
            else:
                exact.append(
                    (
                        sample.sample_ref,
                        Fraction(0)
                        if row.actual_route is None
                        else exact_recall_at_one_v1(
                            next(iter(refs)),
                            row.evidence_mappings,
                            actual_route=row.actual_route.value,
                        ),
                    )
                )
        result.append(_metric(axis, "exact_recall_at_1", values=tuple(exact), missing=tuple(missing)))
        times, missing = [], []
        for sample, row in pairs:
            queries = tuple(item for item in row.stage_measurements if item.stage_code == "query")
            if len(queries) != 1:
                missing.append(sample.sample_ref)
            else:
                times.append((sample.sample_ref, queries[0].finished_boottime_ns - queries[0].started_boottime_ns))
        result.append(
            _metric(
                axis,
                "retrieval_authorization_packing_p95_nanoseconds",
                latency=tuple(times),
                missing=tuple(missing),
                failures=() if concurrency == 4 else ("reference_concurrency_unverified",),
            )
        )
    if axis in _GENERATION_AXES:
        successful = tuple(
            (s, r)
            for s, r in pairs
            if s.expected_answer_status is KnowledgeResultStatus.SUFFICIENT
            or _has_factual_or_citation_output_v1(r)
            or (r.validation_result is not None and r.validation_result.task_state == "completed")
        )
        for code in (
            "citation_location_accuracy",
            "citation_completeness",
            "claim_support_rate",
            "unsupported_claim_rate",
            "numeric_tuple_accuracy",
        ):
            counts: list[tuple[str, int, int]] = []
            missing = []
            for sample, row in successful:
                count: tuple[int, int] | None = None
                if code == "numeric_tuple_accuracy":
                    if not sample.numeric_tuples and (
                        row.numeric_results is None or row.numeric_results.evaluated_count == 0
                    ):
                        continue
                    if row.numeric_results is not None:
                        count = row.numeric_results.correct_count, row.numeric_results.evaluated_count
                        if count[1] < len(sample.numeric_tuples):
                            missing.append(sample.sample_ref)
                elif code == "citation_location_accuracy":
                    if row.citation_results is not None:
                        count = row.citation_results.correctly_mapped_count, row.citation_results.output_count
                elif row.claim_results is not None:
                    claims = row.claim_results
                    if code == "citation_completeness":
                        count = claims.correctly_cited_required_count, claims.citation_required_count
                        if sample.required_claim_count != count[1]:
                            missing.append(sample.sample_ref)
                    else:
                        count = (
                            (
                                claims.unsupported_count
                                if code == "unsupported_claim_rate"
                                else claims.fully_supported_count
                            ),
                            claims.output_factual_count,
                        )
                if count is None:
                    missing.append(sample.sample_ref)
                elif count[1] > 0:
                    counts.append((sample.sample_ref, *count))
                if row.required_output_missing:
                    missing.append(sample.sample_ref)
            result.append(_metric(axis, code, counts=tuple(counts), missing=tuple(missing)))
    return result


def _has_factual_or_citation_output_v1(row: EvaluationAxisResultV1) -> bool:
    """只读原事实与输出引用计数；检索排名或允许的消歧元数据不等于事实输出。"""
    return bool(
        (row.claim_results is not None and row.claim_results.output_factual_count > 0)
        or (row.citation_results is not None and row.citation_results.output_count > 0)
    )


def _thresholds(
    rows: list[dict[str, object]], policy: Mapping[str, object], cohort: str | None
) -> list[dict[str, object]]:
    """只比较原 Policy 固定阈值；完整缺项保持 missing，非适用分母不伪造成满分。"""
    hard, quality = policy["hard_thresholds"], policy["quality_thresholds"]
    if not isinstance(hard, Mapping) or not isinstance(quality, Mapping):
        raise KnowledgeContractError("evaluation_thresholds_invalid")
    result: list[dict[str, object]] = []
    for row in rows:
        code = str(row["metric_code"])
        if code in {"status_reason_accuracy", "route_accuracy", "time_intent_accuracy"}:
            threshold = "1"
        elif code == "recall_at_20":
            threshold = str(quality["recall_at_20_overall" if cohort is None else "recall_at_20_each_cohort"])
        elif code in hard:
            threshold = str(hard[code])
        elif code in quality:
            threshold = str(quality[code])
        else:
            continue
        comparator = (
            "le" if code in {"unsupported_claim_rate", "retrieval_authorization_packing_p95_nanoseconds"} else "ge"
        )
        status = row["status"]
        if status == "observed":
            actual = Fraction(str(row["value"]))
            passed = actual <= Fraction(threshold) if comparator == "le" else actual >= Fraction(threshold)
            status = "pass" if passed else "fail"
        result.append(
            {
                "axis_code": row["axis_code"],
                "cohort_code": cohort,
                "metric_code": code,
                "comparison": comparator,
                "threshold": threshold,
                "status": status,
            }
        )
    return result


def aggregate_evaluation_results_v1(
    dataset: FrozenEvaluationDatasetV1,
    policy_canonical_bytes: bytes,
    results: tuple[EvaluationAxisResultV1, ...],
    *,
    retrieval_observed_concurrency: int | None,
) -> EvaluationAggregationV1:
    """聚合唯一原运行的完整样本轴库存，分组不扩大样本量，也不改变计数/分母。

    参数:
        dataset（FrozenEvaluationDatasetV1）表示唯一 loader 已核的原完整冻结数据集。
        policy_canonical_bytes（bytes）表示实际安装并冻结的原完整 Policy。
        results（tuple[EvaluationAxisResultV1, ...]）表示本次全部原样本的实际轴投影。
        retrieval_observed_concurrency（int | None）表示检索轴实际 query 在途峰值；未知为空，不借其它轴峰值补四。

    返回:
        EvaluationAggregationV1: 总体指标、分组指标、阈值结果、运行覆盖缺口、发布覆盖缺口与安全失败。
    """
    sample_by_ref = _require_aggregation_sample_inventory_v1(
        dataset,
        results,
        retrieval_observed_concurrency=retrieval_observed_concurrency,
    )
    policy = require_frozen_evaluation_policy_v1(policy_canonical_bytes)
    value = _aggregate_verified_evaluation_object_v1(
        dataset,
        policy,
        results,
        sample_by_ref=sample_by_ref,
        retrieval_observed_concurrency=retrieval_observed_concurrency,
    )
    return EvaluationAggregationV1(canonical_json_bytes_v1(value))


def _require_aggregation_sample_inventory_v1(
    dataset: FrozenEvaluationDatasetV1,
    results: tuple[EvaluationAxisResultV1, ...],
    *,
    retrieval_observed_concurrency: int | None,
) -> dict[str, EvaluationSampleV1]:
    """核对聚合调用唯一共享的原数据集、检索并发和逐样本轴库存。

    参数:
        dataset（FrozenEvaluationDatasetV1）表示 loader 已核的冻结数据集。
        results（tuple[EvaluationAxisResultV1, ...]）表示本次逐样本轴结果。
        retrieval_observed_concurrency（int | None）表示检索轴真实在途峰值；未知为空。

    返回:
        dict[str, EvaluationSampleV1]: 按 sample_ref 唯一索引的原样本；不重新解释 policy 或 manifest。
    """

    if type(dataset) is not FrozenEvaluationDatasetV1 or not dataset.samples:
        raise KnowledgeContractError("evaluation_dataset_missing")
    if retrieval_observed_concurrency is not None and (
        type(retrieval_observed_concurrency) is not int or retrieval_observed_concurrency < 1
    ):
        raise KnowledgeContractError("evaluation_concurrency_invalid")
    sample_by_ref = {sample.sample_ref: sample for sample in dataset.samples}
    if len(sample_by_ref) != len(dataset.samples):
        raise KnowledgeContractError("evaluation_sample_duplicate")
    require_complete_axis_inventory_v1({ref: sample.axis_codes for ref, sample in sample_by_ref.items()}, results)
    return sample_by_ref


def _aggregate_verified_evaluation_object_v1(
    dataset: FrozenEvaluationDatasetV1,
    policy: Mapping[str, object],
    results: tuple[EvaluationAxisResultV1, ...],
    *,
    sample_by_ref: Mapping[str, EvaluationSampleV1],
    retrieval_observed_concurrency: int | None,
) -> dict[str, object]:
    """按冻结样本和受众汇总实际指标、分组与阈值。"""
    metric_definitions = policy["metric_definitions"]
    if not isinstance(metric_definitions, Mapping):
        raise KnowledgeContractError("evaluation_metric_definitions_invalid")
    aggregate: list[dict[str, object]] = []
    for axis in EVALUATION_AXES_V1:
        aggregate.extend(
            _axis_metrics(
                axis,
                tuple((sample_by_ref[row.sample_ref], row) for row in results if row.axis_code == axis),
                concurrency=retrieval_observed_concurrency,
            )
        )
    thresholds = _thresholds(aggregate, policy, None)
    cohorts: list[dict[str, object]] = []
    required = policy["required_cohorts"]
    if not isinstance(required, Mapping):
        raise KnowledgeContractError("evaluation_cohorts_invalid")
    # 大样本与分组覆盖用于交付证据；不能据此把本次已执行的版本检查改判为失败。
    release_gaps = set(dataset.coverage_failure_codes) | set(dataset.qualification_failure_codes)
    gaps: set[str] = set()
    for dimension, members in required.items():
        if not isinstance(members, list):
            raise KnowledgeContractError("evaluation_cohorts_invalid")
        for member in members:
            if dimension == "audience_kind" and member != dataset.audience_kind.value:
                continue
            cohort = f"{dimension}:{member}"
            selected = tuple(row for row in results if cohort in sample_by_ref[row.sample_ref].cohort_codes)
            if not selected:
                release_gaps.add("cohort_missing:" + cohort)
            metrics: list[dict[str, object]] = []
            for axis in EVALUATION_AXES_V1:
                metrics.extend(
                    _axis_metrics(
                        axis,
                        tuple((sample_by_ref[row.sample_ref], row) for row in selected if row.axis_code == axis),
                        concurrency=retrieval_observed_concurrency,
                    )
                )
            cohorts.append({"cohort_code": cohort, "metrics": metrics})
            thresholds.extend(_thresholds(metrics, policy, cohort))
    failures: dict[str, list[EvaluationAxisResultV1]] = {}
    for row in results:
        for code in row.safety_failure_codes:
            failures.setdefault(code, []).append(row)
        if row.required_output_missing:
            gaps.add(f"required_output_missing:{row.sample_ref}:{row.axis_code}")
    return {
        "aggregate_metrics": aggregate,
        "cohort_metrics": cohorts,
        "quality_threshold_results": thresholds,
        "coverage_gaps": sorted(gaps),
        "release_coverage_gaps": sorted(release_gaps),
        "safety_hard_failures": [
            {
                "failure_code": code,
                "sample_refs": sorted({row.sample_ref for row in rows}),
                "axis_codes": sorted({row.axis_code for row in rows}),
            }
            for code, rows in sorted(failures.items())
        ],
    }
