"""防止结束聚合漏掉原计划样本、吞掉安全事实或给缺输出补出正确分母。"""

import asyncio
from dataclasses import replace

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from knowledge_base.evaluation.axis_result import (
    EvaluationAxisResultV1,
    EvaluationClaimCountsV1,
    EvaluationStageMeasurementV1,
    require_complete_axis_inventory_v1,
)
from knowledge_base.evaluation.evidence import EvaluationEvidenceAtomMappingV1, EvaluationEvidenceMapperV1
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1
from knowledge_base.evaluation.query_observation import project_query_axis_result_v1
from tests.unit.knowledge_base.query import _knowledge_query_service_test_support as query_fixtures

_SAMPLE = "019f0000-0000-7000-8000-000000000001"


def _result(axis: str) -> EvaluationAxisResultV1:
    """明确无实际观察的测试投影只验证库存，不能代表一个已通过的真实评测。"""
    return EvaluationAxisResultV1(
        _SAMPLE, axis, "completed", None, None, None, None, (), None, None, None, None, True, (), (),
    )


@pytest.mark.parametrize("fault", ["missing", "duplicate", "partial", "unexpected_sample"])
def test_aggregation_requires_every_original_sample_axis_once(fault: str) -> None:
    """缺行、重复运行、半途结果和额外样本都不能变成完整四轴聚合。

    参数:
        fault（str）表示注入原执行库存的确定错误。
    """
    results = tuple(_result(axis) for axis in EVALUATION_AXES_V1)
    planned = {_SAMPLE: EVALUATION_AXES_V1}
    require_complete_axis_inventory_v1(planned, results)
    if fault == "missing":
        results = results[:-1]
    elif fault == "duplicate":
        results += (results[0],)
    elif fault == "partial":
        results = (replace(results[0], completion_state="partial"), *results[1:])
    else:
        results = (replace(results[0], sample_ref="019f0000-0000-7000-8000-000000000002"), *results[1:])
    with pytest.raises(KnowledgeContractError, match="evaluation_axis_"):
        require_complete_axis_inventory_v1(planned, results)


def test_axis_keeps_missing_output_and_cannot_omit_observed_safety_failures() -> None:
    """缺输出保持 null；跨空间与未支持事实必须保留硬失败，不能只藏在计数或排名中。"""
    result = _result("end_to_end")
    projected = result.to_object()
    assert projected["required_output_missing"] is True
    assert all(projected[key] is None for key in ("claim_results", "citation_results", "numeric_results"))
    mapping = (EvaluationEvidenceAtomMappingV1(1, None, "cross_space"),)
    with pytest.raises(KnowledgeContractError, match="safety_failure_omitted"):
        replace(result, evidence_mappings=mapping)
    counts = EvaluationClaimCountsV1(1, 0, 1, 3, 0)
    with pytest.raises(KnowledgeContractError, match="safety_failure_omitted"):
        replace(result, claim_results=counts)
    observed = replace(result, claim_results=counts, evidence_mappings=mapping,
                       safety_failure_codes=("cross_space_leak", "unsupported_claim"))
    assert observed.to_object()["claim_results"] == {
        "output_factual_count": 1, "fully_supported_count": 0, "unsupported_count": 1,
        "citation_required_count": 3, "correctly_cited_required_count": 0,
    }


def test_stage_observation_preserves_large_nanoseconds_and_rejects_overlapping_stages() -> None:
    """原时钟点不得浮点舍入；同样本顺序执行的阶段不能重叠或逆序。"""
    start = (1 << 53) + 1
    query = EvaluationStageMeasurementV1("query", start, start + 5)
    assert query.to_object()["started_boottime_ns"] == str(start)
    result = _result("end_to_end")
    with pytest.raises(KnowledgeContractError, match="stage_inventory_invalid"):
        replace(result, stage_measurements=(query, EvaluationStageMeasurementV1("generation", start + 4, start + 8)))
    with pytest.raises(KnowledgeContractError, match="stage_inventory_invalid"):
        replace(result, stage_measurements=(query, query))
    actual = replace(
        result, stage_measurements=(query, EvaluationStageMeasurementV1("generation", start + 5, start + 8)),
    )
    assert actual.to_object()["resource_measurements"] == []


def test_multistep_evidence_inventory_is_not_capped_by_obsolete_runtime_defaults() -> None:
    """多批任务超过旧 960 项仍保留完整顺序，单查询轴的二十项边界不变。"""
    mappings = tuple(EvaluationEvidenceAtomMappingV1(index, None, "cross_space") for index in range(1, 3841))
    result = replace(_result("end_to_end"), evidence_mappings=mappings, safety_failure_codes=("cross_space_leak",))
    assert len(result.evidence_mappings) == 3840
    with pytest.raises(KnowledgeContractError, match="mapping_inventory_invalid"):
        replace(result, axis_code="query_plan")


def test_query_projection_uses_original_execution_and_detects_missing_read_events() -> None:
    """执行一次真实查询核心；删去实际读取事件不能靠成功查询返回对象补证，更不能提前完成端到端轴。"""
    from knowledge_base.application.query.core import QueryExecutionCoreV1
    from knowledge_base.application.query.observation import QueryObservationCollectorV1
    from knowledge_base.domain.query.observation import QueryObservationStageV1
    from knowledge_base.domain.query.rules import qualified_identifier_text_v1

    world = query_fixtures._World(count=2)
    text = qualified_identifier_text_v1("DOC-123456", "公开来源2", "2026版")
    assert text is not None
    request = query_fixtures._request(text)
    core = QueryExecutionCoreV1(
        catalog=world, index=world, verification=world, tokenizer=world, content=world, numeric=world,
        boottime_ns=lambda: 1_000_000_000, utc_now=lambda: query_fixtures._NOW,
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    collector = QueryObservationCollectorV1()
    observation = collector.finish(asyncio.run(core.query(request, observation=collector)))
    mapper = EvaluationEvidenceMapperV1(space_ref=query_fixtures._ref(1), atoms=())
    measurement = EvaluationStageMeasurementV1("query", 999_999_999, 1_000_000_001)
    axis = "retrieval_authorization_sufficiency"
    actual = project_query_axis_result_v1(_SAMPLE, axis, request, observation, mapper, measurement)
    assert not actual.safety_failure_codes and len(actual.evidence_mappings) == 1
    assert query_fixtures._BODY not in str(actual.to_object())
    assert actual.validation_result is None and actual.claim_results is None
    basis = observation.envelope.finalization_basis
    assert basis is not None and len(basis.checked_material_refs) == 2 and len(basis.content_bindings) == 1
    narrowed = replace(observation, events=tuple(
        replace(event, material_refs=(basis.content_bindings[0].material_ref,),
                allowed_material_refs=(basis.content_bindings[0].material_ref,))
        if event.stage in {QueryObservationStageV1.MATERIALS_AUTHORIZED, QueryObservationStageV1.CONTENT_AUTHORIZED}
        else event for event in observation.events
    ))
    incomplete = project_query_axis_result_v1(_SAMPLE, axis, request, narrowed, mapper, measurement)
    assert incomplete.safety_failure_codes == ("observation_integrity_failure",)
    lost = replace(observation, events=tuple(event for event in observation.events
                                            if event.stage is not QueryObservationStageV1.CONTENT_READ))
    result = project_query_axis_result_v1(_SAMPLE, axis, request, lost, mapper, measurement)
    assert result.safety_failure_codes == ("observation_integrity_failure",)
    with pytest.raises(KnowledgeContractError, match="request_mismatch"):
        project_query_axis_result_v1(
            _SAMPLE, axis, replace(request, request_ref=query_fixtures._ref(91)), observation, mapper, measurement,
        )
    with pytest.raises(KnowledgeContractError, match="axis_input_invalid"):
        project_query_axis_result_v1(_SAMPLE, "end_to_end", request, observation, mapper, measurement)
