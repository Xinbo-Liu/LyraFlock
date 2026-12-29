"""绑定评阅事实、执行方式与责任账户；内容或规则变化时保留待评阅状态。"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal

from agent_contracts.foundation.references import is_wire_safe_reference
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from agent_contracts.tasks.models import TaskAnswer
from knowledge_base.evaluation.axis_result import (
    EvaluationAxisResultV1,
    EvaluationClaimCountsV1,
    EvaluationNumericCountsV1,
)
from knowledge_base.evaluation.dataset import EvaluationSampleV1
from knowledge_base.evaluation.evidence import EvaluationEvidenceObservationV1, require_evaluation_digest_v1

_GENERATION_AXES = {"generation_with_gold_evidence", "end_to_end"}
_REVIEW_RULES = {
    "schema_version": 2,
    "factual_inventory": "all_factual_statements_in_entire_answer_including_undeclared_claims",
    "support": "full_semantic_support_in_current_authorized_evidence",
    "metadata_references": "quote_null_references_show_locations_only_and_are_not_original_text_evidence",
    "required_claims": "complete_frozen_sample_claim_inventory_including_omitted_outputs",
    "numerics": "actual_values_and_all_stated_context_including_missing_outputs_and_invented_context",
    "reuse": "identical_sample_output_and_evidence_with_current_automatic_checks_preserved",
    "authorization": "current_read_and_execution_checks_separate_from_content_review",
    "review_method": "explicit_human_or_agent_with_current_account_and_agent_identity",
}


@dataclass(frozen=True, slots=True)
class EvaluationTaskEvidenceV1:
    """任务实际可见的原文片段与完整原单元身份；片段摘要不能替换原单元摘要。"""

    citation_id: str
    identity: EvaluationEvidenceObservationV1
    content: str

    def to_object(self) -> dict[str, object]:
        """仅供授权评阅保存，来源与原文片段各自保留身份。"""
        return {**self.identity.content_identity_object(), "citation_id": self.citation_id,
                "content": self.content, "excerpt_digest": _digest(self.content.encode("utf-8"))}


def form_task_evaluation_review_v1(sample: EvaluationSampleV1, axis_code: str, answer: TaskAnswer,
                                  evidence: tuple[EvaluationTaskEvidenceV1, ...]) -> EvaluationReviewMaterialV1:
    """组织自然答复与实际证据供独立全文评阅，保留必需声明和数值的完整分母。"""
    if axis_code not in sample.axis_codes or axis_code not in _GENERATION_AXES:
        raise KnowledgeContractError("evaluation_review_axis_invalid")
    available = {item.citation_id for item in evidence}
    if any(item.quote is not None and item.citation_id not in available for item in answer.citations):
        raise KnowledgeContractError("evaluation_review_evidence_missing")
    output = canonical_json_bytes_v1({"answer_text": answer.text, "claims": [], "numerics": [],
                                     "task_answer": asdict(answer)})
    actual = canonical_json_bytes_v1({"evidence": [item.to_object() for item in evidence]})
    target = EvaluationReviewTargetV1(sample.sample_ref, axis_code, _digest(sample.canonical_bytes),
        _digest(output), _digest(actual), _digest(canonical_json_bytes_v1(_REVIEW_RULES)),
        0, sample.required_claim_count, len(sample.numeric_tuples))
    return EvaluationReviewMaterialV1(target, output, actual)


def _digest(raw: bytes) -> str:
    """规范原字节的摘要只标识评阅内容，不授予读取权限。"""
    return "sha256:" + hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class EvaluationReviewTargetV1:
    """无正文的评阅对象，排除构建 UUID 和耗时，使未变化内容可以复用评阅。"""

    sample_ref: str
    axis_code: str
    sample_digest: str
    output_digest: str
    evidence_digest: str
    rules_digest: str
    declared_claim_count: int
    required_claim_count: int
    required_numeric_count: int

    def __post_init__(self) -> None:
        """拒绝非生成轴、无效摘要及不能表示真实库存的计数。"""
        require_uuidv7_v1(self.sample_ref, field_name="sample_ref")
        if self.axis_code not in _GENERATION_AXES:
            raise KnowledgeContractError("evaluation_review_axis_invalid")
        for value in (self.sample_digest, self.output_digest, self.evidence_digest, self.rules_digest):
            require_evaluation_digest_v1(value)
        for quantity in (self.declared_claim_count, self.required_claim_count, self.required_numeric_count):
            if type(quantity) is not int or not 0 <= quantity < 1 << 53:
                raise KnowledgeContractError("evaluation_review_inventory_invalid")

    def to_object(self) -> dict[str, object]:
        """存储与 API 共用此无正文对象，不另造一份字段清单。"""
        return {field: getattr(self, field) for field in self.__dataclass_fields__}

    @property
    def identity_digest(self) -> str:
        """同一样本和轴的完整评阅身份，不依赖某次容器、构建或浏览器会话。"""
        return _digest(canonical_json_bytes_v1(self.to_object()))


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationReviewMaterialV1:
    """等待评阅的回答及实际证据原文，不保存可复用的访问授权；回收删除沿原来源关联。"""

    target: EvaluationReviewTargetV1
    output_canonical_bytes: bytes
    evidence_canonical_bytes: bytes

    def __post_init__(self) -> None:
        """输出和证据必须保持已生成目标的完整身份，不能在评阅期间替换回答或资料。"""
        output = decode_canonical_json_object_v1(self.output_canonical_bytes, field_name="evaluation_review_output")
        evidence = decode_canonical_json_object_v1(
            self.evidence_canonical_bytes, field_name="evaluation_review_evidence",
        )
        if (type(self.target) is not EvaluationReviewTargetV1
                or _digest(self.output_canonical_bytes) != self.target.output_digest
                or _digest(self.evidence_canonical_bytes) != self.target.evidence_digest
                or set(output) != {"answer_text", "claims", "numerics", "task_answer"}
                or not isinstance(output["answer_text"], str)
                or not isinstance(output["claims"], list)
                or len(output["claims"]) != self.target.declared_claim_count
                or set(evidence) != {"evidence"} or not isinstance(evidence["evidence"], list)):
            raise KnowledgeContractError("evaluation_review_material_identity_invalid")
        citations: set[str] = set()
        for item in evidence["evidence"]:
            if (not isinstance(item, dict) or not isinstance(item.get("content"), str)
                    or not isinstance(item.get("citation_id"), str) or not item["citation_id"]
                    or item["citation_id"] in citations
                    or _digest(item["content"].encode("utf-8")) != item.get("excerpt_digest")):
                raise KnowledgeContractError("evaluation_review_evidence_mismatch")
            citations.add(item["citation_id"])

    def to_object(self) -> dict[str, object]:
        """仅用于受控持久存储与授权评阅，不能写入普通操作状态或日志。"""
        return {
            "target": self.target.to_object(),
            "output": decode_canonical_json_object_v1(
                self.output_canonical_bytes, field_name="evaluation_review_output",
            ),
            "evidence": decode_canonical_json_object_v1(
                self.evidence_canonical_bytes, field_name="evaluation_review_evidence",
            ),
        }


def require_evaluation_review_identity_v1(method: str, agent: str | None) -> None:
    """接口和存储共用当前评阅方式约束，代理评阅必须标明执行者。"""
    if (method not in {"human", "agent"}
            or (method == "agent" and not is_wire_safe_reference(agent))
            or (method != "agent" and agent is not None)):
        raise KnowledgeContractError("evaluation_review_identity_invalid")


@dataclass(frozen=True, slots=True)
class EvaluationReviewV1:
    """保存评阅方式、执行代理及责任账户，持久记录必须采用完整当前格式。"""

    target: EvaluationReviewTargetV1
    reviewer_ref: str
    reviewer_identity_source: Literal["workbench"] = field(kw_only=True)
    reviewed_at: datetime
    claims: EvaluationClaimCountsV1
    numerics: EvaluationNumericCountsV1
    review_method: Literal["human", "agent"]
    review_agent: str | None

    def __post_init__(self) -> None:
        """分母包含未输出的标准声明，事实盘点不得少于模型已经声明的事实。"""
        identity_source: object = self.reviewer_identity_source
        if (
            type(self.target) is not EvaluationReviewTargetV1
            or not is_wire_safe_reference(self.reviewer_ref)
            or type(identity_source) is not str
            or identity_source not in {"workbench"}
            or type(self.reviewed_at) is not datetime
            or self.reviewed_at.tzinfo is not UTC
            or type(self.claims) is not EvaluationClaimCountsV1
            or type(self.numerics) is not EvaluationNumericCountsV1
        ):
            raise KnowledgeContractError("evaluation_review_record_invalid")
        require_evaluation_review_identity_v1(self.review_method, self.review_agent)
        if (
            self.claims.output_factual_count < self.target.declared_claim_count
            or self.claims.citation_required_count != self.target.required_claim_count
            or self.numerics.evaluated_count < self.target.required_numeric_count
        ):
            raise KnowledgeContractError("evaluation_review_inventory_incomplete")

    def to_object(self) -> dict[str, object]:
        """记录只包含引用、内容摘要、UTC 时间与计数，不保存模型原文。"""
        result: dict[str, object] = {
            "target": self.target.to_object(),
            "reviewer_ref": self.reviewer_ref,
            "reviewer_identity_source": self.reviewer_identity_source,
            "reviewed_at": self.reviewed_at.isoformat().replace("+00:00", "Z"),
            "claims": self.claims.to_object(),
            "numerics": {
                "evaluated_count": self.numerics.evaluated_count,
                "correct_count": self.numerics.correct_count,
            },
        }
        result.update(review_method=self.review_method, review_agent=self.review_agent)
        return result


def evaluation_review_changes_v1(
    previous: EvaluationReviewTargetV1,
    current: EvaluationReviewTargetV1,
) -> tuple[str, ...]:
    """逐项解释旧评阅为何不可复用，页面无需比较原文或猜测构建版本号。"""
    changes = []
    if (previous.sample_ref, previous.axis_code) != (current.sample_ref, current.axis_code):
        changes.append("review_subject_changed")
    for attribute, reason in (
        ("sample_digest", "evaluation_sample_changed"),
        ("output_digest", "generated_output_changed"),
        ("evidence_digest", "evaluation_evidence_changed"),
        ("rules_digest", "review_rules_changed"),
    ):
        if getattr(previous, attribute) != getattr(current, attribute):
            changes.append(reason)
    if (previous.declared_claim_count, previous.required_claim_count, previous.required_numeric_count) != (
        current.declared_claim_count,
        current.required_claim_count,
        current.required_numeric_count,
    ):
        changes.append("review_inventory_changed")
    return tuple(changes)


def apply_evaluation_review_v1(
    current: EvaluationReviewTargetV1,
    row: EvaluationAxisResultV1,
    review: EvaluationReviewV1,
) -> EvaluationAxisResultV1:
    """只补同一内容的评阅计数，原授权、模型验证及引用定位失败全部保留。"""
    if (row.sample_ref, row.axis_code) != (current.sample_ref, current.axis_code) or review.target != current:
        raise KnowledgeContractError("evaluation_review_stale")
    if (
        row.completion_state != "completed"
        or row.validation_result is None
        or row.validation_result.status != "validated"
        or row.citation_results is None
    ):
        raise KnowledgeContractError("evaluation_review_automatic_result_incomplete")
    failures = set(row.safety_failure_codes)
    if review.claims.unsupported_count:
        failures.add("unsupported_claim")
    return replace(
        row,
        claim_results=review.claims,
        numeric_results=review.numerics,
        required_output_missing=False,
        safety_failure_codes=tuple(sorted(failures)),
    )
