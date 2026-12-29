"""评测定义的开发草稿与单题修订，按当前操作者和受控材料读取核验后保存。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeScopeV1,
    knowledge_scope_managed_v1,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from knowledge_base.application.evaluation.dataset_context import EvaluationDatasetContextReaderV1
from knowledge_base.application.evaluation_materials import EvaluationSegmentReader
from knowledge_base.application.evaluation_preparation import prepare_evaluation_draft
from knowledge_base.application.evaluation_sources import (
    CurrentOperator,
    read_evaluation_source_evidence,
    read_evaluation_source_fragment,
)
from knowledge_base.evaluation.dataset import (
    EvaluationDatasetContextV1,
    read_evaluation_evidence_observation_v1,
    read_evaluation_manifest_v1,
)
from knowledge_base.evaluation.dataset_assets import (
    EvaluationDatasetDefinitionV1,
    EvaluationObjectKindV1,
    EvaluationObjectReferenceV1,
    PreparedEvaluationDatasetV1,
)
from knowledge_base.evaluation.dataset_revisions import (
    append_development_positive_sample_v1,
    append_development_refusal_sample_v1,
    exclude_development_samples_v1,
    revise_evaluation_sample_v1,
)
from knowledge_base.evaluation.numeric import EvaluationNumericTupleV1
from knowledge_base.evaluation.policy import EvaluationQueryComplexityV1
from knowledge_base.evaluation.preparation import (
    DEFAULT_DRAFT_SAMPLES_PER_SOURCE_V1,
    EvaluationPreparationClaimV1,
    EvaluationPreparationRequestV1,
)
from knowledge_base.ports.evaluation_storage import EvaluationDefinitionRepositoryPortV1, EvaluationDefinitionStateV1
from knowledge_base.ports.preview import (
    MaterialPreviewCatalogPortV1,
)


class EvaluationDraftNotWritten(KnowledgeContractError):
    """新题集在定义保存前被拒绝，本次请求没有留下待续传草稿。"""


def require_evaluation_sample_reference(
    definition: EvaluationDatasetDefinitionV1, sample_ref: str,
) -> EvaluationObjectReferenceV1:
    """只接受指定不可变清单内的题目，不能跨资料集或改用其他对象类型。"""
    for item in definition.objects:
        if item.kind is EvaluationObjectKindV1.SAMPLE and item.object_ref == sample_ref:
            return item
    raise KnowledgeContractError("evaluation_sample_unavailable")


async def _definition_write_access(
    *, space_ref: str, catalog: MaterialPreviewCatalogPortV1, current: CurrentOperator,
    utc_now: Callable[[], datetime], changed_actor_reason: str = "evaluation_dataset_actor_changed",
) -> tuple[CurrentUserAccessSnapshotV1, KnowledgeScopeV1, CurrentOperator]:
    """核对目标空间的管理资格；后续读取和结果采用保留同一主体与会话。"""
    actor = await current()
    actor.verify_at(utc_now())
    scope = await catalog.scope(space_ref=space_ref, organization_context_ref=actor.organization_context_ref,
                                effective_scope_refs=actor.effective_scope_refs)

    async def same_operator() -> CurrentUserAccessSnapshotV1:
        latest = await current()
        latest.verify_at(utc_now())
        if not latest.has_same_subject_and_session(actor):
            raise KnowledgeContractError(changed_actor_reason)
        if not knowledge_scope_managed_v1(scope, latest.organization_context_ref, latest.effective_scope_refs):
            raise KnowledgeContractError("evaluation_object_access_unavailable")
        return latest

    return await same_operator(), scope, same_operator


async def create_internal_development_draft(
    *, request_ref: str, space_ref: str, dataset_ref: str, source_version_refs: tuple[str, ...],
    data_basis: Literal["real", "synthetic"], definitions: EvaluationDefinitionRepositoryPortV1,
    catalog: MaterialPreviewCatalogPortV1, current: CurrentOperator,
    utc_now: Callable[[], datetime], segments: EvaluationSegmentReader,
) -> EvaluationDefinitionStateV1:
    """沿原请求确定草稿身份，核对当前来源和操作者后才保存定义。

    准备阶段限时 30 秒，任一来源目录的材料总数超过 50 时拒绝，不截取前 50 项拟稿。
    准备完成后再核原操作者并分批保存；响应未知时可沿原请求接续尚未写齐的定义。
    """
    actor, scope, same_operator = await _definition_write_access(
        space_ref=space_ref, catalog=catalog, current=current, utc_now=utc_now,
    )
    organization = scope.organization_context_ref or actor.organization_context_ref

    existing = await definitions.read_current(
        space_ref=space_ref, dataset_ref=dataset_ref,
        organization_context_ref=organization,
    )
    if existing is not None:
        if existing.content_ready:
            raise KnowledgeContractError("evaluation_definition_revision_conflict")
        original = read_evaluation_manifest_v1(existing.definition.manifest_canonical_bytes)
        if original["dataset_role"] != "internal_development" or original["data_basis"] != data_basis:
            raise KnowledgeContractError("evaluation_definition_revision_conflict")
        # 分批暂存中断后沿原时间重建相同规范字节，不能把续传写成新草稿。
        accepted_at = datetime.fromisoformat(str(original["created_at"]).replace("Z", "+00:00"))
    else:
        accepted_at = utc_now()
    frozen = EvaluationPreparationRequestV1(
        operation_ref=request_ref, space_ref=space_ref, dataset_ref=dataset_ref,
        organization_context_ref=actor.organization_context_ref, created_by=actor.user_account_ref,
        created_by_identity_source=actor.identity_source,
        predecessor_digest=None, source_version_refs=source_version_refs,
        maximum_samples_per_source=DEFAULT_DRAFT_SAMPLES_PER_SOURCE_V1,
        data_basis=data_basis, dataset_role="internal_development",
    )
    try:
        async with asyncio.timeout(30):
            prepared, _ = await prepare_evaluation_draft(
                EvaluationPreparationClaimV1(frozen, accepted_at),
                definitions=definitions, catalog=catalog, current=same_operator,
                scope=scope,
                utc_now=utc_now, segments=segments, maximum_material_count=50,
            )
    except (KnowledgeContractError, TimeoutError) as error:
        reason = "evaluation_development_preparation_timed_out" if isinstance(error, TimeoutError) else str(error)
        if existing is None:
            raise EvaluationDraftNotWritten(reason) from error
        raise KnowledgeContractError(reason) from error
    if existing is not None and prepared.definition.identity_digest != existing.definition.identity_digest:
        raise KnowledgeContractError("evaluation_definition_revision_conflict")
    latest = await same_operator()
    digest = await definitions.stage(
        prepared, organization_context_ref=organization,
        predecessor_digest=None, created_by=latest.user_account_ref,
        created_by_identity_source=latest.identity_source,
    )
    await same_operator()
    state = await definitions.read_state(
        space_ref=space_ref, dataset_ref=dataset_ref,
        organization_context_ref=organization, definition_digest=digest,
    )
    await same_operator()
    return state


async def revise_evaluation_sample(
    *, space_ref: str, dataset_ref: str, sample_ref: str, definition_digest: str,
    query_text: str, claim_edits: tuple[tuple[str, str, tuple[int, ...]], ...],
    numeric_tuples: tuple[EvaluationNumericTupleV1, ...], query_route: KnowledgeQueryRoute,
    query_complexity: tuple[EvaluationQueryComplexityV1, ...],
    definitions: EvaluationDefinitionRepositoryPortV1, catalog: MaterialPreviewCatalogPortV1, current: CurrentOperator,
    utc_now: Callable[[], datetime],
) -> EvaluationDefinitionStateV1:
    """核对原题授权并修订标准；同内容重传不写新定义，变更前再次核对操作者。"""
    actor, scope, same_operator = await _definition_write_access(
        space_ref=space_ref, catalog=catalog, current=current, utc_now=utc_now,
        changed_actor_reason="evaluation_object_access_unavailable",
    )
    organization = scope.organization_context_ref or actor.organization_context_ref

    definition = await definitions.read_definition(
        space_ref=space_ref, dataset_ref=dataset_ref,
        organization_context_ref=organization,
        definition_digest=definition_digest,
    )
    reference = require_evaluation_sample_reference(definition, sample_ref)
    content = await definitions.read_content(
        space_ref=space_ref, dataset_ref=dataset_ref,
        definition_digest=definition_digest, reference=reference, actor=await same_operator(),
    )
    if content.access_expires_at <= utc_now():
        raise KnowledgeContractError("evaluation_object_access_unavailable")
    edits = {ref: (text, ordinals) for ref, text, ordinals in claim_edits}
    if len(edits) != len(claim_edits):
        raise KnowledgeContractError("evaluation_sample_edit_invalid")
    prepared = revise_evaluation_sample_v1(
        definition, reference=reference, current_bytes=content.canonical_bytes,
        query_text=query_text, claim_edits=edits, numeric_tuples=numeric_tuples,
        query_route=query_route, query_complexity=query_complexity,
    )
    digest = prepared.definition.identity_digest
    if digest != definition.identity_digest:
        operator = await same_operator()
        if content.access_expires_at <= utc_now():
            raise KnowledgeContractError("evaluation_object_access_unavailable")
        await definitions.stage(
            prepared, organization_context_ref=organization,
            predecessor_digest=definition.identity_digest, created_by=operator.user_account_ref,
            created_by_identity_source=operator.identity_source,
        )
    await same_operator()
    state = await definitions.read_state(
        space_ref=space_ref, dataset_ref=dataset_ref,
        organization_context_ref=organization, definition_digest=digest,
    )
    await same_operator()
    return state


@dataclass(slots=True, repr=False)
class _DevelopmentDraft:
    """一次草稿修订的来源、操作者和已读资料的最早授权截止。"""

    definition: EvaluationDatasetDefinitionV1
    context: EvaluationDatasetContextV1
    scope: KnowledgeScopeV1
    organization: str
    current: CurrentOperator
    access_expires_at: datetime
    definitions: EvaluationDefinitionRepositoryPortV1
    utc_now: Callable[[], datetime]

    @classmethod
    async def open(
        cls, *, space_ref: str, dataset_ref: str, definition_digest: str,
        definitions: EvaluationDefinitionRepositoryPortV1, catalog: MaterialPreviewCatalogPortV1,
        current: CurrentOperator, utc_now: Callable[[], datetime],
    ) -> _DevelopmentDraft:
        """在请求指定的空间、题集与前驱上核实管理权限和实际来源。"""
        actor, scope, same_operator = await _definition_write_access(
            space_ref=space_ref, catalog=catalog, current=current, utc_now=utc_now,
        )
        organization = scope.organization_context_ref or actor.organization_context_ref
        state = await definitions.read_state(space_ref=space_ref, dataset_ref=dataset_ref,
            organization_context_ref=organization, definition_digest=definition_digest)
        definition = state.definition
        if (not state.content_ready or state.confirmed_by is not None
                or (definition.space_ref, definition.dataset_ref, definition.identity_digest)
                != (space_ref, dataset_ref, definition_digest)):
            raise KnowledgeContractError("evaluation_development_case_revision_conflict")
        if definition.dataset_role != "internal_development":
            raise KnowledgeContractError("evaluation_development_case_role_invalid")
        if scope.audience_kind.value != definition.audience_kind:
            raise KnowledgeContractError("evaluation_dataset_scope_changed")
        context = await EvaluationDatasetContextReaderV1(catalog=catalog, utc_now=utc_now).read(
            space_ref=space_ref, scope=scope, current_access=same_operator,
            dataset_role="internal_development", source_preparations=definition.source_preparations,
            counterpart_dataset_bindings=(),
        )
        return cls(definition, context, scope, organization, same_operator, actor.expires_at, definitions, utc_now)

    async def read_object(self, reference: EvaluationObjectReferenceV1) -> bytes:
        """以当前操作者读取一项内容，保存时仍需满足每项已读内容的授权期限。"""
        content = await self.definitions.read_content(
            space_ref=self.definition.space_ref, dataset_ref=self.definition.dataset_ref,
            definition_digest=self.definition.identity_digest, reference=reference, actor=await self.current(),
        )
        if content.access_expires_at <= self.utc_now():
            raise KnowledgeContractError("evaluation_object_access_unavailable")
        self.access_expires_at = min(self.access_expires_at, content.access_expires_at)
        return content.canonical_bytes

    async def read_all_objects(self) -> dict[str, bytes]:
        """补题保留原草稿的每项内容，按清单顺序逐项取得当前授权。"""
        return {item.content_digest: await self.read_object(item) for item in self.definition.objects}

    async def save(self, prepared: PreparedEvaluationDatasetV1) -> EvaluationDefinitionStateV1:
        """按当前草稿头保存修订。原操作者可以续传缺件，也可直接取回完整的同一后继。"""
        base = self.definition
        if prepared.base_definition is None or prepared.base_definition.canonical_bytes != base.canonical_bytes:
            raise KnowledgeContractError("evaluation_development_case_revision_conflict")

        async def read_revision(digest: str) -> EvaluationDefinitionStateV1:
            """在原空间、题集和管理范围内按摘要读取。"""
            return await self.definitions.read_state(space_ref=base.space_ref, dataset_ref=base.dataset_ref,
                organization_context_ref=self.organization, definition_digest=digest)

        await self.current()
        refreshed = await read_revision(base.identity_digest)
        if (not refreshed.content_ready or refreshed.confirmed_by is not None
                or refreshed.definition.canonical_bytes != base.canonical_bytes):
            raise KnowledgeContractError("evaluation_development_case_revision_conflict")
        digest = prepared.definition.identity_digest
        pending = None
        if refreshed.current_draft_digest == digest:
            operator = await self.current()
            pending = await read_revision(digest)
            if (pending.current_draft_digest != digest or pending.predecessor_digest != base.identity_digest
                    or pending.definition.canonical_bytes != prepared.definition.canonical_bytes
                    or pending.confirmed_by is not None or (pending.created_by_identity_source, pending.created_by) !=
                       (operator.identity_source, operator.user_account_ref)):
                raise KnowledgeContractError("evaluation_development_case_revision_conflict")
        elif refreshed.current_draft_digest != base.identity_digest:
            raise KnowledgeContractError("evaluation_development_case_revision_conflict")

        operator = await self.current()
        if self.access_expires_at <= self.utc_now():
            raise KnowledgeContractError("evaluation_object_access_unavailable")
        if pending is not None and pending.content_ready:
            return pending
        saved_digest = await self.definitions.stage(
            prepared, organization_context_ref=self.organization, predecessor_digest=base.identity_digest,
            created_by=operator.user_account_ref, created_by_identity_source=operator.identity_source,
        )
        if saved_digest != digest:
            raise KnowledgeContractError("evaluation_definition_saved_identity_mismatch")
        await self.current()
        saved = await read_revision(digest)
        await self.current()
        if saved.definition.canonical_bytes != prepared.definition.canonical_bytes:
            raise KnowledgeContractError("evaluation_definition_saved_identity_mismatch")
        return saved


async def exclude_development_evaluation_samples(
    *, space_ref: str, dataset_ref: str, definition_digest: str, sample_refs: tuple[str, ...],
    definitions: EvaluationDefinitionRepositoryPortV1, catalog: MaterialPreviewCatalogPortV1,
    current: CurrentOperator, utc_now: Callable[[], datetime],
) -> EvaluationDefinitionStateV1:
    """在原草稿上批量排除不适合校准的题目，保留原修订供审计与结果未知对账。"""
    draft = await _DevelopmentDraft.open(
        space_ref=space_ref, dataset_ref=dataset_ref, definition_digest=definition_digest,
        definitions=definitions, catalog=catalog, current=current, utc_now=utc_now,
    )
    prepared = await exclude_development_samples_v1(
        draft.definition, sample_refs=sample_refs, expected_context=draft.context, read_object=draft.read_object,
    )
    saved = await draft.save(prepared)
    if not saved.content_ready:
        raise KnowledgeContractError("evaluation_development_case_revision_conflict")
    return saved


async def add_development_refusal_sample(
    *, space_ref: str, dataset_ref: str, definition_digest: str, sample_ref: str,
    query_text: str, case_kind: Literal["no_answer", "source_ambiguity"],
    source_version_refs: tuple[str, ...], retrieval_evidence_atom_refs: tuple[str, ...],
    definitions: EvaluationDefinitionRepositoryPortV1,
    catalog: MaterialPreviewCatalogPortV1, current: CurrentOperator, utc_now: Callable[[], datetime],
) -> EvaluationDefinitionStateV1:
    """按当前操作者和实际来源编制负例；发布前还需操作者核对并经原校准重放。"""
    draft = await _DevelopmentDraft.open(
        space_ref=space_ref, dataset_ref=dataset_ref, definition_digest=definition_digest,
        definitions=definitions, catalog=catalog, current=current, utc_now=utc_now,
    )
    prepared = append_development_refusal_sample_v1(
        draft.definition, context=draft.context, inherited_objects=await draft.read_all_objects(),
        sample_ref=sample_ref,
        query_text=query_text, case_kind=case_kind, source_version_refs=source_version_refs,
        retrieval_evidence_atom_refs=retrieval_evidence_atom_refs,
    )
    return await draft.save(prepared)


async def add_development_positive_sample(
    *, space_ref: str, dataset_ref: str, definition_digest: str, sample_ref: str,
    query_text: str, source_version_ref: str, existing_evidence_atom_refs: tuple[str, ...],
    new_evidence: tuple[tuple[str, str, str], ...],
    claims: tuple[dict[str, object], ...], numeric_tuples: tuple[EvaluationNumericTupleV1, ...],
    query_route: KnowledgeQueryRoute, query_complexity: tuple[EvaluationQueryComplexityV1, ...],
    definitions: EvaluationDefinitionRepositoryPortV1,
    catalog: MaterialPreviewCatalogPortV1, current: CurrentOperator, utc_now: Callable[[], datetime],
    segments: EvaluationSegmentReader,
) -> EvaluationDefinitionStateV1:
    """从已授权完整片段生成原子并追加正例；业务事实仍须操作者确认。"""
    if (not new_evidence and not existing_evidence_atom_refs
            or len(new_evidence) + len(existing_evidence_atom_refs) > 3
            or any(not text or len(text.encode("utf-8")) > 65536 for _, _, text in new_evidence)
            or len({ref for ref, _, _ in new_evidence}) != len(new_evidence)):
        raise KnowledgeContractError("evaluation_development_case_invalid")
    for ref, material, _ in new_evidence:
        require_uuidv7_v1(ref, field_name="evaluation_evidence_atom_ref")
        require_uuidv7_v1(material, field_name="material_ref")
    draft = await _DevelopmentDraft.open(
        space_ref=space_ref, dataset_ref=dataset_ref, definition_digest=definition_digest,
        definitions=definitions, catalog=catalog, current=current, utc_now=utc_now,
    )
    inherited = await draft.read_all_objects()
    shapes: dict[str, Literal["prose", "table"]] = {}
    for ref in existing_evidence_atom_refs:
        atom_reference = next((item for item in draft.definition.objects
                               if item.kind is EvaluationObjectKindV1.EVIDENCE_ATOM and item.object_ref == ref), None)
        if atom_reference is None:
            raise KnowledgeContractError("evaluation_development_case_evidence_invalid")
        raw = inherited[atom_reference.content_digest]
        atom = atom_reference.decode(raw)
        observation = read_evaluation_evidence_observation_v1(atom)
        if observation.source_version_ref != source_version_ref:
            raise KnowledgeContractError("evaluation_development_case_evidence_invalid")
        reread, evidence_expires_at = await read_evaluation_source_evidence(
            observation, catalog=catalog, scope=draft.scope, current=draft.current, utc_now=utc_now,
            dataset_role="internal_development", segments=segments,
        )
        draft.access_expires_at = min(draft.access_expires_at, evidence_expires_at)
        shapes[ref] = reread.content_shape
    observed = {}
    for ref, material, text in new_evidence:
        fragment, evidence_expires_at = await read_evaluation_source_fragment(
            space_ref=space_ref, source_version_ref=source_version_ref,
            material_ref=material, exact_text=text, catalog=catalog, scope=draft.scope,
            current=draft.current, utc_now=utc_now, segments=segments,
        )
        draft.access_expires_at = min(draft.access_expires_at, evidence_expires_at)
        observed[ref] = fragment.observation
        shapes[ref] = fragment.content_shape
    prepared = append_development_positive_sample_v1(
        draft.definition, context=draft.context, inherited_objects=inherited, sample_ref=sample_ref,
        query_text=query_text, source_version_ref=source_version_ref,
        existing_evidence_atom_refs=existing_evidence_atom_refs, new_evidence=observed,
        evidence_shapes=shapes, claims=claims, numeric_tuples=numeric_tuples,
        query_route=query_route, query_complexity=query_complexity,
    )
    return await draft.save(prepared)


async def confirm_evaluation_definition(
    *, space_ref: str, dataset_ref: str, definition_digest: str,
    definitions: EvaluationDefinitionRepositoryPortV1, catalog: MaterialPreviewCatalogPortV1, current: CurrentOperator,
    utc_now: Callable[[], datetime],
) -> EvaluationDefinitionStateV1:
    """以本次有效操作者确认指定定义，再读取仓储中的实际发布状态。"""
    actor, scope, same_operator = await _definition_write_access(
        space_ref=space_ref, catalog=catalog, current=current, utc_now=utc_now,
    )
    organization = scope.organization_context_ref or actor.organization_context_ref
    confirmed_digest = await definitions.confirm(
        space_ref=space_ref, dataset_ref=dataset_ref,
        definition_digest=definition_digest, actor=actor,
    )
    if confirmed_digest != definition_digest:
        raise KnowledgeContractError("evaluation_definition_saved_identity_mismatch")
    await same_operator()
    state = await definitions.read_state(
        space_ref=space_ref, dataset_ref=dataset_ref,
        organization_context_ref=organization, definition_digest=definition_digest,
    )
    await same_operator()
    return state
