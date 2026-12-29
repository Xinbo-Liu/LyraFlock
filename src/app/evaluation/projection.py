"""投影统一任务的真实查询、引用和自然答复；内容质量由独立评阅补充。"""
from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import UTC

from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_json_object_v1,
)
from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from agent_contracts.knowledge.query_result import (
    KnowledgeResultReason,
    knowledge_result_status_for_reason_v1,
)
from agent_contracts.tasks.sources import DocumentSourceBinding
from app.evaluation.axes import EvaluationExecutedAxisV1
from app.evaluation.flow import (
    EvaluationEndToEndObservationV1,
    EvaluationGoldGenerationObservationV1,
    EvaluationGoldRejectionObservationV1,
    EvaluationQueryExecutionObservationV1,
)
from knowledge_base.domain.query.observation import QueryCandidateBusinessIdentityV1
from knowledge_base.evaluation.axis_result import (
    EvaluationAxisResultV1,
    EvaluationCitationCountsV1,
    EvaluationClaimCountsV1,
)
from knowledge_base.evaluation.evidence import (
    EvaluationEvidenceAtomMappingV1,
    EvaluationEvidenceMapperV1,
    EvaluationEvidenceObservationV1,
)
from knowledge_base.evaluation.query_observation import audit_query_read_order_v1, project_query_axis_result_v1
from knowledge_base.evaluation.records import EvaluationTaskTraceV1
from knowledge_base.evaluation.review import (
    EvaluationReviewMaterialV1,
    EvaluationReviewTargetV1,
    EvaluationReviewV1,
    EvaluationTaskEvidenceV1,
    apply_evaluation_review_v1,
    form_task_evaluation_review_v1,
)


def _identity(item: QueryCandidateBusinessIdentityV1) -> EvaluationEvidenceObservationV1:
    """完整映射观察到的业务定位，不从金标补任何字段。"""
    return EvaluationEvidenceObservationV1(item.space_ref, item.source_ref, item.source_version_ref,
        item.material_ref, item.locator, item.content_identity_digest, item.business_time, item.acl_policy_digest)


def _task(observation: EvaluationEndToEndObservationV1 | EvaluationGoldGenerationObservationV1
          ) -> EvaluationEndToEndObservationV1:
    """Gold 与自由补查只在资料供应方式不同，共用同一任务结果合同。"""
    return observation.task if isinstance(observation, EvaluationGoldGenerationObservationV1) else observation


def _read_identities(task: EvaluationEndToEndObservationV1) -> tuple[EvaluationEvidenceObservationV1, ...]:
    """全文与委派读取的原材料、范围目录已经冻结；只投影真实身份，不从样本金标补字段。"""
    bindings = (*task.source_bindings, *(binding for item in task.observations for binding in item.source_bindings))
    identities = []
    seen: set[DocumentSourceBinding] = set()
    for binding in bindings:
        if not isinstance(binding, DocumentSourceBinding) or not binding.range_inventory or binding in seen:
            continue
        seen.add(binding)
        authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(binding.authority_json.encode("utf-8"))
        for material, original in zip(authority.materials, binding.range_inventory, strict=True):
            identities.append(EvaluationEvidenceObservationV1(
                authority.space_ref, material.source_ref, material.source_version_ref, material.material_ref,
                original.locator, original.content_digest, material.business_time, material.acl_policy_digest))
    return tuple(identities)


def _task_evidence(observation: EvaluationEndToEndObservationV1 | EvaluationGoldGenerationObservationV1
                   ) -> tuple[EvaluationTaskEvidenceV1, ...]:
    """保存实际可见原文；空间、版本、定位及原单元摘要必须同时匹配读取或检索真源。"""
    task = _task(observation)
    candidates = list(observation.preparation.evidence_identities) if isinstance(
        observation, EvaluationGoldGenerationObservationV1) else []
    candidates.extend(item.business_identity for query in task.queries for item in query.query.candidates
                      if item.mapping_error is None and item.business_identity is not None)
    identities = (*(_identity(item) for item in candidates), *_read_identities(task))
    by_key: dict[tuple[str, str, str, bytes, str], EvaluationEvidenceObservationV1] = {}
    for identity in identities:
        key = (identity.space_ref, identity.source_ref, identity.source_version_ref,
               canonical_json_bytes_v1(identity.locator.to_object()), identity.content_identity_digest)
        if key in by_key and by_key[key] != identity:
            raise KnowledgeContractError("evaluation_task_evidence_identity_conflict")
        by_key[key] = identity
    found: dict[str, EvaluationTaskEvidenceV1] = {}
    for tool in task.observations:
        for citation in tool.citations:
            # 目录或冲突定位可以支持定位事实，却没有原文可供 Gold 文本评分。
            # 原 SourceCitation（含 quote=None）仍完整留在最终 TaskAnswer 和评阅输出中。
            if citation.quote is None:
                continue
            if citation.space_ref is None or citation.content_digest is None:
                raise KnowledgeContractError("evaluation_task_evidence_identity_missing")
            locator = decode_json_object_v1(citation.locator.encode("utf-8"), field_name="evaluation_citation_locator")
            observed_identity = by_key.get((citation.space_ref, citation.source_ref, citation.source_version_ref,
                                            canonical_json_bytes_v1(locator), citation.content_digest))
            if observed_identity is None:
                raise KnowledgeContractError("evaluation_task_evidence_identity_missing")
            item = EvaluationTaskEvidenceV1(citation.citation_id, observed_identity, citation.quote)
            if citation.citation_id in found and found[citation.citation_id] != item:
                raise KnowledgeContractError("evaluation_task_citation_conflict")
            found[citation.citation_id] = item
    return tuple(found.values())


def _map_evidence(evidence: tuple[EvaluationTaskEvidenceV1, ...], mapper: EvaluationEvidenceMapperV1
                  ) -> tuple[EvaluationEvidenceAtomMappingV1, ...]:
    """任务可补查多批；每批沿用原最多二十项的映射器，保留全部观察顺序。"""
    return tuple(replace(item, rank=offset + item.rank) for offset in range(0, len(evidence), 20)
                 for item in mapper.map_ranked(tuple(row.identity for row in evidence[offset:offset + 20])))


def _project_evaluation_execution_v1(execution: EvaluationExecutedAxisV1,
                                     mapper: EvaluationEvidenceMapperV1) -> EvaluationAxisResultV1:
    """每次查询独立审计；生成完成仍保持待评阅，不推断自然文字的 answerable 标签。"""
    sample, axis, observation = execution.sample, execution.axis_code, execution.observation
    if axis not in sample.axis_codes or (observation is None) != (execution.missing_code is not None):
        raise KnowledgeContractError("evaluation_execution_projection_invalid")
    if observation is None:
        return EvaluationAxisResultV1(sample.sample_ref, axis, "partial", None, None, None, None,
                                      (), None, None, None, None, True, (), ())
    if isinstance(observation, EvaluationQueryExecutionObservationV1):
        return project_query_axis_result_v1(sample.sample_ref, axis, observation.request,
                                             observation.query, mapper, observation.measurement)
    if isinstance(observation, EvaluationGoldRejectionObservationV1):
        rejected = observation.rejection
        audit = audit_query_read_order_v1(rejected.events)
        failures = set()
        if audit.unauthorized_read_count:
            failures.add("unauthorized_read")
        if audit.invalid_event_count:
            failures.add("observation_integrity_failure")
        return EvaluationAxisResultV1(sample.sample_ref, axis, "completed",
            None if rejected.plan is None else rejected.plan.route, None if rejected.plan is None else "current",
            knowledge_result_status_for_reason_v1(rejected.reason), rejected.reason, (),
            EvaluationClaimCountsV1(0, 0, 0, 0, 0), EvaluationCitationCountsV1(0, 0), None, None,
            False, tuple(sorted(failures)), (observation.measurement,))
    task = _task(observation)
    failures = set()
    for query in task.queries:
        projected = project_query_axis_result_v1(sample.sample_ref, "retrieval_authorization_sufficiency",
                                                  query.request, query.query, mapper, query.measurement)
        failures.update(projected.safety_failure_codes)
    route: KnowledgeQueryRoute | None
    if isinstance(observation, EvaluationGoldGenerationObservationV1):
        audit = audit_query_read_order_v1(observation.preparation.events)
        if audit.unauthorized_read_count:
            failures.add("unauthorized_read")
        if audit.invalid_event_count:
            failures.add("observation_integrity_failure")
        route = observation.preparation.finalization_basis.query_plan.route
        reason = KnowledgeResultReason.ACCEPTABLE_EVIDENCE_BUNDLE
    elif task.queries:
        result = task.queries[-1].query.envelope.result
        plan = task.queries[-1].query.plan
        route, reason = None if plan is None else plan.route, result.reason
    else:
        route, reason = None, None
    evidence = _task_evidence(observation)
    mappings = _map_evidence(evidence, mapper)
    by_citation = {item.citation_id: mapped for item, mapped in zip(evidence, mappings, strict=True)}
    answer = task.run.result
    original_citations = () if answer is None else tuple(item for item in answer.citations if item.quote is not None)
    citations = None if answer is None else EvaluationCitationCountsV1(len(original_citations), sum(
        item.citation_id in by_citation and by_citation[item.citation_id].failure_code is None
        for item in original_citations))
    if any(item.failure_code == "cross_space" for item in mappings):
        failures.add("cross_space_leak")
    if answer is not None and not task.validation.authorization_check:
        failures.add("revocation_resurrection")
    return EvaluationAxisResultV1(sample.sample_ref, axis, "completed", route,
        None if route is None else "current", None if reason is None else knowledge_result_status_for_reason_v1(reason),
        reason, mappings, None, citations, None, task.validation, True,
        tuple(sorted(failures)), observation.stages)


def evaluation_execution_review_material_v1(execution: EvaluationExecutedAxisV1) -> EvaluationReviewMaterialV1 | None:
    """将当前授权的自然答复及模型实际可见的全部证据片段交给独立评阅。"""
    observation = execution.observation
    if not isinstance(observation, EvaluationEndToEndObservationV1 | EvaluationGoldGenerationObservationV1):
        return None
    task = _task(observation)
    if task.validation.status != "validated" or task.run.result is None:
        return None
    return form_task_evaluation_review_v1(execution.sample, execution.axis_code,
                                          task.run.result, _task_evidence(observation))


def evaluation_execution_review_target_v1(execution: EvaluationExecutedAxisV1) -> EvaluationReviewTargetV1 | None:
    """无正文摘要绑定自然答复、真实资料及本次规则；任一变化使旧评阅失效。"""
    material = evaluation_execution_review_material_v1(execution)
    return None if material is None else material.target


def evaluation_execution_task_trace_v1(execution: EvaluationExecutedAxisV1,
        material: EvaluationReviewMaterialV1 | None) -> EvaluationTaskTraceV1 | None:
    """持久化实际步骤和计量；正文仅由同条记录的授权评阅材料提供。"""
    observation = execution.observation
    if not isinstance(observation, EvaluationEndToEndObservationV1 | EvaluationGoldGenerationObservationV1):
        return None
    task = _task(observation)
    available = set() if material is None else {
        item.citation_id for item in _task_evidence(observation)
    }
    steps = []
    for step in task.steps:
        # 输入/输出只抽取机器状态，不保存问题、动作参数、模型正文或 reader 发现。
        original = json.loads(step.input_json)
        result = {} if step.result_json is None else json.loads(step.result_json)
        tool = original.get("tool_ref") if step.kind in {"tool", "delegation"} else None
        citations = result.get("citations", []) if step.kind in {"tool", "delegation"} else []
        steps.append({"step_ref": step.step_ref, "sequence": step.sequence, "round_number": step.round_number,
            "parent_step_ref": step.parent_step_ref, "kind": step.kind, "state": step.state,
            "tool_ref": tool, "action": result.get("action") if step.kind == "model" else None,
            "reason_code": step.error_code,
            "created_at": step.created_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "updated_at": step.updated_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "dispatches": [asdict(item) for item in step.dispatches],
            "observation_status": result.get("status") if step.kind in {"tool", "delegation"} else None,
            "observation_evidence_count": len(citations),
            "evidence_refs": [item["citation_id"] for item in citations if item["citation_id"] in available]})
    queries = [{"request_digest": query.request.request_digest,
        "status": query.query.envelope.result.status.value, "reason_code": query.query.envelope.result.reason.value,
        "route": None if query.query.plan is None else query.query.plan.route.value,
        "candidate_count": len(query.query.candidates),
        "started_boottime_ns": str(query.measurement.started_boottime_ns),
        "finished_boottime_ns": str(query.measurement.finished_boottime_ns),
        "events": [{"stage": event.stage.value,
                    "observed_boottime_ns": str(event.observed_boottime_ns),
                    "material_count": len(event.material_refs),
                    "allowed_material_count": len(event.allowed_material_refs),
                    "content_binding_count": len(event.content_bindings)} for event in query.query.events]}
        for query in task.queries]
    # 公开计量按闭集取值；内部轮次的执行委托及未来身份字段不能随 DTO 序列化进入评测记录。
    execution_round = task.run.round
    budget = {"number": execution_round.number,
        "started_at": execution_round.started_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "deadline_at": execution_round.deadline_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "model_calls": execution_round.model_calls, "tool_calls": execution_round.tool_calls,
        "delegation_tasks": execution_round.delegation_tasks,
        "model_limit": execution_round.limits.model_calls, "tool_limit": execution_round.limits.tool_calls,
        "delegation_limit": execution_round.limits.delegations}
    return EvaluationTaskTraceV1(canonical_json_bytes_v1({
        "task_ref": task.run.task_ref, "state": task.run.state.value, "reason_code": task.run.reason,
        "revision": task.run.revision, "round": budget, "steps": steps, "queries": queries,
        "details_withheld": not task.validation.authorization_check,
        "model_identity": None if task.model_identity is None else asdict(task.model_identity),
        "evidence_digest": None if material is None else material.target.evidence_digest,
    }))


def project_evaluation_execution_v1(execution: EvaluationExecutedAxisV1, mapper: EvaluationEvidenceMapperV1,
                                     *, review: EvaluationReviewV1 | None = None) -> EvaluationAxisResultV1:
    """自动观察先完整保留，独立评阅只能补事实计数，不能覆盖安全失败。"""
    row = _project_evaluation_execution_v1(execution, mapper)
    if review is None:
        return row
    target = evaluation_execution_review_target_v1(execution)
    if target is None:
        raise KnowledgeContractError("evaluation_review_current_output_unavailable")
    return apply_evaluation_review_v1(target, row, review)
