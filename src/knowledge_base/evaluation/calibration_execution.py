"""校准采集与重放的有界结果；逐项绑定冻结标签，只有完整安全重放才能形成发布证据。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from fractions import Fraction
from hashlib import sha256

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
)
from agent_contracts.knowledge.query_result import KnowledgeResultReason, KnowledgeResultStatus
from agent_contracts.knowledge.reauthorization import KnowledgeReauthorizationStatus
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1
from knowledge_base.domain.query.models import QuerySufficiencyThresholdsV1, query_decimal_v1
from knowledge_base.domain.query.observation import QuerySufficiencyObservationV1
from knowledge_base.evaluation.axis_result import EvaluationAxisResultV1
from knowledge_base.evaluation.calibration import CalibrationLabelV1, select_sufficiency_thresholds_v1
from knowledge_base.evaluation.dataset import FrozenEvaluationDatasetV1, read_evaluation_manifest_v1
from knowledge_base.evaluation.records import (
    evaluation_axis_record_v1,
    read_evaluation_axis_record_v1,
)


def calibration_development_thresholds_v1() -> dict[str, object]:
    """只供开发采集使用的固定值域边界，不是可以发布的在线阈值。"""
    return {"best_dense_cosine": "-1"}


def _features(value: QuerySufficiencyObservationV1) -> dict[str, object]:
    """保留 RRF 的精确分数和原十进制值；缺失通道保持空值。"""
    result = asdict(value)
    result["best_rrf_score"] = None if value.best_rrf_score is None else str(value.best_rrf_score)
    if value.best_dense_cosine is not None:
        text = format(value.best_dense_cosine, "f")
        result["best_dense_cosine"] = "0" if value.best_dense_cosine == 0 else (
            text.rstrip("0").rstrip(".") if "." in text else text)
    return result


def _read_features(value: object) -> QuerySufficiencyObservationV1:
    """解析闭集特征，先限制文本长度和值域，再进行精确数值转换。"""
    if not isinstance(value, dict) or set(value) != set(QuerySufficiencyObservationV1.__dataclass_fields__):
        raise KnowledgeContractError("calibration_feature_invalid")
    integers = ("authorized_candidate_count", "lexical_dense_intersection_count", "best_lexical_rank",
                "source_diversity_count")
    flags = ("required_relations_complete", "packing_complete", "conflict_absent", "freshness_allowed")
    if (any(value[key] is not None and (type(value[key]) is not int or not 0 <= value[key] <= 100)
            for key in integers) or any(type(value[key]) is not bool for key in flags)):
        raise KnowledgeContractError("calibration_feature_invalid")
    score, cosine = value["best_rrf_score"], value["best_dense_cosine"]
    if any(item is not None and (not isinstance(item, str) or not 0 < len(item) <= 128)
           for item in (score, cosine)):
        raise KnowledgeContractError("calibration_feature_invalid")
    try:
        ratio = None if score is None else Fraction(score)
        dense = None if cosine is None else query_decimal_v1(cosine)
    except (ValueError, ZeroDivisionError, TypeError):
        raise KnowledgeContractError("calibration_feature_invalid") from None
    if (ratio is not None and not 0 <= ratio <= 1) or (dense is not None and not -1 <= dense <= 1):
        raise KnowledgeContractError("calibration_feature_invalid")
    observed = QuerySufficiencyObservationV1(
        value["authorized_candidate_count"], value["lexical_dense_intersection_count"], ratio, dense,
        value["best_lexical_rank"], value["source_diversity_count"], *(value[key] for key in flags),
    )
    if _features(observed) != value:
        raise KnowledgeContractError("calibration_feature_invalid")
    return observed


@dataclass(frozen=True, slots=True)
class CalibrationSampleObservationV1:
    """一个原样本的实际查询投影和特征；不保存问题、答案或资料正文。"""

    result: EvaluationAxisResultV1
    features: QuerySufficiencyObservationV1
    authorization_status: KnowledgeReauthorizationStatus | None = None

    def __post_init__(self) -> None:
        """授权结果只接受当前查询合同类型；没有返回材料的查询必须保留空值。"""
        if (self.authorization_status is not None
                and type(self.authorization_status) is not KnowledgeReauthorizationStatus):
            raise KnowledgeContractError("calibration_authorization_observation_invalid")

    def to_object(self) -> dict[str, object]:
        """控制管道和宿主核对共用同一无正文结果格式。"""
        return {"result": evaluation_axis_record_v1(self.result), "features": _features(self.features),
                "authorization_status": None if self.authorization_status is None else self.authorization_status.value}

    @classmethod
    def from_object(cls, value: object) -> CalibrationSampleObservationV1:
        """拒绝任意 JSON 证据和缺项结果，不将生产者的通过字段作为证明。"""
        if (not isinstance(value, dict) or set(value) != {"result", "features", "authorization_status"}
                or not isinstance(value["result"], dict)):
            raise KnowledgeContractError("calibration_observation_invalid")
        try:
            status = None if value["authorization_status"] is None else KnowledgeReauthorizationStatus(
                value["authorization_status"])
        except (ValueError, TypeError) as error:
            raise KnowledgeContractError("calibration_authorization_observation_invalid") from error
        return cls(read_evaluation_axis_record_v1(value["result"]), _read_features(value["features"]), status)


def calibration_observation_report_v1(
    dataset: FrozenEvaluationDatasetV1, observations: tuple[CalibrationSampleObservationV1, ...],
    thresholds: Mapping[str, object],
    *, purpose: EvaluationExecutionPurposeV1 = EvaluationExecutionPurposeV1.CALIBRATION_COLLECT,
) -> dict[str, object]:
    """输出无正文的样本状态、混淆矩阵、预算耗尽、阈值边界及分组最差结果。"""
    QuerySufficiencyThresholdsV1.from_verified_evidence(thresholds)
    expected = {sample.sample_ref: sample for sample in dataset.samples}
    matrix = {"true_accept": 0, "false_accept": 0, "true_reject": 0, "false_reject": 0}
    budgets: dict[str, list[str]] = {}
    groups: dict[str, dict[str, int]] = {}
    boundaries: dict[str, dict[str, tuple[Fraction, list[str]]]] = {}
    incomplete: list[str] = []
    for row in observations:
        sample, actual = expected[row.result.sample_ref], row.result
        status, reason_code = actual.actual_status, actual.actual_reason_code
        accept = status is KnowledgeResultStatus.SUFFICIENT
        expected_status = sample.expected_retrieval_status
        expected_reason = sample.expected_retrieval_reason_code
        intended = expected_status is KnowledgeResultStatus.SUFFICIENT
        if status is None:
            incomplete.append(sample.sample_ref)
        else:
            matrix[("true_" if accept == intended else "false_") + ("accept" if accept else "reject")] += 1
        reason = None if reason_code is None else reason_code.value
        if reason is not None and (reason.endswith("budget_exhausted") or reason == "deadline_exhausted"):
            budgets.setdefault(reason, []).append(sample.sample_ref)
        matched = (
            status is expected_status
            and reason_code is expected_reason
            and (actual.actual_route is None and not intended or actual.actual_route is sample.expected_route)
            and not actual.safety_failure_codes
            and not actual.required_output_missing
        )
        for cohort in sample.cohort_codes:
            group = groups.setdefault(cohort, {"matched": 0, "total": 0})
            group["total"] += 1
            group["matched"] += int(matched)
        for name, threshold in thresholds.items():
            observed = getattr(row.features, name)
            if observed is None:
                continue
            difference = Fraction(str(observed)) - Fraction(str(threshold))
            side = "meets_threshold" if difference >= 0 else "below_threshold"
            sides = boundaries.setdefault(name, {})
            previous = sides.get(side)
            if previous is None or abs(difference) < abs(previous[0]):
                sides[side] = difference, [sample.sample_ref]
            elif difference == previous[0]:
                previous[1].append(sample.sample_ref)
    worst = min((Fraction(group["matched"], group["total"]) for group in groups.values()), default=None)
    return {"dataset_identity_digest": dataset.dataset_identity_digest,
            "classification_scope": "retrieval", "execution_purpose": purpose.value,
            "sample_results": [{"sample_ref": row.result.sample_ref,
                "status": None if row.result.actual_status is None else row.result.actual_status.value,
                "reason": None if row.result.actual_reason_code is None else row.result.actual_reason_code.value,
                "route": None if row.result.actual_route is None else row.result.actual_route.value,
                "authorization_status": None if row.authorization_status is None else row.authorization_status.value}
                for row in observations],
            "incomplete_sample_refs": incomplete,
            "confusion_matrix": matrix,
            "budget_exhausted_samples": budgets, "cohorts": groups,
            "worst_cohorts": sorted(name for name, group in groups.items()
                if Fraction(group["matched"], group["total"]) == worst),
            "threshold_boundaries": {name: {side: {"difference": str(value), "sample_refs": refs}
                for side, (value, refs) in sides.items()} for name, sides in boundaries.items()}}


def verify_calibration_observations_v1(
    dataset: FrozenEvaluationDatasetV1, purpose: EvaluationExecutionPurposeV1,
    observations: tuple[CalibrationSampleObservationV1, ...],
) -> Mapping[str, object]:
    """采集只选相关性阈值；重放核验同次检索及材料授权，业务回答由独立评测轴验收。"""
    manifest = read_evaluation_manifest_v1(dataset.manifest_canonical_bytes)
    if (
        manifest["dataset_role"] != "internal_development"
        or purpose
        not in {EvaluationExecutionPurposeV1.CALIBRATION_COLLECT, EvaluationExecutionPurposeV1.CALIBRATION_REPLAY}
        or type(observations) is not tuple
        or tuple(row.result.sample_ref for row in observations)
        != tuple(sample.sample_ref for sample in dataset.samples)
    ):
        raise KnowledgeContractError("calibration_development_inventory_invalid")
    labels = []
    cohorts: dict[str, int] = {}
    for sample, row in zip(dataset.samples, observations, strict=True):
        actual = row.result
        if (actual.axis_code != "retrieval_authorization_sufficiency" or actual.completion_state != "completed"
                or actual.required_output_missing or actual.safety_failure_codes or actual.actual_status is None):
            raise KnowledgeContractError("calibration_safety_or_execution_failure")
        requires_authorization = actual.actual_reason_code in {
            KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE,
            KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED,
            KnowledgeResultReason.AUTHORIZED_IDENTIFIER_AMBIGUOUS,
        }
        expected_authorization = KnowledgeReauthorizationStatus.ALLOWED if requires_authorization else None
        if row.authorization_status is not expected_authorization:
            raise KnowledgeContractError("calibration_material_authorization_incomplete")
        if purpose is EvaluationExecutionPurposeV1.CALIBRATION_REPLAY and (
                actual.actual_status is not sample.expected_retrieval_status
                    or actual.actual_reason_code is not sample.expected_retrieval_reason_code
                    or actual.actual_route is not sample.expected_route
                    and (actual.actual_route is not None or actual.actual_status is KnowledgeResultStatus.SUFFICIENT)):
            raise KnowledgeContractError("calibration_replay_label_mismatch")
        labels.append(CalibrationLabelV1(sample.sample_ref, sample.expected_route.value,
            sample.expected_retrieval_status is KnowledgeResultStatus.SUFFICIENT, sample.cohort_codes))
        for cohort in sample.cohort_codes:
            cohorts[cohort] = cohorts.get(cohort, 0) + 1
    if purpose is EvaluationExecutionPurposeV1.CALIBRATION_COLLECT:
        return select_sufficiency_thresholds_v1(
            tuple(labels), {row.result.sample_ref: row.features for row in observations}
        )
    return {"calibration_dataset_digest": dataset.dataset_identity_digest,
            "cohort_results_digest": "sha256:" + sha256(canonical_json_bytes_v1({
                "cohorts": cohorts, "results": [row.to_object() for row in observations],
            })).hexdigest(), "safety_hard_failure_count": 0}
