"""真实拟稿、增量合并与中断接续；只替代文件读取和持久端口，不模拟标准数据结构。"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace
from typing import TypedDict, Unpack, cast
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from starlette.responses import Response

from agent_contracts.knowledge.context import (
    KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1,
    KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1,
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from agent_contracts.knowledge.table import table_row_bytes_v1
from business_workbench.accounts import AccountError
from business_workbench.control.evaluation_preparation import (
    EvaluationPreparationRequest,
    EvaluationPreparationUseCases,
)
from business_workbench.operation_contracts import OperationExecution
from knowledge_base.application.evaluation.dataset_context import EvaluationDatasetContextReaderV1
from knowledge_base.application.evaluation_materials import (
    EvaluationMaterialSegment,
    EvaluationMaterialSegments,
    EvaluationSegmentReader,
)
from knowledge_base.application.evaluation_preparation import (
    _plausible_development_prose,
    execute_evaluation_preparation,
    prepare_evaluation_draft,
)
from knowledge_base.application.evaluation_sources import CurrentOperator, read_evaluation_source_fragment
from knowledge_base.application.preview import (
    PreviewMaterialV1,
    authorize_preview_page_v1,
)
from knowledge_base.application.query.relations import query_canonical_policy_v1, query_object_field_v1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.evaluation.dataset import FrozenEvaluationDatasetV1, read_evaluation_manifest_v1
from knowledge_base.evaluation.dataset_assets import (
    EvaluationDatasetDefinitionV1,
    EvaluationObjectReferenceV1,
    PreparedEvaluationDatasetV1,
    load_stored_evaluation_dataset_v1,
)
from knowledge_base.evaluation.dataset_revisions import (
    append_development_positive_sample_v1,
    append_development_refusal_sample_v1,
)
from knowledge_base.evaluation.numeric import EvaluationNumericTupleV1
from knowledge_base.evaluation.policy import EvaluationQueryComplexityV1
from knowledge_base.evaluation.preparation import (
    EvaluationPreparationClaimV1,
    EvaluationPreparationRequestV1,
    EvaluationPreparationResultV1,
)
from knowledge_base.ports.evaluation_preparation import (
    EvaluationPreparationRepositoryPortV1,
    EvaluationPreparationWorkPortV1,
)
from knowledge_base.ports.evaluation_storage import EvaluationDefinitionRepositoryPortV1
from knowledge_base.ports.preview import (
    MaterialPreviewCatalogPortV1,
    MaterialPreviewPageV1,
)
from tests.unit.knowledge_base.evaluation._evaluation_context_test_support import _ContextWorld, _request
from tests.unit.knowledge_base.query import _knowledge_query_service_test_support as fixtures
from tests.workbench_catalog_test_support import route_identity_access_fixtures


class _DraftOptions(TypedDict):
    """保持拟稿依赖的具名类型，测试组合参数不得退化为 object。"""

    definitions: EvaluationDefinitionRepositoryPortV1
    catalog: MaterialPreviewCatalogPortV1
    current: CurrentOperator
    scope: KnowledgeScopeV1
    utc_now: Callable[[], datetime]
    segments: EvaluationSegmentReader


def test_workbench_preparation_accepts_one_document_version_only() -> None:
    """资料详情的开发评测视图不能通过请求数组绕回整空间拟稿。"""
    version = "01940000-0000-7000-8000-000000000003"
    body = {
        "operation_ref": "01940000-0000-7000-8000-000000000001",
        "dataset_ref": "01940000-0000-7000-8000-000000000002",
        "predecessor_digest": None,
        "source_version_refs": [version],
    }
    assert EvaluationPreparationRequest.model_validate(body).source_version_refs == [version]
    with pytest.raises(ValidationError):
        EvaluationPreparationRequest.model_validate(
            {
                **body,
                "source_version_refs": [version, "01940000-0000-7000-8000-000000000004"],
            }
        )


def test_preparation_role_is_explicit_and_development_cannot_replace_a_definition() -> None:
    """两类数据集均冻结明确用途；开发用途必须创建独立集。"""
    request = EvaluationPreparationRequestV1(
        fixtures._ref(500),
        fixtures._ref(1),
        fixtures._ref(501),
        "org-one",
        "user-one",
        None,
        (fixtures._ref(3),),
        data_basis="synthetic",
        created_by_identity_source="workbench",
    )
    assert request.canonical_bytes == canonical_json_bytes_v1(
        {
            "command_type": "evaluation_dataset.prepare.v1",
            "operation_ref": fixtures._ref(500),
            "space_ref": fixtures._ref(1),
            "dataset_ref": fixtures._ref(501),
            "organization_context_ref": "org-one",
            "created_by": "user-one",
            "created_by_identity_source": "workbench",
            "predecessor_digest": None,
            "source_version_refs": [fixtures._ref(3)],
            "maximum_samples_per_source": 3,
            "data_basis": "synthetic",
            "dataset_role": "version_evaluation",
        }
    )
    assert EvaluationPreparationRequestV1.from_canonical_bytes(request.canonical_bytes) == request
    missing_role = canonical_json_bytes_v1(
        {key: value for key, value in json.loads(request.canonical_bytes).items() if key != "dataset_role"}
    )
    with pytest.raises(KnowledgeContractError, match="evaluation_preparation_input_invalid"):
        EvaluationPreparationRequestV1.from_canonical_bytes(missing_role)
    development = replace(request, dataset_role="internal_development")
    assert EvaluationPreparationRequestV1.from_canonical_bytes(development.canonical_bytes) == development
    with pytest.raises(KnowledgeContractError, match="evaluation_preparation_input_invalid"):
        replace(development, predecessor_digest="sha256:" + "a" * 64)


@pytest.mark.parametrize(
    ("content", "complete"),
    [
        ("唯一编号：YL-3188-B", True),
        ("计划装机容量：18 MW。", True),
        ("是否开工：否", True),
        ("站点名称：北辰示范站。", True),
        ("本资料未记载实际并网日期，也不证明项目已投入运营。", True),
        ("标题：绪论", True),
        ("北辰示范站建设说明", False),
        ("唯一编号：", False),
        ("项目说明：建设中，计划装机容量：", False),
        ("项目说明：建设中，", False),
        ("14 MW", False),
        ("。", False),
        ("月。", False),
    ],
)
def test_development_draft_prefers_plausible_prose_candidate(content: str, complete: bool) -> None:
    """初筛排除明显残片；标题等语义仍须操作者逐题核对。"""
    assert _plausible_development_prose(content) is complete


@pytest.mark.parametrize("shapes", [("prose", "prose"), ("table", "table"), ("prose", "table")])
def test_development_draft_keeps_fragment_only_source_for_later_ambiguity_case(shapes: tuple[str, str]) -> None:
    """零正例的 PDF 仍保留原来源，供有权的真实歧义拒答题绑定。"""

    async def scenario() -> None:
        world = _ContextWorld(media="docx")
        versions = tuple(sorted(item.source_version_ref for item in world.preparations))
        bodies = {versions[0]: "XQ-2047-A", versions[1]: "唯一编号：XQ-2047-A。"}
        material_shapes = dict(zip(versions, shapes, strict=True))
        by_material: dict[str, str] = {}
        for index, row in enumerate(world.catalog):
            value = dict(row.to_object())
            if row.record_kind == "material":
                body = bodies[str(value["source_version_ref"])]
                value["material_kind"] = material_shapes[str(value["source_version_ref"])]
                by_material[row.record_ref] = body
                value["content_digest_hex"] = sha256(body.encode()).hexdigest()
                metadata = dict(query_object_field_v1(value, "metadata"))
                parent = dict(query_object_field_v1(metadata, "parent_locator"))
                if value["source_version_ref"] == versions[0] and value["material_kind"] == "table":
                    parent["node_path"] = ["document", "pdf-page", "1", "section_header-000001"]
                parent["byte_range"] = {"start_byte": 0, "end_byte_exclusive": len(body.encode())}
                metadata["parent_locator"] = parent
                value["metadata"] = metadata
            elif row.record_kind == "canonical_document":
                body = bodies[str(value["source_version_ref"])]
                value["size_bytes"] = len(body.encode())
                source_identity = dict(query_object_field_v1(value, "source_identity"))
                if value["source_version_ref"] == versions[0]:
                    source_identity["media_type"] = "text_pdf"
                else:
                    source_identity["object_digest_hex"] = sha256(b"distinct-docx-original").hexdigest()
                value["source_identity"] = source_identity
            world.catalog[index] = fixtures._row(row.record_kind, row.record_ref, value)

        async def segments(
            space_ref: str,
            materials: tuple[PreviewMaterialV1, ...],
            *,
            after: dict[str, int] | None = None,
        ) -> tuple[EvaluationMaterialSegments, ...]:
            return tuple(
                EvaluationMaterialSegments(
                    (
                        EvaluationMaterialSegment(
                            0,
                            len(by_material[material.material_ref].encode()),
                            by_material[material.material_ref],
                        ),
                    ),
                    None,
                    0,
                )
                for material in materials
            )

        actor = await _request()
        request = EvaluationPreparationRequestV1(
            fixtures._ref(510),
            fixtures._ref(1),
            fixtures._ref(511),
            actor.organization_context_ref,
            actor.user_account_ref,
            None,
            versions,
            data_basis="synthetic",
            dataset_role="internal_development",
            created_by_identity_source="workbench",
        )
        prepared, result = await prepare_evaluation_draft(
            EvaluationPreparationClaimV1(request, fixtures._NOW),
            definitions=AsyncMock(),
            catalog=world,
            current=_request,
            scope=fixtures._request().knowledge_scope,
            utc_now=lambda: fixtures._NOW,
            segments=segments,
            maximum_material_count=50,
        )
        assert result.new_sample_count == 1
        assert {item.source_version_ref for item in prepared.definition.source_preparations} == set(versions)
        context = await EvaluationDatasetContextReaderV1(catalog=world, utc_now=lambda: fixtures._NOW).read(
            space_ref=request.space_ref,
            scope=fixtures._request().knowledge_scope,
            current_access=_request,
            dataset_role="internal_development",
            source_preparations=prepared.definition.source_preparations,
            counterpart_dataset_bindings=(),
        )
        inherited = {item.object_ref: prepared.objects[item.content_digest] for item in prepared.definition.objects}
        with_refusal = append_development_refusal_sample_v1(
            prepared.definition,
            context=context,
            inherited_objects=inherited,
            sample_ref=fixtures._ref(512),
            query_text="XQ-2047-A 出现在两份资料，应先选择哪份？",
            case_kind="source_ambiguity",
            source_version_refs=versions,
            retrieval_evidence_atom_refs=(),
        )
        samples = read_evaluation_manifest_v1(with_refusal.definition.manifest_canonical_bytes)["samples"]
        assert isinstance(samples, list) and len(samples) == 2
        reference = next(item for item in with_refusal.definition.objects if item.object_ref == fixtures._ref(512))
        refusal = json.loads(with_refusal.objects[reference.content_digest])
        expected_shape = shapes[0] if shapes[0] == shapes[1] else "mixed_structure"
        assert "content_shape:" + expected_shape in refusal["cohort_codes"]

    asyncio.run(scenario())


def test_positive_fragment_scans_authorized_second_page_without_reading_other_bodies() -> None:
    """材料在后页时仍经两次授权；前页未选择的材料不进入正文帮助程序。"""

    async def scenario() -> None:
        world = _ContextWorld(media="docx")
        version = world.preparations[0].source_version_ref
        initial = await world.page(space_ref=fixtures._ref(1), source_version_ref=version)
        original = deepcopy(dict(initial.materials[0]))
        material = original["material"]
        assert isinstance(material, dict)
        first_ref = str(material["material_ref"])
        second_ref = fixtures._ref(875)
        later = deepcopy(original)
        later_material = later["material"]
        later_binding = later["binding"]
        assert isinstance(later_material, dict) and isinstance(later_binding, dict)
        later_material["material_ref"] = second_ref
        later_binding["material_ref"] = second_ref
        pages = (
            replace(initial, materials=(original,), next_after_ref=first_ref),
            replace(initial, materials=(later,), next_after_ref=None),
        )
        calls: list[str | None] = []

        class Catalog(_ContextWorld):
            async def page(
                self, *, space_ref: str, source_version_ref: str, after_ref: str | None = None
            ) -> MaterialPreviewPageV1:
                assert (space_ref, source_version_ref) == (fixtures._ref(1), version)
                calls.append(after_ref)
                assert after_ref in {None, first_ref}
                return pages[0 if after_ref is None else 1]

        body_reads: list[tuple[str, ...]] = []

        async def segments(
            space_ref: str, materials: tuple[PreviewMaterialV1, ...], *, after: dict[str, int] | None = None
        ) -> tuple[EvaluationMaterialSegments, ...]:
            body_reads.append(tuple(item.material_ref for item in materials))
            body = fixtures._BODY
            return tuple(
                EvaluationMaterialSegments((EvaluationMaterialSegment(0, len(body.encode()), body),), None, 0)
                for _ in materials
            )

        fragment, expires_at = await read_evaluation_source_fragment(
            space_ref=fixtures._ref(1),
            source_version_ref=version,
            material_ref=second_ref,
            exact_text=fixtures._BODY,
            catalog=Catalog(),
            scope=fixtures._request().knowledge_scope,
            current=_request,
            utc_now=lambda: fixtures._NOW,
            segments=segments,
        )
        assert fragment.observation.material_ref == second_ref
        assert expires_at > fixtures._NOW
        assert calls == [None, None, first_ref, first_ref]
        assert body_reads == [(), (second_ref,)]

    asyncio.run(scenario())


def test_positive_fragment_never_reads_denied_material_body() -> None:
    """未授权材料即使引用和文字都已知，也不能使正文读取帮助程序获得该材料。"""

    async def scenario() -> None:
        world = _ContextWorld(denied=(0,), media="docx")
        version = world.preparations[0].source_version_ref
        page = await world.page(space_ref=fixtures._ref(1), source_version_ref=version)
        material = page.materials[0]["material"]
        assert isinstance(material, Mapping)
        calls: list[tuple[str, ...]] = []

        async def segments(
            space_ref: str, materials: tuple[PreviewMaterialV1, ...], *, after: dict[str, int] | None = None
        ) -> tuple[EvaluationMaterialSegments, ...]:
            calls.append(tuple(item.material_ref for item in materials))
            assert not materials
            return ()

        with pytest.raises(KnowledgeContractError, match="evaluation_development_case_evidence_invalid"):
            await read_evaluation_source_fragment(
                space_ref=fixtures._ref(1),
                source_version_ref=version,
                material_ref=str(material["material_ref"]),
                exact_text=fixtures._BODY,
                catalog=world,
                scope=fixtures._request().knowledge_scope,
                current=_request,
                utc_now=lambda: fixtures._NOW,
                segments=segments,
            )
        assert calls == [()]

    asyncio.run(scenario())


def test_positive_development_sample_reuses_authorized_atom_and_requires_claim_binding() -> None:
    """同一来源已有原子可编成新正例，遗漏事实支持或越界数值在完整加载器前拒绝。"""

    async def scenario() -> None:
        world = _ContextWorld(media="docx")
        actor = await _request()
        version = world.preparations[0].source_version_ref

        async def segments(
            space_ref: str, materials: tuple[PreviewMaterialV1, ...], *, after: dict[str, int] | None = None
        ) -> tuple[EvaluationMaterialSegments, ...]:
            body = fixtures._BODY
            return tuple(
                EvaluationMaterialSegments((EvaluationMaterialSegment(0, len(body.encode()), body),), None, 0)
                for _ in materials
            )

        request = EvaluationPreparationRequestV1(
            fixtures._ref(740),
            fixtures._ref(1),
            fixtures._ref(741),
            actor.organization_context_ref,
            actor.user_account_ref,
            None,
            (version,),
            data_basis="synthetic",
            dataset_role="internal_development",
            created_by_identity_source="workbench",
        )
        prepared, _ = await prepare_evaluation_draft(
            EvaluationPreparationClaimV1(request, fixtures._NOW),
            definitions=AsyncMock(),
            catalog=world,
            current=_request,
            scope=fixtures._request().knowledge_scope,
            utc_now=lambda: fixtures._NOW,
            segments=segments,
        )
        context = await EvaluationDatasetContextReaderV1(catalog=world, utc_now=lambda: fixtures._NOW).read(
            space_ref=request.space_ref,
            scope=fixtures._request().knowledge_scope,
            current_access=_request,
            dataset_role="internal_development",
            source_preparations=prepared.definition.source_preparations,
            counterpart_dataset_bindings=(),
        )
        inherited = {item.object_ref: prepared.objects[item.content_digest] for item in prepared.definition.objects}
        atom_ref = next(item.object_ref for item in prepared.definition.objects if item.kind.value == "evidence_atom")
        claim = {
            "claim_ref": fixtures._ref(742),
            "normalized_claim": "原资料的合成事实",
            "required_evidence_atom_refs": [atom_ref],
            "numeric_tuple_ordinals": [],
        }

        def append(
            claims: tuple[Mapping[str, object], ...], numeric: tuple[EvaluationNumericTupleV1, ...] = ()
        ) -> PreparedEvaluationDatasetV1:
            return append_development_positive_sample_v1(
                prepared.definition,
                context=context,
                inherited_objects=inherited,
                sample_ref=fixtures._ref(743),
                query_text="原资料记录了什么事实？",
                source_version_ref=version,
                existing_evidence_atom_refs=(atom_ref,),
                new_evidence={},
                evidence_shapes={atom_ref: "prose"},
                claims=claims,
                numeric_tuples=numeric,
                query_route=KnowledgeQueryRoute.HYBRID,
                query_complexity=(EvaluationQueryComplexityV1.SINGLE_FACT,),
            )

        appended = append((claim,))
        sample = next(json.loads(raw) for raw in appended.objects.values() if b'"sample_ref"' in raw)
        assert sample["gold_generation_fixture"] == {"evidence_atom_refs": [atom_ref]}
        assert sample["claims"][0]["required_evidence_atom_refs"] == [atom_ref]
        samples = read_evaluation_manifest_v1(appended.definition.manifest_canonical_bytes)["samples"]
        assert isinstance(samples, list) and len(samples) == 2
        with pytest.raises(KnowledgeContractError, match="evaluation_development_case_invalid"):
            append(({**claim, "required_evidence_atom_refs": []},))
        numeric = EvaluationNumericTupleV1(
            {
                "entity_ref": "工单",
                "metric_ref": "编号",
                "value_decimal": "123456",
                "unit_ref": None,
                "scale": "1",
                "currency": None,
                "period_or_as_of": None,
                "qualifier": None,
                "tolerance_policy": "exact",
                "evidence_atom_refs": [atom_ref],
            }
        )
        numbered = append(
            ({**claim, "normalized_claim": "工单编号为 123456", "numeric_tuple_ordinals": [1]},), (numeric,)
        )
        numbered_sample = next(json.loads(raw) for raw in numbered.objects.values() if b'"sample_ref"' in raw)
        assert numbered_sample["numeric_tuples"] == [numeric.to_object()]
        assert numbered_sample["claims"][0]["numeric_tuple_ordinals"] == [1]

    asyncio.run(scenario())


def test_development_draft_continues_after_fragment_batch_without_changing_version_preparation() -> None:
    """开发集跳过首批残片继续读取，版本评测仍只读取原先的前三个材料。"""

    async def scenario() -> None:
        world = _ContextWorld(media="docx")
        version = world.preparations[0].source_version_ref
        original = next(
            row
            for row in world.catalog
            if row.record_kind == "material" and row.to_object()["source_version_ref"] == version
        )
        binding = next(
            row
            for row in world.catalog
            if row.record_kind == "material_acl_binding" and row.record_ref == original.record_ref
        )
        refs = tuple(fixtures._ref(6200 + index) for index in range(9))
        ranked = sorted(refs, key=lambda ref: sha256(ref.encode("ascii")).digest())
        fact = "计划装机容量：18 MW。"
        bodies = {ref: "计划装机容量：" if index % 2 else "。" for index, ref in enumerate(ranked[:8])}
        bodies[ranked[8]] = fact
        world.catalog = [row for row in world.catalog if row not in {original, binding}]
        for ordinal, ref in enumerate(refs, 1):
            body = bodies[ref]
            material = dict(original.to_object())
            material["material_ref"] = ref
            material["content_digest_hex"] = sha256(body.encode()).hexdigest()
            metadata = dict(query_object_field_v1(material, "metadata"))
            parent = dict(query_object_field_v1(metadata, "parent_locator"))
            parent["node_path"] = ["document", f"text-{ordinal:06d}"]
            parent["byte_range"] = {"start_byte": 0, "end_byte_exclusive": len(body.encode())}
            metadata["parent_locator"] = parent
            material["metadata"] = metadata
            access = dict(binding.to_object())
            access["material_ref"] = ref
            world.catalog.extend(
                (fixtures._row("material", ref, material), fixtures._row("material_acl_binding", ref, access))
            )
        for index, row in enumerate(world.catalog):
            if row.record_kind == "canonical_document" and row.to_object()["source_version_ref"] == version:
                document = dict(row.to_object())
                document["size_bytes"] = max(len(body.encode()) for body in bodies.values())
                world.catalog[index] = fixtures._row(row.record_kind, row.record_ref, document)
        read_batches: list[frozenset[str]] = []

        async def segments(
            space_ref: str,
            materials: tuple[PreviewMaterialV1, ...],
            *,
            after: dict[str, int] | None = None,
        ) -> tuple[EvaluationMaterialSegments, ...]:
            read_batches.append(frozenset(item.material_ref for item in materials))
            return tuple(
                EvaluationMaterialSegments(
                    (
                        EvaluationMaterialSegment(
                            0,
                            len(bodies[item.material_ref].encode()),
                            bodies[item.material_ref],
                        ),
                    ),
                    None,
                    0,
                )
                for item in materials
            )

        actor = await _request()
        request = EvaluationPreparationRequestV1(
            fixtures._ref(6300),
            fixtures._ref(1),
            fixtures._ref(6301),
            actor.organization_context_ref,
            actor.user_account_ref,
            None,
            (version,),
            data_basis="synthetic",
            dataset_role="internal_development",
            created_by_identity_source="workbench",
        )
        prepared, result = await prepare_evaluation_draft(
            EvaluationPreparationClaimV1(request, fixtures._NOW),
            definitions=AsyncMock(),
            catalog=world,
            current=_request,
            scope=fixtures._request().knowledge_scope,
            utc_now=lambda: fixtures._NOW,
            segments=segments,
            maximum_material_count=10,
        )
        assert result.new_sample_count == 1
        assert read_batches == [frozenset(ranked[:8]), frozenset(ranked[8:])]
        atoms = [json.loads(raw) for raw in prepared.objects.values() if b'"evidence_atom_ref"' in raw]
        assert len(atoms) == 1 and atoms[0]["content_identity_digest"] == "sha256:" + sha256(fact.encode()).hexdigest()

        read_batches.clear()
        await prepare_evaluation_draft(
            EvaluationPreparationClaimV1(
                replace(
                    request,
                    operation_ref=fixtures._ref(6302),
                    dataset_ref=fixtures._ref(6303),
                    dataset_role="version_evaluation",
                ),
                fixtures._NOW,
            ),
            definitions=AsyncMock(),
            catalog=world,
            current=_request,
            scope=fixtures._request().knowledge_scope,
            utc_now=lambda: fixtures._NOW,
            segments=segments,
        )
        assert read_batches == [frozenset(ranked[:3])]

    asyncio.run(scenario())


@pytest.mark.parametrize("material_kind", ("prose", "table"))
def test_development_draft_rechecks_source_and_freezes_its_own_role(material_kind: str) -> None:
    """开发集核对原件和角色；DOCX 文本表格保持可供人工核对。"""

    async def scenario() -> None:
        world = _ContextWorld(media="docx")
        actor = await _request()
        body = fixtures._BODY
        for index, row in enumerate(world.catalog):
            if row.record_kind == "material":
                world.catalog[index] = fixtures._row(
                    "material", row.record_ref, {**row.to_object(), "material_kind": material_kind}
                )

        async def segments(
            space_ref: str,
            materials: tuple[PreviewMaterialV1, ...],
            *,
            after: dict[str, int] | None = None,
        ) -> tuple[EvaluationMaterialSegments, ...]:
            return tuple(
                EvaluationMaterialSegments((EvaluationMaterialSegment(0, len(body.encode()), body),), None, 0)
                for _ in materials
            )

        request = EvaluationPreparationRequestV1(
            fixtures._ref(502),
            fixtures._ref(1),
            fixtures._ref(503),
            actor.organization_context_ref,
            actor.user_account_ref,
            None,
            (world.preparations[0].source_version_ref,),
            data_basis="synthetic",
            dataset_role="internal_development",
            created_by_identity_source="workbench",
        )
        prepared, result = await prepare_evaluation_draft(
            EvaluationPreparationClaimV1(request, fixtures._NOW),
            definitions=AsyncMock(),
            catalog=world,
            current=_request,
            scope=fixtures._request().knowledge_scope,
            utc_now=lambda: fixtures._NOW,
            segments=segments,
            maximum_material_count=1,
        )
        manifest = read_evaluation_manifest_v1(prepared.definition.manifest_canonical_bytes)
        assert result.new_sample_count == 1
        sample = next(json.loads(raw) for raw in prepared.objects.values() if b'"sample_ref"' in raw)
        assert f"content_shape:{material_kind}" in sample["cohort_codes"]
        assert manifest["dataset_role"] == "internal_development"
        assert all(
            item.frozen_dataset_role == "internal_development" for item in prepared.definition.source_preparations
        )
        assert world.calls.count("metadata") >= 3  # 分别读取准备、片段和当前来源上下文。

    asyncio.run(scenario())


def test_table_drafts_preserve_reference_cells_coordinates_and_original_evidence() -> None:
    """两个项目分别保留原行摘要和参考格坐标，不把解析器表头直接当作业务字段。"""

    async def scenario() -> None:
        world = _ContextWorld(media="xlsx")
        headers = [
            ["A1", "项目", None, "General", False, 1, 1],
            ["B1", "预算（测试单位）", None, "General", False, 1, 1],
        ]
        rows = []
        for ordinal, cells in enumerate(
            (
                headers,
                [["A2", "Aurora", None, "General", False, 1, 1], ["B2", "240", "240", "General", False, 1, 1]],
                [["A3", "Boreal", None, "General", False, 1, 1], ["B3", "180", "180", "General", False, 1, 1]],
            ),
            1,
        ):
            rows.append(
                table_row_bytes_v1(
                    {
                        "schema": "kb.xlsx-row/1",
                        "sheet": "项目资料",
                        "sheet_ordinal": 1,
                        "row_start": ordinal,
                        "row_end": ordinal,
                        "column_start": 1,
                        "column_end": 2,
                        "headers": [] if ordinal == 1 else headers,
                        "cells": cells,
                        "source_digest": world.preparations[0].source_object_digest,
                    }
                )
                + b"\n"
            )
        body = b"".join(rows)
        for index, row in enumerate(world.catalog):
            value = dict(row.to_object())
            if row.record_kind == "material":
                value.update(material_kind="table", content_digest_hex=sha256(body).hexdigest())
                metadata = dict(query_object_field_v1(value, "metadata"))
                parent_locator = dict(query_object_field_v1(metadata, "parent_locator"))
                parent_locator.update(
                    node_path=["document", "table-000001"],
                    byte_range={"start_byte": 0, "end_byte_exclusive": len(body)},
                )
                metadata["parent_locator"] = parent_locator
                value["metadata"] = metadata
            elif row.record_kind == "canonical_document":
                value["size_bytes"] = len(body)
            world.catalog[index] = fixtures._row(row.record_kind, row.record_ref, value)

        async def segments(
            space_ref: str,
            materials: tuple[PreviewMaterialV1, ...],
            *,
            after: dict[str, int] | None = None,
        ) -> tuple[EvaluationMaterialSegments, ...]:
            offset = 0
            pieces: list[EvaluationMaterialSegment] = []
            for row in rows:
                pieces.append(EvaluationMaterialSegment(offset, offset + len(row), row.decode()))
                offset += len(row)
            return tuple(EvaluationMaterialSegments(tuple(pieces), None, 0) for _ in materials)

        actor = await _request()
        request = EvaluationPreparationRequestV1(
            fixtures._ref(21100),
            fixtures._ref(1),
            fixtures._ref(21101),
            actor.organization_context_ref,
            actor.user_account_ref,
            None,
            (world.preparations[0].source_version_ref,),
            data_basis="synthetic",
            created_by_identity_source="workbench",
        )
        prepared, result = await prepare_evaluation_draft(
            EvaluationPreparationClaimV1(request, fixtures._NOW),
            definitions=AsyncMock(),
            catalog=world,
            current=_request,
            scope=fixtures._request().knowledge_scope,
            utc_now=lambda: fixtures._NOW,
            segments=segments,
        )
        values = [json.loads(value) for value in prepared.objects.values()]
        standards = [item for item in values if "sample_ref" in item]
        assert result.new_sample_count == 2
        texts = [item["claims"][0]["normalized_claim"] for item in standards]
        assert set(texts) == {
            f"项目资料，第 {row}—{row} 行\n"
            "参考单元格（按原坐标）：\nA1 · 项目\nB1 · 预算（测试单位）\n本行单元格：\n"
            f"A{row} · {project}\nB{row} · {value}"
            for row, project, value in ((2, "Aurora", "240"), (3, "Boreal", "180"))
        }
        assert all('"cells"' not in text for text in texts)
        numeric_values = [number["value_decimal"] for item in standards for number in item["numeric_tuples"]]
        assert sorted(numeric_values) == ["180", "240"]
        assert all("240" not in item["query_text"] and "180" not in item["query_text"] for item in standards)
        assert all(item["claims"][0]["numeric_tuple_ordinals"] == [1] for item in standards)
        identities = {item["content_identity_digest"] for item in values if "evidence_atom_ref" in item}
        assert identities == {"sha256:" + sha256(row).hexdigest() for row in rows[1:]}

    asyncio.run(scenario())


def test_development_table_draft_skips_labels_and_keeps_native_numeric_rows() -> None:
    """开发初稿只取原生数值行；说明、编号和列名不抢占有限配额。"""

    async def scenario() -> None:
        world = _ContextWorld(media="xlsx")

        def cell(address: str, text: str, native: str | None = None) -> list[object]:
            return [address, text, native, "General", False, 1, 1]

        cells_by_row = (
            [cell("A1", "样本电量")],
            [cell("A2", "合成资料说明")],
            [cell("A3", "资料编号"), cell("B3", "XQ-2047-A")],
            [cell("A4", "月份"), cell("B4", "样本电量"), cell("C4", "单位")],
            *(
                [cell(f"A{row}", f"2027-0{row - 4}"), cell(f"B{row}", value, value), cell(f"C{row}", "MWh")]
                for row, value in ((5, "120"), (6, "135"), (7, "145"))
            ),
            [cell("A8", "一季度合计"), cell("B8", "400", "400"), cell("C8", "MWh")],
            [cell("A9", "合成资料说明")],
        )
        headers = cells_by_row[0]
        rows = tuple(
            table_row_bytes_v1(
                {
                    "schema": "kb.xlsx-row/1",
                    "sheet": "样本电量",
                    "sheet_ordinal": 1,
                    "row_start": ordinal,
                    "row_end": ordinal,
                    "column_start": 1,
                    "column_end": max(len(cells), len(headers)),
                    "headers": [] if ordinal == 1 else headers,
                    "cells": cells,
                    "source_digest": world.preparations[0].source_object_digest,
                }
            )
            + b"\n"
            for ordinal, cells in enumerate(cells_by_row, 1)
        )
        body = b"".join(rows)
        for index, record in enumerate(world.catalog):
            value = dict(record.to_object())
            if record.record_kind == "material":
                value.update(material_kind="table", content_digest_hex=sha256(body).hexdigest())
                metadata = dict(query_object_field_v1(value, "metadata"))
                parent = dict(query_object_field_v1(metadata, "parent_locator"))
                parent.update(
                    node_path=["document", "table-000001"],
                    byte_range={"start_byte": 0, "end_byte_exclusive": len(body)},
                )
                metadata["parent_locator"] = parent
                value["metadata"] = metadata
            elif record.record_kind == "canonical_document":
                value["size_bytes"] = len(body)
            world.catalog[index] = fixtures._row(record.record_kind, record.record_ref, value)

        reads = 0

        async def segments(
            space_ref: str,
            materials: tuple[PreviewMaterialV1, ...],
            *,
            after: dict[str, int] | None = None,
        ) -> tuple[EvaluationMaterialSegments, ...]:
            nonlocal reads
            reads += 1
            pieces = []
            offset = 0
            for row in rows:
                pieces.append(EvaluationMaterialSegment(offset, offset + len(row), row.decode()))
                offset += len(row)
            return tuple(EvaluationMaterialSegments(tuple(pieces), None, 0) for _ in materials)

        actor = await _request()
        request = EvaluationPreparationRequestV1(
            fixtures._ref(21200),
            fixtures._ref(1),
            fixtures._ref(21201),
            actor.organization_context_ref,
            actor.user_account_ref,
            None,
            (world.preparations[0].source_version_ref,),
            data_basis="synthetic",
            dataset_role="internal_development",
            created_by_identity_source="workbench",
        )
        prepared, result = await prepare_evaluation_draft(
            EvaluationPreparationClaimV1(request, fixtures._NOW),
            definitions=AsyncMock(),
            catalog=world,
            current=_request,
            scope=fixtures._request().knowledge_scope,
            utc_now=lambda: fixtures._NOW,
            segments=segments,
            maximum_material_count=1,
        )
        objects = [json.loads(raw) for raw in prepared.objects.values()]
        samples = [item for item in objects if "sample_ref" in item]
        atoms = [item for item in objects if "evidence_atom_ref" in item]
        assert result.new_sample_count == len(samples) == len(atoms) == 3
        assert sorted(number["value_decimal"] for item in samples for number in item["numeric_tuples"]) == [
            "120",
            "135",
            "145",
        ]
        assert {item["content_identity_digest"] for item in atoms} == {
            "sha256:" + sha256(row).hexdigest() for row in rows[4:7]
        }
        assert reads == 1

    asyncio.run(scenario())


def test_drafts_retain_unrelated_standards_and_remove_only_changed_dependencies() -> None:
    """先拟一份，再新增另一份，最后移除首份；每次完整加载实际评测集核对引用与分类。"""

    async def scenario() -> None:
        world = _ContextWorld(media="docx")
        # 两份独立原文件；相同测试文字不能把整个原文件摘要误当成同一文件。
        for index, row in enumerate(world.catalog):
            if (
                row.record_kind == "canonical_document"
                and row.to_object()["source_version_ref"] == world.preparations[1].source_version_ref
            ):
                value = dict(row.to_object())
                source_identity = dict(query_object_field_v1(value, "source_identity"))
                source_identity["object_digest_hex"] = sha256(b"second-original-file").hexdigest()
                value["source_identity"] = source_identity
                world.catalog[index] = fixtures._row(row.record_kind, row.record_ref, value)
        actor = await _request()
        scope = fixtures._request().knowledge_scope
        versions = tuple(sorted(item.source_version_ref for item in world.preparations))
        repository = AsyncMock(spec=EvaluationDefinitionRepositoryPortV1)
        definition_repository: EvaluationDefinitionRepositoryPortV1 = repository
        body = fixtures._BODY
        calls: list[str] = []

        async def segments(
            space_ref: str,
            materials: tuple[PreviewMaterialV1, ...],
            *,
            after: dict[str, int] | None = None,
        ) -> tuple[EvaluationMaterialSegments, ...]:
            calls.extend(item.material_ref for item in materials)
            return tuple(
                EvaluationMaterialSegments((EvaluationMaterialSegment(0, len(body.encode()), body),), None, 0)
                for _ in materials
            )

        request = EvaluationPreparationRequestV1(
            fixtures._ref(21000),
            fixtures._ref(1),
            fixtures._ref(21001),
            actor.organization_context_ref,
            actor.user_account_ref,
            None,
            versions[:1],
            data_basis="synthetic",
            created_by_identity_source="workbench",
        )
        assert EvaluationPreparationRequestV1.from_canonical_bytes(request.canonical_bytes) == request
        claim = EvaluationPreparationClaimV1(request, fixtures._NOW)
        options: _DraftOptions = {
            "definitions": definition_repository,
            "catalog": world,
            "current": _request,
            "scope": scope,
            "utc_now": lambda: fixtures._NOW,
            "segments": segments,
        }
        first, result = await prepare_evaluation_draft(claim, **options)
        repeated, _ = await prepare_evaluation_draft(claim, **options)
        assert first.definition == repeated.definition and first.objects == repeated.objects
        assert result.new_sample_count == 1 and result.retained_sample_count == 0
        contents = dict(first.objects)
        original_refs = first.definition.objects
        repository.read_definition.return_value = first.definition
        changed = replace(
            request,
            operation_ref=fixtures._ref(21002),
            predecessor_digest=first.definition.identity_digest,
            source_version_refs=versions,
        )
        before = len(calls)
        world.space["access_revision"] = 99
        second, result = await prepare_evaluation_draft(replace(claim, request=changed), **options)
        assert len(calls) - before == 1 and result.new_sample_count == result.retained_sample_count == 1
        assert all(item in second.definition.objects for item in original_refs)
        assert not set(first.objects) & set(second.objects)
        contents.update(second.objects)

        async def validate(definition: EvaluationDatasetDefinitionV1) -> FrozenEvaluationDatasetV1:
            context = await EvaluationDatasetContextReaderV1(catalog=world, utc_now=lambda: fixtures._NOW).read(
                space_ref=request.space_ref,
                scope=scope,
                current_access=_request,
                dataset_role="version_evaluation",
                source_preparations=definition.source_preparations,
                counterpart_dataset_bindings=(),
            )

            async def read(reference: EvaluationObjectReferenceV1) -> bytes:
                return contents[reference.content_digest]

            return await load_stored_evaluation_dataset_v1(definition, read_object=read, expected_context=context)

        dataset = await validate(second.definition)
        assert len(dataset.samples) == 2
        repository.read_definition.return_value = second.definition
        final_request = replace(
            changed,
            operation_ref=fixtures._ref(21003),
            predecessor_digest=second.definition.identity_digest,
            source_version_refs=versions[1:],
        )
        third, result = await prepare_evaluation_draft(replace(claim, request=final_request), **options)
        assert result.new_sample_count == 0 and result.retained_sample_count == 1 and not third.objects
        assert len(calls) - before == 1
        assert all(not set(item.source_version_refs) & set(versions[:1]) for item in third.definition.objects)
        assert len((await validate(third.definition)).samples) == 1
        repository.read_content.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("scenario_name", [
    "resume_partial", "resume_complete", "current_unavailable",
    "actor_changed", "scope_denied", "scope_unavailable", "digest_changed",
    "public_denied", "public_scope_changed", "public_draft_changed", "public_bind_changed", "public_stage_changed",
])
def test_preparation_claim_owns_input_failures_and_recovery(
    scenario_name: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """领取原操作后沿当前管理范围读取、保存和接续；拒绝记失败，暂时故障保持未知。"""
    from knowledge_base.application.preview import MaterialPreviewError
    from knowledge_base.ports.errors import (
        KnowledgeCommandError,
        KnowledgeCommandFailureV1,
        KnowledgeReadError,
        KnowledgeReadFailureV1,
    )

    async def scenario() -> None:
        definitions = AsyncMock(spec=EvaluationDefinitionRepositoryPortV1)
        definition_repository: EvaluationDefinitionRepositoryPortV1 = definitions
        organization_admin = replace(await _request(), effective_scope_refs=(KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1,))
        public = scenario_name.startswith("public_") or scenario_name == "resume_complete"
        actor = (
            replace(organization_admin, effective_scope_refs=(
                KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1, KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1,
            )) if public and scenario_name != "public_denied" else organization_admin
        )
        current_actor = actor
        stored = (
            EvaluationPreparationResultV1("sha256:" + "a" * 64, 1, 0, 0, 0)
            if scenario_name == "public_scope_changed" else None
        )
        content_calls, scope_calls = 0, 0
        failure: Exception | None = {
            "current_unavailable": OSError("identity storage unavailable"),
            "scope_denied": MaterialPreviewError("space_unavailable"),
            "scope_unavailable": KnowledgeReadError(KnowledgeReadFailureV1.UNAVAILABLE),
        }.get(scenario_name)
        current_failure = failure if scenario_name.startswith("current_") else None

        class Catalog(_ContextWorld):
            """共享资料目录只在指定空间读取边界改变账户权限或报告故障。"""

            async def scope(self, *, space_ref: str, organization_context_ref: str,
                            effective_scope_refs: tuple[str, ...]) -> KnowledgeScopeV1:
                nonlocal scope_calls, current_actor
                assert preparations.active
                scope_calls += 1
                if scenario_name.startswith("scope_") and failure is not None:
                    raise failure
                if public:
                    assert space_ref == fixtures._ref(1) and organization_context_ref == actor.organization_context_ref
                    if scenario_name == "public_scope_changed":
                        current_actor = organization_admin
                    return KnowledgeScopeV1(
                        KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"
                    )
                return await super().scope(space_ref=space_ref, organization_context_ref=organization_context_ref,
                                           effective_scope_refs=effective_scope_refs)

        world = Catalog()
        if public:
            world.space.update(audience_kind="platform_public", organization_context_ref=None)

            def public_policy(raw: Mapping[str, object]) -> dict[str, object]:
                value = dict(raw, policy_kind="space_authenticated", allow_user_account_refs=[])
                canonical = query_canonical_policy_v1(value, space_ref=fixtures._ref(1))
                del canonical["canonical_digest"]
                value["canonical_digest_hex"] = sha256(canonical_json_bytes_v1(canonical)).hexdigest()
                return value

            world.directory_policy = public_policy(world.directory_policy)
            world.catalog = [
                fixtures._row(row.record_kind, row.record_ref, public_policy(row.to_object()))
                if row.record_kind == "acl_policy" else row for row in world.catalog
            ]
            if scenario_name == "public_denied":
                source = world.preparations[0].source_version_ref
                page = await world.page(space_ref=fixtures._ref(1), source_version_ref=source)
                assert authorize_preview_page_v1(
                    page,
                    space_ref=fixtures._ref(1),
                    source_version_ref=source,
                    snapshot=organization_admin,
                    scope=KnowledgeScopeV1(
                        KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"
                    ),
                )
        request = EvaluationPreparationRequestV1(
            fixtures._ref(22000),
            fixtures._ref(1),
            fixtures._ref(22001),
            actor.organization_context_ref,
            actor.user_account_ref,
            None,
            (world.preparations[0].source_version_ref,),
            data_basis="synthetic",
            created_by_identity_source="workbench",
        )
        original = EvaluationPreparationClaimV1(request, fixtures._NOW)

        class Preparations:
            """只实现本测试使用的端口语义，其他仓储动作若被调用立即失败。"""

            active = False
            value: EvaluationPreparationClaimV1
            finished = AsyncMock()

            async def accept(
                self, request: EvaluationPreparationRequestV1, *, caller_uid: int,
                authority: ManagementAccessContextV1 | None = None,
            ) -> None:
                raise AssertionError((request, caller_uid))

            @asynccontextmanager
            async def claim(self, _ref: str) -> AsyncIterator[EvaluationPreparationWorkPortV1]:
                assert _ref == request.operation_ref
                self.value = replace(original, prepared_result=stored)
                self.active = True
                try:
                    yield self
                finally:
                    self.active = False

            async def read(
                self,
                operation_ref: str,
                *,
                organization_context_ref: str,
                effective_scope_refs: tuple[str, ...] = (),
            ) -> tuple[EvaluationPreparationRequestV1, EvaluationPreparationResultV1 | None]:
                raise AssertionError((operation_ref, organization_context_ref))

            async def bind_definition(
                self,
                _definition: EvaluationDatasetDefinitionV1,
                result: EvaluationPreparationResultV1,
            ) -> None:
                nonlocal stored, current_actor
                assert self.active
                assert stored is None or stored == result
                stored = result
                if scenario_name == "public_bind_changed":
                    current_actor = organization_admin

            async def finish(
                self,
                *,
                failure_code: str | None = None,
                unknown: bool = False,
            ) -> None:
                assert self.active
                if failure_code is not None:
                    await self.finished(failure_code=failure_code)
                elif unknown:
                    await self.finished(unknown=True)
                else:
                    await self.finished()

        async def current() -> CurrentUserAccessSnapshotV1:
            assert preparations.active
            if current_failure is not None:
                raise current_failure
            return (
                replace(current_actor, user_account_ref="another-actor")
                if scenario_name == "actor_changed" else current_actor
            )

        async def segments(
            space_ref: str,
            materials: tuple[PreviewMaterialV1, ...],
            *,
            after: dict[str, int] | None = None,
        ) -> tuple[EvaluationMaterialSegments, ...]:
            nonlocal content_calls
            content_calls += 1
            return tuple(
                EvaluationMaterialSegments(
                    (EvaluationMaterialSegment(0, len(fixtures._BODY.encode()), fixtures._BODY),), None, 0
                )
                for _ in materials
            )

        preparations = Preparations()
        preparation_repository: EvaluationPreparationRepositoryPortV1 = preparations

        if scenario_name == "public_draft_changed":
            from knowledge_base.application import evaluation_preparation as preparation_module

            async def draft_then_revoke(
                claim: EvaluationPreparationClaimV1, **options: Unpack[_DraftOptions],
            ) -> tuple[PreparedEvaluationDatasetV1, EvaluationPreparationResultV1]:
                nonlocal current_actor
                result = await prepare_evaluation_draft(claim, **options)
                current_actor = organization_admin
                return result

            monkeypatch.setattr(preparation_module, "prepare_evaluation_draft", draft_then_revoke)

        if scenario_name == "public_stage_changed":
            async def stage_then_revoke(prepared: PreparedEvaluationDatasetV1, **_options: object) -> str:
                nonlocal current_actor
                current_actor = organization_admin
                return prepared.definition.identity_digest

            definitions.stage.side_effect = stage_then_revoke

        async def execute() -> None:
            await execute_evaluation_preparation(
                request.operation_ref,
                expected_request_digest=bytes(32) if scenario_name == "digest_changed" else request.request_digest,
                preparations=preparation_repository,
                definitions=definition_repository,
                catalog=world,
                current=current,
                utc_now=lambda: fixtures._NOW,
                segments=segments,
                expected_adapter_error=lambda error: isinstance(error, AccountError),
            )

        if not scenario_name.startswith("resume_"):
            with pytest.raises(type(failure) if failure is not None else KnowledgeContractError) as failed:
                await execute()
            if failure is not None:
                assert failed.value is failure
            else:
                assert str(failed.value) == (
                    "evaluation_preparation_actor_source_changed" if scenario_name == "digest_changed"
                    else "evaluation_preparation_actor_changed"
                )
            if scenario_name.endswith("unavailable"):
                preparations.finished.assert_awaited_once_with(unknown=True)
            else:
                preparations.finished.assert_awaited_once_with(failure_code="evaluation_preparation_input_unavailable")
            assert not preparations.active
            assert (stored is not None) == (scenario_name in {
                "public_scope_changed", "public_bind_changed", "public_stage_changed",
            })
            assert content_calls == int(scenario_name in {
                "public_draft_changed", "public_bind_changed", "public_stage_changed",
            })
            assert scope_calls == int(scenario_name.startswith(("scope_", "public_")))
            assert definitions.stage.await_count == int(scenario_name == "public_stage_changed")
            definitions.read_state.assert_not_awaited()
            definitions.read_definition.assert_not_awaited()
            return

        definitions.stage.side_effect = [OSError("interrupted"), None]
        with pytest.raises(OSError):
            await execute()
        assert stored is not None
        saved_complete = scenario_name == "resume_complete"
        definitions.read_state.return_value.content_ready = saved_complete
        await execute()
        assert preparations.finished.call_args_list[0].kwargs == {"unknown": True}
        assert preparations.finished.call_args_list[1].kwargs == {}
        assert not preparations.active and scope_calls == 2
        assert content_calls == (1 if saved_complete else 2)
        if not saved_complete:
            assert definitions.stage.call_args_list[0] == definitions.stage.call_args_list[1]
            return

        preparations.finished.reset_mock()
        definitions.read_state.reset_mock()
        current_failure = AccountError("operation_actor_unavailable", 403)
        with pytest.raises(AccountError) as denied:
            await execute()
        assert denied.value is current_failure
        preparations.finished.assert_awaited_once_with(failure_code="evaluation_preparation_input_unavailable")
        definitions.read_state.assert_not_awaited()
        assert not preparations.active
        current_failure = None

        def state_then_revoke(**_options: object) -> object:
            nonlocal current_actor
            current_actor = organization_admin
            return cast(object, definitions.read_state.return_value)

        definitions.read_state.side_effect = state_then_revoke
        preparations.finished.reset_mock()
        with pytest.raises(KnowledgeContractError, match="evaluation_preparation_actor_changed"):
            await execute()
        preparations.finished.assert_awaited_once_with(failure_code="evaluation_preparation_input_unavailable")
        definitions.read_state.assert_awaited_once()
        assert not preparations.active and content_calls == 1 and definitions.stage.await_count == 1
        current_actor = actor

        for code, ending in (
            (KnowledgeCommandFailureV1.REJECTED, {"failure_code": "evaluation_preparation_input_changed"}),
            (KnowledgeCommandFailureV1.UNAVAILABLE, {"unknown": True}),
        ):
            preparations.finished.reset_mock()
            error = KnowledgeCommandError(
                code,
                failure_code="evaluation_definition_head_changed"
                if code is KnowledgeCommandFailureV1.REJECTED
                else None,
            )
            definitions.read_state.side_effect = error
            with pytest.raises(KnowledgeCommandError) as failed:
                await execute()
            assert failed.value is error
            preparations.finished.assert_awaited_once_with(**ending)
            assert not preparations.active

    asyncio.run(scenario())


@pytest.mark.parametrize("status_read_failure", (False, True))
@pytest.mark.anyio
async def test_evaluation_preparation_submit_and_continue_use_review_capability(
    monkeypatch: pytest.MonkeyPatch,
    status_read_failure: bool,
) -> None:
    """首次拟稿及原操作接续在仅允许读取和评阅时均可执行，不借用构建权限。"""
    import httpx2 as httpx
    from fastapi import FastAPI, Request

    from business_workbench import security
    from business_workbench.account_contracts import AccountRole
    from business_workbench.accounts import AccountSession
    from business_workbench.context import workbench_scope_refs
    from business_workbench.evaluation_preparation_routes import register_evaluation_preparation_routes
    from business_workbench.knowledge import register_knowledge_routes
    from business_workbench.management_contracts import KnowledgeManagementPort, ManagementCapability
    from knowledge_base.domain.governance.control import (
        OperationCommandTypeV1,
        OperationStateV1,
        OperationStatusDetailV1,
        OperationStatusV1,
    )
    from knowledge_base.domain.governance.management import ManagementQueryV1
    from knowledge_base.domain.governance.management_catalog import ManagementCatalogV1
    from tests.workbench_catalog_test_support import catalog_page

    now = fixtures._NOW
    authority_fixtures = route_identity_access_fixtures()
    accounts = authority_fixtures["accounts"]
    actor = AccountSession(
        session_ref="session-reviewer", account_ref="reviewer", username="reviewer",
        authorization_space_ref="authority-reviewer", credential_revision=1, authorization_revision=1,
        organization_context_ref="org-one", department_ref="fixture-dept", role=AccountRole.PLATFORM_ADMIN,
        csrf_token="csrf-reviewer", expires_at=now.timestamp() + 60, idle_expires_at=now.timestamp() + 60,
    )
    space, operation, dataset, version = (fixtures._ref(value) for value in (1, 500, 501, 3))
    status = OperationStatusV1(
        operation,
        space,
        OperationCommandTypeV1.EVALUATION_DATASET_PREPARE,
        OperationStateV1.ACCEPTED,
        None,
        None,
        now,
        None,
        OperationStatusDetailV1(
            {
                "progress": {
                    "phase": "queued",
                    "needs_refresh": True,
                    "next_action": "wait",
                    "next_attempt_at": None,
                    "reason_code": None,
                    "evaluation_run_ref": None,
                    "task_types": [],
                }
            }
        ),
        now,
    )
    accepted: list[EvaluationPreparationRequestV1] = []
    resumes: list[str] = []
    status_reads = 0
    from knowledge_base.ports.errors import KnowledgeReadError, KnowledgeReadFailureV1

    monkeypatch.setattr("business_workbench.diagnostic_events.emit_internal_failure", lambda *_args, **_kwargs: None)

    async def accept(
        request: EvaluationPreparationRequestV1,
        *,
        caller_uid: int,
        authority: ManagementAccessContextV1 | None = None,
    ) -> None:
        assert caller_uid == 10001
        assert authority is not None and authority.actor.user_account_ref == actor.account_ref
        accepted.append(request)

    async def read_status(operation_ref: str, *, authority: ManagementAccessContextV1) -> OperationStatusV1:
        nonlocal status_reads
        assert operation_ref == operation
        assert authority.actor.user_account_ref == actor.account_ref
        status_reads += 1
        if status_read_failure and status_reads == 1:
            raise KnowledgeReadError(KnowledgeReadFailureV1.UNAVAILABLE)
        return status

    async def page(query: ManagementQueryV1) -> ManagementCatalogV1:
        assert query.space_ref == space
        return catalog_page(query, {"items": [{"space_ref": space}], "next_after_ref": None})

    async def resume(original: OperationStatusV1) -> None:
        resumes.append(original.operation_ref)

    async def execution(_original: OperationStatusV1) -> list[OperationExecution]:
        return []

    # 故障注入替身：仅装配评测拟稿消费的控制端口，以观察原身份和权限顺序。
    management = cast(
        KnowledgeManagementPort,
        SimpleNamespace(
            page=page,
            status=read_status,
            resume=resume,
            execution=execution,
        ),
    )
    # 故障注入替身：只接收拟稿受理，记录提交时的原 actor 与操作引用。
    preparations = cast(EvaluationPreparationRepositoryPortV1, SimpleNamespace(accept=accept))
    app = FastAPI()

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.workbench_session = actor
        request.state.trace_id = "trc_1234567890abcdef1234567890abcdef"
        return await call_next(request)

    register_knowledge_routes(app, management=management, **authority_fixtures)
    register_evaluation_preparation_routes(
        app, use_cases=EvaluationPreparationUseCases(accounts, management, preparations, 10001)
    )
    monkeypatch.setattr(
        security,
        "management_capabilities",
        lambda _role: frozenset(
            {
                ManagementCapability.VIEW,
                ManagementCapability.REVIEW,
            }
        ),
    )

    async def scenario() -> None:
        root = "/business-workbench-api/v1/knowledge"
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://test.internal") as client:
            first = await client.post(
                f"{root}/spaces/{space}/evaluation-preparations",
                json={
                    "operation_ref": operation,
                    "dataset_ref": dataset,
                    "predecessor_digest": None,
                    "source_version_refs": [version],
                },
            )
            assert first.status_code == (503 if status_read_failure else 202)
            if status_read_failure:
                assert first.json()["next_action"] == "refresh"
                assert accepted[0].operation_ref == operation
            continued = await client.post(f"{root}/operations/{operation}/continue")
            assert continued.status_code == 202
            assert len(accepted) == 1 and accepted[0].created_by == actor.account_ref
            cast(AsyncMock, accounts.bind_operation_origin).assert_awaited_once_with(
                operation_ref=operation, request_digest=accepted[0].request_digest,
                session=actor, organization_context_ref=actor.organization_context_ref,
                scope_refs=workbench_scope_refs(actor.role),
            )
            assert resumes == ([operation] if status_read_failure else [operation, operation])

    (await scenario())
