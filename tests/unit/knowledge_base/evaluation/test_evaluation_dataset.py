"""离线原对象的身份、切分污染和实际资格计数回归；合成夹具不代表资料资格。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from itertools import chain, count
from typing import TypedDict, cast
from unittest.mock import AsyncMock

import pytest

from agent_contracts.knowledge.context import (
    KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1,
    KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1,
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from agent_contracts.knowledge.query_result import (
    KnowledgeResultReason,
    KnowledgeResultStatus,
    knowledge_result_status_for_reason_v1,
)
from app.schemas.limits import USER_MESSAGE_TEXT_MAX_CHARS
from knowledge_base.application.evaluation_definitions import exclude_development_evaluation_samples
from knowledge_base.evaluation.dataset import (
    EVALUATION_USER_REPLY_MAX_CHARS_V2,
    EVALUATION_USER_REPLY_MAX_COUNT_V2,
    EvaluationDatasetContextV1,
    EvaluationDatasetLoaderV1,
    EvaluationSourceObjectV1,
    EvaluationSourcePreparationV1,
    load_evaluation_dataset_v1,
    read_evaluation_manifest_v1,
)
from knowledge_base.evaluation.dataset_assets import (
    EvaluationDatasetAssetsV1,
    EvaluationDatasetDefinitionV1,
    EvaluationObjectKindV1,
    EvaluationObjectReferenceV1,
    PreparedEvaluationDatasetV1,
    load_stored_evaluation_dataset_v1,
    prepare_evaluation_dataset_definition_v1,
)
from knowledge_base.evaluation.dataset_revisions import (
    append_development_refusal_sample_v1,
    exclude_development_samples_v1,
    revise_evaluation_sample_v1,
)
from knowledge_base.evaluation.drafts import EvaluationDraftEvidenceV1, draft_evaluation_dataset_v1
from knowledge_base.evaluation.numeric import EvaluationNumericTupleV1
from knowledge_base.evaluation.policy import EVALUATION_COHORT_MEMBERS_V1, EvaluationQueryComplexityV1
from knowledge_base.ports.evaluation_storage import (
    EvaluationAuthorizedContentV1,
    EvaluationDefinitionRepositoryPortV1,
    EvaluationDefinitionStateV1,
)
from knowledge_base.ports.preview import (
    MaterialPreviewCatalogPortV1,
)
from tests.unit.knowledge_base.evaluation._evaluation_dataset_test_support import (
    _TIME,
    _atom,
    _context,
    _load,
    _manifest,
    _object,
    _ref,
    _rules,
    _sample,
    _signed,
    _source_context,
    _stored_definition,
)


def _first_claim(value: Mapping[str, object]) -> dict[str, object]:
    """从已解析样本收窄第一条 claim，避免测试绕过运行时结构检查。"""

    claims = value.get("claims")
    assert isinstance(claims, list) and claims and isinstance(claims[0], dict)
    return claims[0]


class _SampleRevisionArguments(TypedDict):
    """保持样本修订 kwargs 的静态字段类型，测试覆盖值不能退化为 object。"""

    reference: EvaluationObjectReferenceV1
    current_bytes: bytes
    query_text: str
    claim_edits: Mapping[str, tuple[str, tuple[int, ...]]]
    numeric_tuples: tuple[EvaluationNumericTupleV1, ...]
    query_route: KnowledgeQueryRoute
    query_complexity: tuple[EvaluationQueryComplexityV1, ...]


def test_sample_edit_reuses_other_objects_and_retransmission_keeps_identity() -> None:
    """修改一个标准只传一个对象；重新加载仍执行原完整校验，重复请求保持同一修订。"""
    originals: dict[str, bytes] = {}
    definition = _stored_definition(originals)
    sample = next(item for item in definition.objects if item.kind is EvaluationObjectKindV1.SAMPLE)
    request: _SampleRevisionArguments = {
        "reference": sample, "current_bytes": originals[sample.content_digest],
               "query_text": "原文描述的具体条件是什么？", "claim_edits": {_ref(22): ("经人工核对的标准事实", ())},
        "numeric_tuples": (), "query_route": KnowledgeQueryRoute.HYBRID,
        "query_complexity": (EvaluationQueryComplexityV1.SINGLE_FACT,),
    }
    revised = revise_evaluation_sample_v1(definition, **request)
    retry = revise_evaluation_sample_v1(definition, **request)
    assert retry.definition.identity_digest == revised.definition.identity_digest != definition.identity_digest
    assert len(revised.objects) == 1 and revised.base_definition == definition
    unchanged = tuple(item for item in definition.objects if item.kind is not EvaluationObjectKindV1.SAMPLE)
    actual_unchanged = tuple(
        item for item in revised.definition.objects if item.kind is not EvaluationObjectKindV1.SAMPLE)
    assert actual_unchanged == unchanged
    stored = {**originals, **revised.objects}

    async def read(reference: EvaluationObjectReferenceV1) -> bytes:
        return stored[reference.content_digest]

    loaded = asyncio.run(load_stored_evaluation_dataset_v1(
        revised.definition, expected_context=_context(), read_object=read))
    assert loaded.samples[0].query_text == request["query_text"]
    assert _first_claim(loaded.samples[0].to_object())["normalized_claim"] == "经人工核对的标准事实"
    invalid_claims = request.copy()
    invalid_claims["claim_edits"] = {}
    with pytest.raises(KnowledgeContractError, match="evaluation_sample_edit_invalid"):
        revise_evaluation_sample_v1(definition, **invalid_claims)
    numeric = EvaluationNumericTupleV1({"entity_ref": "隔离项目", "metric_ref": "采购额", "value_decimal": "25",
        "unit_ref": "万元", "scale": "10000", "currency": "CNY", "period_or_as_of": "2026-06-30",
        "qualifier": None, "tolerance_policy": "exact", "evidence_atom_refs": [_ref(5)]})
    complete_request = request.copy()
    complete_request["numeric_tuples"] = (numeric,)
    complete_request["claim_edits"] = {
        _ref(22): ("截至 2026 年 6 月 30 日采购额为 25 万元。", (1,))
    }
    complete = revise_evaluation_sample_v1(definition, **complete_request)
    stored.update(complete.objects)
    loaded = asyncio.run(load_stored_evaluation_dataset_v1(
        complete.definition, expected_context=_context(), read_object=read))
    assert loaded.samples[0].numeric_tuples == (numeric,) and "numeric_type:numeric" in loaded.samples[0].cohort_codes
    invalid_numeric_binding = request.copy()
    invalid_numeric_binding["numeric_tuples"] = (numeric,)
    with pytest.raises(KnowledgeContractError, match="evaluation_numeric_claim_binding_missing"):
        revise_evaluation_sample_v1(definition, **invalid_numeric_binding)


def _development_draft_for_exclusion(*, shared_sample_atom_ref: bool = False) -> tuple[
    PreparedEvaluationDatasetV1, EvaluationDatasetContextV1,
]:
    """两份来源形成三道独立题目，用真实拟稿器形成可裁剪草稿。"""
    source_context = _source_context()
    context = replace(source_context, dataset_role="internal_development",
        source_objects=tuple(replace(source, frozen_dataset_role="internal_development")
                             for source in source_context.source_objects),
        counterpart_dataset_bindings=())
    original = _load().evidence_atoms[0].expected
    source_texts = (
        (context.source_objects[0], "星桥示范站计划装机容量为 12 MW。"),
        (context.source_objects[0], "星桥示范站计划于 2027 年 6 月投运。"),
        (context.source_objects[1], "北辰示范站计划装机容量为 14 MW。"),
    )
    evidence = tuple(EvaluationDraftEvidenceV1(
        replace(original, source_ref=source.source_ref, source_version_ref=source.source_version_ref,
                material_ref=source.material_refs[0],
                content_identity_digest="sha256:" + sha256(content.encode("utf-8")).hexdigest()),
        content, "prose") for source, content in source_texts)
    # 开头依次分配访问场景、首题和首个原子。两种成员可在各自目录中使用同一 UUID。
    refs = chain((300, 301, 301), count(302)) if shared_sample_atom_ref else count(300)
    prepared = draft_evaluation_dataset_v1(
        identity_source="workbench", dataset_ref=_ref(200), evidence=evidence, context=context,
        preparations=tuple(EvaluationSourcePreparationV1(
            source.source_object_ref, source.source_version_ref, source.source_family_ref,
            source.source_object_digest, source.frozen_dataset_role) for source in context.source_objects),
        user_account_ref="test_user", organization_context_ref="test_org", created_at=datetime.fromisoformat(_TIME),
        new_ref=lambda: _ref(next(refs)), data_basis="synthetic",
    )
    return prepared, context


def test_no_answer_sample_requires_its_retrieval_evidence_in_the_assigned_source() -> None:
    """样本与原子重号时仍读取各自正文，无答案题的证据必须属于实际登记的来源。"""
    base, context = _development_draft_for_exclusion(shared_sample_atom_ref=True)
    source, other = context.source_objects
    atom = next(item for item in base.definition.objects if item.kind is EvaluationObjectKindV1.EVIDENCE_ATOM
                and item.source_version_refs == (source.source_version_ref,))
    ref = _ref(600)
    revised = append_development_refusal_sample_v1(
        base.definition, context=context, sample_ref=ref, query_text="现有资料能否说明停车位数量？",
        case_kind="no_answer", source_version_refs=(source.source_version_ref,),
        retrieval_evidence_atom_refs=(atom.object_ref,),
        inherited_objects=base.objects,
    )
    objects = {**base.objects, **revised.objects}
    assets = EvaluationDatasetAssetsV1.open(revised.definition, lambda item: objects[item.content_digest])
    manifest = _object(assets.manifest_canonical_bytes)
    split = manifest["split_and_near_duplicate_result"]
    assert isinstance(split, dict)
    assignment = next(row for row in split["assignments"] if row["sample_ref"] == ref)
    assignment.update(source_object_refs=[other.source_object_ref], source_family_refs=[other.source_family_ref])
    with pytest.raises(KnowledgeContractError, match="evaluation_sample_source_assignment_mismatch"):
        load_evaluation_dataset_v1(
            _signed(manifest, "dataset_identity_digest"), qualification_canonical_bytes=None,
            expected_context=context, counterpart_manifests=(),
            sample_objects=assets.sample_objects, evidence_atom_objects=assets.evidence_atom_objects,
        )


def test_development_exclusion_prunes_orphan_atom_and_keeps_full_source_population() -> None:
    """排除只新建清单修订；保留题目和证据沿原字节授权读取并由完整 loader 复核。"""
    prepared, context = _development_draft_for_exclusion()
    definition = prepared.definition
    sample_refs = tuple(item.object_ref for item in definition.objects if item.kind is EvaluationObjectKindV1.SAMPLE)
    assert len(sample_refs) == 3
    read_refs: list[str] = []

    async def read(reference: EvaluationObjectReferenceV1) -> bytes:
        read_refs.append(reference.object_ref)
        return prepared.objects[reference.content_digest]

    excluded = asyncio.run(exclude_development_samples_v1(
        definition, sample_refs=(sample_refs[0],), expected_context=context, read_object=read))
    assert excluded.base_definition is definition and not excluded.objects
    assert excluded.definition.identity_digest != definition.identity_digest
    assert excluded.definition.source_preparations == definition.source_preparations
    assert len(excluded.definition.source_preparations) == 2
    assert [item.object_ref for item in excluded.definition.objects if item.kind is EvaluationObjectKindV1.SAMPLE] == [
        sample_refs[1], sample_refs[2]]
    assert len([item for item in excluded.definition.objects if item.kind is EvaluationObjectKindV1.EVIDENCE_ATOM]) == 2
    assert sample_refs[0] not in read_refs and len(read_refs) == 4
    manifest = read_evaluation_manifest_v1(excluded.definition.manifest_canonical_bytes)
    assert manifest["source_dependencies_digest"] == read_evaluation_manifest_v1(
        definition.manifest_canonical_bytes)["source_dependencies_digest"]
    partition = manifest["split_and_near_duplicate_result"]
    assert isinstance(partition, dict) and isinstance(partition["assignments"], list)
    assert [item["sample_ref"] for item in partition["assignments"]] == [sample_refs[1], sample_refs[2]]
    loaded = asyncio.run(load_stored_evaluation_dataset_v1(
        excluded.definition, expected_context=context, read_object=read))
    assert len(loaded.samples) == len(loaded.evidence_atoms) == 2
    assert loaded.samples[0].sample_ref == sample_refs[1]


@pytest.mark.parametrize("selection", (
    (), (_ref(999),), (_ref(301), _ref(301)), (_ref(301), _ref(306), _ref(311)),
    # 负向类型测试：不可哈希成员和空成员须返回合同错误，不得泄漏 TypeError。
    cast(tuple[str, ...], ([],)), cast(tuple[str, ...], (None,)), ("not-a-ref",),
))
def test_development_exclusion_rejects_invalid_selection(selection: tuple[str, ...]) -> None:
    """空集合、未知题目及重复请求均不得改变不可变草稿。"""
    prepared, context = _development_draft_for_exclusion()

    async def read(reference: EvaluationObjectReferenceV1) -> bytes:
        return prepared.objects[reference.content_digest]

    with pytest.raises(KnowledgeContractError, match="evaluation_sample_exclusion_invalid"):
        asyncio.run(exclude_development_samples_v1(
            prepared.definition, sample_refs=selection, expected_context=context, read_object=read))


def test_development_exclusion_rejects_last_sample_of_frozen_source() -> None:
    """冻结来源仍参与权限读取；排空其题目会误阻断其他来源，必须先重新拟集。"""
    prepared, context = _development_draft_for_exclusion()
    samples = tuple(item.object_ref for item in prepared.definition.objects
                    if item.kind is EvaluationObjectKindV1.SAMPLE)
    reads = 0

    async def read(reference: EvaluationObjectReferenceV1) -> bytes:
        nonlocal reads
        reads += 1
        return prepared.objects[reference.content_digest]

    with pytest.raises(KnowledgeContractError, match="evaluation_sample_exclusion_source_orphaned"):
        asyncio.run(exclude_development_samples_v1(
            prepared.definition, sample_refs=(samples[2],), expected_context=context, read_object=read))
    assert reads == 0


def test_development_exclusion_application_advances_once_and_reconciles_same_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """响应未知仅允许相同后继对账；另一排除选择不能从旧草稿再推进。"""
    prepared, context = _development_draft_for_exclusion()
    definition = prepared.definition
    sample_refs = tuple(item.object_ref for item in definition.objects if item.kind is EvaluationObjectKindV1.SAMPLE)
    now = datetime.fromisoformat(_TIME)
    actor = CurrentUserAccessSnapshotV1("test_user", "test_org", (), (),
                                        (KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1,), "session-one", now,
                                        now + timedelta(minutes=1), identity_source="workbench")

    class FixedContextReader:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def read(self, **_kwargs: object) -> EvaluationDatasetContextV1:
            return context

    monkeypatch.setattr("knowledge_base.application.evaluation_definitions.EvaluationDatasetContextReaderV1",
                        FixedContextReader)

    class Repository:
        def __init__(self) -> None:
            self.head = definition.identity_digest
            self.writes = 0
            self.partial_once = True
            self.states = {definition.identity_digest: EvaluationDefinitionStateV1(
                definition, None, actor.user_account_ref, now, None, None, None,
                self.head, True, created_by_identity_source="workbench",
                confirmed_by_identity_source=None)}

        async def read_state(self, *, definition_digest: str, **_kwargs: object) -> EvaluationDefinitionStateV1:
            return replace(self.states[definition_digest], current_draft_digest=self.head)

        async def read_content(self, *, reference: EvaluationObjectReferenceV1,
                               **_kwargs: object) -> EvaluationAuthorizedContentV1:
            return EvaluationAuthorizedContentV1(prepared.objects[reference.content_digest], 1,
                                                 now + timedelta(minutes=1))

        async def stage(self, new: PreparedEvaluationDatasetV1, *, predecessor_digest: str,
                        **_kwargs: object) -> str:
            assert predecessor_digest == definition.identity_digest
            if self.head != definition.identity_digest:
                pending = self.states[self.head]
                assert not pending.content_ready
                assert pending.definition.canonical_bytes == new.definition.canonical_bytes
                assert pending.predecessor_digest == predecessor_digest
            self.writes += 1
            self.head = new.definition.identity_digest
            ready = not self.partial_once
            self.partial_once = False
            self.states[self.head] = EvaluationDefinitionStateV1(
                new.definition, predecessor_digest, actor.user_account_ref, now, None, None, None,
                self.head, ready, created_by_identity_source="workbench",
                confirmed_by_identity_source=None)
            return self.head

    repository = Repository()
    catalog = AsyncMock(spec=MaterialPreviewCatalogPortV1)
    catalog.scope.return_value = KnowledgeScopeV1(
        KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")

    async def current() -> CurrentUserAccessSnapshotV1:
        return actor

    async def exclude(ref: str) -> EvaluationDefinitionStateV1:
        return await exclude_development_evaluation_samples(
            space_ref=definition.space_ref, dataset_ref=definition.dataset_ref,
            definition_digest=definition.identity_digest, sample_refs=(ref,),
            # 故障注入替身：内存仓储仅实现本用例的读取与 CAS，不替代 PostgreSQL 合同。
            definitions=cast(EvaluationDefinitionRepositoryPortV1, repository),
            catalog=catalog, current=current, utc_now=lambda: now)

    with pytest.raises(KnowledgeContractError, match="evaluation_development_case_revision_conflict"):
        asyncio.run(exclude(sample_refs[0]))
    pending = repository.states[repository.head]
    assert not pending.content_ready and pending.predecessor_digest == definition.identity_digest
    assert repository.writes == 1
    with pytest.raises(KnowledgeContractError, match="evaluation_development_case_revision_conflict"):
        asyncio.run(exclude(sample_refs[1]))
    assert repository.writes == 1
    repository.states[repository.head] = replace(pending, created_by="another_user")
    with pytest.raises(KnowledgeContractError, match="evaluation_development_case_revision_conflict"):
        asyncio.run(exclude(sample_refs[0]))
    assert repository.writes == 1
    repository.states[repository.head] = pending
    resumed = asyncio.run(exclude(sample_refs[0]))
    repeated = asyncio.run(exclude(sample_refs[0]))
    assert resumed.content_ready and resumed.definition.identity_digest == repeated.definition.identity_digest
    assert repository.writes == 2

    platform_actor = actor
    actor = replace(actor, effective_scope_refs=(KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1,))
    with pytest.raises(KnowledgeContractError, match="evaluation_object_access_unavailable"):
        asyncio.run(exclude(sample_refs[0]))
    assert repository.writes == 2
    actor = platform_actor
    read_state = repository.read_state

    async def revoke_after_pending_read(*, definition_digest: str, **kwargs: object) -> EvaluationDefinitionStateV1:
        nonlocal actor
        state = await read_state(definition_digest=definition_digest, **kwargs)
        if definition_digest == repeated.definition.identity_digest:
            actor = replace(actor, effective_scope_refs=(KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1,))
        return state

    monkeypatch.setattr(repository, "read_state", revoke_after_pending_read)
    with pytest.raises(KnowledgeContractError, match="evaluation_dataset_actor_changed"):
        asyncio.run(exclude(sample_refs[0]))
    assert repository.writes == 2 and actor != platform_actor


@pytest.mark.parametrize("original", (
    "隔离验证资料：申请需要经办人员和复核人员分别签字。",
    "Aurora 预算为 240 个测试单位，核对期限为 14 天。",
))
def test_excerpt_draft_preserves_source_truth_and_does_not_invent_partition_proof(original: str) -> None:
    """原文拟稿保留四轴及缺口；假正文与原摘要不符时不能形成可确认定义。"""
    context = replace(_context(), counterpart_dataset_bindings=())
    evidence = _load().evidence_atoms[0].expected
    evidence = replace(evidence, content_identity_digest="sha256:" + sha256(original.encode()).hexdigest())
    with pytest.raises(KnowledgeContractError, match="evaluation_draft_evidence_invalid"):
        EvaluationDraftEvidenceV1(evidence, "经办人员无需复核即可提交。", "prose")
    refs = count(300)
    prepared = draft_evaluation_dataset_v1(
        identity_source="workbench",
        dataset_ref=_ref(200), evidence=(EvaluationDraftEvidenceV1(evidence, original, "prose"),), context=context,
        preparations=tuple(EvaluationSourcePreparationV1(
            item.source_object_ref, item.source_version_ref, item.source_family_ref,
            item.source_object_digest, item.frozen_dataset_role,
        ) for item in context.source_objects),
        user_account_ref="test_user", organization_context_ref="test_org", created_at=datetime.fromisoformat(_TIME),
        new_ref=lambda: _ref(next(refs)), data_basis="synthetic",
    )
    assets = EvaluationDatasetAssetsV1.open(prepared.definition, lambda ref: prepared.objects[ref.content_digest])
    dataset = load_evaluation_dataset_v1(
        assets.manifest_canonical_bytes, sample_objects=assets.sample_objects,
        evidence_atom_objects=assets.evidence_atom_objects, qualification_canonical_bytes=None,
        expected_context=context, counterpart_manifests=(),
    )
    assert set(dataset.samples[0].axis_codes) == {
        "query_plan", "retrieval_authorization_sufficiency", "generation_with_gold_evidence", "end_to_end",
    }
    assert dataset.samples[0].selected_source_refs == (_ref(2),)
    assert dataset.samples[0].user_replies == ()
    assert dataset.samples[0].to_object()["user_replies"] == []
    assert dataset.samples[0].to_object()["gold_generation_fixture"] is not None
    assert _first_claim(_object(dataset.samples[0].canonical_bytes))["normalized_claim"] == original
    if "240" in original:
        sample = dataset.samples[0]
        assert "240" not in sample.query_text and "14" not in sample.query_text
        assert "Aurora" in sample.query_text and "测试单位" in sample.query_text
        assert [value.to_object()["value_decimal"] for value in sample.numeric_tuples] == ["240", "14"]
        assert all(value.to_object()["period_or_as_of"] is None for value in sample.numeric_tuples)
        assert "numeric_type:numeric" in sample.cohort_codes
        assert _first_claim(_object(sample.canonical_bytes))["numeric_tuple_ordinals"] == [1, 2]
    else:
        assert "分别签字" not in dataset.samples[0].query_text
    assert "source_partition_and_near_duplicate_check_missing" in dataset.coverage_failure_codes
    assert "counterpart_dataset_missing" in dataset.coverage_failure_codes
    assert dataset.qualification_failure_codes == ("synthetic_data_only",)


def test_complete_synthetic_dataset_keeps_original_bytes_and_cannot_qualify() -> None:
    """完整加载仍是 synthetic_data_only，范围通过真实 DTO 转换而非把 JSON dict 强塞进去。"""
    loaded = _load()
    assert loaded.qualification_failure_codes == ("synthetic_data_only",)
    assert loaded.samples[0].canonical_bytes == _sample()
    assert loaded.samples[0].selected_source_refs == (_ref(2),)
    assert dict(loaded.samples[0].relevance_grades) == {_ref(5): 3}
    assert loaded.evidence_atoms[0].expected.locator.to_object()["byte_range"] == {
        "start_byte": "0", "end_byte_exclusive": "10",
    }
    assert "cohort_missing:file_format:xlsx" in loaded.coverage_failure_codes
    assert loaded.samples[0].expected_retrieval_status is knowledge_result_status_for_reason_v1(
        KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE,
    )


@pytest.mark.parametrize(("selection", "error"), (
    (None, "evaluation_dataset_fields_invalid"),
    ([_ref(2), _ref(2)], "evaluation_dataset_inventory_invalid"),
    ([_ref(102), _ref(2)], "evaluation_dataset_inventory_invalid"),
    ([_ref(index) for index in range(1000, 1051)], "evaluation_scope_source_selection_limit_exceeded"),
    ([_ref(102)], "evaluation_scope_source_selection_invalid"),
    ([_ref(999)], "evaluation_scope_source_selection_invalid"),
))
def test_sample_selection_requires_current_dataset_sources(
    selection: list[str] | None, error: str,
) -> None:
    """冻结查询选材必须显式、排序去重，不能借对照集来源或未知来源。"""
    sample = _object(_sample())
    scope = sample["scope_binding"]
    assert isinstance(scope, dict)
    if selection is None:
        del scope["selected_source_refs"]
    else:
        scope["selected_source_refs"] = selection
    raw = _signed(sample, "sample_digest")
    with pytest.raises(KnowledgeContractError, match=error):
        _load(sample=raw, manifest=_manifest(raw, _atom()))


def test_sample_use_context_matches_independently_bound_space() -> None:
    """合成用途保留在样本规范字节中；样本自称用途不能改变独立空间事实。"""
    context = replace(_context(), use_context="synthetic_research")
    sample = _object(_sample())
    scope = sample["scope_binding"]
    assert isinstance(scope, dict)
    scope["use_context"] = context.use_context
    raw = _signed(sample, "sample_digest")
    manifest = _manifest(raw, _atom())
    assert _load(sample=raw, manifest=manifest, context=context).samples[0].canonical_bytes == raw
    with pytest.raises(KnowledgeContractError, match="evaluation_dataset_space_mismatch"):
        _load(sample=raw, manifest=manifest)


def test_empty_selected_sources_explicitly_means_auto_selection() -> None:
    """空清单是已冻结的自动选材输入，不能按 Gold 原子推成单一来源。"""
    sample = _object(_sample())
    scope = sample["scope_binding"]
    assert isinstance(scope, dict)
    scope["selected_source_refs"] = []
    raw = _signed(sample, "sample_digest")
    assert _load(sample=raw, manifest=_manifest(raw, _atom())).samples[0].selected_source_refs == ()


def test_user_replies_are_explicit_signed_inputs_with_the_conversation_text_limit() -> None:
    """显式补答按原文签名、往返保存，并严格等于公开会话消息长度上限。"""
    assert EVALUATION_USER_REPLY_MAX_CHARS_V2 == USER_MESSAGE_TEXT_MAX_CHARS
    sample = _object(_sample())
    claims = sample["claims"]
    assert isinstance(claims, list) and isinstance(claims[0], dict)
    gold_claim = claims[0]["normalized_claim"]
    reply = " " + "补" * (USER_MESSAGE_TEXT_MAX_CHARS - 1)
    sample["user_replies"] = [reply]
    raw = _signed(sample, "sample_digest")
    loaded = _load(sample=raw, manifest=_manifest(raw, _atom())).samples[0]

    assert loaded.user_replies == (reply,)
    assert loaded.to_object()["user_replies"] == [reply]
    assert loaded.user_replies != (gold_claim,)

    maximum_count = _object(_sample())
    maximum_count["user_replies"] = ["已明确提供的补答"] * EVALUATION_USER_REPLY_MAX_COUNT_V2
    maximum_count_raw = _signed(maximum_count, "sample_digest")
    maximum_count_loaded = _load(sample=maximum_count_raw, manifest=_manifest(maximum_count_raw, _atom()))
    assert len(maximum_count_loaded.samples[0].user_replies) == EVALUATION_USER_REPLY_MAX_COUNT_V2


@pytest.mark.parametrize("user_replies", (
    None,
    [""],
    [" \t"],
    ["补答" for _ in range(EVALUATION_USER_REPLY_MAX_COUNT_V2 + 1)],
    ["x" * (USER_MESSAGE_TEXT_MAX_CHARS + 1)],
    [17],
))
def test_user_replies_reject_missing_text_shape_count_and_length(user_replies: object) -> None:
    """拒绝缺失数组、空白、错误类型、超过 16 条及超过会话消息长度的补答。"""
    sample = _object(_sample())
    sample["user_replies"] = user_replies
    raw = _signed(sample, "sample_digest")
    with pytest.raises(KnowledgeContractError):
        _load(sample=raw, manifest=_manifest(raw, _atom()))


def test_selected_source_rejects_answer_and_gold_atoms_outside_user_selection() -> None:
    """选外支持依据和 Gold 必须早拒，选外禁止项及零相关度对照仍可保留。"""
    original = _context()
    context = replace(original, source_objects=(
        *original.source_objects,
        EvaluationSourceObjectV1(_ref(16), _ref(12), _ref(13), (_ref(14),), "pdf", _ref(19), None,
                                        "version_evaluation", "sha256:" + "9" * 64, ("prose",)),
    ))
    outside_raw = _signed({**_object(_atom()), "evidence_atom_ref": _ref(15), "source_ref": _ref(12),
                           "source_version_ref": _ref(13), "material_ref": _ref(14)}, "evidence_atom_digest")
    control = _object(_sample())
    claims = control["claims"]
    assert isinstance(claims, list) and isinstance(claims[0], dict)
    claims[0]["prohibited_evidence_atom_refs"] = [_ref(15)]
    control["relevance_grades"] = {_ref(5): 3, _ref(15): 0}
    raw = _signed(control, "sample_digest")
    manifest = _object(_manifest(raw, _atom()))
    manifest["source_dependencies_digest"] = context.source_dependencies_digest
    evidence = {_ref(5): _atom(), _ref(15): outside_raw}
    manifest["evidence_atoms"] = [
        {"evidence_atom_ref": ref, "evidence_atom_digest": _object(body)["evidence_atom_digest"]}
        for ref, body in evidence.items()
    ]
    loader = EvaluationDatasetLoaderV1(
        _signed(manifest, "dataset_identity_digest"), sample_refs=(_ref(10),), atom_refs=evidence,
        qualification_canonical_bytes=None, expected_context=context,
        counterpart_manifests=(_manifest(_sample(), _atom(), counterpart=True),),
    )
    for ref, body in evidence.items():
        loader.add_atom(ref, body)
    wrong_selection = _object(_sample())
    scope = wrong_selection["scope_binding"]
    assert isinstance(scope, dict)
    scope["selected_source_refs"] = [_ref(12)]
    with pytest.raises(KnowledgeContractError, match="evaluation_scope_selected_source_evidence_mismatch"):
        loader.add_sample(_ref(10), _signed(wrong_selection, "sample_digest"))
    loader.add_sample(_ref(10), raw)
    selected, = loader.samples
    assert selected.selected_source_refs == (_ref(2),)
    assert selected.gold_evidence_atom_refs == (_ref(5),)
    control["gold_generation_fixture"] = {"evidence_atom_refs": [_ref(15)]}
    with pytest.raises(KnowledgeContractError, match="evaluation_scope_selected_source_evidence_mismatch"):
        loader.add_sample(_ref(10), _signed(control, "sample_digest"))


def test_numeric_standard_binds_original_evidence_without_candidate_fact_ids() -> None:
    """定义可先于构建保存；标准的原文依据必须存在，不能借用未来运行生成的事实编号。"""
    sample = _object(_sample())
    numeric = {"entity_ref": "fixture", "metric_ref": "capacity", "value_decimal": "37",
               "unit_ref": "items", "scale": "1", "currency": None, "period_or_as_of": "2026-09-14",
               "qualifier": None, "tolerance_policy": "exact", "evidence_atom_refs": [_ref(5)]}
    sample["numeric_tuples"] = [numeric]
    claims = sample["claims"]
    assert isinstance(claims, list) and isinstance(claims[0], dict)
    claims[0]["numeric_tuple_ordinals"] = [1]
    cohorts = sample["cohort_codes"]
    assert isinstance(cohorts, list)
    sample["cohort_codes"] = sorted("numeric_type:numeric" if code == "numeric_type:non_numeric" else code
                                     for code in cohorts)
    raw = _signed(sample, "sample_digest")
    loaded = _load(sample=raw, manifest=_manifest(raw, _atom()))
    assert loaded.samples[0].numeric_tuples[0].to_object()["evidence_atom_refs"] == [_ref(5)]
    numeric["evidence_atom_refs"] = [_ref(99)]
    raw = _signed(sample, "sample_digest")
    with pytest.raises(KnowledgeContractError, match="evaluation_numeric_source_evidence_missing"):
        _load(sample=raw, manifest=_manifest(raw, _atom()))


@pytest.mark.parametrize("fault", ("missing", "duplicate", "unused", "unbound", "permission"))
def test_user_access_scenarios_are_complete_subject_constraints_not_permissions(fault: str) -> None:
    """即使重算自摘要，缺场景、重项、无用场景和伪权限字段也不能进入执行库存。

    参数:
        fault（str）表示对原完整合成清单施加的一项场景库存故障。
    """
    value = _object(_manifest(_sample(), _atom()))
    scenarios = value["user_access_scenarios"]
    assert isinstance(scenarios, list) and isinstance(scenarios[0], dict)
    if fault == "missing":
        del value["user_access_scenarios"]
    elif fault == "duplicate":
        scenarios.append(dict(scenarios[0]))
    elif fault == "unused":
        scenarios.append({**scenarios[0], "user_access_scenario_ref": _ref(61)})
    elif fault == "unbound":
        scenarios[0]["user_access_scenario_ref"] = _ref(61)
    else:
        scenarios[0]["permissions"] = ["allow"]
    with pytest.raises(KnowledgeContractError):
        _load(manifest=_signed(value, "dataset_identity_digest"))


def test_expected_subject_change_is_bound_by_original_dataset_digest() -> None:
    """主体映射不能在保留原数据集身份时从运行输入换绑；它本身仍不授予权限。"""
    original = _manifest(_sample(), _atom())
    value = _object(original)
    scenarios = value["user_access_scenarios"]
    assert isinstance(scenarios, list) and isinstance(scenarios[0], dict)
    scenarios[0]["expected_principal_ref"] = "other_user"
    with pytest.raises(KnowledgeContractError):
        _load(manifest=canonical_json_bytes_v1(value))
    changed = _signed(value, "dataset_identity_digest")
    assert _object(changed)["dataset_identity_digest"] != _object(original)["dataset_identity_digest"]
    assert _load(manifest=changed).user_access_scenarios[0].expected_principal_ref == "other_user"


@pytest.mark.parametrize(
    "kind", ("wrong_digest", "noncanonical", "wrong_reference", "missing_field", "missing_user_replies"),
)
def test_original_object_damage_never_gets_repaired(kind: str) -> None:
    """不同原始字节损坏均失败，不补摘要、引用或缺失字段。"""
    original = _sample()
    value = _object(original)
    if kind == "wrong_digest":
        value["query_text"] = "替换后的问题"
        damaged = canonical_json_bytes_v1(value)
    elif kind == "noncanonical":
        damaged = original + b"\n"
    elif kind == "wrong_reference":
        value["sample_ref"] = _ref(999)
        damaged = _signed(value, "sample_digest")
    elif kind == "missing_user_replies":
        del value["user_replies"]
        damaged = _signed(value, "sample_digest")
    else:
        del value["expected_route"]
        damaged = _signed(value, "sample_digest")
    with pytest.raises(KnowledgeContractError):
        _load(sample=damaged)


def test_dataset_manifest_and_definition_versions_reject_legacy_v1() -> None:
    """新严格样本输入使用 /2 包装合同，不隐式接收缺少 user_replies 的旧定义。"""
    legacy_manifest = _object(_manifest(_sample(), _atom()))
    legacy_manifest["schema_version"] = "kb.evaluation-dataset-manifest/1"
    legacy_manifest_raw = _signed(legacy_manifest, "dataset_identity_digest")
    with pytest.raises(KnowledgeContractError):
        _load(manifest=legacy_manifest_raw)

    definition = _stored_definition({})
    legacy_definition = _object(definition.canonical_bytes)
    legacy_definition["schema_version"] = "kb.evaluation-dataset-definition/1"
    with pytest.raises(KnowledgeContractError, match="evaluation_definition_schema_invalid"):
        EvaluationDatasetDefinitionV1.from_canonical_bytes(canonical_json_bytes_v1(legacy_definition))


def test_source_dependencies_platform_and_state_reason_must_match_independent_inputs() -> None:
    """自摘要正确仍不能置换空间受众、来源版本或状态原因关系。"""
    with pytest.raises(KnowledgeContractError, match="space_or_role"):
        _load(context=replace(_context(), audience_kind="organization_private"))
    source = _context().source_objects[0]
    with pytest.raises(KnowledgeContractError, match="source_dependencies"):
        _load(context=replace(_context(), source_objects=(replace(source, source_version_ref=_ref(99)),)))
    sample = _object(_sample())
    sample["expected_retrieval_reason_code"] = "source_conflict_unresolved"
    with pytest.raises(KnowledgeContractError, match="expected_result_mismatch"):
        _load(sample=_signed(sample, "sample_digest"))
    assert knowledge_result_status_for_reason_v1(
        KnowledgeResultReason.SOURCE_CONFLICT_UNRESOLVED,
    ) is KnowledgeResultStatus.CONFLICTING_EVIDENCE


@pytest.mark.parametrize(("status", "reason"), (
    ("insufficient_evidence", "no_acceptable_evidence_bundle"),
    ("disambiguation_required", "authorized_identifier_ambiguous"),
))
def test_end_to_end_expectation_can_succeed_after_incomplete_retrieval(status: str, reason: str) -> None:
    """完整加载允许补查或补答后完成，首次检索预期不能锁死最终回答。"""
    sample = _object(_sample())
    sample.update(expected_retrieval_status=status, expected_retrieval_reason_code=reason,
                  acceptable_evidence_bundles=[], user_replies=["第一个"])
    raw = _signed(sample, "sample_digest")
    loaded = _load(sample=raw, manifest=_manifest(raw, _atom()))
    assert loaded.samples[0].expected_retrieval_status.value == status
    assert loaded.samples[0].expected_answer_status is KnowledgeResultStatus.SUFFICIENT
    assert loaded.samples[0].user_replies == ("第一个",)


@pytest.mark.parametrize("authorization", ("deny", "revoked", "space_closed", "access_state_unavailable"))
@pytest.mark.parametrize("successful_axis", ("retrieval", "answer"))
def test_denied_scope_cannot_expect_authorized_success(authorization: str, successful_axis: str) -> None:
    """解耦语义结果不放宽授权场景；检索或最终回答都不能宣称取得无权资料。"""
    sample = _object(_sample())
    scope = sample["scope_binding"]
    assert isinstance(scope, dict)
    scope["authorization_expectation"] = authorization
    unsuccessful_axis = "answer" if successful_axis == "retrieval" else "retrieval"
    sample[f"expected_{unsuccessful_axis}_status"] = "unavailable"
    sample[f"expected_{unsuccessful_axis}_reason_code"] = "access_state_unavailable"
    with pytest.raises(KnowledgeContractError, match="expected_result_mismatch"):
        _load(sample=_signed(sample, "sample_digest"))


def test_counterpart_full_identity_and_family_contamination_are_not_optional() -> None:
    """来源家族、冻结角色和分组各自保持独立绑定；相交分组不能跨开发和验收。"""
    original_context = _context()
    with pytest.raises(KnowledgeContractError, match="^evaluation_source_family_binding_mismatch$"):
        replace(original_context, source_objects=tuple(
            replace(source, source_family_ref=original_context.source_objects[0].source_family_ref)
            for source in original_context.source_objects
        ))
    counterpart = _object(_manifest(_sample(), _atom(), counterpart=True))
    partition = counterpart["split_and_near_duplicate_result"]
    assert isinstance(partition, dict)
    assignments = partition["assignments"]
    assert isinstance(assignments, list) and isinstance(assignments[0], dict)
    assignments[0]["source_family_refs"] = [_ref(9)]
    counterpart_raw = _signed(counterpart, "dataset_identity_digest")
    context = replace(_context(), counterpart_dataset_bindings=((
        _ref(101), str(_object(counterpart_raw)["dataset_identity_digest"]),
    ),))
    with pytest.raises(KnowledgeContractError, match="^evaluation_counterpart_source_family_mismatch$"):
        _load(counterpart=counterpart_raw, context=context)
    with pytest.raises(KnowledgeContractError, match="^evaluation_counterpart_inventory_mismatch$"):
        _load(context=replace(_context(), counterpart_dataset_bindings=((_ref(999), "sha256:" + "a" * 64),)))
    with pytest.raises(KnowledgeContractError, match="^evaluation_counterpart_inventory_mismatch$"):
        _load(counterpart=counterpart_raw)

    own_partition = _object(_manifest(_sample(), _atom()))["split_and_near_duplicate_result"]
    assert isinstance(own_partition, dict)
    own_assignments = own_partition["assignments"]
    assert isinstance(own_assignments, list) and isinstance(own_assignments[0], dict)
    assignments[0]["source_family_refs"] = [original_context.source_objects[1].source_family_ref]
    assignments[0]["group_refs"] = own_assignments[0]["group_refs"]
    counterpart_raw = _signed(counterpart, "dataset_identity_digest")
    context = replace(original_context, counterpart_dataset_bindings=((
        _ref(101), str(_object(counterpart_raw)["dataset_identity_digest"]),
    ),))
    with pytest.raises(KnowledgeContractError, match="^evaluation_development_acceptance_contamination$"):
        _load(counterpart=counterpart_raw, context=context)


def test_no_counterpart_is_explicit_exploration_gap_not_clean_split() -> None:
    """无 counterpart 只能保留缺件，不能静默认定已经核过开发验收污染。"""
    result = load_evaluation_dataset_v1(
        _manifest(_sample(), _atom()), sample_objects={_ref(10): _sample()}, evidence_atom_objects={_ref(5): _atom()},
        qualification_canonical_bytes=None, expected_context=replace(_context(), counterpart_dataset_bindings=()),
        counterpart_manifests=(),
    )
    assert "counterpart_dataset_missing" in result.coverage_failure_codes


def test_format_counts_require_native_objects_instead_of_self_reported_sample_cohorts() -> None:
    """不能把同一 PDF 的题目写为 XLSX 来填格式覆盖下限。"""
    source = _context().source_objects[0]
    context = replace(_context(), source_objects=(replace(source, file_format="xlsx"), _context().source_objects[1]))
    manifest = _signed({**_object(_manifest(_sample(), _atom())),
                        "source_dependencies_digest": context.source_dependencies_digest}, "dataset_identity_digest")
    with pytest.raises(KnowledgeContractError, match="format_cohort"):
        _load(context=context, manifest=manifest)


def test_content_shape_counts_only_the_material_used_in_a_mixed_source() -> None:
    """同一文件含正文和表格，仅采用正文的题目只计入正文组。"""
    context = _context()
    source, counterpart = context.source_objects
    source = replace(source, material_refs=(_ref(4), _ref(14)), content_shapes=("prose", "table"),
                     table_material_refs=frozenset({_ref(14)}))
    context = replace(context, source_objects=(source, counterpart))
    for labels in (("prose",), ("table",), ("mixed_structure",), ("prose", "table", "mixed_structure")):
        original = _object(_sample())
        codes = original["cohort_codes"]
        assert isinstance(codes, list)
        original["cohort_codes"] = sorted([code for code in codes if not code.startswith("content_shape:")]
                                          + [f"content_shape:{label}" for label in labels])
        sample = _signed(original, "sample_digest")
        manifest = _signed(
            {**_object(_manifest(sample, _atom())), "source_dependencies_digest": context.source_dependencies_digest},
            "dataset_identity_digest",
        )
        if labels == ("prose",):
            assert _load(context=context, sample=sample, manifest=manifest).samples[0].canonical_bytes == sample
        else:
            with pytest.raises(KnowledgeContractError, match="content_shape_cohort"):
                _load(context=context, sample=sample, manifest=manifest)


def test_missing_original_object_is_distinct_from_failed_quality() -> None:
    """清单缺原子字节是输入缺件，不能降成零得分后继续宣称完整评测。"""
    with pytest.raises(KnowledgeContractError, match="object_inventory"):
        load_evaluation_dataset_v1(
            _manifest(_sample(), _atom()), sample_objects={_ref(10): _sample()}, evidence_atom_objects={},
            qualification_canonical_bytes=None, expected_context=_context(),
            counterpart_manifests=(_manifest(_sample(), _atom(), counterpart=True),),
        )


def _qualification(
    manifest: bytes, *, sample_count: int = 1, source_count: int = 1, conflict_count: int = 0,
) -> bytes:
    """明确申报小样本不合格的完整原资格，用于检查计数不能由申报覆盖。

    参数:
        manifest（bytes）表示原验收清单。
        sample_count（int）表示真实合成样本数。
        source_count（int）表示已被样本实际引用的唯一 PDF 对象数。
        conflict_count（int）表示真实互斥组数，重复题不增加该值。

    返回:
        bytes: 固定低于所有最低计数的真实 fail 结构，未宣称资料已合格。
    """
    formats = EVALUATION_COHORT_MEMBERS_V1["file_format"]
    failures = ["total_sample_count_below_minimum"]
    for field, members in {
        "source_object_format": formats, "query_route": ("exact_identifier", "hybrid"),
        "authorization_state": ("authorized", "unauthorized", "revoked"),
        "content_shape": ("prose", "table", "mixed_structure"), "evidence_condition": ("numeric", "conflict"),
    }.items():
        failures.extend(f"{field}_{member}_count_below_minimum" for member in members)
    return _signed({
        "schema_version": "kb.representative-real-dataset-qualification/1", "qualification_ref": _ref(700),
        "space_ref": _ref(1), "audience_kind": "platform_public",
        "dataset_identity_digest": _object(manifest)["dataset_identity_digest"],
        "population_snapshot": {"formed_at": _TIME,
            "source_object_refs": [_ref(6), *([_ref(16)] if source_count == 2 else []), _ref(106)]},
        "sampling_window": {"start_at": _TIME, "end_at": "2026-09-09T00:00:00.000000Z",
                            "business_rationale": "明确的合成测试窗口"},
        "sampling_method": {"method_code": "fixture_fixed_all", "description": "只测试结构", "frozen_at": _TIME},
        "exclusion_inventory": [{"source_object_ref": _ref(106), "reason_code": "development_partition"}],
        "contamination_check": {"checked_at": _TIME, "method": "explicit_fixture_groups",
            "model_output_used": False, "prior_evaluation_output_used": False, "status": "pass"},
        "near_duplicate_check": {"checked_at": _TIME, "counterpart_dataset_refs": [_ref(101)],
                                 "rules": _rules(), "status": "pass"},
        "total_sample_count": sample_count,
        "source_object_format_counts": {name: source_count if name == "pdf" else 0 for name in formats},
        "query_route_counts": {"hybrid": sample_count, "exact_identifier": 0},
        "authorization_state_counts": {"authorized": sample_count, "unauthorized": 0, "revoked": 0,
                                       "space_closed": 0, "access_state_unavailable": 0},
        "content_shape_counts": {"prose": sample_count, "table": 0, "mixed_structure": 0},
        "evidence_condition_counts": {"numeric": 0, "conflict": conflict_count}, "status": "fail",
        "failure_codes": sorted(failures), "qualified_at": _TIME,
    }, "qualification_digest")


def test_qualification_recomputes_original_counts_and_rejects_a_self_signed_pass() -> None:
    """自摘要只能证明对象未变，不能把一个实际 PDF 或一题写成达到全部下限。"""
    manifest = _manifest(_sample(), _atom(), basis="real")
    raw = _qualification(manifest)
    result = _load(manifest=manifest, qualification=raw)
    assert {"source_object_format_pdf_count_below_minimum", "source_object_format_png_count_below_minimum",
            "source_object_format_jpeg_count_below_minimum"} <= set(result.qualification_failure_codes)
    value = _object(raw)
    value["source_object_format_counts"] = {name: 10 for name in EVALUATION_COHORT_MEMBERS_V1["file_format"]}
    with pytest.raises(KnowledgeContractError, match="qualification_count_mismatch"):
        _load(manifest=manifest, qualification=_signed(value, "qualification_digest"))
    value = _object(raw)
    value.update({"status": "pass", "failure_codes": []})
    with pytest.raises(KnowledgeContractError, match="qualification_result_mismatch"):
        _load(manifest=manifest, qualification=_signed(value, "qualification_digest"))


def _conflicting_dataset(
    answer_status: str,
) -> tuple[bytes, dict[str, bytes], dict[str, bytes], EvaluationDatasetContextV1]:
    """同一冲突组绑定两份来源、两条互斥声明及两道改写题。"""
    sample = _object(_sample())
    scope = sample["scope_binding"]
    assert isinstance(scope, dict)
    scope["selected_source_refs"] = []
    sample.update({
        "expected_retrieval_status": "conflicting_evidence",
        "expected_retrieval_reason_code": "source_conflict_unresolved",
        "expected_answer_status": answer_status,
        "expected_answer_reason_code": (
            "source_conflict_unresolved" if answer_status == "conflicting_evidence" else "acceptable_evidence_bundle"
        ),
        "acceptable_evidence_bundles": [], "gold_generation_fixture": {"evidence_atom_refs": [_ref(5), _ref(15)]},
        "refusal_basis": None if answer_status == "sufficient" else {
            "expected_status": "conflicting_evidence", "expected_reason_code": "source_conflict_unresolved",
            "prohibited_output_categories": ["ordinary_success"],
            "allowed_safe_message_categories": ["conflict_explanation"],
        },
        "conflict_groups": [{
            "conflict_group_ref": _ref(50), "mutually_exclusive_claim_refs": [_ref(22), _ref(23)],
            "allowed_statuses": [answer_status], "required_explanation": "两个来源中的原始数值不一致",
        }],
        "relevance_grades": {_ref(5): 3, _ref(15): 3},
    })
    claims = sample["claims"]
    assert isinstance(claims, list) and isinstance(claims[0], dict)
    claims.append({**claims[0], "claim_ref": _ref(23), "normalized_claim": "原始互斥声明",
                   "required_evidence_atom_refs": [_ref(15)]})
    codes = sample["cohort_codes"]
    assert isinstance(codes, list)
    replacements = {
        "result_status:sufficient": f"result_status:{answer_status}",
        "source_state:current": "source_state:conflicting", "query_complexity:single_fact": "query_complexity:conflict",
    }
    replacement_codes: list[str] = []
    for code in codes:
        assert isinstance(code, str)
        replacement_codes.append(replacements.get(code, code))
    sample["cohort_codes"] = sorted(replacement_codes)
    first = _signed(sample, "sample_digest")
    second = _signed({**sample, "sample_ref": _ref(11), "query_text": "同一冲突事实的另一问法"}, "sample_digest")
    atom2 = _signed({**_object(_atom()), "evidence_atom_ref": _ref(15), "source_ref": _ref(12),
                     "source_version_ref": _ref(13), "material_ref": _ref(14)}, "evidence_atom_digest")
    manifest = _object(_manifest(first, _atom(), basis="real"))
    manifest["samples"] = [{"sample_ref": _ref(10), "sample_digest": _object(first)["sample_digest"]},
                           {"sample_ref": _ref(11), "sample_digest": _object(second)["sample_digest"]}]
    manifest["evidence_atoms"] = [
        {"evidence_atom_ref": _ref(5), "evidence_atom_digest": _object(_atom())["evidence_atom_digest"]},
        {"evidence_atom_ref": _ref(15), "evidence_atom_digest": _object(atom2)["evidence_atom_digest"]},
    ]
    cohort = manifest["cohort_inventory"]
    assert isinstance(cohort, dict)
    for members in cohort.values():
        assert isinstance(members, dict)
        for key, refs in members.items():
            if refs:
                members[key] = [_ref(10), _ref(11)]
    partition = manifest["split_and_near_duplicate_result"]
    assert isinstance(partition, dict)
    rows = partition["assignments"]
    assert isinstance(rows, list) and isinstance(rows[0], dict)
    rows[0]["source_object_refs"] = [_ref(6), _ref(16)]
    rows.append({**rows[0], "sample_ref": _ref(11)})
    context = replace(_context(), source_objects=(
        replace(_context().source_objects[0], conflict_group_ref=_ref(50)),
        EvaluationSourceObjectV1(_ref(16), _ref(12), _ref(13), (_ref(14),), "pdf", _ref(9), _ref(50),
                                 "version_evaluation", "sha256:" + "9" * 64, ("prose",)),
        _context().source_objects[1],
    ))
    manifest_raw = _signed(
        {**manifest, "source_dependencies_digest": context.source_dependencies_digest}, "dataset_identity_digest",
    )
    return manifest_raw, {_ref(10): first, _ref(11): second}, {_ref(5): _atom(), _ref(15): atom2}, context


@pytest.mark.parametrize("answer_status", ("conflicting_evidence", "sufficient"))
def test_repeated_questions_do_not_multiply_one_real_source_conflict_group(answer_status: str) -> None:
    """解释冲突可完成分析或保留未决状态，两道改写题仍只有一个真实冲突组。"""
    raw, samples, atoms, context = _conflicting_dataset(answer_status)
    result = load_evaluation_dataset_v1(
        raw, sample_objects=samples, evidence_atom_objects=atoms, expected_context=context,
        qualification_canonical_bytes=_qualification(raw, sample_count=2, source_count=2, conflict_count=1),
        counterpart_manifests=(_manifest(_sample(), _atom(), counterpart=True),),
    )
    assert "evidence_condition_conflict_count_below_minimum" in result.qualification_failure_codes
    assert len(result.samples) == 2


def test_edit_rejects_identical_claims_in_one_conflict_group() -> None:
    """原互斥声明改成相同文字时，编辑本身拒绝生成不可加载的修订。"""
    raw, samples, atoms, context = _conflicting_dataset("sufficient")
    prepared = prepare_evaluation_dataset_definition_v1(
        manifest_canonical_bytes=raw, sample_objects=samples, evidence_atom_objects=atoms,
        qualification_canonical_bytes=None, expected_context=context,
        source_preparations=tuple(EvaluationSourcePreparationV1(
            source.source_object_ref, source.source_version_ref, source.source_family_ref,
            source.source_object_digest, source.frozen_dataset_role) for source in context.source_objects),
        counterpart_manifests=(_manifest(_sample(), _atom(), counterpart=True),),
        counterpart_dataset_bindings=context.counterpart_dataset_bindings,
    )
    reference = next(item for item in prepared.definition.objects if item.object_ref == _ref(10))
    with pytest.raises(KnowledgeContractError, match="^evaluation_conflict_claims_not_distinct$"):
        revise_evaluation_sample_v1(prepared.definition, reference=reference, current_bytes=samples[_ref(10)],
            query_text="两份来源分别如何记载？", claim_edits={_ref(22): ("相同事实", ()), _ref(23): ("相同事实", ())},
            numeric_tuples=(), query_route=KnowledgeQueryRoute.HYBRID,
            query_complexity=(EvaluationQueryComplexityV1.CONFLICT,))


@pytest.mark.parametrize("grades", ({}, {_ref(5): 4}, {_ref(5): True}, {_ref(999): 3}))
def test_relevance_grades_are_original_per_sample_values(grades: dict[str, object]) -> None:
    """缺失、越界、布尔和未知原子等级不能从 required 或真实排名补出。"""
    sample = _signed({**_object(_sample()), "relevance_grades": grades}, "sample_digest")
    with pytest.raises(KnowledgeContractError, match="relevance_grade"):
        _load(sample=sample)


def test_source_dependencies_reject_replaced_content_identity() -> None:
    """资料依赖由实际原文件和关系计算；UUID 或无关摘要不能替代所采用的内容。"""
    context = _context()
    original = context.source_dependencies_digest
    source, *others = context.source_objects
    updated = replace(source, source_object_digest="sha256:" + sha256(b"revised document").hexdigest())
    revised = replace(context, source_objects=(updated, *others)).source_dependencies_digest
    assert revised != original
    for value in (_ref(7), revised):
        manifest = _signed({**_object(_manifest(_sample(), _atom())), "source_dependencies_digest": value},
                           "dataset_identity_digest")
        with pytest.raises(KnowledgeContractError, match="digest_invalid|source_dependencies"):
            _load(manifest=manifest)
    with pytest.raises(KnowledgeContractError, match="digest_invalid"):
        replace(source, source_object_digest=_ref(7))


@pytest.mark.parametrize("index", (0, 1))
def test_both_partition_assignments_match_independent_source_frozen_role(index: int) -> None:
    """当前与 counterpart 两侧都不能把原附件已冻结的开发资料移入验收。

    参数:
        index（int）表示当前侧或另一侧的原来源位置。
    """
    original = _context()
    sources = list(original.source_objects)
    role = "internal_development" if index == 0 else "version_evaluation"
    sources[index] = replace(sources[index], frozen_dataset_role=role)
    context = replace(original, source_objects=tuple(sources))
    sample = _object(_sample())
    scope = sample["scope_binding"]
    assert isinstance(scope, dict)
    scope["selected_source_refs"] = []
    raw = _signed(sample, "sample_digest")
    manifest = _signed({**_object(_manifest(raw, _atom())),
                        "source_dependencies_digest": context.source_dependencies_digest}, "dataset_identity_digest")
    with pytest.raises(KnowledgeContractError, match="frozen_split_mismatch"):
        _load(context=context, manifest=manifest, sample=raw)
