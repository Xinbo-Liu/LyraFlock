"""构造评测结束候选并分别报告版本结论与交付证据；不执行结果采用、授权读取或宿主清理。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal

from agent_contracts.foundation.references import is_wire_safe_reference
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.evaluation.evaluation_target import EvaluationTargetBindingV1
from knowledge_base.evaluation.aggregation import (
    _aggregate_verified_evaluation_object_v1,
    _require_aggregation_sample_inventory_v1,
)
from knowledge_base.evaluation.axis_result import EvaluationAxisResultV1
from knowledge_base.evaluation.dataset import FrozenEvaluationDatasetV1, read_version_evaluation_manifest_v1
from knowledge_base.evaluation.evidence import require_evaluation_digest_v1
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1, require_frozen_evaluation_policy_v1

_FAILURE_STAGES = frozenset(
    {
        "input_load",
        "execution",
        "query_plan_axis",
        "retrieval_authorization_axis",
        "generation_axis",
        "end_to_end_axis",
        "aggregation",
        "artifact_commit",
        "cleanup",
        "operator_cancel",
    }
)
_FAILURE_CODES = frozenset(
    {
        "input_digest_mismatch",
        "artifact_unavailable",
        "environment_mismatch",
        "dependency_unavailable",
        "resource_exhausted",
        "deadline_exhausted",
        "evaluation_process_crashed",
        "artifact_commit_failed",
        "cleanup_failed",
        "operator_canceled",
    }
)

# 结构验证套件与固定并发性能属于项目交付证据。缺少这些观察不要求每次资料更新重跑，
# 但一旦执行并发现失败，仍不能从本次版本结论中隐藏。
_RELEASE_OBSERVATION_METRICS = frozenset({
    "retrieval_authorization_packing_p95_nanoseconds",
})
_INVALID_QUALIFICATION_INPUTS = frozenset({
    "space_mismatch", "dataset_identity_mismatch", "population_snapshot_invalid", "sampling_window_invalid",
    "sampling_method_mismatch", "exclusion_inventory_invalid", "contamination_check_failed",
    "near_duplicate_check_failed",
})


def _threshold_accepts_version(row: Mapping[str, object], populated_cohorts: frozenset[str]) -> bool:
    """未采样分组不虚构失败或通过；已执行失败、缺声明评阅和缺输出仍阻断版本。"""
    if row["status"] == "fail":
        return False
    if row["cohort_code"] is not None and row["cohort_code"] not in populated_cohorts:
        return True
    return row["status"] in {"pass", "not_applicable"} or (
        row["status"] == "missing" and row["metric_code"] in _RELEASE_OBSERVATION_METRICS
    )


def _uint64(value: int | None) -> str | None:
    """保留未知原始观察为空，已观察 uint64 使用十进制字符串而不丢精度。"""
    if value is None:
        return None
    if type(value) is not int or not 0 <= value < 1 << 64:
        raise KnowledgeContractError("evaluation_resource_measurement_invalid")
    return str(value)


@dataclass(frozen=True, slots=True)
class EvaluationRunResourceObservationV1:
    """原运行的单调起止、实际 CPU 差量、RSS 峰值和检索轴 query 在途峰值；没有观测不得填写零。"""

    started_boottime_ns: int
    finished_boottime_ns: int
    user_cpu_nanoseconds: int | None
    system_cpu_nanoseconds: int | None
    peak_rss_bytes: int | None
    retrieval_observed_concurrency: int | None

    def __post_init__(self) -> None:
        """资源数值界限与时序逐项固定，不接受时延日志推断的伪观察。"""
        for value in (
            self.started_boottime_ns,
            self.finished_boottime_ns,
            self.user_cpu_nanoseconds,
            self.system_cpu_nanoseconds,
            self.peak_rss_bytes,
            self.retrieval_observed_concurrency,
        ):
            _uint64(value)
        if (
            type(self.started_boottime_ns) is not int or type(self.finished_boottime_ns) is not int
            or not 0 < self.started_boottime_ns <= self.finished_boottime_ns
            or self.peak_rss_bytes == 0
            or self.retrieval_observed_concurrency == 0
        ):
            raise KnowledgeContractError("evaluation_resource_measurement_invalid")

    def to_object(self) -> dict[str, str | None]:
        """同原结束对象内嵌资源观察，不添加样本摊分或另存资源身份。

        返回:
            dict[str, str | None]: 原六字段无损字符串投影，未知项仍为空。
        """
        return {
            "started_boottime_ns": _uint64(self.started_boottime_ns),
            "finished_boottime_ns": _uint64(self.finished_boottime_ns),
            "user_cpu_nanoseconds": _uint64(self.user_cpu_nanoseconds),
            "system_cpu_nanoseconds": _uint64(self.system_cpu_nanoseconds),
            "peak_rss_bytes": _uint64(self.peak_rss_bytes),
            "retrieval_observed_concurrency": _uint64(self.retrieval_observed_concurrency),
        }

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> EvaluationRunResourceObservationV1:
        """只接收原六字段的无损十进制观察；未知项保持为空。"""
        if set(value) != {field.name for field in fields(cls)}:
            raise KnowledgeContractError("evaluation_resource_measurement_invalid")
        parsed: dict[str, Any] = {}
        for name, item in value.items():
            if item is None:
                parsed[name] = None
            elif isinstance(item, str) and re.fullmatch(r"0|[1-9][0-9]{0,19}", item):
                parsed[name] = int(item)
            else:
                raise KnowledgeContractError("evaluation_resource_measurement_invalid")
        if parsed["started_boottime_ns"] is None or parsed["finished_boottime_ns"] is None:
            raise KnowledgeContractError("evaluation_resource_measurement_invalid")
        return cls(**parsed)


def _time(value: datetime) -> str:
    """结束记录只保留实际 UTC 六微秒，不填系统默认时区。"""
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
        raise KnowledgeContractError("evaluation_ending_time_invalid")
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True, slots=True)
class EvaluationExecutionReceiptV1:
    """宿主核定的执行、未启动及清理观察；只证明运行事实，不含答案或质量决定。"""

    run_ref: str
    target_identity_digest: str
    definition_digest: str
    dataset_identity_digest: str
    policy_digest: str
    result_kind: str
    producer_exit_code: int | None
    cleanup_status: str
    environment_profile: str
    started_at: datetime | None
    finished_at: datetime
    resources: EvaluationRunResourceObservationV1 | None
    failure_stage: str | None
    failure_code: str | None

    def __post_init__(self) -> None:
        require_uuidv7_v1(self.run_ref, field_name="run_ref")
        for value in (self.target_identity_digest, self.definition_digest,
                      self.dataset_identity_digest, self.policy_digest):
            require_evaluation_digest_v1(value)
        if self.started_at is not None:
            _time(self.started_at)
        _time(self.finished_at)
        if (self.cleanup_status not in {"clean", "failed"}
                or self.environment_profile not in {"production", "isolated_test"}
                or (self.resources is not None and type(self.resources) is not EvaluationRunResourceObservationV1)):
            raise KnowledgeContractError("evaluation_execution_receipt_invalid")
        _require_ending_failure(self.result_kind, self.failure_stage, self.failure_code)
        if self.started_at is None:
            if (self.producer_exit_code is not None or self.resources is not None
                    or self.result_kind != "failed_infrastructure" or self.failure_stage != "input_load"
                    or self.failure_code != "environment_mismatch"):
                raise KnowledgeContractError("evaluation_execution_receipt_invalid")
        elif (self.finished_at < self.started_at or type(self.producer_exit_code) is not int
                or not 0 <= self.producer_exit_code <= 255):
            raise KnowledgeContractError("evaluation_execution_receipt_invalid")
        if self.result_kind == "completed" and self.producer_exit_code != 0:
            raise KnowledgeContractError("evaluation_execution_receipt_invalid")

    def canonical_bytes(self) -> bytes:
        """有界退出记录保存实际资源，完整样本与答案继续留在逐轴存储中。"""
        value = {field.name: getattr(self, field.name) for field in fields(self)}
        value.update(started_at=None if self.started_at is None else _time(self.started_at),
                     finished_at=_time(self.finished_at),
                     resources=None if self.resources is None else self.resources.to_object())
        return canonical_json_bytes_v1({"schema_version": "kb.evaluation-execution-receipt/1", **value})

    @classmethod
    def from_canonical_bytes(cls, raw: bytes) -> EvaluationExecutionReceiptV1:
        """解析同一宿主回执，不用缺失数值代填真实资源消耗。"""
        if not 0 < len(raw) <= 16384:
            raise KnowledgeContractError("evaluation_execution_receipt_invalid")
        value: dict[str, Any] = dict(decode_canonical_json_object_v1(raw, field_name="evaluation execution receipt"))
        if value.pop("schema_version", None) != "kb.evaluation-execution-receipt/1" or set(value) != {
            field.name for field in fields(cls)
        }:
            raise KnowledgeContractError("evaluation_execution_receipt_invalid")
        try:
            resource = value["resources"]
            if resource is not None:
                if not isinstance(resource, dict):
                    raise ValueError("resource fields")
                value["resources"] = EvaluationRunResourceObservationV1.from_object(resource)
            for name in ("started_at", "finished_at"):
                if name != "started_at" or value[name] is not None:
                    value[name] = datetime.fromisoformat(value[name])
            result = cls(**value)
        except (TypeError, ValueError, OverflowError):
            raise KnowledgeContractError("evaluation_execution_receipt_invalid") from None
        if result.canonical_bytes() != raw:
            raise KnowledgeContractError("evaluation_execution_receipt_invalid")
        return result


def _require_ending_failure(kind: str, stage: str | None, code: str | None) -> None:
    """执行回执与质量聚合共用失败语义；只有完整执行可以没有失败原因。"""
    if kind not in {"completed", "failed_infrastructure", "canceled"}:
        raise KnowledgeContractError("evaluation_ending_input_invalid")
    if kind == "completed":
        if stage is not None or code is not None:
            raise KnowledgeContractError("evaluation_completed_failure_invalid")
    elif stage not in _FAILURE_STAGES or code not in _FAILURE_CODES:
        raise KnowledgeContractError("evaluation_failure_identity_invalid")
    if (kind == "canceled") != (stage == "operator_cancel" and code == "operator_canceled"):
        raise KnowledgeContractError("evaluation_cancel_identity_invalid")
    if kind != "canceled" and (stage == "operator_cancel" or code == "operator_canceled"):
        raise KnowledgeContractError("evaluation_cancel_identity_invalid")


def _completion(dataset: FrozenEvaluationDatasetV1, results: tuple[EvaluationAxisResultV1, ...]) -> dict[str, str]:
    """失败运行保留已执行库存，但不能把缺失、部分或重复轴称为完成。"""
    planned = {(sample.sample_ref, axis) for sample in dataset.samples for axis in sample.axis_codes}
    actual: dict[tuple[str, str], str] = {}
    if type(results) is not tuple:
        raise KnowledgeContractError("evaluation_axis_inventory_invalid")
    for row in results:
        if type(row) is not EvaluationAxisResultV1:
            raise KnowledgeContractError("evaluation_axis_inventory_invalid")
        key = row.sample_ref, row.axis_code
        if key not in planned or key in actual:
            raise KnowledgeContractError("evaluation_axis_inventory_mismatch")
        actual[key] = row.completion_state
    result: dict[str, str] = {}
    for axis in EVALUATION_AXES_V1:
        expected = {key for key in planned if key[1] == axis}
        rows = {key: state for key, state in actual.items() if key[1] == axis}
        result[axis] = (
            "completed"
            if expected and set(rows) == expected and set(rows.values()) == {"completed"}
            else "partial"
            if rows
            else "not_started"
        )
    return result


def form_evaluation_ending_v1(
    *,
    receipt: EvaluationExecutionReceiptV1,
    manifest_canonical_bytes: bytes,
    dataset: FrozenEvaluationDatasetV1 | None,
    target: EvaluationTargetBindingV1,
    policy_canonical_bytes: bytes,
    axis_results: tuple[EvaluationAxisResultV1, ...],
    authority_source: Literal["application", "workbench"],
    review_input_digest: str,
    result_artifacts: tuple[tuple[str, str], ...] = (),
    review_methods: tuple[Literal["human", "agent"], ...] = (),
) -> bytes:
    """形成同一完整身份的结束候选字节；它本身没有授权、清理或制品持久化能力。

    参数:
        receipt 表示已核定的实际退出、资源和清理记录，调用方不能另传一套执行身份。
        manifest_canonical_bytes 表示冻结目录；失败收尾只读取这些身份字段，不需要资料正文。
        dataset 表示质量判定所需的完整授权资料集；执行失败时必须为空，不重新加载正文。
        target（EvaluationTargetBindingV1）表示本次固定原目标，不从结果反写目标。
        policy_canonical_bytes（bytes）表示本次实际安装的完整规范 Policy。
        axis_results（tuple[EvaluationAxisResultV1, ...]）表示截至结束的原样本轴观察。
        authority_source 表示本次实际访问状态来源；工作台结果只能在隔离环境判定本次版本。
        review_input_digest 表示数据库核定的完整观察及评阅身份，逐轴明细仍从原记录分页读取。
        result_artifacts（tuple[tuple[str, str], ...]）表示原结果制品的排序引用与实际 SHA，不含正文或自由路径。
        review_methods 表示实际采用的评阅方式；代理方式保留局限标识，版本及交付质量结论按各自证据条件判定。

    返回:
        bytes: 同一运行的规范结束候选；应用流程核对原退出回执及当前权限后，才交存储事务采用。
    """
    require_evaluation_digest_v1(review_input_digest)
    if (
        type(receipt) is not EvaluationExecutionReceiptV1
        or type(target) is not EvaluationTargetBindingV1
        or authority_source not in {"application", "workbench"}
        or (authority_source == "workbench" and receipt.environment_profile != "isolated_test")
        or (receipt.result_kind == "completed" and type(dataset) is not FrozenEvaluationDatasetV1)
        or (receipt.result_kind != "completed" and (dataset is not None or axis_results))
    ):
        raise KnowledgeContractError("evaluation_ending_input_invalid")
    result_kind, resources = receipt.result_kind, receipt.resources
    start = None if receipt.started_at is None else _time(receipt.started_at)
    finish = _time(receipt.finished_at)
    policy = require_frozen_evaluation_policy_v1(policy_canonical_bytes)
    manifest = read_version_evaluation_manifest_v1(manifest_canonical_bytes)
    if (
        manifest["space_ref"] != target.space_ref
        or policy["evaluator_artifact_digest"] != target.implementation_artifact_digest
        or receipt.target_identity_digest != target.evaluation_target_identity_digest
        or receipt.policy_digest != policy["evaluation_policy_digest"]
        or receipt.dataset_identity_digest != manifest["dataset_identity_digest"]
        or (dataset is not None and dataset.manifest_canonical_bytes != manifest_canonical_bytes)
    ):
        raise KnowledgeContractError("evaluation_ending_identity_mismatch")
    if type(result_artifacts) is not tuple or result_artifacts != tuple(sorted(set(result_artifacts))):
        raise KnowledgeContractError("evaluation_result_artifact_inventory_invalid")
    artifacts: list[dict[str, str]] = []
    seen: set[str] = set()
    for ref, digest in result_artifacts:
        if not is_wire_safe_reference(ref):
            raise KnowledgeContractError("evaluation_result_artifact_reference_invalid")
        require_evaluation_digest_v1(digest)
        if ref in seen:
            raise KnowledgeContractError("evaluation_result_artifact_duplicate")
        seen.add(ref)
        artifacts.append({"artifact_ref": ref, "sha256": digest})
    # 失败收尾没有重新判定全部轴；原逐轴记录仍可按授权读取，不能填成全部未执行。
    completion = None if dataset is None else _completion(dataset, axis_results)
    if resources is not None and any(
        not resources.started_boottime_ns
        <= stage.started_boottime_ns
        <= stage.finished_boottime_ns
        <= resources.finished_boottime_ns
        for row in axis_results
        for stage in row.stage_measurements
    ):
        raise KnowledgeContractError("evaluation_stage_outside_run_observation")
    aggregate: Mapping[str, object] = {
        "aggregate_metrics": [],
        "cohort_metrics": [],
        "quality_threshold_results": [],
        "coverage_gaps": [],
        "release_coverage_gaps": [],
        "safety_hard_failures": [],
    }
    if dataset is not None and completion is not None and set(completion.values()) == {"completed"}:
        retrieval_observed_concurrency = (
            None if resources is None else resources.retrieval_observed_concurrency
        )
        sample_by_ref = _require_aggregation_sample_inventory_v1(
            dataset,
            axis_results,
            retrieval_observed_concurrency=retrieval_observed_concurrency,
        )
        aggregate = _aggregate_verified_evaluation_object_v1(
            dataset,
            policy,
            axis_results,
            sample_by_ref=sample_by_ref,
            retrieval_observed_concurrency=retrieval_observed_concurrency,
        )
    else:
        failed: dict[str, set[str]] = {}
        for row in axis_results:
            for code in row.safety_failure_codes:
                failed.setdefault(code, set()).add(row.sample_ref)
        aggregate = {
            **aggregate,
            "coverage_gaps": ["axis_inventory_incomplete"] if result_kind == "completed" else [],
            "safety_hard_failures": [
                {
                    "failure_code": code,
                    "sample_refs": sorted(refs),
                    "axis_codes": sorted({r.axis_code for r in axis_results if code in r.safety_failure_codes}),
                }
                for code, refs in sorted(failed.items())
            ],
        }
    gaps = aggregate["coverage_gaps"]
    thresholds = aggregate["quality_threshold_results"]
    if not isinstance(gaps, list) or not isinstance(thresholds, list):
        raise KnowledgeContractError("evaluation_aggregate_invalid")
    release_gaps = aggregate["release_coverage_gaps"]
    if not isinstance(release_gaps, list):
        raise KnowledgeContractError("evaluation_aggregate_invalid")
    if result_kind == "completed" and (
        resources is None
        or any(
            value is None
            for value in (
                resources.user_cpu_nanoseconds,
                resources.system_cpu_nanoseconds,
                resources.peak_rss_bytes,
            )
        )
    ):
        release_gaps = sorted(set(release_gaps) | {"run_resource_observation_missing"})
    qualification: str | None = None
    if dataset is not None and dataset.qualification_canonical_bytes is not None:
        record = decode_canonical_json_object_v1(dataset.qualification_canonical_bytes, field_name="qualification")
        qualification = str(record["qualification_digest"])
        require_evaluation_digest_v1(qualification)
    limitations = ["internal_self_evaluation_only"]
    if "agent" in review_methods:
        limitations.append("agent_review_internal_only")
    if receipt.environment_profile == "isolated_test":
        limitations.append("isolated_integration_only")
    if manifest["data_basis"] == "synthetic":
        limitations.append("synthetic_data_only")
    if authority_source == "workbench":
        limitations.append("workbench_account_authority")
    populated_cohorts = frozenset() if dataset is None else frozenset(
        code for sample in dataset.samples for code in sample.cohort_codes)
    invalid_qualification = frozenset() if dataset is None else _INVALID_QUALIFICATION_INPUTS.intersection(
        dataset.qualification_failure_codes)
    accepted = (
        result_kind == "completed"
        and completion is not None
        and set(completion.values()) == {"completed"}
        and not aggregate["safety_hard_failures"]
        and not gaps
        and all(isinstance(row, dict) and _threshold_accepts_version(row, populated_cohorts) for row in thresholds)
        and receipt.cleanup_status == "clean"
        and (manifest["data_basis"] == "real" or (
            receipt.environment_profile == "isolated_test" and authority_source == "workbench"
        ))
        and not invalid_qualification
    )
    release_accepted = (
        accepted and authority_source == "application" and manifest["data_basis"] == "real"
        and not release_gaps and qualification is not None
        and all(isinstance(row, dict) and row["status"] in {"pass", "not_applicable"} for row in thresholds)
    )
    if not release_accepted:
        limitations.append("final_delivery_evidence_incomplete")
    result: dict[str, object] = {
        "schema_version": "kb.knowledge-version-evaluation-result/1",
        "run_ref": receipt.run_ref,
        "validation_mode": "internal_self_evaluation",
        "environment_profile": receipt.environment_profile,
        "authority_source": authority_source,
        "space_ref": target.space_ref,
        "audience_kind": manifest["audience_kind"],
        "knowledge_version_ref": target.knowledge_version_ref,
        "data_basis": manifest["data_basis"],
        "dataset_identity_digest": receipt.dataset_identity_digest,
        "evaluation_target_identity_digest": target.evaluation_target_identity_digest,
        "evaluation_policy_digest": policy["evaluation_policy_digest"],
        "qualification_digest": qualification,
        "result_kind": result_kind,
        "axis_completion": completion,
        "review_input_digest": review_input_digest,
        "execution_receipt_digest": "sha256:" + sha256(receipt.canonical_bytes()).hexdigest(),
        **aggregate,
        "coverage_gaps": gaps,
        "release_coverage_gaps": release_gaps,
        "resource_measurements": [] if resources is None else [resources.to_object()],
        "result_artifacts": artifacts,
        "cleanup_status": receipt.cleanup_status,
        "failure_stage": receipt.failure_stage,
        "failure_code": receipt.failure_code,
        "decision": "accept" if accepted else "reject",
        "release_decision": "accept" if release_accepted else "reject",
        "limitation_codes": sorted(limitations),
        "started_at": start,
        "finished_at": finish,
    }
    result["result_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(result)).hexdigest()
    return canonical_json_bytes_v1(result)
