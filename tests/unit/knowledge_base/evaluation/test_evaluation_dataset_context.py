"""构建前评测来源准备：用合成原始目录运行实际授权与关系核验，不连接查询或模型。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta

import pytest

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.application.evaluation.dataset_context import EvaluationDatasetContextReaderV1
from knowledge_base.application.preview import (
    PREVIEW_PAGE_SIZE,
    MaterialPreviewError,
)
from knowledge_base.ports.preview import (
    MaterialPreviewPageV1,
)
from tests.unit.knowledge_base.evaluation._evaluation_context_test_support import _ContextWorld, _request
from tests.unit.knowledge_base.query import _knowledge_query_service_test_support as fixtures

_SNAPSHOT = "sha256:" + "7" * 64


def _reader(world: _ContextWorld) -> EvaluationDatasetContextReaderV1:
    """准备来源时不装配查询；即使候选和模型从未存在，元数据读取也有独立入口。"""
    return EvaluationDatasetContextReaderV1(catalog=world, utc_now=lambda: fixtures._NOW)


def test_shared_version_is_read_once_and_requested_original_can_start_on_later_page() -> None:
    """两个原文件跨页时不重复扫描版本，也不要求第一页包含随后才出现的原文件。"""
    async def scenario() -> None:
        world = _ContextWorld()
        first, second = world.preparations
        page = await world.page(space_ref=fixtures._ref(1), source_version_ref=first.source_version_ref)
        other = await world.page(space_ref=fixtures._ref(1), source_version_ref=second.source_version_ref)
        row = deepcopy(dict(other.materials[0]))
        material = row["material"]
        document = row["document"]
        assert isinstance(material, dict) and isinstance(document, dict)
        material["source_version_ref"] = first.source_version_ref
        document["source_version_ref"] = first.source_version_ref
        page_material = page.materials[0]["material"]
        assert isinstance(page_material, Mapping)
        cursor = str(page_material["material_ref"])
        pages = (replace(page, next_after_ref=cursor), replace(page, materials=(row,)))
        second = replace(second, source_version_ref=first.source_version_ref)

        class Catalog(_ContextWorld):
            page_calls: list[str | None]

            async def page(
                self,
                *,
                space_ref: str,
                source_version_ref: str,
                after_ref: str | None = None,
            ) -> MaterialPreviewPageV1:
                assert space_ref == fixtures._ref(1) and source_version_ref == first.source_version_ref
                self.page_calls.append(after_ref)
                return pages[0 if after_ref is None else 1]

        catalog = Catalog()
        for prepared in ((second,), (first, second)):
            catalog.page_calls = []
            context = await EvaluationDatasetContextReaderV1(catalog=catalog, utc_now=lambda: fixtures._NOW).read(
                space_ref=fixtures._ref(1), scope=fixtures._request().knowledge_scope,
                current_access=_request, dataset_role="version_evaluation", source_preparations=prepared,
                counterpart_dataset_bindings=())
            assert {item.source_object_ref for item in context.source_objects} == {
                item.source_object_ref for item in prepared}
            assert catalog.page_calls == [None, cursor]

    asyncio.run(scenario())


@pytest.mark.parametrize("shapes", [("prose", "prose"), ("table", "table"), ("prose", "table")])
def test_context_enumerates_actual_population_without_building_numeric_facts(shapes: tuple[str, str]) -> None:
    """来源资格仅取受控元数据，不读取正文或先装配构建后的数值事实。"""
    async def scenario() -> None:
        world = _ContextWorld(denied=(1,))
        material_index = 0
        for index, row in enumerate(world.catalog):
            if row.record_kind == "material":
                value = dict(row.to_object())
                value["material_kind"] = shapes[material_index]
                world.catalog[index] = fixtures._row(row.record_kind, row.record_ref, value)
                material_index += 1
        context = await _reader(world).read(space_ref=fixtures._ref(1), scope=fixtures._request().knowledge_scope,
            current_access=_request, dataset_role="version_evaluation",
            source_preparations=tuple(world.preparations), counterpart_dataset_bindings=())
        assert context.source_dependencies_digest != _SNAPSHOT and len(context.source_objects) == 2
        assert len(context.governance_record_refs) == 6 and not context.counterpart_dataset_bindings
        assert world.calls == ["metadata", "metadata"]
        assert all(item.frozen_dataset_role == "version_evaluation" for item in context.source_objects)
        assert [item.content_shapes for item in context.source_objects] == [(shape,) for shape in shapes]
    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ("preparation_digest", "object", "lineage", "family", "role"))
def test_context_rejects_independent_source_binding_faults_before_any_body(fault: str) -> None:
    """原件身份、治理关联及同内容分组异常都在正文读取前拒绝。"""
    async def scenario() -> None:
        world = _ContextWorld()
        prepared = tuple(world.preparations)
        if fault == "preparation_digest":
            prepared = (replace(prepared[0], source_object_digest="sha256:" + "9" * 64), prepared[1])
        elif fault == "family":
            prepared = (prepared[0], replace(prepared[1], source_family_ref=fixtures._ref(801)))
        elif fault == "role":
            prepared = (prepared[0], replace(prepared[1], frozen_dataset_role="internal_development"))
        else:
            kind = "canonical_document" if fault == "object" else "source_rights_declaration"
            index = next(i for i, row in enumerate(world.catalog) if row.record_kind == kind)
            row = world.catalog[index]
            value = dict(row.to_object())
            if fault == "object":
                identity = value["source_identity"]
                assert isinstance(identity, dict)
                identity["object_digest_hex"] = "9" * 64
            else:
                value["source_version_ref"] = fixtures._ref(999)
            world.catalog[index] = fixtures._row(row.record_kind, row.record_ref, value)
        with pytest.raises(KnowledgeContractError):
            await _reader(world).read(space_ref=fixtures._ref(1), scope=fixtures._request().knowledge_scope,
            current_access=_request, dataset_role="version_evaluation",
                source_preparations=prepared, counterpart_dataset_bindings=())
        assert not world.body_contexts
    asyncio.run(scenario())


def test_context_accepts_pdf_with_ordinary_rights_evidence_without_requesting_body() -> None:
    """权利附件无需包含评测元数据，非数值来源只形成目录上下文，不读正文。"""
    async def scenario() -> None:
        world = _ContextWorld(media="text_pdf")
        context = await _reader(world).read(space_ref=fixtures._ref(1), scope=fixtures._request().knowledge_scope,
            current_access=_request, dataset_role="version_evaluation",
            source_preparations=tuple(world.preparations), counterpart_dataset_bindings=())
        assert {item.file_format for item in context.source_objects} == {"pdf"}
        assert not world.body_contexts
    asyncio.run(scenario())


def test_context_limits_definition_to_prepared_sources() -> None:
    """无关资料、全局修订或更新当前版本，不替换已准备的原版本。"""
    async def scenario() -> None:
        world = _ContextWorld(media="text_pdf")
        reader = _reader(world)
        prepared = tuple(world.preparations[:1])
        first = await reader.read(space_ref=fixtures._ref(1), scope=fixtures._request().knowledge_scope,
            current_access=_request, dataset_role="version_evaluation",
                                  source_preparations=prepared, counterpart_dataset_bindings=())
        world.space["access_revision"] = 2
        world.sources[1]["citation_source_label"] = "无关变更"
        world.sources[0]["currentness"] = "superseded"
        second = await reader.read(space_ref=fixtures._ref(1), scope=fixtures._request().knowledge_scope,
            current_access=_request, dataset_role="version_evaluation",
                                   source_preparations=prepared, counterpart_dataset_bindings=())
        assert len(first.source_objects) == 1
        assert first.source_dependencies_digest == second.source_dependencies_digest
        assert first.source_objects[0].source_object_ref == prepared[0].source_object_ref
        assert not world.body_contexts
    asyncio.run(scenario())


@pytest.mark.parametrize("change_actor", (False, True))
def test_context_pages_beyond_query_capacity_with_current_actor(change_actor: bool) -> None:
    """三百材料分批核对，每页重取当前账户；总时间不受一次查询三秒限制，不能换人。"""
    async def scenario() -> None:
        world = _ContextWorld(media="text_pdf")
        elapsed = 0
        pages = 0

        class PagedCatalog(_ContextWorld):
            async def page(self, *, space_ref: str, source_version_ref: str,
                           after_ref: str | None = None) -> MaterialPreviewPageV1:
                nonlocal pages
                base = await world.page(space_ref=space_ref, source_version_ref=source_version_ref)
                original = base.materials[0]
                material, binding = original["material"], original["binding"]
                assert isinstance(material, Mapping) and isinstance(binding, Mapping)
                start = pages * PREVIEW_PAGE_SIZE
                assert after_ref == (fixtures._ref(2000 + start - 1) if start else None)
                rows = tuple({**original,
                    "material": {**material, "material_ref": fixtures._ref(2000 + index),
                                 "material_kind": "table" if start else "prose"},
                    "binding": {**binding, "material_ref": fixtures._ref(2000 + index)}}
                    for index in range(start, start + PREVIEW_PAGE_SIZE))
                pages += 1
                return replace(base, observed_at=fixtures._NOW + timedelta(seconds=elapsed), materials=rows,
                    next_after_ref=fixtures._ref(2000 + start + PREVIEW_PAGE_SIZE - 1) if pages < 30 else None)

        async def refresh() -> CurrentUserAccessSnapshotV1:
            nonlocal elapsed
            elapsed += 1
            now = fixtures._NOW + timedelta(seconds=elapsed)
            return replace(fixtures._request().current_user_access_snapshot,
                user_account_ref="changed-account" if change_actor and elapsed > 1 else "user-one",
                created_at=now, expires_at=now + timedelta(seconds=30))

        reader = EvaluationDatasetContextReaderV1(catalog=PagedCatalog(),
            utc_now=lambda: fixtures._NOW + timedelta(seconds=elapsed))
        operation = reader.read(space_ref=fixtures._ref(1), scope=fixtures._request().knowledge_scope,
            current_access=refresh, dataset_role="version_evaluation",
            source_preparations=(world.preparations[0],), counterpart_dataset_bindings=())
        if change_actor:
            with pytest.raises(KnowledgeContractError, match="actor_changed"):
                await operation
            assert pages == 1
        else:
            context = await operation
            assert len(context.source_objects[0].material_refs) == 300
            assert context.source_objects[0].content_shapes == ("prose", "table")
            assert context.source_objects[0].table_material_refs == frozenset(
                fixtures._ref(2000 + index) for index in range(PREVIEW_PAGE_SIZE, 300)
            )
            assert pages == 30 and elapsed > 3
        assert not world.body_contexts
    asyncio.run(scenario())


@pytest.mark.parametrize("state", ("recycled", "revoked"))
def test_context_cannot_prepare_currently_unavailable_source(state: str) -> None:
    """没有候选构建依赖，也必须拒绝已回收或撤权的来源身份。"""
    world = _ContextWorld()
    world.sources[0]["access_state"] = state
    with pytest.raises(MaterialPreviewError, match="source_preview_unavailable"):
        asyncio.run(_reader(world).read(space_ref=fixtures._ref(1), scope=fixtures._request().knowledge_scope,
            current_access=_request, dataset_role="version_evaluation",
            source_preparations=(world.preparations[0],), counterpart_dataset_bindings=()))
