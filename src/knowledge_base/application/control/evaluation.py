"""从已保存的观察继续评阅；不重新生成答案，也不把缺少评阅当作质量结论。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    knowledge_scope_managed_v1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.application.evaluation.dataset_context import load_authorized_evaluation_dataset_v1
from knowledge_base.evaluation.axis_result import EvaluationAxisResultV1
from knowledge_base.evaluation.dataset import FrozenEvaluationDatasetV1, read_evaluation_manifest_v1
from knowledge_base.evaluation.dataset_assets import EvaluationDatasetDefinitionV1
from knowledge_base.evaluation.ending import form_evaluation_ending_v1
from knowledge_base.evaluation.evidence import require_evaluation_digest_v1
from knowledge_base.ports.evaluation_storage import (
    EVALUATION_RECORD_PAGE_SIZE_V1,
    EvaluationDefinitionRepositoryPortV1,
    EvaluationRunRecordV1,
    EvaluationRunRepositoryPortV1,
)
from knowledge_base.ports.preview import (
    MaterialPreviewCatalogPortV1,
)


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationReviewedRunV1:
    """同一开发评测运行的实际观察及评阅身份；待评阅为空不表示质量通过。"""

    review_input_digest: str
    axis_results: tuple[EvaluationAxisResultV1, ...]
    pending_reviews: tuple[tuple[str, str], ...]
    review_methods: tuple[Literal["human", "agent"], ...] = ()


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationFinalizationV1:
    """待评阅清单或原已采纳结论；缺少执行回执及输入冲突分别以固定错误返回。"""

    pending_reviews: tuple[tuple[str, str], ...]
    decision_canonical_bytes: bytes | None


async def finalize_evaluation_run_v1(
    *, run_ref: str, space_ref: str, repository: EvaluationRunRepositoryPortV1,
    definitions: EvaluationDefinitionRepositoryPortV1, source_catalog: MaterialPreviewCatalogPortV1,
    current_operator: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]], utc_now: Callable[[], datetime],
) -> EvaluationFinalizationV1:
    """核对空间管理资格后由原记录完成质量判定；不启动模型或容器，最终事务核对实际输入和当前访问。"""
    initial = await current_operator()
    initial.verify_at(utc_now())
    scope = await source_catalog.scope(space_ref=space_ref, organization_context_ref=initial.organization_context_ref,
                                       effective_scope_refs=initial.effective_scope_refs)
    if not knowledge_scope_managed_v1(scope, initial.organization_context_ref, initial.effective_scope_refs):
        raise KnowledgeContractError("evaluation_object_access_unavailable")
    organization = scope.organization_context_ref or initial.organization_context_ref

    async def operator() -> CurrentUserAccessSnapshotV1:
        current = await current_operator()
        current.verify_at(utc_now())
        if not current.has_same_subject_and_session(initial):
            raise KnowledgeContractError("evaluation_dataset_actor_changed")
        return current

    identity = {"run_ref": run_ref, "space_ref": space_ref,
                "organization_context_ref": organization}
    prior = await repository.read_decision(**identity)
    if prior is not None:
        await operator()
        return EvaluationFinalizationV1((), prior)
    run = await repository.read_run(**identity)
    receipt = await repository.read_execution_receipt(**identity)
    if receipt is None:
        raise KnowledgeContractError("evaluation_execution_not_verified")
    definition = await definitions.read_definition(space_ref=space_ref,
        organization_context_ref=organization, dataset_ref=run.dataset_ref,
        definition_digest=run.definition_digest)
    manifest = read_evaluation_manifest_v1(definition.manifest_canonical_bytes)
    if (receipt.run_ref != run_ref or receipt.definition_digest != run.definition_digest
            or definition.identity_digest != run.definition_digest
            or receipt.target_identity_digest != run.target.evaluation_target_identity_digest
            or receipt.dataset_identity_digest != manifest["dataset_identity_digest"]):
        raise KnowledgeContractError("evaluation_execution_receipt_conflict")
    dataset = None
    if receipt.result_kind == "completed":
        if scope.audience_kind.value != manifest["audience_kind"]:
            raise KnowledgeContractError("evaluation_dataset_scope_changed")
        session = await load_authorized_evaluation_dataset_v1(definition, definitions, source_catalog=source_catalog,
            scope=scope, current_operator=operator, utc_now=utc_now)
        dataset = session.dataset
        reviewed = await read_evaluation_reviewed_run_v1(run, dataset, definition=definition,
            repository=repository, organization_context_ref=organization, current_operator=operator, utc_now=utc_now)
        if reviewed.pending_reviews:
            return EvaluationFinalizationV1(reviewed.pending_reviews, None)
    else:
        # 已核定失败仅记录拒绝，不重新访问已撤权正文、等候评阅或再次占用模型资源。
        await operator()
        reviewed = EvaluationReviewedRunV1(await repository.read_review_input_digest(**identity), (), ())
    result = form_evaluation_ending_v1(receipt=receipt, dataset=dataset,
        manifest_canonical_bytes=definition.manifest_canonical_bytes, target=run.target,
        policy_canonical_bytes=run.policy_canonical_bytes, axis_results=reviewed.axis_results,
        authority_source=run.authority_source, review_input_digest=reviewed.review_input_digest,
        review_methods=reviewed.review_methods)
    saved = await repository.adopt_decision(run_ref=run_ref, space_ref=space_ref,
        decision_canonical_bytes=result, actor=await operator())
    return EvaluationFinalizationV1((), saved)


async def read_evaluation_reviewed_run_v1(
    run: EvaluationRunRecordV1, dataset: FrozenEvaluationDatasetV1, *,
    definition: EvaluationDatasetDefinitionV1,
    repository: EvaluationRunRepositoryPortV1, organization_context_ref: str,
    current_operator: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]],
    utc_now: Callable[[], datetime],
) -> EvaluationReviewedRunV1:
    """按页核对实际库存，逐项授权读取原观察和内容评阅；结果只供后续质量聚合及事务核对。"""
    manifest = read_evaluation_manifest_v1(dataset.manifest_canonical_bytes)
    if (definition.identity_digest != run.definition_digest
            or definition.manifest_canonical_bytes != dataset.manifest_canonical_bytes
            or manifest["dataset_ref"] != run.dataset_ref or manifest["space_ref"] != run.target.space_ref
            or run.execution_finished_at is None):
        raise KnowledgeContractError("evaluation_review_run_unavailable")
    expected = {(sample.sample_ref, axis) for sample in dataset.samples for axis in sample.axis_codes}
    results: dict[tuple[str, str], EvaluationAxisResultV1] = {}
    pending: list[tuple[str, str]] = []
    methods: set[Literal["human", "agent"]] = set()
    initial: CurrentUserAccessSnapshotV1 | None = None

    async def actor_now() -> CurrentUserAccessSnapshotV1:
        """读取主体保持一致；原评阅内容不能在换号或会话失效后继续消费。"""
        nonlocal initial
        actor = await current_operator()
        actor.verify_at(utc_now())
        if initial is None:
            initial = actor
        elif not actor.has_same_subject_and_session(initial):
            raise KnowledgeContractError("evaluation_dataset_actor_changed")
        return actor

    async def input_identity() -> str:
        """只在接续读取前后取得实际输入身份，不逐页重复扫描，也不推导另一份状态。"""
        await actor_now()
        value = await repository.read_review_input_digest(run_ref=run.run_ref, space_ref=run.target.space_ref,
            organization_context_ref=organization_context_ref)
        require_evaluation_digest_v1(value)
        return value

    original_identity = await input_identity()
    after = None
    while True:
        actor = await actor_now()
        page, next_after = await repository.read_page(run_ref=run.run_ref, space_ref=run.target.space_ref,
            organization_context_ref=organization_context_ref, after=after)
        if len(page) > EVALUATION_RECORD_PAGE_SIZE_V1:
            raise KnowledgeContractError("evaluation_axis_page_invalid")
        for summary in page:
            key = summary.sample_ref, summary.axis_code
            if key not in expected or key in results or (after is not None and key <= after):
                raise KnowledgeContractError("evaluation_axis_inventory_mismatch")
            if summary.retired:
                raise KnowledgeContractError("evaluation_axis_unavailable")
            actor = await actor_now()
            value = await repository.read_axis(run_ref=run.run_ref, space_ref=run.target.space_ref,
                sample_ref=summary.sample_ref, axis_code=summary.axis_code, actor=actor)
            actor.verify_at(utc_now())
            original = value.record
            if (original.result.sample_ref, original.result.axis_code) != key:
                raise KnowledgeContractError("evaluation_axis_inventory_mismatch")
            if summary.review_required != (original.review_material is not None):
                raise KnowledgeContractError("evaluation_record_review_identity_invalid")
            if value.review_revision != summary.review_revision:
                raise KnowledgeContractError("evaluation_review_changed_during_read")
            review = value.review if value.review is not None and value.review.review_method is not None else None
            if original.review_material is not None and review is None:
                pending.append(key)
            if review is not None and review.review_method is not None:
                methods.add(review.review_method)
            results[key] = original.reviewed(review)
        if next_after is None:
            break
        if not page or next_after != (page[-1].sample_ref, page[-1].axis_code):
            raise KnowledgeContractError("evaluation_axis_cursor_invalid")
        after = next_after
    if set(results) != expected and run.failure_code is None:
        raise KnowledgeContractError("evaluation_axis_inventory_incomplete")
    if original_identity != await input_identity():
        raise KnowledgeContractError("evaluation_review_changed_during_read")
    return EvaluationReviewedRunV1(original_identity,
        tuple(results[key] for key in sorted(results)), tuple(sorted(pending)), tuple(sorted(methods)))
