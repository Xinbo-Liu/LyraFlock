"""评测按对象读取与小型执行描述回归；外部内容读取为受控替身，不宣称真实四轴已通过。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.application.evaluation.dataset_context import (
    EvaluationDatasetContextReaderV1,
    EvaluationDatasetSessionV1,
    load_authorized_evaluation_dataset_v1,
)
from knowledge_base.evaluation.dataset import load_evaluation_dataset_v1
from knowledge_base.evaluation.dataset_assets import (
    EvaluationDatasetAssetsV1,
    EvaluationDatasetDefinitionV1,
    EvaluationObjectReferenceV1,
    prepare_evaluation_dataset_definition_v1,
)
from knowledge_base.evaluation.execution_input import (
    EVALUATION_INPUT_MAXIMUM_BYTES_V1,
    EvaluationAuthoritySourceV1,
    parse_evaluation_run_descriptor_v1,
)
from knowledge_base.ports.evaluation_storage import (
    EvaluationAuthorizedContentV1,
    EvaluationContentAccessV1,
    EvaluationDefinitionRepositoryPortV1,
)
from tests.unit.knowledge_base.evaluation import _evaluation_dataset_test_support as fixtures
from tests.unit.knowledge_base.evaluation._evaluation_aggregation_test_support import _target


def _input(definition: EvaluationDatasetDefinitionV1) -> dict[str, object]:
    """安装字段在解析测试留空；解析器不因此提供执行能力。"""
    return {"run_ref": fixtures._ref(700), "target_binding": fixtures._object(_target().canonical_bytes()),
            "dataset_ref": definition.dataset_ref, "definition_digest": definition.identity_digest,
            "authority_source": "workbench", "purpose": "version_evaluation", "execution_installation": {},
            "model_binding": fixtures._model_binding().to_canonical_object()}


def test_input_reads_frozen_definition_and_objects_through_existing_loader() -> None:
    """全部原字节和资格缺件保持准确；样本不经 stdin 传入，枚举不读正文。"""
    objects: dict[str, bytes] = {}
    definition = fixtures._stored_definition(objects)
    descriptor = parse_evaluation_run_descriptor_v1(canonical_json_bytes_v1(_input(definition)))
    descriptor.require_definition(definition)
    assert descriptor.authority_source is EvaluationAuthoritySourceV1.WORKBENCH
    assert not hasattr(descriptor, "execution_identity")
    reads: list[str] = []

    def read(ref: EvaluationObjectReferenceV1) -> bytes:
        reads.append(ref.object_ref)
        return objects[ref.content_digest]

    assets = EvaluationDatasetAssetsV1.open(definition, read)
    assert reads == [fixtures._ref(101)]  # 对照清单；样本正文尚未读取。
    assert tuple(assets.sample_objects) == (fixtures._ref(10),)
    assert reads == [fixtures._ref(101)]
    dataset = load_evaluation_dataset_v1(
        assets.manifest_canonical_bytes, sample_objects=assets.sample_objects,
        evidence_atom_objects=assets.evidence_atom_objects, qualification_canonical_bytes=None,
        expected_context=fixtures._context(), counterpart_manifests=assets.counterpart_manifests,
    )
    assert reads == [fixtures._ref(101), fixtures._ref(5), fixtures._ref(10)]
    assert dataset.qualification_failure_codes and dataset.samples[0].canonical_bytes == fixtures._sample()
    with pytest.raises(KnowledgeContractError, match="evaluation_input_definition_mismatch"):
        replace(descriptor, definition_digest="sha256:" + "f" * 64).require_definition(definition)


@pytest.mark.parametrize("field", ["samples", "evaluation_policy", "authority_configuration", "download_url"])
def test_execution_description_rejects_inline_content_and_external_selectors(field: str) -> None:
    """正文、配置或路径不能作为小型运行描述的旁路输入。"""
    value = _input(fixtures._stored_definition({}))
    value[field] = "unexpected"
    with pytest.raises(KnowledgeContractError, match="evaluation_input_fields_invalid"):
        parse_evaluation_run_descriptor_v1(canonical_json_bytes_v1(value))


def test_object_read_rechecks_authorization_and_does_not_reuse_cached_body() -> None:
    """第一次成功后撤权必须阻断下一次读取；篡改字节不能替换冻结内容。"""
    objects: dict[str, bytes] = {}
    definition = fixtures._stored_definition(objects)
    allowed = True

    def read(ref: EvaluationObjectReferenceV1) -> bytes:
        if not allowed:
            raise PermissionError("current_access_denied")
        return objects[ref.content_digest]

    assets = EvaluationDatasetAssetsV1.open(definition, read)
    assert assets.sample_objects[fixtures._ref(10)] == fixtures._sample()
    allowed = False
    with pytest.raises(PermissionError, match="current_access_denied"):
        _ = assets.sample_objects[fixtures._ref(10)]
    allowed = True
    sample_ref = next(item for item in definition.objects if item.object_ref == fixtures._ref(10))
    objects[sample_ref.content_digest] = canonical_json_bytes_v1({"sample_ref": sample_ref.object_ref})
    with pytest.raises(KnowledgeContractError, match="evaluation_object_content_mismatch"):
        _ = assets.sample_objects[fixtures._ref(10)]


def test_large_dataset_content_is_read_one_object_at_a_time(tmp_path: Path) -> None:
    """超过单次传输预算仍逐项归档，来源在读取后更新也保留已核验的证据原件。"""
    base = fixtures._object(fixtures._sample())
    base["query_text"] = "已确认标准事实" * 1000
    # UUID 与自摘要的编码长度固定，按完整样本字节数推算跨越输入预算需要的数量。
    sample_size = len(fixtures._signed(base, "sample_digest"))
    samples = {}
    for index in range(EVALUATION_INPUT_MAXIMUM_BYTES_V1 // sample_size + 1):
        ref = fixtures._ref(1000 + index)
        samples[ref] = fixtures._signed({**base, "sample_ref": ref}, "sample_digest")
    manifest = fixtures._object(fixtures._manifest(fixtures._sample(), fixtures._atom()))
    manifest["samples"] = [{"sample_ref": ref, "sample_digest": fixtures._object(raw)["sample_digest"]}
                           for ref, raw in samples.items()]
    cohorts, partition = manifest["cohort_inventory"], manifest["split_and_near_duplicate_result"]
    assert isinstance(cohorts, dict) and isinstance(partition, dict)
    for members in cohorts.values():
        for key, refs in members.items():
            members[key] = list(samples) if refs else []
    assignment = partition["assignments"][0]
    partition["assignments"] = [{**assignment, "sample_ref": ref} for ref in samples]
    original = fixtures._stored_definition({})
    atom = next(item for item in original.objects if item.object_ref == fixtures._ref(5))
    updated = fixtures._signed({**fixtures._object(fixtures._atom()), "content_identity_digest": "sha256:" + "d" * 64},
                               "evidence_atom_digest")

    class UpdatedSource(dict[str, bytes]):
        def __getitem__(self, ref: str) -> bytes:
            """模拟每次读取返回当时的资料修订。"""
            raw = super().__getitem__(ref)
            self[ref] = updated
            return raw

    prepared = prepare_evaluation_dataset_definition_v1(
        manifest_canonical_bytes=fixtures._signed(manifest, "dataset_identity_digest"),
        sample_objects=samples, evidence_atom_objects=UpdatedSource({atom.object_ref: fixtures._atom()}),
        qualification_canonical_bytes=None, source_preparations=original.source_preparations,
        counterpart_manifests=(), counterpart_dataset_bindings=(),
        expected_context=replace(fixtures._context(), counterpart_dataset_bindings=()),
    )
    assert prepared.objects[atom.content_digest] == fixtures._atom()
    definition = prepared.definition
    sizes = [len(raw) for raw in prepared.objects.values()]
    for digest, raw in prepared.objects.items():
        (tmp_path / digest[7:]).write_bytes(raw)
    assert sum(sizes) > EVALUATION_INPUT_MAXIMUM_BYTES_V1
    assert max(sizes) < EVALUATION_INPUT_MAXIMUM_BYTES_V1
    assert len(definition.canonical_bytes) < EVALUATION_INPUT_MAXIMUM_BYTES_V1
    assert len(canonical_json_bytes_v1(_input(definition))) < 4096
    reads: list[str] = []

    def read(ref: EvaluationObjectReferenceV1) -> bytes:
        reads.append(ref.object_ref)
        return (tmp_path / ref.content_digest[7:]).read_bytes()

    assets = EvaluationDatasetAssetsV1.open(definition, read)
    assert len(assets.sample_objects) == len(samples) and not reads
    for ref in assets.sample_objects:
        assert assets.sample_objects[ref] == samples[ref]
        assert reads == [ref]
        reads.clear()


def test_input_size_limit_is_checked_before_object_processing() -> None:
    """管道上限保留；规模通过对象引用处理。"""
    with pytest.raises(KnowledgeContractError, match="evaluation_input_size_invalid"):
        parse_evaluation_run_descriptor_v1(b" " * (EVALUATION_INPUT_MAXIMUM_BYTES_V1 + 1))


def test_async_sample_access_checks_current_grant_and_loaded_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """冻结资料只读一次。存储替身分别返回撤权、到期和不同内容身份，核对首次及后续使用。"""

    async def scenario() -> None:
        objects: dict[str, bytes] = {}
        definition = fixtures._stored_definition(objects)
        context = fixtures._context()
        now = datetime(2026, 1, 1, tzinfo=UTC)
        actor = CurrentUserAccessSnapshotV1("reader", "org", (), (), (), "session", now, now + timedelta(seconds=60),
                                            identity_source="workbench")
        operator = AsyncMock(return_value=actor)
        storage = AsyncMock(spec=EvaluationDefinitionRepositoryPortV1)
        monkeypatch.setattr(EvaluationDatasetContextReaderV1, "read", AsyncMock(return_value=context))

        async def read(*, reference: EvaluationObjectReferenceV1, **_kwargs: object) -> EvaluationAuthorizedContentV1:
            return EvaluationAuthorizedContentV1(objects[reference.content_digest], 1, actor.expires_at)

        async def open_session() -> EvaluationDatasetSessionV1:
            return await load_authorized_evaluation_dataset_v1(
                definition, storage, source_catalog=AsyncMock(), current_operator=operator, utc_now=lambda: now,
                scope=KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context=context.use_context),
            )

        storage.read_content.side_effect = read
        session = await open_session()
        sample, = session.dataset.samples
        reference = storage.read_content.await_args.kwargs["reference"]
        grant = EvaluationContentAccessV1(reference.content_digest, 1, actor.expires_at)
        storage.authorize_content.return_value = grant
        await session.authorize_sample(sample)
        storage.authorize_content.assert_awaited_once_with(
            space_ref=definition.space_ref, dataset_ref=definition.dataset_ref,
            definition_digest=definition.identity_digest, kind=reference.kind, object_ref=sample.sample_ref,
            actor=actor,
        )
        for authorization, body, error in (
            (replace(grant, access_expires_at=now), sample, "evaluation_object_unavailable"),
            (replace(grant, content_digest="sha256:" + "a" * 64), sample, "evaluation_sample_changed"),
            (grant, replace(sample, canonical_bytes=b"{}"), "evaluation_sample_changed"),
        ):
            storage.authorize_content.return_value = authorization
            with pytest.raises(KnowledgeContractError, match=error):
                await session.authorize_sample(body)
        storage.authorize_content.side_effect = PermissionError("current_access_denied")
        with pytest.raises(PermissionError, match="current_access_denied"):
            await session.authorize_sample(sample)
        reads = [call.kwargs["reference"] for call in storage.read_content.await_args_list]
        assert [item.kind.value for item in reads] == ["counterpart_manifest", "evidence_atom", "sample"]
        assert operator.await_count == len(reads) + storage.authorize_content.await_count == 8
        first = EvaluationAuthorizedContentV1(objects[reads[0].content_digest], 1, actor.expires_at)
        expired = EvaluationAuthorizedContentV1(objects[reads[1].content_digest], 1, now)
        for outcome, exception, code in (
            (PermissionError("current_access_denied"), PermissionError, "current_access_denied"),
            (expired, KnowledgeContractError, "evaluation_object_unavailable"),
        ):
            storage.read_content.reset_mock()
            storage.read_content.side_effect = [first, outcome]
            with pytest.raises(exception, match=code):
                await open_session()
            assert storage.read_content.await_count == 2

    asyncio.run(scenario())
