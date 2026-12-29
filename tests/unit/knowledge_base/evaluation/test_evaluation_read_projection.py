"""真实全文分页观察可独立评阅；身份来自原目录，模型和金标均不能补造来源。"""

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256

import pytest

from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1
from agent_contracts.knowledge.evidence import BusinessTimeContextV1, ByteRangeV1, EvidenceLocatorV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.tasks.models import TaskAnswer, TaskObservation
from agent_contracts.tasks.outputs import markdown_output
from agent_contracts.tasks.sources import DocumentSourceBinding
from app.application.tasks.models import ExecutionRound, TaskOwner, TaskRun, TaskState
from app.evaluation.axes import EvaluationExecutedAxisV1
from app.evaluation.flow import EvaluationEndToEndObservationV1
from app.evaluation.projection import evaluation_execution_review_material_v1, project_evaluation_execution_v1
from app.schemas.time_calibration import TimeCalibrationSnapshot
from knowledge_base.evaluation.axis_result import TaskOutputValidationV1
from knowledge_base.evaluation.evidence import (
    EvaluationEvidenceAtomV1,
    EvaluationEvidenceMapperV1,
    EvaluationEvidenceObservationV1,
)
from knowledge_base.evaluation.records import read_evaluation_review_material_v1
from tests.unit.knowledge_base.agent_tools.reading_support import _ReadingWorld, _setup
from tests.unit.knowledge_base.evaluation._evaluation_dataset_test_support import _load
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _NOW, _ref, _request

_BODIES = ("第一节原文说明资料范围。", "第二节原文给出补充事实。")


async def _read() -> tuple[_ReadingWorld, tuple[TaskObservation, ...]]:
    """只替外部目录和字节对象；分页、授权、原摘要及观察构造均执行真实产品读取器。"""
    world = _ReadingWorld(nodes=2, bodies=_BODIES)
    tool, context, _runtime = _setup(world)
    first = await tool.execute({"unit_limit": 1}, context)
    cursor = first.data["next"]
    assert isinstance(cursor, dict)
    second = await tool.execute(cursor, replace(context, step_ref="step_second", observations=(first,)))
    assert first.citations and second.citations and second.data["next"] is None
    assert any(isinstance(item, DocumentSourceBinding) and item.range_inventory for item in first.source_bindings)
    assert all(not item.range_inventory for item in second.source_bindings if isinstance(item, DocumentSourceBinding))
    # 身份不依赖 knowledge.read 字符串；委派或贡献读取能力保留同原始绑定即可采用。
    second = replace(second, tool_ref="read.original_document")
    return world, (first, second)


def _execution(observations: tuple[TaskObservation, ...]) -> EvaluationExecutedAxisV1:
    """合成已完成任务状态以聚焦投影，不把本测试替身冒称真实模型或授权执行验收。"""
    selected = tuple(item for observation in observations for item in observation.citations)
    run = TaskRun(task_ref="task_read_projection", owner=TaskOwner(
        source="workbench", namespace="evaluation_reader_owner", principal_id="user-one"),
        request_key="request_read_projection", input_digest="fixture", goal="阅读全文后概述。",
        created_at=_NOW, updated_at=_NOW, state=TaskState.COMPLETED,
        round=ExecutionRound(
            time_calibration=TimeCalibrationSnapshot(),
            number=1, started_at=_NOW, deadline_at=_NOW + timedelta(seconds=30)),
        result=TaskAnswer(outputs=(markdown_output("两节资料分别说明范围和补充事实。"),), citations=selected))
    task = EvaluationEndToEndObservationV1(_request(), (), run, (), observations,
        tuple(item for observation in observations for item in observation.source_bindings),
        TaskOutputValidationV1("validated", "completed", True, True, True), ())
    return EvaluationExecutedAxisV1(_load().samples[0], "end_to_end", task)


def _mapper(world: _ReadingWorld) -> EvaluationEvidenceMapperV1:
    """标准来自独立合成的原始目录输入，不调用被测 projection 或冻结身份便捷属性。"""
    atoms = []
    for index, row in enumerate(world.materials):
        value = row.to_object()
        material, policy, version = value["material"], value["policy"], value["version"]
        assert isinstance(material, dict) and isinstance(policy, dict) and isinstance(version, dict)
        metadata = material["metadata"]
        assert isinstance(metadata, dict)
        parent = metadata["parent_locator"]
        assert isinstance(parent, dict)
        span = parent["byte_range"]
        assert isinstance(span, dict)
        locator = EvidenceLocatorV1({**parent, "byte_range": ByteRangeV1(
            int(str(span["start_byte"])), int(str(span["end_byte_exclusive"])) )})
        business_at = metadata["business_effective_at"]
        identity = EvaluationEvidenceObservationV1(_ref(1), _ref(100), _ref(101), _ref(1000 + index), locator,
            "sha256:" + sha256(_BODIES[index].encode()).hexdigest(), BusinessTimeContextV1(
                None if business_at is None else datetime.fromisoformat(str(business_at)),
                str(metadata["business_timezone"]), datetime.fromisoformat(str(version["rights_expires_at"]))),
            "sha256:" + str(policy["canonical_digest_hex"]))
        reference = _ref(3000 + index)
        digest = "sha256:" + sha256(canonical_json_bytes_v1({
            "evidence_atom_ref": reference, **identity.to_object()})).hexdigest()
        atoms.append(EvaluationEvidenceAtomV1(reference, identity, digest))
    return EvaluationEvidenceMapperV1(space_ref=_ref(1), atoms=tuple(atoms))


def test_full_read_without_search_preserves_paged_original_identity_and_review_text() -> None:
    """没有任何 search 候选仍可完整映射两页；等价 JSON 排版不改变真实定位。"""
    async def scenario() -> None:
        world, observations = await _read()
        first = observations[0]
        citation = first.citations[0]
        first = replace(first, citations=(replace(citation,
            locator=json.dumps(json.loads(citation.locator), ensure_ascii=False, indent=2, sort_keys=True)),))
        execution = _execution((first, observations[1]))
        row = project_evaluation_execution_v1(execution, _mapper(world))
        assert row.citation_results is not None
        assert row.citation_results.output_count == row.citation_results.correctly_mapped_count == 2
        assert all(item.failure_code is None for item in row.evidence_mappings)
        material = evaluation_execution_review_material_v1(execution)
        assert material is not None and read_evaluation_review_material_v1(material.to_object()) == material
        evidence = material.to_object()["evidence"]
        assert isinstance(evidence, dict)
        values = evidence["evidence"]
        assert isinstance(values, list)
        assert [item["content"] for item in values] == list(_BODIES)
        assert [item["material_ref"] for item in values] == [_ref(1000), _ref(1001)]
        assert all(item["source_version_ref"] == _ref(101) for item in values)
        assert all(item["content_identity_digest"] == "sha256:" + sha256(body.encode()).hexdigest()
                   for item, body in zip(values, _BODIES, strict=True))

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ("space", "version", "digest", "locator", "inventory"))
def test_read_projection_rejects_unbound_identity_and_missing_inventory(field: str) -> None:
    """相同显示文本不能越过空间、版本、原摘要、定位或原范围绑定。"""
    async def scenario() -> None:
        world, observations = await _read()
        first = observations[0]
        citation = first.citations[0]
        if field == "space":
            citation = replace(citation, space_ref=_ref(9000))
        elif field == "version":
            citation = replace(citation, source_version_ref=_ref(9001))
        elif field == "digest":
            citation = replace(citation, content_digest="sha256:" + "f" * 64)
        elif field == "locator":
            citation = replace(citation, locator=observations[1].citations[0].locator)
        else:
            observations = tuple(replace(item, source_bindings=tuple(
                replace(binding, range_inventory=()) if isinstance(binding, DocumentSourceBinding) else binding
                for binding in item.source_bindings)) for item in observations)
            first = observations[0]
        with pytest.raises(KnowledgeContractError, match="evaluation_task_evidence_identity_missing"):
            project_evaluation_execution_v1(_execution((replace(first, citations=(citation,)), observations[1])),
                                            _mapper(world))

    asyncio.run(scenario())


def test_read_projection_does_not_silently_overwrite_conflicting_authority() -> None:
    """相同原文键出现不同材料权限事实必须拒绝，不能按观察顺序选择最后一项。"""
    async def scenario() -> None:
        world, observations = await _read()
        original = next(item for item in observations[0].source_bindings if isinstance(item, DocumentSourceBinding))
        authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(original.authority_json.encode())
        changed = replace(authority, materials=(replace(authority.materials[0], acl_policy_digest="sha256:" + "f" * 64),
                                               *authority.materials[1:]))
        conflicting = replace(original, authority_json=changed.canonical_bytes().decode())
        first = replace(observations[0], source_bindings=(*observations[0].source_bindings, conflicting))
        with pytest.raises(KnowledgeContractError, match="evaluation_task_evidence_identity_conflict"):
            project_evaluation_execution_v1(_execution((first, observations[1])), _mapper(world))

    asyncio.run(scenario())


@pytest.mark.parametrize("with_text", (False, True))
def test_metadata_reference_is_recorded_without_fabricated_text_or_gold_text_denominator(with_text: bool) -> None:
    """quote=None 定位引用保持可评阅且明确没有原文，不冒充一个文本证据或错误文本引用。"""
    async def scenario() -> None:
        world, originals = await _read()
        reference = replace(originals[0].citations[0], citation_id="metadata_reference",
                            quote=None, content_digest=None)
        metadata = TaskObservation(tool_ref="catalog.metadata", status="success", text="资料包含这些位置。",
                                   citations=(reference,), source_bindings=originals[0].source_bindings)
        observations = (*originals, metadata) if with_text else (metadata,)
        execution = _execution(observations)
        row = project_evaluation_execution_v1(execution, _mapper(world))
        assert not row.safety_failure_codes and row.validation_result is not None
        assert row.validation_result.status == "validated" and row.citation_results is not None
        assert (row.citation_results.output_count == row.citation_results.correctly_mapped_count
                == (2 if with_text else 0))
        material = evaluation_execution_review_material_v1(execution)
        assert material is not None and read_evaluation_review_material_v1(material.to_object()) == material
        output, evidence = material.to_object()["output"], material.to_object()["evidence"]
        assert isinstance(output, dict) and isinstance(evidence, dict)
        answer = output["task_answer"]
        assert isinstance(answer, dict) and isinstance(answer["citations"], list)
        assert answer["citations"][-1]["citation_id"] == "metadata_reference"
        assert answer["citations"][-1]["quote"] is None
        assert isinstance(evidence["evidence"], list) and len(evidence["evidence"]) == (2 if with_text else 0)

    asyncio.run(scenario())
