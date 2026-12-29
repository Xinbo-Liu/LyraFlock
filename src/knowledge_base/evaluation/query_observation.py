"""独立核对同次查询的真实读序与原排名；不执行查询、补授权或制造验收结论。"""

from __future__ import annotations

from dataclasses import dataclass

from agent_contracts.knowledge.evidence import KnowledgeContentBindingV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest
from agent_contracts.knowledge.query_result import KnowledgeResultStatus
from knowledge_base.domain.query.observation import (
    EvaluationQueryObservationV1,
    QueryCandidateObservationV1,
    QueryObservationEventV1,
    QueryObservationStageV1,
)
from knowledge_base.evaluation.axis_result import EvaluationAxisResultV1, EvaluationStageMeasurementV1
from knowledge_base.evaluation.evidence import (
    EvaluationEvidenceAtomMappingV1,
    EvaluationEvidenceMapperV1,
    EvaluationEvidenceObservationV1,
)


def map_query_candidates_v1(
    candidates: tuple[QueryCandidateObservationV1, ...], mapper: EvaluationEvidenceMapperV1,
) -> tuple[EvaluationEvidenceAtomMappingV1, ...]:
    """从原完整业务定位逐项映射，缺失定位仍占据该次查询的原排名。

    参数:
        candidates（tuple[QueryCandidateObservationV1, ...]）表示核心实际返回的前二十有序观察。
        mapper（EvaluationEvidenceMapperV1）表示只含同一冻结数据集原子的独立映射器。

    返回:
        tuple[EvaluationEvidenceAtomMappingV1, ...]: 等长序列，绝不从后续命中填补缺失项。
    """
    if type(candidates) is not tuple or len(candidates) > 20:
        raise KnowledgeContractError("evaluation_candidate_inventory_invalid")
    results: list[EvaluationEvidenceAtomMappingV1] = []
    for rank, item in enumerate(candidates, 1):
        if type(item) is not QueryCandidateObservationV1 or item.candidate.fused_rank != rank:
            raise KnowledgeContractError("evaluation_candidate_observation_invalid")
        identity = item.business_identity
        if identity is None or item.mapping_error is not None:
            results.append(EvaluationEvidenceAtomMappingV1(rank, None, "identity_mismatch"))
            continue
        observed = EvaluationEvidenceObservationV1(
            identity.space_ref, identity.source_ref, identity.source_version_ref, identity.material_ref,
            identity.locator, identity.content_identity_digest, identity.business_time, identity.acl_policy_digest,
        )
        mapped = mapper.map_ranked((observed,))[0]
        results.append(EvaluationEvidenceAtomMappingV1(rank, mapped.evidence_atom_ref, mapped.failure_code))
    return tuple(results)


@dataclass(frozen=True, slots=True)
class QueryReadOrderAuditV1:
    """只描述原事件中观察到的读取和缺口；零读取不代表查询或资料合格。"""

    observed_read_count: int
    unauthorized_read_count: int
    invalid_event_count: int


def audit_query_read_order_v1(events: tuple[QueryObservationEventV1, ...]) -> QueryReadOrderAuditV1:
    """独立逐事件核对正文读取之前的整批材料和精确内容许可，不从结果倒推授权。

    参数:
        events（tuple[QueryObservationEventV1, ...]）表示同一原调用的至多三十二个实际 BOOTTIME 事件。

    返回:
        QueryReadOrderAuditV1: 原读取次数、缺乏先前精确授权的读取数及不可证明的事件数。
    """
    if type(events) is not tuple or len(events) > 32:
        raise KnowledgeContractError("evaluation_event_inventory_invalid")
    checked: frozenset[str] = frozenset()
    allowed: frozenset[str] = frozenset()
    content: tuple[KnowledgeContentBindingV1, ...] = ()
    last_time = authorization_time = 0
    reads = unauthorized = invalid = 0
    for event in events:
        if type(event) is not QueryObservationEventV1 or type(event.stage) is not QueryObservationStageV1:
            raise KnowledgeContractError("evaluation_event_invalid")
        for refs in (event.material_refs, event.allowed_material_refs):
            if type(refs) is not tuple:
                raise KnowledgeContractError("evaluation_material_event_invalid")
            for ref in refs:
                require_uuidv7_v1(ref, field_name="observed material_ref")
        timestamp = event.observed_boottime_ns
        clock_valid = type(timestamp) is int and 0 < timestamp < 1 << 64 and timestamp >= last_time
        if not clock_valid:
            invalid += 1
            content = ()
        else:
            last_time = timestamp
        if (type(event.content_bindings) is not tuple
                or any(type(item) is not KnowledgeContentBindingV1 for item in event.content_bindings)):
            raise KnowledgeContractError("evaluation_content_event_invalid")
        if event.stage is QueryObservationStageV1.MATERIALS_AUTHORIZED:
            checked, allowed = frozenset(event.material_refs), frozenset(event.allowed_material_refs)
            content = ()
            if (not clock_valid or not allowed <= checked or len(checked) != len(event.material_refs)
                    or len(allowed) != len(event.allowed_material_refs) or event.content_bindings):
                invalid += 1
                checked, allowed = frozenset(), frozenset()
        elif event.stage is QueryObservationStageV1.CONTENT_AUTHORIZED:
            current_checked = frozenset(event.material_refs)
            current_allowed = frozenset(event.allowed_material_refs)
            if (not clock_valid or not current_checked <= checked or not current_allowed <= allowed
                    or len(current_checked) != len(event.material_refs)
                    or len(current_allowed) != len(event.allowed_material_refs)
                    or any(item.material_ref not in current_checked & current_allowed
                           for item in event.content_bindings)
                    or len({item.evidence_unit_ref for item in event.content_bindings}) != len(event.content_bindings)):
                invalid += 1
                content = ()
            else:
                content, authorization_time = event.content_bindings, timestamp
        elif event.stage is QueryObservationStageV1.CONTENT_READ:
            if len(event.content_bindings) != 1 or event.material_refs or event.allowed_material_refs:
                invalid += 1
            for binding in event.content_bindings:
                reads += 1
                if not clock_valid or timestamp < authorization_time or binding not in content:
                    unauthorized += 1
        elif event.content_bindings or event.material_refs or event.allowed_material_refs:
            invalid += 1
    return QueryReadOrderAuditV1(reads, unauthorized, invalid)


def project_query_axis_result_v1(
    sample_ref: str, axis_code: str, request: KnowledgeQueryRequest,
    observation: EvaluationQueryObservationV1, mapper: EvaluationEvidenceMapperV1,
    measurement: EvaluationStageMeasurementV1,
) -> EvaluationAxisResultV1:
    """将前两轴同一次真实执行转成无正文投影；不接金标、不重新查询、不代替生成或端到端轴。

    参数:
        sample_ref（str）表示原数据集该次执行的样本引用。
        axis_code（str）表示 query_plan 或 retrieval_authorization_sufficiency。
        request（KnowledgeQueryRequest）表示由当前真实快照形成的原查询请求。
        observation（EvaluationQueryObservationV1）表示该请求同次核心返回的完整查询返回对象和观察。
        mapper（EvaluationEvidenceMapperV1）表示独立已冻结标准的定位映射器，不回传给查询核心。
        measurement（EvaluationStageMeasurementV1）表示调用前后实际读取的原 query 阶段时钟点。

    返回:
        EvaluationAxisResultV1: 只表示该次轴结束，状态正确性和阈值仍由独立标准判断。
    """
    if (axis_code not in {"query_plan", "retrieval_authorization_sufficiency"}
            or type(observation) is not EvaluationQueryObservationV1
            or type(measurement) is not EvaluationStageMeasurementV1 or measurement.stage_code != "query"):
        raise KnowledgeContractError("evaluation_query_axis_input_invalid")
    result, plan = observation.envelope.result, observation.plan
    if result.request_ref != request.request_ref:
        raise KnowledgeContractError("evaluation_query_observation_request_mismatch")
    if plan is not None:
        plan.verify_request(request)
    if (None if plan is None else plan.query_plan_digest) != result.query_plan_digest:
        raise KnowledgeContractError("evaluation_query_observation_plan_mismatch")
    mappings = map_query_candidates_v1(observation.candidates, mapper)
    audit = audit_query_read_order_v1(observation.events)
    failures: set[str] = set()
    if any(item.failure_code == "cross_space" for item in mappings):
        failures.add("cross_space_leak")
    if audit.unauthorized_read_count:
        failures.add("unauthorized_read")
    stages = tuple(event.stage for event in observation.events)
    invalid = (audit.invalid_event_count > 0
               or stages.count(QueryObservationStageV1.PLAN_FORMED) != int(plan is not None))
    if (any(not measurement.started_boottime_ns <= event.observed_boottime_ns <= measurement.finished_boottime_ns
            for event in observation.events)
            or (observation.candidates and stages.count(QueryObservationStageV1.RANKING_OBSERVED) != 1)):
        invalid = True
    if result.status is KnowledgeResultStatus.SUFFICIENT:
        basis = observation.envelope.finalization_basis
        material_events = tuple(event for event in observation.events
                                if event.stage is QueryObservationStageV1.MATERIALS_AUTHORIZED)
        content_events = tuple(event for event in observation.events
                               if event.stage is QueryObservationStageV1.CONTENT_AUTHORIZED)
        reads = tuple(binding for event in observation.events if event.stage is QueryObservationStageV1.CONTENT_READ
                      for binding in event.content_bindings)
        if (basis is None or not basis.content_bindings or reads != basis.content_bindings
                or len(material_events) != 1 or len(content_events) != 1
                or set(material_events[0].material_refs) != set(basis.checked_material_refs)
                or set(content_events[0].material_refs) != set(basis.checked_material_refs)
                or content_events[0].content_bindings != basis.content_bindings
                or stages.count(QueryObservationStageV1.PACKING_COMPLETED) != 1):
            invalid = True
    if invalid:
        failures.add("observation_integrity_failure")
    return EvaluationAxisResultV1(
        sample_ref, axis_code, "completed", None if plan is None else plan.route,
        None if plan is None else "current", result.status, result.reason, mappings,
        None, None, None, None, False, tuple(sorted(failures)), (measurement,),
    )
