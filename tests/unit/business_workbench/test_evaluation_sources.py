"""资料分析到拟稿的读取边界：真实目录校验、原文偏移及读取期间的访问变化。"""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import count
from typing import Literal, TypedDict
from unittest.mock import AsyncMock

import pytest

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeScopeV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.application.evaluation.dataset_context import EvaluationDatasetContextReaderV1
from knowledge_base.application.evaluation_materials import (
    EvaluationMaterialSegment,
    EvaluationMaterialSegments,
    EvaluationSegmentReader,
)
from knowledge_base.application.evaluation_preparation import prepare_evaluation_draft
from knowledge_base.application.evaluation_sources import (
    CurrentOperator,
    EvaluationDraftSourcePage,
    read_evaluation_source_evidence,
    read_evaluation_source_fragment,
    read_evaluation_source_page,
)
from knowledge_base.application.preview import (
    PREVIEW_PAGE_SIZE,
    MaterialPreviewError,
    PreviewMaterialV1,
)
from knowledge_base.application.query.relations import query_canonical_policy_v1, query_object_field_v1
from knowledge_base.domain.governance.management_access_context import ManagementRoleV1, management_scope_refs_v1
from knowledge_base.evaluation.drafts import draft_evaluation_dataset_v1
from knowledge_base.evaluation.preparation import EvaluationPreparationClaimV1, EvaluationPreparationRequestV1
from knowledge_base.ports.preview import (
    MaterialPreviewCatalogPortV1,
    MaterialPreviewPageV1,
)
from tests.unit.knowledge_base.evaluation._evaluation_context_test_support import _ContextWorld, _request
from tests.unit.knowledge_base.query import _knowledge_query_service_test_support as fixtures


class _SourceReadOptions(TypedDict):
    """固定评测原文读取依赖的具名类型，测试组合参数不得退化为 object。"""

    catalog: MaterialPreviewCatalogPortV1
    scope: KnowledgeScopeV1
    current: CurrentOperator
    utc_now: Callable[[], datetime]
    dataset_role: Literal["internal_development", "version_evaluation"]
    segments: EvaluationSegmentReader


@pytest.mark.parametrize("reader", ("context", "draft", "evidence", "fragment"))
@pytest.mark.parametrize("cycle", (False, True), ids=("node-order", "cursor-cycle"))
def test_material_pagination_uses_opaque_cursors_and_rejects_cycles(reader: str, cycle: bool) -> None:
    """四份文档按节点号交错分页，UUID 可下降；目录、拟稿和原文读取仍须阻断游标环路。"""
    async def scenario() -> None:
        world = _ContextWorld(media="text_pdf")
        original = world.preparations[0]
        base = await world.page(space_ref=fixtures._ref(1), source_version_ref=original.source_version_ref)
        row = base.materials[0]
        material, document, binding = (query_object_field_v1(row, key) for key in ("material", "document", "binding"))
        metadata = query_object_field_v1(material, "metadata")
        parent = query_object_field_v1(metadata, "parent_locator")
        size = len(fixtures._BODY.encode())
        documents = tuple(fixtures._ref(4000 + index) for index in range(4))
        preparations = tuple(replace(original, source_object_ref=fixtures._ref(5000 + index)) for index in range(4))
        rows: list[Mapping[str, object]] = []
        references: list[str] = []
        # 节点号在各文档内从 1 开始；每份文档的材料 UUID 仍按导入约定严格递增。
        for ordinal in range(1, 9):
            for index, prepared in enumerate(preparations):
                reference = fixtures._ref(2000 + 100 * index + ordinal)
                references.append(reference)
                rows.append({**row,
                    "material": {**material, "material_ref": reference, "canonical_document_ref": documents[index],
                        "metadata": {**metadata, "parent_locator": {**parent, "node_ordinal": ordinal,
                            "byte_range": {"start_byte": (ordinal - 1) * size, "end_byte_exclusive": ordinal * size}}}},
                    "binding": {**binding, "material_ref": reference},
                    "document": {**document, "canonical_document_ref": documents[index], "size_bytes": 8 * size,
                        "source_identity": {**query_object_field_v1(document, "source_identity"),
                                            "source_object_ref": prepared.source_object_ref}}})
        header = {**base.header, "directories": [
            {"canonical_document_ref": reference, "policy": world.directory_policy} for reference in documents]}

        class Catalog(_ContextWorld):
            async def page(self, *, space_ref: str, source_version_ref: str,
                           after_ref: str | None = None) -> MaterialPreviewPageV1:
                assert space_ref == fixtures._ref(1) and source_version_ref == original.source_version_ref
                start = 0 if after_ref is None else references.index(after_ref) + 1
                stop = min(start + PREVIEW_PAGE_SIZE, len(rows))
                next_ref = references[stop - 1] if stop < len(rows) else None
                if cycle and start == 2 * PREVIEW_PAGE_SIZE:
                    next_ref = references[PREVIEW_PAGE_SIZE - 1]
                return replace(base, header=header, materials=tuple(rows[start:stop]), next_after_ref=next_ref)

        async def segments(space_ref: str, materials: tuple[PreviewMaterialV1, ...], *,
                           after: dict[str, int] | None = None) -> tuple[EvaluationMaterialSegments, ...]:
            return tuple(EvaluationMaterialSegments((EvaluationMaterialSegment(0, size, fixtures._BODY),), None, 0)
                         for _ in materials)

        catalog = Catalog()
        args: _SourceReadOptions = {"catalog": catalog, "scope": fixtures._request().knowledge_scope,
            "current": _request, "utc_now": lambda: fixtures._NOW, "dataset_role": "version_evaluation",
            "segments": segments}

        async def read() -> None:
            if reader == "context":
                context = await EvaluationDatasetContextReaderV1(catalog=catalog, utc_now=args["utc_now"]).read(
                    space_ref=fixtures._ref(1), scope=args["scope"], current_access=_request,
                    dataset_role="version_evaluation", source_preparations=preparations,
                    counterpart_dataset_bindings=())
                assert [len(item.material_refs) for item in context.source_objects] == [8] * 4
            elif reader == "draft":
                request = EvaluationPreparationRequestV1(fixtures._ref(510), fixtures._ref(1), fixtures._ref(511),
                    "org-one", "user-one", None, (original.source_version_ref,), maximum_samples_per_source=1,
                    data_basis="synthetic", created_by_identity_source="workbench")
                _, result = await prepare_evaluation_draft(EvaluationPreparationClaimV1(request, fixtures._NOW),
                    definitions=AsyncMock(), catalog=catalog, current=_request, scope=args["scope"],
                    utc_now=args["utc_now"], segments=segments)
                assert result.new_sample_count == 1 and result.unselected_material_count == 31
            elif reader == "evidence":
                last = await read_evaluation_source_page(space_ref=fixtures._ref(1),
                    source_version_ref=original.source_version_ref,
                    after_material_ref=references[3 * PREVIEW_PAGE_SIZE - 1], **args)
                expected = last.evidence[-1].observation
                found, _ = await read_evaluation_source_evidence(expected, **args)
                assert found.observation.content_identity_object() == expected.content_identity_object()
            else:
                found, _ = await read_evaluation_source_fragment(space_ref=fixtures._ref(1),
                    source_version_ref=original.source_version_ref, material_ref=references[-1],
                    exact_text=fixtures._BODY,
                    catalog=catalog, scope=args["scope"], current=_request, utc_now=args["utc_now"], segments=segments)
                assert found.observation.material_ref == references[-1] and found.content == fixtures._BODY

        if cycle:
            with pytest.raises(KnowledgeContractError,
                               match="evaluation_(source_cursor_invalid|dataset_cursor_not_advancing)"):
                await read()
        else:
            await read()

    asyncio.run(scenario())


@pytest.mark.parametrize("administrator", (False, True), ids=("member-directory", "administrator"))
def test_evaluation_source_expiry_uses_current_authorization(administrator: bool) -> None:
    """评测原文复用目录和材料的当前授权期限；管理员的合法读取不被成员 ACL 到期误拒绝。"""
    async def scenario() -> None:
        world = _ContextWorld()
        directory = world.directory_policy
        directory["expires_at"] = (fixtures._NOW + timedelta(seconds=-1 if administrator else 1)).isoformat()
        canonical = query_canonical_policy_v1(directory, space_ref=fixtures._ref(1))
        del canonical["canonical_digest"]
        directory["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
        if administrator:
            for index, record in enumerate(world.catalog):
                if record.record_kind == "acl_policy":
                    value = record.to_object()
                    value["expires_at"] = directory["expires_at"]
                    canonical = query_canonical_policy_v1(value, space_ref=fixtures._ref(1))
                    del canonical["canonical_digest"]
                    value["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
                    world.catalog[index] = fixtures._row(record.record_kind, record.record_ref, value)

        async def current() -> CurrentUserAccessSnapshotV1:
            actor = await _request()
            return replace(actor, effective_scope_refs=tuple(sorted(management_scope_refs_v1(
                ManagementRoleV1.ORGANIZATION_ADMIN if administrator else ManagementRoleV1.MEMBER,
            ))))

        async def segments(
            space_ref: str, materials: tuple[PreviewMaterialV1, ...], *, after: dict[str, int] | None = None,
        ) -> tuple[EvaluationMaterialSegments, ...]:
            return tuple(EvaluationMaterialSegments((EvaluationMaterialSegment(
                0, len(fixtures._BODY.encode()), fixtures._BODY),), None, 0) for _ in materials)

        page = await read_evaluation_source_page(
            catalog=world, space_ref=fixtures._ref(1), source_version_ref=world.preparations[0].source_version_ref,
            scope=fixtures._request().knowledge_scope, current=current, utc_now=lambda: fixtures._NOW,
            dataset_role="version_evaluation", segments=segments,
        )
        assert page.evidence[0].content == fixtures._BODY
        assert page.expires_at == fixtures._NOW + timedelta(seconds=60 if administrator else 1)
        assert page.evidence[0].observation.business_time.valid_through == (
            datetime.fromisoformat("2027-01-01T00:00:00+00:00") if administrator else page.expires_at
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["unrelated_upload", "recycle_source"])
def test_source_draft_uses_original_bytes_and_rechecks_access_after_read(change: str) -> None:
    """只替代宿主字节读取；其余目录、定位和完整评测定义读取器均执行实际逻辑。"""
    async def scenario() -> None:
        world = _ContextWorld()
        version = world.preparations[0].source_version_ref
        scope = fixtures._request().knowledge_scope
        body = fixtures._BODY
        calls: list[tuple[str, tuple[PreviewMaterialV1, ...]]] = []

        async def segments(
            space_ref: str,
            materials: tuple[PreviewMaterialV1, ...],
            *,
            after: dict[str, int] | None = None,
        ) -> tuple[EvaluationMaterialSegments, ...]:
            calls.append((space_ref, materials))
            assert len(materials) == 1
            assert materials[0].content_object_ref == "sha256:" + sha256(body.encode()).hexdigest()
            assert after is None
            if change == "recycle_source":
                world.sources[0]["access_state"] = "recycled"
            else:
                world.space["access_revision"] = 2
            return (EvaluationMaterialSegments((EvaluationMaterialSegment(0, len(body.encode()), body),), None, 0),)

        async def read() -> EvaluationDraftSourcePage:
            return await read_evaluation_source_page(catalog=world, space_ref=fixtures._ref(1),
                source_version_ref=version, scope=scope, current=_request, utc_now=lambda: fixtures._NOW,
                dataset_role="version_evaluation",
                segments=segments)

        if change == "recycle_source":
            with pytest.raises(MaterialPreviewError, match="source_preview_unavailable"):
                await read()
        else:
            page = await read()
            assert page.access_revision == 2 and page.evidence[0].content == body
            assert len(page.source_preparations) == 1 and page.next_material_ref is None
            locator = page.evidence[0].observation.locator.to_object()
            span = locator["byte_range"]
            assert isinstance(span, Mapping)
            assert int(span["end_byte_exclusive"]) - int(span["start_byte"]) == len(body.encode())
            context = await EvaluationDatasetContextReaderV1(catalog=world, utc_now=lambda: fixtures._NOW).read(
                space_ref=fixtures._ref(1), scope=scope, current_access=_request, dataset_role="version_evaluation",
                source_preparations=page.source_preparations, counterpart_dataset_bindings=())
            refs = count(12000)
            actor = await _request()
            prepared = draft_evaluation_dataset_v1(dataset_ref=fixtures._ref(11000), evidence=page.evidence,
                context=context, preparations=page.source_preparations, user_account_ref=actor.user_account_ref,
                organization_context_ref=actor.organization_context_ref, created_at=fixtures._NOW,
                new_ref=lambda: fixtures._ref(next(refs)), data_basis="synthetic",
                identity_source="workbench")
            assert prepared.definition.source_preparations == page.source_preparations
        assert len(calls) == 1

    asyncio.run(scenario())


def test_standard_preview_reads_exact_evidence_and_rejects_changed_content() -> None:
    """原文查找消费标准位置，不用标准答案文字代替实际源文件；回收后不再次读取字节。"""
    async def scenario() -> None:
        world = _ContextWorld()
        reads: list[dict[str, int] | None] = []
        version = world.preparations[0].source_version_ref
        scope = fixtures._request().knowledge_scope

        async def segments(
            space_ref: str,
            materials: tuple[PreviewMaterialV1, ...],
            *,
            after: dict[str, int] | None = None,
        ) -> tuple[EvaluationMaterialSegments, ...]:
            reads.append(after)
            return tuple(EvaluationMaterialSegments((EvaluationMaterialSegment(
                0, len(fixtures._BODY.encode()), fixtures._BODY),), None, 0) for _ in materials)

        args: _SourceReadOptions = {
            "catalog": world,
            "scope": scope,
            "current": _request,
            "utc_now": lambda: fixtures._NOW,
            "dataset_role": "internal_development",
            "segments": segments,
        }
        original = await read_evaluation_source_page(space_ref=fixtures._ref(1), source_version_ref=version, **args)
        assert original.source_preparations[0].frozen_dataset_role == "internal_development"
        expected = original.evidence[0].observation
        actual, expiry = await read_evaluation_source_evidence(expected, **args)
        assert actual.content == fixtures._BODY
        assert actual.observation.content_identity_object() == expected.content_identity_object()
        assert expiry > fixtures._NOW and reads[-1] == {expected.material_ref: 0}
        with pytest.raises(KnowledgeContractError, match="evaluation_source_evidence_changed"):
            await read_evaluation_source_evidence(
                replace(expected, content_identity_digest="sha256:" + "0" * 64), **args)
        before = len(reads)
        world.sources[0]["access_state"] = "recycled"
        with pytest.raises(MaterialPreviewError):
            await read_evaluation_source_evidence(expected, **args)
        assert len(reads) == before

    asyncio.run(scenario())
