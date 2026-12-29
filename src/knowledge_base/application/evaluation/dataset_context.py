"""从解析目录与独立冻结的来源分组准备评测，不依赖候选构建、检索或模型。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from functools import cache

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeScopeV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_uuidv7_v1,
)
from knowledge_base.application.preview import (
    authorize_preview_page_v1,
)
from knowledge_base.application.query.relations import (
    QueryRelationsV1,
    query_hex_digest_v1,
    query_object_field_v1,
    query_text_field_v1,
)
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1
from knowledge_base.domain.query.models import QueryCatalogRecordV1
from knowledge_base.evaluation.dataset import (
    EvaluationDatasetContextV1,
    EvaluationSampleV1,
    EvaluationSourceObjectV1,
    EvaluationSourcePreparationV1,
    FrozenEvaluationDatasetV1,
)
from knowledge_base.evaluation.dataset_assets import (
    EvaluationDatasetDefinitionV1,
    EvaluationObjectKindV1,
    EvaluationObjectReferenceV1,
    load_stored_evaluation_dataset_v1,
)
from knowledge_base.evaluation.evidence import require_evaluation_digest_v1
from knowledge_base.ports.evaluation_storage import EvaluationDefinitionRepositoryPortV1
from knowledge_base.ports.preview import (
    MaterialPreviewCatalogPortV1,
    MaterialPreviewPageV1,
)


@dataclass(slots=True)
class _SourceMaterials:
    """一次目录读取中，同一原文件的固定归属与逐页收集的材料形态。"""

    preparation: EvaluationSourcePreparationV1
    source_ref: str
    file_format: str
    conflict_group_ref: str | None
    materials: dict[str, str]

    def freeze(self) -> EvaluationSourceObjectV1:
        """按引用顺序导出完整的材料与形态观察。"""
        item = self.preparation
        return EvaluationSourceObjectV1(
            item.source_object_ref, self.source_ref, item.source_version_ref, tuple(sorted(self.materials)),
            self.file_format, item.source_family_ref, self.conflict_group_ref, item.frozen_dataset_role,
            item.source_object_digest, tuple(sorted(set(self.materials.values()))),
            frozenset(ref for ref, kind in self.materials.items() if kind == "table"),
        )


def _page_source_governance(
    relations: QueryRelationsV1, *, space_ref: str, version_ref: str, governance: set[str],
) -> tuple[str, str | None]:
    """核对一页所用的来源版本、权利及沿革，返回原件所属资料和冲突组。"""
    version = relations.get("source_version", version_ref).to_object()
    source_ref = query_text_field_v1(version, "source_ref")
    source = relations.get("source", source_ref).to_object()
    if (source.get("source_ref") != source_ref or source.get("access_state") != "readable"
            or version.get("access_state") != "readable"):
        raise KnowledgeContractError("evaluation_dataset_source_relation_mismatch")
    basis_ref = query_text_field_v1(version, "rights_basis_ref")
    declaration_ref = query_text_field_v1(version, "rights_declaration_ref")
    lineage_ref = query_text_field_v1(version, "source_lineage_ref")
    basis = relations.get("source_rights_basis", basis_ref).to_object()
    declaration = relations.get("source_rights_declaration", declaration_ref).to_object()
    lineage = relations.get("source_lineage", version_ref).to_object()
    if (basis.get("basis_ref") != basis_ref or basis.get("import_package_ref") != version.get("import_package_ref")
            or declaration.get("basis_ref") != basis_ref or declaration.get("declaration_ref") != declaration_ref
            or declaration.get("source_ref") != source_ref or declaration.get("source_version_ref") != version_ref
            or declaration.get("space_ref") != space_ref or lineage.get("space_ref") != space_ref
            or lineage.get("source_version_ref") != version_ref or lineage.get("source_lineage_ref") != lineage_ref):
        raise KnowledgeContractError("evaluation_source_governance_relation_mismatch")
    # 权利附件和当前 ACL 由原目录授权流程核验。来源分组只需要已核对的治理记录身份。
    require_evaluation_digest_v1(query_text_field_v1(basis, "evidence_digest"))
    for ref in (basis_ref, declaration_ref, lineage_ref):
        governance.add(require_uuidv7_v1(ref, field_name="evaluation governance record"))
    conflict = version.get("conflict_group_ref")
    if conflict is not None and not isinstance(conflict, str):
        raise KnowledgeContractError("evaluation_source_conflict_invalid")
    return source_ref, conflict


def _collect_source_materials(
    relations: QueryRelationsV1, prepared: dict[str, EvaluationSourcePreparationV1], *, space_ref: str,
    version_ref: str, sources: dict[str, _SourceMaterials], governance: set[str],
) -> None:
    """各规范文档在本页只解析一次，跨页再次出现的原件必须保持相同归属。"""
    seen: set[str] = set()
    page_source: tuple[str, str | None] | None = None

    @cache
    def document_source(document_ref: str) -> _SourceMaterials | None:
        """仅已准备的原件参与分组和治理核对。"""
        nonlocal page_source
        parsed = relations.get("canonical_document", document_ref).to_object()
        identity = query_object_field_v1(parsed, "source_identity")
        object_ref = query_text_field_v1(identity, "source_object_ref")
        preparation = prepared.get(object_ref)
        if preparation is None:
            return None
        if parsed.get("source_version_ref") != version_ref:
            raise KnowledgeContractError("evaluation_dataset_source_relation_mismatch")
        if set(identity) != {"source_object_ref", "object_digest_hex", "media_type"}:
            raise KnowledgeContractError("evaluation_dataset_native_identity_invalid")
        media = query_text_field_v1(identity, "media_type")
        if media not in ImportMediaTypeV1:
            raise KnowledgeContractError("evaluation_source_preparation_missing")
        file_format = "pdf" if media == ImportMediaTypeV1.TEXT_PDF else media
        if (preparation.source_object_digest != query_hex_digest_v1(identity, "object_digest_hex")
                or preparation.source_version_ref != version_ref):
            raise KnowledgeContractError("evaluation_prepared_object_digest_mismatch")
        if page_source is None:
            page_source = _page_source_governance(
                relations, space_ref=space_ref, version_ref=version_ref, governance=governance,
            )
        source_ref, conflict = page_source
        current = sources.get(object_ref)
        if current is None:
            require_uuidv7_v1(source_ref, field_name="evaluation dataset reference")
            if conflict is not None:
                require_uuidv7_v1(conflict, field_name="evaluation dataset reference")
            current = _SourceMaterials(preparation, source_ref, file_format, conflict, {})
            sources[object_ref] = current
        elif (current.source_ref, current.file_format, current.conflict_group_ref) != (
            source_ref, file_format, conflict,
        ):
            if object_ref in seen:
                raise KnowledgeContractError("evaluation_source_object_relation_mismatch")
            raise KnowledgeContractError("evaluation_dataset_source_changed_during_read")
        seen.add(object_ref)
        return current

    for row in relations.of_kind("material"):
        material = row.to_object()
        current = document_source(query_text_field_v1(material, "canonical_document_ref"))
        if current is None:
            continue
        if row.record_ref != material.get("material_ref") or material.get("source_version_ref") != version_ref:
            raise KnowledgeContractError("evaluation_dataset_source_relation_mismatch")
        kind = query_text_field_v1(material, "material_kind")
        if current.materials.setdefault(row.record_ref, kind) != kind:
            raise KnowledgeContractError("evaluation_dataset_source_changed_during_read")


def _page_relations(page: MaterialPreviewPageV1) -> QueryRelationsV1:
    """预览已核空间、权利与 ACL；这里只整理来源身份，不把可见元数据当成正文许可。"""
    relations = QueryRelationsV1()
    for key, kind, reference_key in (
        ("source", "source", "source_ref"), ("version", "source_version", "source_version_ref"),
        ("rights", "source_rights_basis", "basis_ref"),
        ("declaration", "source_rights_declaration", "declaration_ref"),
        ("lineage", "source_lineage", "source_version_ref"),
    ):
        value = query_object_field_v1(page.header, key)
        relations.add((QueryCatalogRecordV1(kind, query_text_field_v1(value, reference_key),
                                           canonical_json_bytes_v1(value)),))
    for item in page.materials:
        for key, kind, reference_key in (("material", "material", "material_ref"),
                                         ("document", "canonical_document", "canonical_document_ref")):
            value = query_object_field_v1(item, key)
            relations.add((QueryCatalogRecordV1(kind, query_text_field_v1(value, reference_key),
                                               canonical_json_bytes_v1(value)),))
    return relations


class EvaluationDatasetContextReaderV1:
    """构建前读取解析目录的来源身份、材料形态及治理引用；正文与样本在实际使用时重新授权。"""

    def __init__(self, *, catalog: MaterialPreviewCatalogPortV1, utc_now: Callable[[], datetime]) -> None:
        """注入既有目录与时钟，不装配查询、模型、索引或候选执行身份。"""
        self._catalog, self._utc_now = catalog, utc_now

    async def read(
        self, *, space_ref: str, scope: KnowledgeScopeV1,
        current_access: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]], dataset_role: str,
        source_preparations: tuple[EvaluationSourcePreparationV1, ...],
        counterpart_dataset_bindings: tuple[tuple[str, str], ...],
    ) -> EvaluationDatasetContextV1:
        """每页重取当前身份与有界目录，汇总原文件、材料形态及治理引用，不返回正文。"""
        require_uuidv7_v1(space_ref, field_name="space_ref")
        if (type(source_preparations) is not tuple or not source_preparations
                or any(type(item) is not EvaluationSourcePreparationV1 for item in source_preparations)
                or len({item.source_object_ref for item in source_preparations}) != len(source_preparations)):
            raise KnowledgeContractError("evaluation_source_preparation_missing")
        initial: CurrentUserAccessSnapshotV1 | None = None

        async def actor_now() -> CurrentUserAccessSnapshotV1:
            """连续页面必须属于原主体与会话；快照过期、撤销或换人不能复用先前结果。"""
            nonlocal initial
            current = await current_access()
            current.verify_at(self._utc_now())
            if initial is None:
                initial = current
            elif not current.has_same_subject_and_session(initial):
                raise KnowledgeContractError("evaluation_dataset_actor_changed")
            return current

        sources: dict[str, _SourceMaterials] = {}
        governance: set[str] = set()
        by_version: dict[str, dict[str, EvaluationSourcePreparationV1]] = {}
        for prepared in source_preparations:
            by_version.setdefault(prepared.source_version_ref, {})[prepared.source_object_ref] = prepared
        for version_ref, prepared_items in sorted(by_version.items()):
            after = None
            seen_cursors: set[str] = set()
            while True:
                async with asyncio.timeout(3):
                    actor = await actor_now()
                    page = await self._catalog.page(space_ref=space_ref,
                        source_version_ref=version_ref, after_ref=after)
                    authorize_preview_page_v1(page, space_ref=space_ref,
                        source_version_ref=version_ref, snapshot=actor, scope=scope)
                    actor.verify_at(self._utc_now())
                # 待确认资料只供归属人和管理范围内的管理员预览，不能成为已确认评测资料。
                if query_object_field_v1(page.header, "version").get("rights_state") == "pending_confirmation":
                    raise KnowledgeContractError("evaluation_source_rights_unconfirmed")
                _collect_source_materials(_page_relations(page), prepared_items, space_ref=space_ref,
                                          version_ref=version_ref, sources=sources, governance=governance)
                if page.next_after_ref is None:
                    break
                require_uuidv7_v1(page.next_after_ref, field_name="evaluation_dataset_cursor")
                if page.next_after_ref in seen_cursors:
                    raise KnowledgeContractError("evaluation_dataset_cursor_not_advancing")
                seen_cursors.add(page.next_after_ref)
                after = page.next_after_ref
        if set(sources) != {item.source_object_ref for item in source_preparations}:
            raise KnowledgeContractError("evaluation_source_population_incomplete")
        await actor_now()
        return EvaluationDatasetContextV1(space_ref, scope.audience_kind.value, dataset_role,
            tuple(sorted(governance)), tuple(sources[ref].freeze() for ref in sorted(sources)),
            counterpart_dataset_bindings, use_context=scope.use_context)


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationDatasetSessionV1:
    """固定定义与逐次授权读取能力；资料已在内存中也不能跳过实际使用时的权限核对。"""

    dataset: FrozenEvaluationDatasetV1
    authorize_sample: Callable[[EvaluationSampleV1], Awaitable[None]]


async def load_authorized_evaluation_dataset_v1(
    definition: EvaluationDatasetDefinitionV1, storage: EvaluationDefinitionRepositoryPortV1, *,
    source_catalog: MaterialPreviewCatalogPortV1, scope: KnowledgeScopeV1,
    current_operator: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]], utc_now: Callable[[], datetime],
) -> EvaluationDatasetSessionV1:
    """执行与评阅接续共用定义读取；模型、候选查询和执行资源均不属于本函数。"""
    initial: CurrentUserAccessSnapshotV1 | None = None

    async def current() -> CurrentUserAccessSnapshotV1:
        """每个对象和每次后续使用都重取账户，原资料加载不能成为持久授权。"""
        nonlocal initial
        actor = await current_operator()
        actor.verify_at(utc_now())
        if initial is None:
            initial = actor
        elif not actor.has_same_subject_and_session(initial):
            raise KnowledgeContractError("evaluation_dataset_actor_changed")
        return actor

    context = await EvaluationDatasetContextReaderV1(catalog=source_catalog, utc_now=utc_now).read(
        space_ref=definition.space_ref, scope=scope, current_access=current, dataset_role=definition.dataset_role,
        source_preparations=definition.source_preparations,
        counterpart_dataset_bindings=definition.counterpart_dataset_bindings,
    )

    def verify_access(actor: CurrentUserAccessSnapshotV1, expires_at: datetime) -> None:
        """对象返回时，用同一时点核对账户快照和资料授权的最早截止。"""
        now = utc_now()
        actor.verify_at(now)
        if expires_at <= now:
            raise KnowledgeContractError("evaluation_object_unavailable")

    async def read(reference: EvaluationObjectReferenceV1) -> bytes:
        actor = await current()
        content = await storage.read_content(space_ref=definition.space_ref, dataset_ref=definition.dataset_ref,
            definition_digest=definition.identity_digest, reference=reference, actor=actor)
        verify_access(actor, content.access_expires_at)
        return content.canonical_bytes

    dataset = await load_stored_evaluation_dataset_v1(definition, expected_context=context, read_object=read)
    references = {item.object_ref: item for item in definition.objects if item.kind is EvaluationObjectKindV1.SAMPLE}

    async def authorize_sample(sample: EvaluationSampleV1) -> None:
        """重核当前权限和已加载样本的内容身份，权限到期或内容变化时停止该项评测。"""
        reference = references.get(sample.sample_ref)
        if reference is None:
            raise KnowledgeContractError("evaluation_sample_changed")
        actor = await current()
        access = await storage.authorize_content(
            space_ref=definition.space_ref, dataset_ref=definition.dataset_ref,
            definition_digest=definition.identity_digest, kind=reference.kind, object_ref=reference.object_ref,
            actor=actor,
        )
        verify_access(actor, access.access_expires_at)
        if access.content_digest != reference.content_digest or not reference.matches_content(sample.canonical_bytes):
            raise KnowledgeContractError("evaluation_sample_changed")

    return EvaluationDatasetSessionV1(dataset, authorize_sample)
