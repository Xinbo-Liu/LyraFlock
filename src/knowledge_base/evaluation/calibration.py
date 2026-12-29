"""从冻结开发标签与实际特征选取阈值；真实重放和受信记录发布由调用流程负责。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from decimal import Decimal

from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from knowledge_base.domain.query.models import QuerySufficiencyThresholdsV1
from knowledge_base.domain.query.observation import QuerySufficiencyObservationV1


@dataclass(frozen=True, slots=True)
class CalibrationLabelV1:
    """原开发样本标签，不能根据查询或模型返回的状态修改。"""

    sample_ref: str
    expected_route: str
    expected_sufficient: bool
    cohort_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        """标签必须显式给出路由、预期与排序唯一的原分组。"""
        require_uuidv7_v1(self.sample_ref, field_name="sample_ref")
        if (self.expected_route not in {"exact_identifier", "hybrid"} or type(self.expected_sufficient) is not bool
                or type(self.cohort_codes) is not tuple or not self.cohort_codes
                or any(not isinstance(code, str) or not code for code in self.cohort_codes)
                or self.cohort_codes != tuple(sorted(set(self.cohort_codes)))):
            raise KnowledgeContractError("calibration_label_invalid")


def _decimal_text(value: Decimal) -> str:
    """只移除冗余零，保持原有限十进制值，不使用当前 Decimal 上下文舍入。"""
    if type(value) is not Decimal or not value.is_finite() or not -1 <= value <= 1:
        raise KnowledgeContractError("calibration_feature_invalid")
    parts = value.as_tuple()
    if type(parts.exponent) is not int or parts.exponent < -126 or len(parts.digits) > 128:
        raise KnowledgeContractError("calibration_feature_invalid")
    result = format(value, "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".")
    return "0" if value == 0 else result


def select_sufficiency_thresholds_v1(
    labels: tuple[CalibrationLabelV1, ...], observations: Mapping[str, QuerySufficiencyObservationV1],
) -> Mapping[str, object]:
    """逐项消费全部开发观测，按合格 hybrid 标签选择相关性阈值，不对版本检查集调参。

    参数:
        labels（tuple[CalibrationLabelV1, ...]）表示已验证属于同一冻结内部开发集的原标签。
        observations（Mapping[str, QuerySufficiencyObservationV1]）表示同次开发采集返回的实际十特征。

    返回:
        Mapping[str, object]: 语义相关性阈值；最终策略实际重放后才能形成校准记录。
    """
    if (type(labels) is not tuple or not labels or any(type(label) is not CalibrationLabelV1 for label in labels)
            or len({label.sample_ref for label in labels}) != len(labels)
            or set(observations) != {label.sample_ref for label in labels}
            or any(type(value) is not QuerySufficiencyObservationV1 for value in observations.values())):
        raise KnowledgeContractError("calibration_observation_inventory_invalid")
    selected: list[QuerySufficiencyThresholdsV1] = []
    for label in labels:
        if not label.expected_sufficient or label.expected_route != "hybrid":
            continue
        actual = observations[label.sample_ref]
        if actual.best_dense_cosine is None:
            raise KnowledgeContractError("calibration_required_feature_missing")
        values: dict[str, object] = {
            "best_dense_cosine": _decimal_text(actual.best_dense_cosine),
        }
        selected.append(QuerySufficiencyThresholdsV1.from_verified_evidence(values))
    if not selected:
        raise KnowledgeContractError("calibration_sufficient_hybrid_samples_missing")
    return asdict(QuerySufficiencyThresholdsV1(
        best_dense_cosine=_decimal_text(min(Decimal(value.best_dense_cosine) for value in selected)),
    ))
