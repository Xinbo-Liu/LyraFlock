"""评测拟稿共用受控来源读取；后台准备有原操作，开发草稿由定义仓储保存。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from itertools import count

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeScopeV1,
    knowledge_scope_managed_v1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import is_canonical_table_text_v1
from agent_contracts.knowledge.table_reading import table_row_reading_v1
from knowledge_base.application.evaluation.dataset_context import EvaluationDatasetContextReaderV1
from knowledge_base.application.evaluation_materials import EvaluationSegmentReader
from knowledge_base.application.evaluation_sources import CurrentOperator, read_evaluation_source_page
from knowledge_base.application.preview import (
    MaterialPreviewError,
    authorize_preview_page_v1,
)
from knowledge_base.application.query.relations import query_hex_digest_v1, query_object_field_v1, query_text_field_v1
from knowledge_base.domain.analysis.source_numbers import is_derived_document_material_v1, source_number_positions_v1
from knowledge_base.evaluation.dataset import EvaluationSourcePreparationV1, read_evaluation_manifest_v1
from knowledge_base.evaluation.dataset_assets import (
    EvaluationObjectKindV1,
    PreparedEvaluationDatasetV1,
)
from knowledge_base.evaluation.dataset_revisions import merge_evaluation_draft_v1
from knowledge_base.evaluation.drafts import EvaluationDraftEvidenceV1, draft_evaluation_dataset_v1
from knowledge_base.evaluation.preparation import (
    EvaluationPreparationClaimV1,
    EvaluationPreparationResultV1,
    preparation_reference_v1,
)
from knowledge_base.ports.errors import KnowledgeCommandError, KnowledgeCommandFailureV1
from knowledge_base.ports.evaluation_preparation import EvaluationPreparationRepositoryPortV1
from knowledge_base.ports.evaluation_storage import EvaluationDefinitionRepositoryPortV1
from knowledge_base.ports.preview import (
    MaterialPreviewCatalogPortV1,
)

_DEVELOPMENT_READ_BATCH_SIZE = 8


def _plausible_development_prose(content: str) -> bool:
    """初筛供操作者核对的字段或句子；语义与证据仍须逐题确认。"""
    text = content.strip()
    left, separator, right = text.partition("：")
    if not separator:
        left, separator, right = text.partition(":")
    def meaningful(part: str) -> int:
        return sum(character.isalnum() for character in part)
    if separator:
        return (meaningful(left) >= 2 and meaningful(right) >= 1
                and not text.endswith(("：", ":", "，", ",", "、", "；", ";")))
    return meaningful(text) >= 8 and text.endswith(("。", "！", "？", ".", "!", "?"))


def _plausible_development_evidence(item: EvaluationDraftEvidenceV1, source_digest: str) -> bool:
    """规范 XLSX 行取原生数值；其他表格和文字仍由操作者核验。"""
    if is_derived_document_material_v1(item.observation.locator):
        return False
    if item.content_shape == "table":
        return (not is_canonical_table_text_v1(item.content)
                or any(source_number_positions_v1(
                    item.content, material_kind=item.content_shape,
                    native_source_digest=source_digest, locator=item.observation.locator)))
    return item.content_shape == "prose" and _plausible_development_prose(item.content)


async def prepare_evaluation_draft(
    claim: EvaluationPreparationClaimV1,
    *,
    definitions: EvaluationDefinitionRepositoryPortV1,
    catalog: MaterialPreviewCatalogPortV1,
    current: CurrentOperator,
    scope: KnowledgeScopeV1,
    utc_now: Callable[[], datetime],
    segments: EvaluationSegmentReader,
    maximum_material_count: int | None = None,
) -> tuple[PreparedEvaluationDatasetV1, EvaluationPreparationResultV1]:
    """元数据分页，正文只读所选材料；日常初稿不承担完整规模或业务代表性证明。

    每份有覆盖缺口的来源按稳定材料身份读取有界片段页。开发草稿分批跳过明显残片，
    每来源至多选指定数量，允许某来源没有正例；整体仍须有真实正例。
    标题和原表头不单独充当事实样本。单个材料只读首个有界分段页，未读游标、
    未选材料及不可检索片段均不被宣告已经过评测。
    知识版本评测准备使用已受理操作引用；开发草稿仅以请求引用确定样本成员，原子身份由定义 stage 确定。
    maximum_material_count 限定单来源目录的材料总数；为空时不限，超限直接拒绝，不截断材料目录。
    """
    request = claim.request
    if maximum_material_count is not None and (type(maximum_material_count) is not int
                                               or maximum_material_count < 1):
        raise KnowledgeContractError("evaluation_development_material_limit_invalid")
    base = (
        None
        if request.predecessor_digest is None
        else await definitions.read_definition(
            space_ref=request.space_ref,
            organization_context_ref=scope.organization_context_ref or request.organization_context_ref,
            dataset_ref=request.dataset_ref,
            definition_digest=request.predecessor_digest,
        )
    )
    wanted = set(request.source_version_refs)
    covered = (
        set()
        if base is None
        else {
            ref
            for item in base.objects
            if item.kind is EvaluationObjectKindV1.SAMPLE and set(item.source_version_refs) <= wanted
            for ref in item.source_version_refs
        }
    )
    preparations = (
        {}
        if base is None
        else {item.source_object_ref: item for item in base.source_preparations if item.source_version_ref in covered}
    )
    if (
        base is not None
        and read_evaluation_manifest_v1(base.manifest_canonical_bytes)["data_basis"] != request.data_basis
    ):
        raise KnowledgeContractError("evaluation_preparation_data_basis_changed")
    evidence: list[EvaluationDraftEvidenceV1] = []
    omitted, non_retrievable = 0, 0
    development = request.dataset_role == "internal_development"
    actor = await current()
    actor.verify_at(utc_now())
    if (actor.identity_source, actor.user_account_ref, actor.organization_context_ref) != (
        request.created_by_identity_source,
        request.created_by,
        request.organization_context_ref,
    ):
        raise KnowledgeContractError("evaluation_preparation_actor_changed")
    for version in sorted(wanted - covered):
        # 材料位置只保存游标和引用；不会在这里复制原文或将目录整体传给子进程。
        locations: dict[str, str | None] = {}
        source_digests: dict[str, str] = {}
        headings: set[str] = set()
        total = 0
        accessible_count = 0
        after = None
        seen_cursors: set[str] = set()
        while True:
            async with asyncio.timeout(3):
                checked = await current()
                page = await catalog.page(space_ref=request.space_ref, source_version_ref=version, after_ref=after)
                allowed = authorize_preview_page_v1(
                    page, space_ref=request.space_ref, source_version_ref=version, snapshot=checked, scope=scope
                )
            if not checked.has_same_subject_and_session(actor):
                raise KnowledgeContractError("evaluation_preparation_actor_changed")
            if query_object_field_v1(page.header, "version").get("rights_state") == "pending_confirmation":
                raise KnowledgeContractError("evaluation_source_rights_unconfirmed")
            allowed_refs = {item.material_ref for item in allowed}
            total += len(page.materials)
            accessible_count += len(allowed_refs)
            if maximum_material_count is not None and total > maximum_material_count:
                raise KnowledgeContractError("evaluation_development_source_too_large")
            source = query_text_field_v1(query_object_field_v1(page.header, "source"), "source_ref")
            for row in page.materials:
                material = query_text_field_v1(query_object_field_v1(row, "material"), "material_ref")
                if material not in allowed_refs:
                    continue
                original = query_object_field_v1(query_object_field_v1(row, "document"), "source_identity")
                original_ref = query_text_field_v1(original, "source_object_ref")
                original_digest = query_hex_digest_v1(original, "object_digest_hex")
                preparations[original_ref] = EvaluationSourcePreparationV1(
                    original_ref, version, source, original_digest, request.dataset_role,
                )
                locations[material] = after
                if development:
                    source_digests[material] = original_digest
                metadata = query_object_field_v1(query_object_field_v1(row, "material"), "metadata")
                node = query_object_field_v1(metadata, "parent_locator").get("node_path")
                if (isinstance(node, list) and node and isinstance(node[-1], str)
                        and node[-1].rpartition("-")[0] in {"title", "section_header", "page_header", "page_footer"}):
                    headings.add(material)
            if page.next_after_ref is None:
                break
            if page.next_after_ref in seen_cursors:
                raise KnowledgeContractError("evaluation_dataset_cursor_not_advancing")
            seen_cursors.add(page.next_after_ref)
            after = page.next_after_ref
        if maximum_material_count is not None and total and accessible_count == 0:
            raise KnowledgeContractError("evaluation_source_access_unavailable")
        ranked = sorted(locations.keys() - headings, key=lambda ref: sha256(ref.encode("ascii")).digest())
        if not development:
            ranked = ranked[: request.maximum_samples_per_source]
            if not ranked:
                raise KnowledgeContractError("evaluation_preparation_no_candidate")
        chosen: list[EvaluationDraftEvidenceV1] = []
        batch_size = _DEVELOPMENT_READ_BATCH_SIZE if development else max(1, len(ranked))
        for start in range(0, len(ranked), batch_size):
            selected = ranked[start:start + batch_size]
            by_page: dict[str | None, set[str]] = {}
            for material in selected:
                by_page.setdefault(locations[material], set()).add(material)
            candidates: dict[str, list[EvaluationDraftEvidenceV1]] = {}
            for cursor, material_refs in by_page.items():
                page_result = await read_evaluation_source_page(
                    catalog=catalog,
                    space_ref=request.space_ref,
                    source_version_ref=version,
                    scope=scope,
                    current=current,
                    utc_now=utc_now,
                    dataset_role=request.dataset_role,
                    after_material_ref=cursor,
                    only_material_refs=frozenset(material_refs),
                    segments=segments,
                )
                for item in page_result.evidence:
                    candidates.setdefault(item.observation.material_ref, []).append(item)
                non_retrievable += page_result.non_retrievable_count
            for material, pieces in candidates.items():
                readings = [table_row_reading_v1(item.content) if item.content_shape == "table" else None
                            for item in pieces]
                headers = frozenset(address for reading in readings if reading is not None
                                    for address in reading.header_addresses)
                candidates[material] = [item for item, reading in zip(pieces, readings, strict=True)
                                        if (reading is None or not reading.cell_addresses <= headers)
                                        and (not development or _plausible_development_evidence(
                                            item, source_digests[material]
                                        ))]
            candidates = {ref: pieces for ref, pieces in candidates.items() if pieces}
            if not candidates and not development:
                raise KnowledgeContractError("evaluation_preparation_no_candidate")
            for ordinal in range(max(map(len, candidates.values()), default=0)):
                for material in selected:
                    pieces = candidates.get(material, [])
                    if ordinal < len(pieces) and len(chosen) < request.maximum_samples_per_source:
                        chosen.append(pieces[ordinal])
            if len(chosen) >= request.maximum_samples_per_source:
                break
        evidence.extend(chosen)
        omitted += total - len({item.observation.material_ref for item in chosen})
    prepared_sources = tuple(preparations[key] for key in sorted(preparations))
    context = await EvaluationDatasetContextReaderV1(catalog=catalog, utc_now=utc_now).read(
        space_ref=request.space_ref,
        scope=scope,
        current_access=current,
        dataset_role=request.dataset_role,
        source_preparations=prepared_sources,
        counterpart_dataset_bindings=(),
    )
    serial = count()
    scenario_ref = None
    if base is not None:
        scenarios = read_evaluation_manifest_v1(base.manifest_canonical_bytes)["user_access_scenarios"]
        if (
            not isinstance(scenarios, list)
            or len(scenarios) != 1
            or not isinstance(scenarios[0], dict)
            or (scenarios[0]["expected_identity_source"], scenarios[0]["expected_principal_ref"],
                scenarios[0]["org_context_ref"])
            != (request.created_by_identity_source, request.created_by, request.organization_context_ref)
        ):
            raise KnowledgeContractError("evaluation_preparation_scenarios_require_review")
        scenario_ref = str(scenarios[0]["user_access_scenario_ref"])
    additions = (
        None
        if not evidence
        else draft_evaluation_dataset_v1(
            dataset_ref=request.dataset_ref,
            evidence=tuple(evidence),
            context=context,
            preparations=prepared_sources,
            user_account_ref=request.created_by,
            identity_source=request.created_by_identity_source,
            organization_context_ref=request.organization_context_ref,
            created_at=claim.accepted_at,
            new_ref=lambda: preparation_reference_v1(request.operation_ref, next(serial)),
            data_basis=request.data_basis,
            user_access_scenario_ref=scenario_ref,
        )
    )
    if base is None:
        if additions is None:
            raise KnowledgeContractError("evaluation_preparation_no_candidate")
        prepared = additions
    else:
        prepared = merge_evaluation_draft_v1(
            base,
            additions,
            context=context,
            created_at=claim.accepted_at.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
        )
    added = (
        0
        if additions is None
        else sum(item.kind is EvaluationObjectKindV1.SAMPLE for item in additions.definition.objects)
    )
    retained = sum(item.kind is EvaluationObjectKindV1.SAMPLE for item in prepared.definition.objects) - added
    return prepared, EvaluationPreparationResultV1(
        prepared.definition.identity_digest, added, retained, omitted, non_retrievable
    )


async def execute_evaluation_preparation(
    operation_ref: str,
    *,
    expected_request_digest: bytes,
    preparations: EvaluationPreparationRepositoryPortV1,
    definitions: EvaluationDefinitionRepositoryPortV1,
    catalog: MaterialPreviewCatalogPortV1,
    current: CurrentOperator,
    utc_now: Callable[[], datetime],
    segments: EvaluationSegmentReader,
    expected_adapter_error: Callable[[Exception], bool] | None = None,
) -> None:
    """原操作执行权内核对受理身份和管理范围；读取、保存与完整结果对账均复核操作者。"""
    async with preparations.claim(operation_ref) as work:
        if work is None:
            return
        claim, request = work.value, work.value.request
        try:
            if request.request_digest != expected_request_digest:
                raise KnowledgeContractError("evaluation_preparation_actor_source_changed")
            # 完整保存后的对账也核对原操作者，账户失效不能由已有结果绕过。
            actor = await current()
            actor.verify_at(utc_now())
            if (actor.identity_source, actor.user_account_ref, actor.organization_context_ref) != (
                request.created_by_identity_source,
                request.created_by,
                request.organization_context_ref,
            ):
                raise KnowledgeContractError("evaluation_preparation_actor_changed")
            scope = await catalog.scope(
                space_ref=request.space_ref,
                organization_context_ref=actor.organization_context_ref,
                effective_scope_refs=actor.effective_scope_refs,
            )
            if not knowledge_scope_managed_v1(scope, actor.organization_context_ref, actor.effective_scope_refs):
                raise KnowledgeContractError("evaluation_preparation_actor_changed")

            async def same_operator() -> CurrentUserAccessSnapshotV1:
                """读取和保存均维持已核验的管理范围、原主体及会话；快照时效独立核验。"""
                latest = await current()
                latest.verify_at(utc_now())
                if not latest.has_same_subject_and_session(actor):
                    raise KnowledgeContractError("evaluation_preparation_actor_changed")
                return latest

            await same_operator()
            if claim.prepared_result is not None:
                state = await definitions.read_state(
                    space_ref=request.space_ref,
                    organization_context_ref=scope.organization_context_ref or request.organization_context_ref,
                    dataset_ref=request.dataset_ref,
                    definition_digest=claim.prepared_result.definition_digest,
                )
                if state.content_ready:
                    await same_operator()
                    await work.finish()
                    return
            prepared, result = await prepare_evaluation_draft(
                claim,
                definitions=definitions,
                catalog=catalog,
                current=same_operator,
                scope=scope,
                utc_now=utc_now,
                segments=segments,
            )
            await same_operator()
            await work.bind_definition(prepared.definition, result)
            if prepared.definition.identity_digest != request.predecessor_digest:
                await same_operator()
                await definitions.stage(
                    prepared,
                    organization_context_ref=scope.organization_context_ref or request.organization_context_ref,
                    predecessor_digest=request.predecessor_digest,
                    created_by=request.created_by,
                    created_by_identity_source=request.created_by_identity_source,
                )
            await same_operator()
            await work.finish()
        except Exception as error:
            # 领域错误在此分类；适配器只补充自身可确定的拒绝。
            rejected = isinstance(error, KnowledgeCommandError) and error.reason is KnowledgeCommandFailureV1.REJECTED
            if (isinstance(error, KnowledgeContractError | MaterialPreviewError) or rejected
                    or expected_adapter_error is not None and expected_adapter_error(error)):
                code = (
                    error.failure_code or "rejected"
                    if isinstance(error, KnowledgeCommandError) and rejected else str(error)
                )
                reason = {
                    "evaluation_preparation_no_candidate": "evaluation_preparation_no_candidate",
                    "evaluation_preparation_scenarios_require_review": (
                        "evaluation_preparation_standard_review_required"
                    ),
                    "evaluation_preparation_qualified_dataset_requires_review": (
                        "evaluation_preparation_standard_review_required"
                    ),
                    "evaluation_definition_head_changed": "evaluation_preparation_input_changed",
                    "evaluation_definition_revision_conflict": "evaluation_preparation_input_changed",
                    "evaluation_preparation_input_changed": "evaluation_preparation_input_changed",
                }.get(code, "evaluation_preparation_input_unavailable")
                await work.finish(failure_code=reason)
            else:
                await work.finish(unknown=True)
            raise
        except BaseException:
            # 仍在原独占连接内收尾；连接若已失效，保持未知等待接续，不能另连覆盖新执行。
            await work.finish(unknown=True)
            raise
