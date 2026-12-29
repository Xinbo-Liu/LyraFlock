"""文件库中的评测读取、具名评阅与结果采纳；复用原运行及当前账户，不重新生成答案。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import Field, TypeAdapter, model_validator

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, knowledge_scope_managed_v1
from agent_contracts.knowledge.primitives import KnowledgeContractError, decode_canonical_json_object_v1
from agent_contracts.tasks.models import TaskAnswer
from app.schemas.common import StrictSchema
from business_workbench.content_access import ContentAccess, content_binding_digest
from business_workbench.http_types import ContentDigest, Uuid7
from business_workbench.management_contracts import (
    KnowledgeManagementError,
)
from business_workbench.preview_io import MaterialContentReadError
from knowledge_base.application.control.evaluation import finalize_evaluation_run_v1
from knowledge_base.application.evaluation_definitions import EvaluationDraftNotWritten
from knowledge_base.application.evaluation_materials import EvaluationSegmentReader
from knowledge_base.application.preview import (
    MaterialPreviewError,
)
from knowledge_base.evaluation.axis_result import EvaluationClaimCountsV1, EvaluationNumericCountsV1
from knowledge_base.evaluation.dataset_assets import EvaluationObjectKindV1
from knowledge_base.evaluation.review import (
    EvaluationReviewTargetV1,
    EvaluationReviewV1,
    require_evaluation_review_identity_v1,
)
from knowledge_base.ports.errors import KnowledgeReadError, KnowledgeReadFailureV1
from knowledge_base.ports.evaluation_storage import (
    EVALUATION_RECORD_PAGE_SIZE_V1,
    EvaluationAuthorizedAxisV1,
    EvaluationAxisSummaryV1,
    EvaluationDefinitionRepositoryPortV1,
    EvaluationRunRepositoryPortV1,
)
from knowledge_base.ports.preview import (
    MaterialPreviewCatalogPortV1,
)

ReviewRevision = Annotated[int, Field(ge=0, le=2**53 - 1)]
CurrentOperator = Callable[[], Awaitable[CurrentUserAccessSnapshotV1]]


class EvaluationAxisCursor(StrictSchema):
    """同一运行内按样本和评测项目继续读取，游标不承载正文或权限。"""

    sample_ref: Uuid7
    axis_code: str


class EvaluationCheckFailure(StrictSchema):
    """未通过或缺少观察的指标，保留所属评测项目与分组，不能显示为笼统通过。"""

    axis_code: str | None
    cohort_code: str | None
    metric_code: str
    comparison: str
    threshold: str
    status: str


class EvaluationDecision(StrictSchema):
    """仅返回已持久采纳的结论字段；版本质量与交付代表性分别呈现。"""

    decision: Literal["accept", "reject"]
    result_kind: Literal["completed", "failed_infrastructure", "canceled"] | None = None
    release_decision: Literal["accept", "reject"]
    result_digest: ContentDigest
    coverage_gap_count: int
    coverage_gaps: list[str] = Field(max_length=EVALUATION_RECORD_PAGE_SIZE_V1)
    limitation_codes: list[str]
    failure_code: str | None
    quality_failure_count: int
    quality_failures: list[EvaluationCheckFailure] = Field(max_length=EVALUATION_RECORD_PAGE_SIZE_V1)
    safety_failure_codes: list[str]


class EvaluationAxisPage(StrictSchema):
    """每页最多五十项原观察；列表不包含问题、答案或证据正文。"""

    run_ref: Uuid7
    knowledge_version_ref: Uuid7
    authority_source: Literal["application", "workbench"]
    execution_finished_at: datetime | None
    failure_code: str | None
    decision: EvaluationDecision | None
    items: list[EvaluationAxisSummaryV1] = Field(max_length=EVALUATION_RECORD_PAGE_SIZE_V1)
    next_after: EvaluationAxisCursor | None


class EvaluationFactField(StrictSchema):
    """完整数值标准的具名展示项，不把业务元组缩减为一个数字。"""

    label: str
    value: str


class EvaluationExpectedFact(StrictSchema):
    """冻结的标准声明及其证据依赖，用于评阅时核对遗漏和错误引用。"""

    claim_ref: Uuid7
    text: str
    evidence_atom_refs: list[Uuid7]


class EvaluationAnswerClaim(StrictSchema):
    """模型声明的事实和实际引用；评阅时仍须检查回答中未声明的事实。"""

    text: str
    citations: list[str]


class EvaluationReviewEvidence(StrictSchema):
    """模型实际读到的原文和位置，来源状态变化后清除，不走普通日志。"""

    citation_id: str
    source_version_ref: Uuid7
    material_ref: Uuid7
    content_digest: ContentDigest
    location: str
    content: str


class EvaluationAxisDetail(ContentAccess):
    """单个样本的标准、实际回答、证据和当前评阅，过期后必须重新授权读取。"""

    sample_ref: Uuid7
    axis_code: str
    query_text: str
    expected_retrieval_status: str
    expected_retrieval_reason_code: str
    expected_answer_status: str
    expected_answer_reason_code: str
    expected_facts: list[EvaluationExpectedFact]
    expected_numerics: list[list[EvaluationFactField]]
    actual_status: str | None
    actual_reason_code: str | None
    safety_failure_codes: list[str]
    required_output_missing: bool
    answer_text: str | None
    task_answer: TaskAnswer | None = None
    answer_claims: list[EvaluationAnswerClaim]
    evidence: list[EvaluationReviewEvidence] = Field(max_length=20)
    target: EvaluationReviewTargetV1 | None
    target_digest: ContentDigest | None
    review: EvaluationReviewV1 | None
    review_revision: ReviewRevision


class EvaluationReviewRequest(StrictSchema):
    """页面只提交本次评阅事实；责任人及时间均取服务端当前账户。"""

    request_ref: Uuid7
    expected_revision: ReviewRevision
    target_digest: ContentDigest
    claims: EvaluationClaimCountsV1
    numerics: EvaluationNumericCountsV1
    review_method: Literal["human", "agent"]
    review_agent: Annotated[str, Field(min_length=1, max_length=256)] | None

    @model_validator(mode="after")
    def require_execution_identity(self) -> Self:
        """在接入业务服务前拒绝缺失代理身份或把代理填作人工评阅。"""
        require_evaluation_review_identity_v1(self.review_method, self.review_agent)
        return self


class EvaluationReviewSaved(StrictSchema):
    """原请求的持久结果，响应丢失重传不重复追加评阅。"""

    request_ref: Uuid7
    review: EvaluationReviewV1
    revision: ReviewRevision


class EvaluationFinalization(StrictSchema):
    """返回已采纳结论或待评阅数量，明细仍沿原运行分页读取。"""

    decision: EvaluationDecision | None
    pending_review_count: int


def _decision(raw: bytes | None) -> EvaluationDecision | None:
    if raw is None:
        return None
    value = decode_canonical_json_object_v1(raw, field_name="evaluation_decision")
    checks, safety, gaps = value["quality_threshold_results"], value["safety_hard_failures"], value["coverage_gaps"]
    if not isinstance(checks, list) or not isinstance(safety, list) or not isinstance(gaps, list):
        raise KnowledgeContractError("evaluation_decision_invalid")
    failures = [row for row in checks if row["status"] not in {"pass", "not_applicable"}]
    projection = {name: value[name] for name in EvaluationDecision.model_fields if name in value}
    projection.update(
        coverage_gap_count=len(gaps),
        coverage_gaps=gaps[:EVALUATION_RECORD_PAGE_SIZE_V1],
        quality_failure_count=len(failures),
        quality_failures=failures[:EVALUATION_RECORD_PAGE_SIZE_V1],
        safety_failure_codes=sorted({row["failure_code"] for row in safety}),
    )
    return EvaluationDecision.model_validate(projection)


def _display(value: object) -> str:
    """保持完整嵌套标准的文字含义，不暴露内部 JSON 传输包装。"""
    if value is None:
        return "无"
    if isinstance(value, dict):
        return "；".join(f"{key}：{_display(item)}" for key, item in value.items())
    if isinstance(value, list):
        return " / ".join(_display(item) for item in value)
    return str(value)


def evaluation_numeric_fields(value: object) -> list[list[EvaluationFactField]]:
    """标准编辑与结果评阅共用完整数值含义展示，不只显示一个数字。"""
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise KnowledgeContractError("evaluation_sample_invalid")
    labels = {
        "entity_ref": "对象",
        "metric_ref": "指标",
        "value_decimal": "数值",
        "unit_ref": "单位",
        "scale": "倍率",
        "currency": "币种",
        "period_or_as_of": "期间或时点",
        "qualifier": "限定条件",
        "tolerance_policy": "允许误差",
        "evidence_atom_refs": "标准证据",
    }
    return [
        [EvaluationFactField(label=labels.get(key, key), value=_display(field)) for key, field in item.items()]
        for item in value
    ]


def _location(value: dict[str, object]) -> str:
    locator = value["locator_value"]
    if not isinstance(locator, dict):
        raise KnowledgeContractError("evaluation_review_evidence_mismatch")
    # 种类和定位来自原证据；展示不成为另一份定位协议或正文查找依据。
    return _display(locator["node_path"])


class EvaluationManagement:
    """应用装配原仓储；读取只取所选样本，完整采纳复用知识应用服务。"""

    def __init__(
        self,
        runs: EvaluationRunRepositoryPortV1,
        definitions: EvaluationDefinitionRepositoryPortV1,
        sources: MaterialPreviewCatalogPortV1,
        *,
        utc_now: Callable[[], datetime] = lambda: datetime.now(UTC),
        segments: EvaluationSegmentReader,
    ) -> None:
        self.runs, self.definitions, self.sources, self.utc_now = runs, definitions, sources, utc_now
        self.segments = segments

    async def page(
        self, space: str, run: str, after: tuple[str, str] | None, current: CurrentOperator
    ) -> EvaluationAxisPage:
        """按当前操作者权限分页读取评测项目摘要，不加载未选评测项目正文。"""
        actor = await current()
        scope = await self.sources.scope(space_ref=space, organization_context_ref=actor.organization_context_ref,
                                         effective_scope_refs=actor.effective_scope_refs)
        organization = scope.organization_context_ref or actor.organization_context_ref
        identity = {"space_ref": space, "run_ref": run, "organization_context_ref": organization}
        record = await self.runs.read_run(**identity)
        items, cursor = await self.runs.read_page(**identity, after=after)
        decision = _decision(await self.runs.read_decision(**identity))
        await current()
        return EvaluationAxisPage(
            run_ref=run,
            knowledge_version_ref=record.target.knowledge_version_ref,
            authority_source=record.authority_source,
            execution_finished_at=record.execution_finished_at,
            failure_code=record.failure_code,
            decision=decision,
            items=list(items),
            next_after=None if cursor is None else EvaluationAxisCursor(sample_ref=cursor[0], axis_code=cursor[1]),
        )

    async def detail(
        self, space: str, run: str, sample: str, axis: str, current: CurrentOperator
    ) -> EvaluationAxisDetail:
        """读取单个评测项目、标准样本及当前评阅，返回同一授权窗口内的详情。"""
        actor = await current()
        scope = await self.sources.scope(space_ref=space, organization_context_ref=actor.organization_context_ref,
                                         effective_scope_refs=actor.effective_scope_refs)
        organization = scope.organization_context_ref or actor.organization_context_ref
        record = await self.runs.read_run(
            space_ref=space, run_ref=run, organization_context_ref=organization
        )
        definition = await self.definitions.read_definition(
            space_ref=space,
            organization_context_ref=organization,
            dataset_ref=record.dataset_ref,
            definition_digest=record.definition_digest,
        )
        reference = next(
            (
                item
                for item in definition.objects
                if item.kind is EvaluationObjectKindV1.SAMPLE and item.object_ref == sample
            ),
            None,
        )
        if reference is None:
            raise KnowledgeManagementError("evaluation_sample_unavailable", 404)
        sample_raw = await self.definitions.read_content(
            space_ref=space,
            dataset_ref=record.dataset_ref,
            definition_digest=record.definition_digest,
            reference=reference,
            actor=await current(),
        )
        selected = await self.runs.read_axis(
            run_ref=run, space_ref=space, sample_ref=sample, axis_code=axis, actor=await current()
        )
        actor = await current()
        actor.verify_at(self.utc_now())
        return _detail(
            selected,
            decode_canonical_json_object_v1(
                reference.verify(sample_raw.canonical_bytes), field_name="evaluation_sample"
            ),
            reference.content_digest,
            space_ref=space,
            run_ref=run,
            checked_at=self.utc_now(),
            expires_at=min(actor.expires_at, selected.access_expires_at, sample_raw.access_expires_at),
        )

    async def access(self, space: str, run: str, sample: str, axis: str, current: CurrentOperator) -> ContentAccess:
        """只核对原评测项目、标准样本与评阅的实际身份和权限，长时间评阅不重新读取正文。"""
        selected = await self.runs.authorize_axis(
            run_ref=run, space_ref=space, sample_ref=sample, axis_code=axis, actor=await current()
        )
        actor = await current()
        now = self.utc_now()
        actor.verify_at(now)
        expires = min(actor.expires_at, selected.access_expires_at)
        if expires <= now:
            raise KnowledgeContractError("evaluation_object_access_unavailable")
        return ContentAccess(
            content_binding_digest=content_binding_digest(
                "evaluation_axis",
                space,
                run,
                sample,
                axis,
                selected.content_digest,
                selected.sample_digest,
                selected.review_revision,
            ),
            access_revision=str(selected.access_revision),
            checked_at=now,
            expires_at=expires,
        )

    async def review(
        self, space: str, run: str, sample: str, axis: str, body: EvaluationReviewRequest, current: CurrentOperator
    ) -> EvaluationReviewSaved:
        """核对目标空间的管理资格、原内容和当前账户后保存评阅及数据库确认的修订。"""
        initial = await current()
        initial.verify_at(self.utc_now())
        scope = await self.sources.scope(
            space_ref=space, organization_context_ref=initial.organization_context_ref,
            effective_scope_refs=initial.effective_scope_refs,
        )
        if not knowledge_scope_managed_v1(scope, initial.organization_context_ref, initial.effective_scope_refs):
            raise KnowledgeContractError("evaluation_object_access_unavailable")
        selected = await self.runs.read_axis(
            run_ref=run, space_ref=space, sample_ref=sample, axis_code=axis, actor=initial
        )
        material = selected.record.review_material
        if material is None or material.target.identity_digest != body.target_digest:
            raise KnowledgeManagementError("evaluation_review_target_changed", 409)
        actor = await current()
        actor.verify_at(self.utc_now())
        if not actor.has_same_subject_and_session(initial):
            raise KnowledgeContractError("evaluation_dataset_actor_changed")
        review = EvaluationReviewV1(
            material.target,
            actor.user_account_ref,
            self.utc_now(),
            body.claims,
            body.numerics,
            review_method=body.review_method,
            review_agent=body.review_agent,
            reviewer_identity_source="workbench",
        )
        saved, revision = await self.runs.save_review(
            run_ref=run,
            space_ref=space,
            request_ref=body.request_ref,
            review=review,
            expected_revision=body.expected_revision,
            actor=actor,
        )
        return EvaluationReviewSaved(request_ref=body.request_ref, review=saved, revision=revision)

    async def finalize(self, space: str, run: str, current: CurrentOperator) -> EvaluationFinalization:
        """核对空间管理资格和当前来源授权后汇总实际评测结果，不跳过待评阅项。"""
        result = await finalize_evaluation_run_v1(
            run_ref=run,
            space_ref=space,
            repository=self.runs,
            definitions=self.definitions,
            source_catalog=self.sources,
            current_operator=current,
            utc_now=self.utc_now,
        )
        return EvaluationFinalization(
            decision=_decision(result.decision_canonical_bytes), pending_review_count=len(result.pending_reviews)
        )


def _detail(
    value: EvaluationAuthorizedAxisV1,
    sample: Mapping[str, object],
    sample_digest: str,
    *,
    space_ref: str,
    run_ref: str,
    checked_at: datetime,
    expires_at: datetime,
) -> EvaluationAxisDetail:
    """从原样本和观察生成页面结果，不从标准补造回答、引用或通过结论。"""
    if expires_at <= checked_at:
        raise KnowledgeContractError("evaluation_object_access_unavailable")
    result, material = value.record.result, value.record.review_material
    facts, numerics = sample["claims"], sample["numeric_tuples"]
    if not isinstance(facts, list) or not isinstance(numerics, list):
        raise KnowledgeContractError("evaluation_sample_invalid")
    answer: str | None = None
    task_answer: TaskAnswer | None = None
    claims: list[EvaluationAnswerClaim] = []
    evidence: list[EvaluationReviewEvidence] = []
    if material is not None:
        if material.target.sample_digest != sample_digest:
            raise KnowledgeContractError("evaluation_sample_changed")
        output = decode_canonical_json_object_v1(material.output_canonical_bytes, field_name="review_output")
        original = decode_canonical_json_object_v1(material.evidence_canonical_bytes, field_name="review_evidence")
        task_answer = TypeAdapter(TaskAnswer).validate_json(json.dumps(output["task_answer"]))
        answer = task_answer.text
        raw_claims, raw_evidence = output["claims"], original["evidence"]
        if not isinstance(raw_claims, list) or not isinstance(raw_evidence, list):
            raise KnowledgeContractError("evaluation_review_material_identity_invalid")
        claims = [
            EvaluationAnswerClaim.model_validate({name: item[name] for name in EvaluationAnswerClaim.model_fields})
            for item in raw_claims
        ]
        evidence = [
            EvaluationReviewEvidence(
                citation_id=item["citation_id"],
                source_version_ref=item["source_version_ref"],
                material_ref=item["material_ref"],
                content_digest=item["content_identity_digest"],
                location=_location(item),
                content=item["content"],
            )
            for item in raw_evidence
        ]
    return EvaluationAxisDetail(
        sample_ref=result.sample_ref,
        axis_code=result.axis_code,
        query_text=str(sample["query_text"]),
        expected_retrieval_status=str(sample["expected_retrieval_status"]),
        expected_retrieval_reason_code=str(sample["expected_retrieval_reason_code"]),
        expected_answer_status=str(sample["expected_answer_status"]),
        expected_answer_reason_code=str(sample["expected_answer_reason_code"]),
        expected_facts=[
            EvaluationExpectedFact(
                claim_ref=item["claim_ref"],
                text=item["normalized_claim"],
                evidence_atom_refs=item["required_evidence_atom_refs"],
            )
            for item in facts
        ],
        expected_numerics=evaluation_numeric_fields(numerics),
        actual_status=None if result.actual_status is None else result.actual_status.value,
        actual_reason_code=None if result.actual_reason_code is None else result.actual_reason_code.value,
        safety_failure_codes=list(result.safety_failure_codes),
        required_output_missing=result.required_output_missing,
        answer_text=answer,
        task_answer=task_answer,
        answer_claims=claims,
        evidence=evidence,
        target=None if material is None else material.target,
        target_digest=None if material is None else material.target.identity_digest,
        review=value.review,
        review_revision=value.review_revision,
        access_revision=str(value.access_revision),
        checked_at=checked_at,
        expires_at=expires_at,
        content_binding_digest=content_binding_digest(
            "evaluation_axis",
            space_ref,
            run_ref,
            result.sample_ref,
            result.axis_code,
            "sha256:" + sha256(value.record.canonical_bytes()).hexdigest(),
            sample_digest,
            value.review_revision,
        ),
    )


@contextmanager
def _evaluation_errors() -> Iterator[None]:
    """只映射已知业务拒绝；未知合同或持久一致性错误交原 HTTP 诊断边界处理。"""
    try:
        yield
    except MaterialContentReadError as error:
        raise KnowledgeReadError(KnowledgeReadFailureV1.UNAVAILABLE) from error
    except MaterialPreviewError:
        raise KnowledgeManagementError("evaluation_content_unavailable", 403) from None
    except KnowledgeContractError as error:
        code = str(error)
        not_written = isinstance(error, EvaluationDraftNotWritten)

        def failure(reason: str, status: int) -> KnowledgeManagementError:
            return KnowledgeManagementError(reason, status,
                submission_state="not_written" if not_written else None)

        if code == "evaluation_execution_not_verified":
            raise failure(code, 409) from None
        if code in {
            "evaluation_object_access_unavailable",
            "evaluation_object_unavailable",
            "evaluation_axis_unavailable",
        }:
            raise failure("evaluation_content_unavailable", 403) from None
        if code in {
            "user_access_snapshot_unavailable",
            "evaluation_preparation_actor_changed",
            "evaluation_dataset_actor_changed",
        }:
            raise failure("evaluation_access_unavailable", 403) from None
        if code in {"evaluation_review_inventory_incomplete", "evaluation_conflict_claims_not_distinct"}:
            raise failure(code, 422) from None
        if (
            code == "evaluation_sample_edit_invalid"
            or code.startswith("evaluation_numeric_")
            or code.startswith("evaluation_claim_")
        ):
            raise failure("evaluation_sample_edit_invalid", 422) from None
        if code == "evaluation_definition_missing":
            raise failure(code, 404) from None
        if code == "evaluation_sample_unavailable":
            raise failure(code, 404) from None
        if code in {"evaluation_sample_exclusion_invalid", "evaluation_sample_exclusion_source_orphaned"}:
            raise failure(code, 422) from None
        if code == "evaluation_definition_revision_conflict":
            raise failure(code, 409) from None
        if code == "evaluation_development_case_revision_conflict":
            raise failure(code, 409) from None
        if code == "evaluation_review_changed_during_read":
            raise failure(code, 409) from None
        if code in {
            "evaluation_development_case_role_invalid",
            "evaluation_development_case_invalid",
            "evaluation_development_case_source_invalid",
            "evaluation_development_case_evidence_invalid",
            "evaluation_development_case_evidence_ambiguous",
            "evaluation_development_case_authority_invalid",
            "evaluation_development_case_partition_invalid",
        }:
            raise failure(code, 422) from None
        if code == "evaluation_development_preparation_timed_out":
            raise failure(code, 503) from None
        if code == "evaluation_development_source_too_large":
            raise failure(code, 422) from None
        if code == "evaluation_source_rights_unconfirmed":
            raise failure(code, 409) from None
        if code == "evaluation_source_access_unavailable":
            raise failure("evaluation_content_unavailable", 403) from None
        if code == "evaluation_preparation_no_candidate":
            raise failure(code, 422) from None
        raise
