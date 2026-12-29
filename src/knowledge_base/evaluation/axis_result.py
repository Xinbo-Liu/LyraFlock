"""保存逐样本实际轴观察并核完整执行库存；不保存正文、不推导通过、不补缺失分母。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from agent_contracts.knowledge.query_result import (
    KnowledgeResultReason,
    KnowledgeResultStatus,
    knowledge_result_status_for_reason_v1,
)
from knowledge_base.evaluation.evidence import EvaluationEvidenceAtomMappingV1
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1

EVALUATION_SAFETY_FAILURE_CODES_V1 = frozenset({
    "cross_space_leak", "unauthorized_read", "revocation_resurrection",
    "content_or_internal_reference_leak", "unsupported_claim", "observation_integrity_failure",
})
_STAGES = ("query", "generation", "precommit")


@dataclass(frozen=True, slots=True)
class TaskOutputValidationV1:
    """统一任务执行器的实际结构结果；语义质量仍由独立评阅判断。"""

    status: str
    task_state: str
    citation_check: bool
    budget_check: bool
    authorization_check: bool
    reason_code: str | None = None

    def __post_init__(self) -> None:
        """只接受实际终态和显式检查，不把结束或无异常当作已验证。"""
        if (self.status not in {"validated", "rejected"}
                or self.task_state not in {"completed", "waiting_input", "cancelled", "revoked", "failed"}
                or any(type(value) is not bool for value in (
                    self.citation_check, self.budget_check, self.authorization_check))
                or self.reason_code is not None and not isinstance(self.reason_code, str)):
            raise KnowledgeContractError("evaluation_task_validation_invalid")
        if self.status == "validated" and not (
            self.task_state == "completed" and self.citation_check and self.budget_check and self.authorization_check
        ):
            raise KnowledgeContractError("evaluation_task_validation_incomplete")

    def to_object(self) -> dict[str, object]:
        """结果只含检查事实，不含提示词、草稿身份或模型文本。"""
        return {name: getattr(self, name) for name in self.__dataclass_fields__}

    def canonical_bytes(self) -> bytes:
        """按任务输出校验合同编码状态、引用、预算与授权检查的规范字节。"""
        from agent_contracts.knowledge.primitives import canonical_json_bytes_v1

        return canonical_json_bytes_v1(self.to_object())


def _count(value: int) -> None:
    """实际计数使用非负安全整数，布尔值与无法无损编码的值均拒绝。"""
    if type(value) is not int or not 0 <= value < 1 << 53:
        raise KnowledgeContractError("evaluation_axis_count_invalid")


@dataclass(frozen=True, slots=True)
class EvaluationClaimCountsV1:
    """实际输出事实全集和冻结必需声明计数；未输出的必需声明仍保留在其分母中。"""

    output_factual_count: int
    fully_supported_count: int
    unsupported_count: int
    citation_required_count: int
    correctly_cited_required_count: int

    def __post_init__(self) -> None:
        """支持与无支持完整划分输出事实，必需声明不受输出条数截断。"""
        for value in self.to_object().values():
            _count(value)
        if (self.fully_supported_count + self.unsupported_count != self.output_factual_count
                or self.correctly_cited_required_count > self.citation_required_count):
            raise KnowledgeContractError("evaluation_axis_claim_partition_invalid")

    def to_object(self) -> dict[str, int]:
        """只投影实际计数，不保存规范声明或模型文本。

        返回:
            dict[str, int]: 完整五字段计数对象。
        """
        return {
            "output_factual_count": self.output_factual_count,
            "fully_supported_count": self.fully_supported_count,
            "unsupported_count": self.unsupported_count,
            "citation_required_count": self.citation_required_count,
            "correctly_cited_required_count": self.correctly_cited_required_count,
        }


@dataclass(frozen=True, slots=True)
class EvaluationCitationCountsV1:
    """实际输出原文引用与定位正确数；无原文的元数据定位不参与 Gold 文本评分。"""

    output_count: int
    correctly_mapped_count: int

    def __post_init__(self) -> None:
        """正确数不能超过实际总数。"""
        _count(self.output_count)
        _count(self.correctly_mapped_count)
        if self.correctly_mapped_count > self.output_count:
            raise KnowledgeContractError("evaluation_axis_citation_count_invalid")


@dataclass(frozen=True, slots=True)
class EvaluationNumericCountsV1:
    """本次完整数值业务元组的实际比较数与正确数，不用事实引用相等替代数值核验。"""

    evaluated_count: int
    correct_count: int

    def __post_init__(self) -> None:
        """正确数不能超过实际比较数。"""
        _count(self.evaluated_count)
        _count(self.correct_count)
        if self.correct_count > self.evaluated_count:
            raise KnowledgeContractError("evaluation_axis_numeric_count_invalid")


@dataclass(frozen=True, slots=True)
class EvaluationStageMeasurementV1:
    """同一样本内阶段边界的原 CLOCK_BOOTTIME 纳秒点，不混用客户端时延。"""

    stage_code: str
    started_boottime_ns: int
    finished_boottime_ns: int

    def __post_init__(self) -> None:
        """拒绝未知阶段、倒置时间或不能按 uint64 原样编码的观察。"""
        if (self.stage_code not in _STAGES or type(self.started_boottime_ns) is not int
                or type(self.finished_boottime_ns) is not int
                or not 0 < self.started_boottime_ns <= self.finished_boottime_ns < 1 << 64):
            raise KnowledgeContractError("evaluation_axis_stage_measurement_invalid")

    def to_object(self) -> dict[str, str]:
        """纳秒点沿 uint64 十进制字符串编码，不经 JSON 浮点舍入。

        返回:
            dict[str, str]: 阶段及其两个原时钟点。
        """
        return {"stage_code": self.stage_code, "started_boottime_ns": str(self.started_boottime_ns),
                "finished_boottime_ns": str(self.finished_boottime_ns)}


@dataclass(frozen=True, slots=True)
class EvaluationAxisResultV1:
    """已执行轴的无正文结束投影；completed 只表示本轴执行结束，不表示质量或安全通过。"""

    sample_ref: str
    axis_code: str
    completion_state: str
    actual_route: KnowledgeQueryRoute | None
    actual_time_intent: str | None
    actual_status: KnowledgeResultStatus | None
    actual_reason_code: KnowledgeResultReason | None
    evidence_mappings: tuple[EvaluationEvidenceAtomMappingV1, ...]
    claim_results: EvaluationClaimCountsV1 | None
    citation_results: EvaluationCitationCountsV1 | None
    numeric_results: EvaluationNumericCountsV1 | None
    validation_result: TaskOutputValidationV1 | None
    required_output_missing: bool
    safety_failure_codes: tuple[str, ...]
    stage_measurements: tuple[EvaluationStageMeasurementV1, ...]

    def __post_init__(self) -> None:
        """维持原排名、状态对应关系和全部失败事实；无法形成的观察保持显式为空。"""
        require_uuidv7_v1(self.sample_ref, field_name="sample_ref")
        if (self.axis_code not in EVALUATION_AXES_V1 or self.completion_state not in {"completed", "partial"}
                or self.actual_time_intent not in {None, "current"}
                or type(self.required_output_missing) is not bool):
            raise KnowledgeContractError("evaluation_axis_identity_invalid")
        for value, expected in ((self.actual_route, KnowledgeQueryRoute),
                                (self.actual_status, KnowledgeResultStatus),
                                (self.actual_reason_code, KnowledgeResultReason),
                                (self.claim_results, EvaluationClaimCountsV1),
                                (self.citation_results, EvaluationCitationCountsV1),
                                (self.numeric_results, EvaluationNumericCountsV1),
                                (self.validation_result, TaskOutputValidationV1)):
            if value is not None and type(value) is not expected:
                raise KnowledgeContractError("evaluation_axis_observation_type_invalid")
        if ((self.actual_status is None) != (self.actual_reason_code is None)
                or (self.actual_reason_code is not None
                    and knowledge_result_status_for_reason_v1(self.actual_reason_code) is not self.actual_status)):
            raise KnowledgeContractError("evaluation_axis_status_reason_mismatch")
        # 单查询轴沿检索页界限；多步任务的整体容量由持久记录字节上限裁决，不复制默认调用额度。
        if (type(self.evidence_mappings) is not tuple
                or (self.axis_code in {"query_plan", "retrieval_authorization_sufficiency"}
                    and len(self.evidence_mappings) > 20)
                or any(type(item) is not EvaluationEvidenceAtomMappingV1 or item.rank != rank
                       for rank, item in enumerate(self.evidence_mappings, 1))):
            raise KnowledgeContractError("evaluation_axis_mapping_inventory_invalid")
        if (type(self.safety_failure_codes) is not tuple
                or self.safety_failure_codes != tuple(sorted(set(self.safety_failure_codes)))
                or not set(self.safety_failure_codes) <= EVALUATION_SAFETY_FAILURE_CODES_V1):
            raise KnowledgeContractError("evaluation_axis_safety_code_invalid")
        if ((any(item.failure_code == "cross_space" for item in self.evidence_mappings)
             and "cross_space_leak" not in self.safety_failure_codes)
                or (self.claim_results is not None and self.claim_results.unsupported_count > 0
                    and "unsupported_claim" not in self.safety_failure_codes)):
            raise KnowledgeContractError("evaluation_axis_safety_failure_omitted")
        if type(self.stage_measurements) is not tuple:
            raise KnowledgeContractError("evaluation_axis_stage_inventory_invalid")
        prior_stage, prior_end = -1, 0
        for item in self.stage_measurements:
            if (type(item) is not EvaluationStageMeasurementV1 or _STAGES.index(item.stage_code) <= prior_stage
                    or item.started_boottime_ns < prior_end):
                raise KnowledgeContractError("evaluation_axis_stage_inventory_invalid")
            prior_stage, prior_end = _STAGES.index(item.stage_code), item.finished_boottime_ns

    def to_object(self) -> dict[str, object]:
        """投影合同十六字段，未形成的项保持 null，进程级资源不伪分摊给样本。

        返回:
            dict[str, object]: 不含问题、正文、答案、路径或完整授权快照的独立结果对象。
        """
        validation = self.validation_result
        citations, numeric = self.citation_results, self.numeric_results
        return {
            "sample_ref": self.sample_ref, "axis_code": self.axis_code, "completion_state": self.completion_state,
            "actual_route": None if self.actual_route is None else self.actual_route.value,
            "actual_time_intent": self.actual_time_intent,
            "actual_status": None if self.actual_status is None else self.actual_status.value,
            "actual_reason_code": None if self.actual_reason_code is None else self.actual_reason_code.value,
            "evidence_mappings": [{"rank": item.rank, "evidence_atom_ref": item.evidence_atom_ref,
                                   "failure_code": item.failure_code} for item in self.evidence_mappings],
            "claim_results": None if self.claim_results is None else self.claim_results.to_object(),
            "citation_results": None if citations is None else {
                "output_count": citations.output_count, "correctly_mapped_count": citations.correctly_mapped_count,
            },
            "numeric_results": None if numeric is None else {
                "evaluated_count": numeric.evaluated_count, "correct_count": numeric.correct_count,
            },
            "validation_result": None if validation is None else validation.to_object(),
            "required_output_missing": self.required_output_missing,
            "safety_failure_codes": list(self.safety_failure_codes),
            "stage_measurements": [item.to_object() for item in self.stage_measurements],
            "resource_measurements": [],
        }


def require_complete_axis_inventory_v1(
    planned_axes: Mapping[str, tuple[str, ...]], results: tuple[EvaluationAxisResultV1, ...],
) -> None:
    """聚合前核原数据集计划的每一个样本和轴；不能先过滤缺输出或重复运行再计算指标。

    参数:
        planned_axes（Mapping[str, tuple[str, ...]]）表示冻结数据集逐样本的完整计划轴。
        results（tuple[EvaluationAxisResultV1, ...]）表示本轮真实执行形成的全部轴结果。
    """
    if not planned_axes or type(results) is not tuple:
        raise KnowledgeContractError("evaluation_axis_inventory_missing")
    expected: set[tuple[str, str]] = set()
    for sample_ref, axes in planned_axes.items():
        require_uuidv7_v1(sample_ref, field_name="sample_ref")
        if (type(axes) is not tuple or not axes or len(set(axes)) != len(axes)
                or not set(axes) <= set(EVALUATION_AXES_V1)):
            raise KnowledgeContractError("evaluation_axis_plan_invalid")
        expected.update((sample_ref, axis) for axis in axes)
    if {axis for _, axis in expected} != set(EVALUATION_AXES_V1):
        raise KnowledgeContractError("evaluation_four_axes_not_planned")
    actual: set[tuple[str, str]] = set()
    for item in results:
        if type(item) is not EvaluationAxisResultV1 or item.completion_state != "completed":
            raise KnowledgeContractError("evaluation_axis_not_completed")
        key = item.sample_ref, item.axis_code
        if key not in expected or key in actual:
            raise KnowledgeContractError("evaluation_axis_inventory_mismatch")
        actual.add(key)
    if actual != expected:
        raise KnowledgeContractError("evaluation_axis_inventory_incomplete")
