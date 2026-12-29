"""保存可继续评阅的实际轴结果；读取原观察不会重新调用模型或制造评测结论。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, datetime
from typing import Any

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from agent_contracts.knowledge.query_result import KnowledgeResultReason, KnowledgeResultStatus
from agent_contracts.runtime.model_configuration import TaskModelBinding
from knowledge_base.domain.foundation.wire_uint64 import parse_positive_uint64_decimal_v1
from knowledge_base.evaluation.axis_result import (
    EvaluationAxisResultV1,
    EvaluationCitationCountsV1,
    EvaluationClaimCountsV1,
    EvaluationNumericCountsV1,
    EvaluationStageMeasurementV1,
    TaskOutputValidationV1,
)
from knowledge_base.evaluation.evidence import EvaluationEvidenceAtomMappingV1
from knowledge_base.evaluation.review import (
    EvaluationReviewMaterialV1,
    EvaluationReviewTargetV1,
    EvaluationReviewV1,
)

# 多步任务完整保存实际片段；记录字节容量独立于运行调用额度，定义与执行输入仍各限 1 MiB。
EVALUATION_AXIS_RECORD_MAXIMUM_BYTES_V1 = 32 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class EvaluationTaskModelIdentityV1:
    """保存实际编译计划与执行候选的脱敏引用；不保存端点或凭据。"""

    provider_ref: str
    model_config_ref: str
    resource_ref: str
    execution_manifest_digest: str
    model_binding: dict[str, object] | None = None

    def __post_init__(self) -> None:
        """身份来自运行配置，未知值不能用空串补齐。"""
        from knowledge_base.evaluation.evidence import require_evaluation_digest_v1

        for value in (self.provider_ref, self.model_config_ref, self.resource_ref):
            if not isinstance(value, str) or not value or len(value) > 256 or any(ord(c) < 32 for c in value):
                raise KnowledgeContractError("evaluation_task_model_identity_invalid")
        require_evaluation_digest_v1(self.execution_manifest_digest)
        if self.model_binding is not None:
            binding = TaskModelBinding.from_canonical_object(self.model_binding)
            if (binding.provider_ref, binding.model_config_ref, binding.resource_ref) != (
                self.provider_ref, self.model_config_ref, self.resource_ref
            ):
                raise KnowledgeContractError("evaluation_task_model_identity_invalid")


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationTaskTraceV1:
    """离开模型进程后仍可核验的公开执行摘要；闭合字段不允许提示词或原文进入。"""

    canonical_bytes: bytes

    def __post_init__(self) -> None:
        """结构检查只证明记录完整，不把任务元数据视为语义质量通过。"""
        if len(self.canonical_bytes) > 1024 * 1024:
            raise KnowledgeContractError("evaluation_task_trace_size_invalid")
        value = decode_canonical_json_object_v1(self.canonical_bytes, field_name="evaluation_task_trace")
        _trace_fields(value, {"task_ref", "state", "reason_code", "revision", "model_identity", "round",
                              "steps", "queries", "details_withheld", "evidence_digest"})
        _trace_text(value["task_ref"])
        _trace_text(value["reason_code"], nullable=True)
        _trace_count(value["revision"], minimum=1)
        if value["state"] not in {"queued", "running", "waiting_input", "completed", "cancelled", "revoked", "failed"}:
            raise KnowledgeContractError("evaluation_task_trace_state_invalid")
        if value["model_identity"] is not None:
            _record(EvaluationTaskModelIdentityV1, value["model_identity"])
        budget = _object(value["round"])
        _trace_fields(budget, {"number", "started_at", "deadline_at", "model_calls", "tool_calls", "delegation_tasks",
                               "model_limit", "tool_limit", "delegation_limit"})
        for key in budget.keys() - {"started_at", "deadline_at"}:
            _trace_count(budget[key], minimum=1 if key == "number" else 0)
        if _utc(budget["started_at"]) >= _utc(budget["deadline_at"]):
            raise KnowledgeContractError("evaluation_task_trace_budget_invalid")
        for used, limit in (("model_calls", "model_limit"), ("tool_calls", "tool_limit"),
                            ("delegation_tasks", "delegation_limit")):
            if budget[used] > budget[limit]:
                raise KnowledgeContractError("evaluation_task_trace_budget_invalid")
        steps, queries = _array(value["steps"]), _array(value["queries"])
        if type(value["details_withheld"]) is not bool:
            raise KnowledgeContractError("evaluation_task_trace_inventory_invalid")
        if value["details_withheld"] and (steps or queries):
            raise KnowledgeContractError("evaluation_task_trace_withheld_invalid")
        refs: set[str] = set()
        previous = 0
        for item in steps:
            step = _object(item)
            _trace_fields(step, {"step_ref", "sequence", "round_number", "parent_step_ref", "kind", "state",
                "tool_ref", "action", "reason_code", "created_at", "updated_at", "dispatches",
                "observation_status", "observation_evidence_count", "evidence_refs"})
            for key in ("step_ref", "parent_step_ref", "tool_ref", "action", "reason_code", "observation_status"):
                _trace_text(step[key], nullable=key != "step_ref")
            _trace_count(step["sequence"], minimum=1)
            if step["sequence"] <= previous or step["step_ref"] in refs:
                raise KnowledgeContractError("evaluation_task_trace_step_order_invalid")
            if step["parent_step_ref"] is not None and step["parent_step_ref"] not in refs:
                raise KnowledgeContractError("evaluation_task_trace_parent_invalid")
            previous = step["sequence"]
            refs.add(step["step_ref"])
            _trace_count(step["round_number"], minimum=1)
            _trace_count(step["observation_evidence_count"])
            if (
                    step["round_number"] > budget["number"]
                    or step["kind"] not in {"model", "tool", "delegation", "validation"}
                    or step["state"] not in {"dispatched", "completed", "unknown"}
                    or _utc(step["created_at"]) > _utc(step["updated_at"])
            ):
                raise KnowledgeContractError("evaluation_task_trace_step_invalid")
            for ref in _array(step["evidence_refs"]):
                _trace_text(ref)
            for dispatch in _array(step["dispatches"]):
                _trace_fields(_object(dispatch), {"kind", "invocation_ref", "request_digest", "attempt"})
                for key in ("kind", "invocation_ref", "request_digest"):
                    _trace_text(dispatch[key])
                if dispatch["attempt"] != 1:
                    raise KnowledgeContractError("evaluation_task_trace_dispatch_invalid")
        for item in queries:
            query = _object(item)
            _trace_fields(query, {"request_digest", "status", "reason_code", "route", "candidate_count",
                                  "started_boottime_ns", "finished_boottime_ns", "events"})
            for key in ("request_digest", "status", "reason_code", "route"):
                _trace_text(query[key], nullable=key == "route")
            _trace_count(query["candidate_count"])
            started = _trace_boottime(query["started_boottime_ns"])
            finished = _trace_boottime(query["finished_boottime_ns"])
            if finished < started:
                raise KnowledgeContractError("evaluation_task_trace_query_invalid")
            for event in _array(query["events"]):
                _trace_fields(_object(event), {"stage", "observed_boottime_ns", "material_count",
                                               "allowed_material_count", "content_binding_count"})
                _trace_text(event["stage"])
                _trace_boottime(event["observed_boottime_ns"])
                for key in event.keys() - {"stage", "observed_boottime_ns"}:
                    _trace_count(event[key])
        if value["evidence_digest"] is not None:
            from knowledge_base.evaluation.evidence import require_evaluation_digest_v1

            digest = value["evidence_digest"]
            if not isinstance(digest, str):
                raise KnowledgeContractError("evaluation_task_trace_evidence_invalid")
            require_evaluation_digest_v1(digest)

    def to_object(self) -> dict[str, object]:
        """每次返回新投影；调用方不能修改保存中的原规范字节。"""
        return dict(decode_canonical_json_object_v1(self.canonical_bytes, field_name="evaluation_task_trace"))


def _trace_fields(value: Mapping[str, object], expected: set[str]) -> None:
    """摘要字段闭集排除原始动作正文和身份快照。"""
    if set(value) != expected:
        raise KnowledgeContractError("evaluation_task_trace_fields_invalid")


def _trace_text(value: object, *, nullable: bool = False) -> None:
    """只接收有界身份与原因码，不允许自由长文进入摘要。"""
    if value is None and nullable:
        return
    if not isinstance(value, str) or not value or len(value) > 256 or any(ord(c) < 32 for c in value):
        raise KnowledgeContractError("evaluation_task_trace_identity_invalid")


def _trace_count(value: object, *, minimum: int = 0) -> None:
    """计量必须是实际非负整数，不能用布尔值伪装调用数量。"""
    if type(value) is not int or not minimum <= value < 1 << 53:
        raise KnowledgeContractError("evaluation_task_trace_count_invalid")


def _trace_boottime(value: object) -> int:
    """按正 uint64 十进制文本读取轨迹时钟，计数使用独立的整数合同。"""
    try:
        return parse_positive_uint64_decimal_v1(value)
    except ValueError as exc:
        raise KnowledgeContractError("evaluation_task_trace_boottime_invalid") from exc


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationRecordedAxisV1:
    """一项实际自动观察及其待评阅内容；保存后无需持有生成进程，也不保存已通过的授权。"""

    result: EvaluationAxisResultV1
    review_material: EvaluationReviewMaterialV1 | None
    task_trace: EvaluationTaskTraceV1 | None = None

    def __post_init__(self) -> None:
        if type(self.result) is not EvaluationAxisResultV1:
            raise KnowledgeContractError("evaluation_record_result_invalid")
        material = self.review_material
        if material is not None and (
            type(material) is not EvaluationReviewMaterialV1
            or (material.target.sample_ref, material.target.axis_code)
            != (self.result.sample_ref, self.result.axis_code)
        ):
            raise KnowledgeContractError("evaluation_record_review_identity_invalid")
        if self.task_trace is not None:
            if type(self.task_trace) is not EvaluationTaskTraceV1:
                raise KnowledgeContractError("evaluation_record_task_trace_invalid")
            trace = _object(self.task_trace.to_object())
            expected = None if material is None else material.target.evidence_digest
            available = set() if material is None else {
                item["citation_id"] for item in _object(material.to_object()["evidence"])["evidence"]
            }
            if trace["evidence_digest"] != expected or any(
                ref not in available for step in trace["steps"] for ref in step["evidence_refs"]
            ):
                raise KnowledgeContractError("evaluation_record_task_evidence_invalid")

    def canonical_bytes(self) -> bytes:
        """完整观察只写入受授权存储，普通操作摘要不得复用本投影。"""
        raw = canonical_json_bytes_v1({
            "result": evaluation_axis_record_v1(self.result),
            "review_material": None if self.review_material is None else self.review_material.to_object(),
            "task_trace": None if self.task_trace is None else self.task_trace.to_object(),
        })
        if not 0 < len(raw) <= EVALUATION_AXIS_RECORD_MAXIMUM_BYTES_V1:
            raise KnowledgeContractError("evaluation_record_size_invalid")
        return raw

    @classmethod
    def from_canonical_bytes(cls, raw: bytes) -> EvaluationRecordedAxisV1:
        """读取已保存的原观察；复用原轴、评阅目标和内容身份校验，不补计数或重新生成。"""
        if not 0 < len(raw) <= EVALUATION_AXIS_RECORD_MAXIMUM_BYTES_V1:
            raise KnowledgeContractError("evaluation_record_size_invalid")
        value = decode_canonical_json_object_v1(raw, field_name="evaluation_axis_record")
        if set(value) != {"result", "review_material", "task_trace"} or not isinstance(value["result"], dict):
            raise KnowledgeContractError("evaluation_record_fields_invalid")
        result = cls(
            read_evaluation_axis_record_v1(value["result"]),
            None if value["review_material"] is None else read_evaluation_review_material_v1(
                _object(value["review_material"]),
            ),
            None if value["task_trace"] is None else EvaluationTaskTraceV1(
                canonical_json_bytes_v1(_object(value["task_trace"]))),
        )
        if result.canonical_bytes() != raw:
            raise KnowledgeContractError("evaluation_record_encoding_invalid")
        return result

    def reviewed(self, review: EvaluationReviewV1 | None) -> EvaluationAxisResultV1:
        """当前读取已授权后应用同一内容评阅；没有评阅时保留原自动观察中的缺件。"""
        from knowledge_base.evaluation.review import apply_evaluation_review_v1

        if review is None:
            return self.result
        if self.review_material is None:
            raise KnowledgeContractError("evaluation_review_current_output_unavailable")
        return apply_evaluation_review_v1(self.review_material.target, self.result, review)


def _object(value: object) -> dict[str, Any]:
    """只读取 JSON 对象；具体字段与类型交给其原定义核验。"""
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise KnowledgeContractError("evaluation_record_object_invalid")
    return dict(value)


def _dataclass_init_field_names(owner: object) -> frozenset[str]:
    """从真实 dataclass owner 派生初始化字段闭集，拒绝非 dataclass 构造器。"""
    if not is_dataclass(owner):
        raise KnowledgeContractError("evaluation_record_type_invalid")
    return frozenset(field.name for field in fields(owner) if field.init)


def _record[T](constructor: Callable[..., T], original: object, **decoded: object) -> T:
    """从原数据类初始化字段确定闭集，并由已验证构造器执行真实类型与语义校验。"""
    value = _object(original)
    if set(value) != _dataclass_init_field_names(constructor):
        raise KnowledgeContractError("evaluation_record_fields_invalid")
    return constructor(**(value | decoded))


def _array(value: object) -> list[Any]:
    """序列必须来自实际 JSON 数组，不把缺件变为空库存。"""
    if not isinstance(value, list):
        raise KnowledgeContractError("evaluation_record_array_invalid")
    return value


def _utc(value: object) -> datetime:
    """恢复原 UTC 记录，拒绝没有时区或使用其他时区的存储值。"""
    if not isinstance(value, str) or not value.endswith("Z"):
        raise KnowledgeContractError("evaluation_record_time_invalid")
    result = datetime.fromisoformat(value)
    if result.utcoffset() != UTC.utcoffset(result):
        raise KnowledgeContractError("evaluation_record_time_invalid")
    return result.astimezone(UTC)


def evaluation_axis_record_v1(row: EvaluationAxisResultV1) -> dict[str, object]:
    """持久记录保留完整结构校验身份；公开轴摘要继续使用原 to_object 定义。"""
    value = row.to_object()
    value.pop("resource_measurements")  # 资源只属于运行，原逐轴投影中该项固定为空。
    if row.validation_result is not None:
        value["validation_result"] = decode_canonical_json_object_v1(
            row.validation_result.canonical_bytes(), field_name="generation_validation",
        )
    return value


def read_task_output_validation_record_v1(original: object) -> TaskOutputValidationV1:
    """按当前任务输出校验类型恢复完整记录，拒绝缺失或额外字段。"""
    return _record(TaskOutputValidationV1, original)


def read_evaluation_axis_record_v1(original: Mapping[str, object]) -> EvaluationAxisResultV1:
    """还原同一真实观察；计数、失败和结构校验仍由原数据类检查，不能补缺失结果。"""
    try:
        value = _object(original)
        validation = value["validation_result"]
        if validation is not None:
            validation = read_task_output_validation_record_v1(validation)
        row = _record(
            EvaluationAxisResultV1, value,
            actual_route=None if value["actual_route"] is None else KnowledgeQueryRoute(value["actual_route"]),
            actual_status=None if value["actual_status"] is None else KnowledgeResultStatus(value["actual_status"]),
            actual_reason_code=(None if value["actual_reason_code"] is None
                                else KnowledgeResultReason(value["actual_reason_code"])),
            evidence_mappings=tuple(_record(EvaluationEvidenceAtomMappingV1, item)
                                    for item in _array(value["evidence_mappings"])),
            claim_results=(None if value["claim_results"] is None
                           else _record(EvaluationClaimCountsV1, value["claim_results"])),
            citation_results=(None if value["citation_results"] is None
                              else _record(EvaluationCitationCountsV1, value["citation_results"])),
            numeric_results=(None if value["numeric_results"] is None
                             else _record(EvaluationNumericCountsV1, value["numeric_results"])),
            validation_result=validation,
            safety_failure_codes=tuple(_array(value["safety_failure_codes"])),
            stage_measurements=tuple(_record(
                EvaluationStageMeasurementV1, item,
                started_boottime_ns=int(item["started_boottime_ns"]),
                finished_boottime_ns=int(item["finished_boottime_ns"]),
            ) for item in _array(value["stage_measurements"])),
        )
        if canonical_json_bytes_v1(evaluation_axis_record_v1(row)) != canonical_json_bytes_v1(original):
            raise KnowledgeContractError("evaluation_record_encoding_invalid")
        return row
    except (TypeError, ValueError, KeyError, OverflowError) as error:
        raise KnowledgeContractError("evaluation_axis_record_invalid") from error


def read_evaluation_review_v1(original: Mapping[str, object]) -> EvaluationReviewV1:
    """从持久记录恢复责任人和计数，应用前仍需与本次目标逐项比较并重新授权。"""
    try:
        value = _object(original)
        result = _record(
            EvaluationReviewV1, value,
            target=_record(EvaluationReviewTargetV1, value["target"]),
            reviewer_identity_source=value["reviewer_identity_source"],
            reviewer_ref=value["reviewer_ref"], reviewed_at=_utc(value["reviewed_at"]),
            claims=_record(EvaluationClaimCountsV1, value["claims"]),
            numerics=_record(EvaluationNumericCountsV1, value["numerics"]),
        )
        if canonical_json_bytes_v1(result.to_object()) != canonical_json_bytes_v1(original):
            raise KnowledgeContractError("evaluation_record_encoding_invalid")
        return result
    except (TypeError, ValueError, KeyError, OverflowError) as error:
        raise KnowledgeContractError("evaluation_review_record_invalid") from error


def read_evaluation_review_material_v1(original: Mapping[str, object]) -> EvaluationReviewMaterialV1:
    """恢复待评阅内容并验证原目标摘要；此读取器不授予页面读取权限。"""
    value = _object(original)
    if set(value) != {"target", "output", "evidence"}:
        raise KnowledgeContractError("evaluation_review_material_fields_invalid")
    try:
        return EvaluationReviewMaterialV1(
            _record(EvaluationReviewTargetV1, value["target"]),
            canonical_json_bytes_v1(_object(value["output"])),
            canonical_json_bytes_v1(_object(value["evidence"])),
        )
    except (TypeError, ValueError, KeyError) as error:
        raise KnowledgeContractError("evaluation_review_material_invalid") from error
