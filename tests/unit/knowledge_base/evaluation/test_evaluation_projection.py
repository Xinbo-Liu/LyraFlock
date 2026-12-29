"""原应用生成与引用计划的结果投影回归；目录、权威、模型及标准均为明确合成输入。"""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from unittest.mock import AsyncMock, patch

import pytest

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from app.application.auth.task_identity_models import (
    TaskOperationExecutionGrant,
    TaskWorkbenchExecutionGrant,
    TaskWorkbenchIdentityReference,
)
from app.application.tasks.models import ExecutionRound, TaskOwner, TaskRun
from app.evaluation.axes import EvaluationExecutedAxisV1
from app.evaluation.flow import (
    EvaluationEndToEndObservationV1,
    EvaluationGoldGenerationObservationV1,
    EvaluationQueryExecutionObservationV1,
)
from app.evaluation.projection import (
    evaluation_execution_review_material_v1,
    evaluation_execution_review_target_v1,
    evaluation_execution_task_trace_v1,
    project_evaluation_execution_v1,
)
from app.infrastructure.postgres import PostgresDatabase
from knowledge_base.application.control.evaluation import (
    EvaluationFinalizationV1,
    EvaluationReviewedRunV1,
    finalize_evaluation_run_v1,
    read_evaluation_reviewed_run_v1,
)
from knowledge_base.application.evaluation.dataset_context import EvaluationDatasetSessionV1
from knowledge_base.domain.governance.management_access_context import ManagementRoleV1, management_scope_refs_v1
from knowledge_base.domain.query.observation import (
    QueryCandidateBusinessIdentityV1,
    QueryObservationEventV1,
    QueryObservationStageV1,
)
from knowledge_base.evaluation.axis_result import (
    EvaluationClaimCountsV1,
    EvaluationNumericCountsV1,
    EvaluationStageMeasurementV1,
)
from knowledge_base.evaluation.ending import EvaluationExecutionReceiptV1, EvaluationRunResourceObservationV1
from knowledge_base.evaluation.evidence import (
    EvaluationEvidenceAtomV1,
    EvaluationEvidenceMapperV1,
    EvaluationEvidenceObservationV1,
)
from knowledge_base.evaluation.records import (
    EvaluationRecordedAxisV1,
    EvaluationTaskTraceV1,
    evaluation_axis_record_v1,
    read_evaluation_axis_record_v1,
    read_evaluation_review_material_v1,
    read_evaluation_review_v1,
)
from knowledge_base.evaluation.review import EvaluationReviewV1
from knowledge_base.ports.evaluation_storage import (
    EvaluationAuthorizedAxisV1,
    EvaluationAxisSummaryV1,
    EvaluationDefinitionRepositoryPortV1,
    EvaluationRunRecordV1,
    EvaluationRunRepositoryPortV1,
)
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _uuid
from tests.unit.knowledge_base.evaluation._evaluation_aggregation_test_support import _policy, _target
from tests.unit.knowledge_base.evaluation._evaluation_dataset_test_support import _load, _stored_definition
from tests.unit.knowledge_base.evaluation._evaluation_end_to_end_test_support import (
    _Authority,
    _EvaluationQuery,
    _GoldQuery,
    _task_flow,
    _TaskGateway,
)
from tests.unit.knowledge_base.evaluation.test_evaluation_read_projection import _execution


class _ExtendedInternalRound(ExecutionRound):
    """合成未来内部状态字段；测试公开投影不依赖已知私有字段的逐项删除。"""

    private_runtime_state: dict[str, str]


def _mapper(identities: tuple[QueryCandidateBusinessIdentityV1, ...]) -> EvaluationEvidenceMapperV1:
    """从本测试独立合成目录形成标准；不读取被测轴的通过结论。"""
    atoms = []
    for index, item in enumerate(identities):
        expected = EvaluationEvidenceObservationV1(
            item.space_ref, item.source_ref, item.source_version_ref, item.material_ref, item.locator,
            item.content_identity_digest, item.business_time, item.acl_policy_digest,
        )
        ref = _uuid(200 + index)
        digest = "sha256:" + sha256(canonical_json_bytes_v1({
            "evidence_atom_ref": ref, **expected.to_object(),
        })).hexdigest()
        atoms.append(EvaluationEvidenceAtomV1(ref, expected, digest))
    return EvaluationEvidenceMapperV1(space_ref=_uuid(1), atoms=tuple(atoms))


async def _verify_saved_review_resume(record: EvaluationRecordedAxisV1, review: EvaluationReviewV1) -> None:
    """同一原观察跨页接续评阅；存储替身不持有模型或查询资源。"""
    dataset, definition = _load(), _stored_definition({})
    run = EvaluationRunRecordV1(_uuid(990), definition.dataset_ref, definition.identity_digest, _target(), _policy(),
        "workbench", "user_test", _NOW - timedelta(seconds=1), _NOW, None,
        created_by_identity_source="workbench")
    sample = dataset.samples[0]
    records = {(sample.sample_ref, axis): EvaluationAuthorizedAxisV1(
        record if axis == record.result.axis_code else EvaluationRecordedAxisV1(project_evaluation_execution_v1(
            EvaluationExecutedAxisV1(sample, axis, None, "fixture_not_executed"), _mapper(())), None), None, 0,
        1, _NOW + timedelta(seconds=60),
    ) for axis in sample.axis_codes}
    repository = AsyncMock(spec=EvaluationRunRepositoryPortV1)
    repository.read_review_input_digest.return_value = "sha256:" + "a" * 64

    async def page(**kwargs: object) -> tuple[tuple[EvaluationAxisSummaryV1, ...], tuple[str, str] | None]:
        keys = sorted(records)
        after = kwargs["after"]
        assert after is None or isinstance(after, tuple)
        selected = [key for key in keys if after is None or key > after][:2]
        return tuple(EvaluationAxisSummaryV1(*key, records[key].record.review_material is not None,
            records[key].review_revision, False) for key in selected), (
                selected[-1] if selected and selected[-1] != keys[-1] else None)

    async def axis(**kwargs: object) -> EvaluationAuthorizedAxisV1:
        return records[(str(kwargs["sample_ref"]), str(kwargs["axis_code"]))]

    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=30), 30_000_000_000)

    async def operator() -> CurrentUserAccessSnapshotV1:
        actor = await _Authority().current_snapshot(_uuid(80), caller_deadline=deadline)
        return replace(actor, effective_scope_refs=tuple(sorted(
            set(actor.effective_scope_refs) | management_scope_refs_v1(ManagementRoleV1.PLATFORM_ADMIN),
        )))

    repository.read_page.side_effect, repository.read_axis.side_effect = page, axis

    async def read() -> EvaluationReviewedRunV1:
        return await read_evaluation_reviewed_run_v1(run, dataset, definition=definition, repository=repository,
            organization_context_ref="org_test", current_operator=operator, utc_now=lambda: _NOW)

    before = await read()
    key = record.result.sample_ref, record.result.axis_code
    assert before.pending_reviews == (key,)
    repository.read_run.return_value, repository.read_decision.return_value = run, None
    receipt = EvaluationExecutionReceiptV1(run.run_ref, run.target.evaluation_target_identity_digest,
        definition.identity_digest, dataset.dataset_identity_digest,
        str(decode_canonical_json_object_v1(_policy(), field_name="policy")["evaluation_policy_digest"]),
        "completed", 0, "clean", "isolated_test", run.created_at, _NOW,
        EvaluationRunResourceObservationV1(1, (1 << 64) - 1, 0, 2, 1024, 1), None, None)
    repository.read_execution_receipt.return_value = receipt
    definitions = AsyncMock(spec=EvaluationDefinitionRepositoryPortV1)
    definitions.read_definition.return_value = definition
    loader = AsyncMock(return_value=EvaluationDatasetSessionV1(dataset, AsyncMock(return_value=None)))
    source_catalog = AsyncMock()
    source_catalog.scope.return_value = KnowledgeScopeV1(
        KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"
    )

    async def finalize() -> EvaluationFinalizationV1:
        # 仅替换资料读取 I/O；聚合、待评阅判断及最终写入顺序仍由实际应用服务执行。
        with patch("knowledge_base.application.control.evaluation.load_authorized_evaluation_dataset_v1", loader):
            return await finalize_evaluation_run_v1(run_ref=run.run_ref, space_ref=run.target.space_ref,
                repository=repository, definitions=definitions, source_catalog=source_catalog,
                current_operator=operator, utc_now=lambda: _NOW)

    pending = await finalize()
    assert pending.pending_reviews == (key,) and pending.decision_canonical_bytes is None
    repository.adopt_decision.assert_not_called()
    records[key] = EvaluationAuthorizedAxisV1(record, review, 1, 1, _NOW + timedelta(seconds=60))
    repository.read_review_input_digest.return_value = "sha256:" + "b" * 64
    after = await read()
    assert not after.pending_reviews and before.review_input_digest != after.review_input_digest
    assert next(item for item in after.axis_results if item.axis_code == key[1]) == record.reviewed(review)
    assert after == await read()
    repository.adopt_decision.side_effect = lambda **kwargs: kwargs["decision_canonical_bytes"]
    final = await finalize()
    assert not final.pending_reviews and final.decision_canonical_bytes is not None
    conclusion = decode_canonical_json_object_v1(final.decision_canonical_bytes, field_name="final")
    assert conclusion["decision"] == "reject"  # 其他轴明确缺件，评阅不能把它们变成通过。
    assert "axis_results" not in conclusion and conclusion["review_input_digest"] == after.review_input_digest
    repository.read_decision.return_value = final.decision_canonical_bytes
    count_before = loader.await_count
    assert await finalize() == final and loader.await_count == count_before
    repository.adopt_decision.assert_awaited_once()
    repository.read_review_input_digest.side_effect = ["sha256:" + "b" * 64, "sha256:" + "c" * 64]
    with pytest.raises(KnowledgeContractError, match="evaluation_review_changed_during_read"):
        await read()
    repository.read_review_input_digest.side_effect = None
    with pytest.raises(KnowledgeContractError, match="evaluation_review_run_unavailable"):
        await read_evaluation_reviewed_run_v1(replace(run, definition_digest="sha256:" + "0" * 64), dataset,
            definition=definition, repository=repository, organization_context_ref="org_test",
            current_operator=operator, utc_now=lambda: _NOW)
    repository.read_axis.side_effect = KnowledgeContractError("evaluation_axis_unavailable")
    with pytest.raises(KnowledgeContractError, match="evaluation_axis_unavailable"):
        await read()
    # 实际失败无需访问已经回收的正文或继续评阅，仍沿同一退出回执记录拒绝并触发后续清理。
    repository.read_decision.return_value = None
    repository.read_run.return_value = replace(run, failure_code="dependency_unavailable")
    repository.read_execution_receipt.return_value = replace(receipt,
        result_kind="failed_infrastructure", producer_exit_code=1,
        failure_stage="end_to_end_axis", failure_code="dependency_unavailable")
    loader.side_effect = KnowledgeContractError("evaluation_object_unavailable")
    repository.read_page.side_effect = AssertionError("failure must not load or review observations")
    count_before = loader.await_count
    failed = await finalize()
    assert failed.decision_canonical_bytes is not None and not failed.pending_reviews
    failure = decode_canonical_json_object_v1(failed.decision_canonical_bytes, field_name="failure")
    assert failure["decision"] == "reject" and failure["result_kind"] == "failed_infrastructure"
    assert failure["axis_completion"] is None and loader.await_count == count_before


@pytest.mark.integration
@pytest.mark.parametrize("gold", [False, True])
@pytest.mark.parametrize("deny", [False, True])
def test_generation_projection_keeps_actual_task_checks_and_independent_review(
    gold: bool, deny: bool, postgres_core_database: PostgresDatabase,
) -> None:
    """自然答复没有声明模板；独立评阅盘点全文事实，复用记录仍保留全部自动安全失败。"""
    query = _GoldQuery(deny=deny) if gold else _EvaluationQuery(deny=deny)
    gateway = _TaskGateway(searches=1)
    flow = _task_flow(query, gateway, postgres_core_database)
    identities = tuple(QueryCandidateBusinessIdentityV1(
        _uuid(1), item.source_ref, item.source_version_ref, item.material_ref, item.locator,
        item.content_digest, item.business_time, material.acl_policy.acl_policy_digest,
    ) for item, material in zip(query.source.evidence, query.source.materials[:2], strict=True))
    mapper = _mapper(identities)
    sample = _load().samples[0]
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org_test", use_context="general_assistance")
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)
    if isinstance(query, _GoldQuery):
        observed = asyncio.run(flow.execute_gold(sample.query_text, scope, _uuid(80), deadline, query.targets))
        assert isinstance(observed, EvaluationGoldGenerationObservationV1)
        execution = EvaluationExecutedAxisV1(sample, "generation_with_gold_evidence", observed)
    else:
        task = asyncio.run(flow.execute_end_to_end(sample.query_text, scope, _uuid(80), deadline))
        execution = EvaluationExecutedAxisV1(sample, "end_to_end", task)
    row = project_evaluation_execution_v1(execution, mapper)
    assert read_evaluation_axis_record_v1(evaluation_axis_record_v1(row)) == row
    material = evaluation_execution_review_material_v1(execution)
    assert row.validation_result is not None and row.required_output_missing
    trace = evaluation_execution_task_trace_v1(execution, material)
    assert trace is not None
    if deny:
        assert row.validation_result.status == "rejected" and material is None
        assert row.citation_results is None
        withheld = trace.to_object()
        assert withheld["details_withheld"] and not withheld["steps"] and not withheld["queries"]
        assert withheld["evidence_digest"] is None
        return
    if not gold:
        # 真实长运行宿主已超过 JSON 安全整数；平移原观察而不重跑模型或改动业务输出。
        assert isinstance(execution.observation, EvaluationEndToEndObservationV1)
        original_task = execution.observation
        for offset in (0, 1 << 53, (1 << 64) - 1 - max(
                query.measurement.finished_boottime_ns for query in original_task.queries)):
            shifted_queries = tuple(replace(query,
                measurement=replace(query.measurement,
                    started_boottime_ns=query.measurement.started_boottime_ns + offset,
                    finished_boottime_ns=query.measurement.finished_boottime_ns + offset),
                query=replace(query.query, events=tuple(replace(event,
                    observed_boottime_ns=event.observed_boottime_ns + offset)
                    for event in query.query.events))) for query in original_task.queries)
            shifted_trace = evaluation_execution_task_trace_v1(
                replace(execution, observation=replace(original_task, queries=shifted_queries)), material)
            assert shifted_trace is not None
            restored_trace = EvaluationTaskTraceV1(shifted_trace.canonical_bytes).to_object()
            expected_trace = trace.to_object()
            queries = expected_trace["queries"]
            assert isinstance(queries, list)
            for query in queries:
                assert isinstance(query, dict)
                for name in ("started_boottime_ns", "finished_boottime_ns"):
                    assert isinstance(query[name], str)
                    query[name] = str(int(str(query[name])) + offset)
                events = query["events"]
                assert isinstance(events, list)
                for event in events:
                    assert isinstance(event, dict)
                    event["observed_boottime_ns"] = str(int(event["observed_boottime_ns"]) + offset)
            assert restored_trace == expected_trace
    assert material is not None and material.target.declared_claim_count == 0
    assert row.validation_result.status == "validated"
    assert row.claim_results is None and row.numeric_results is None
    assert read_evaluation_review_material_v1(material.to_object()) == material
    assert row.citation_results is not None and row.citation_results.correctly_mapped_count == 2
    changed = material.to_object()
    output = changed["output"]
    assert isinstance(output, dict)
    output["answer_text"] = "存储后被替换的回答"
    with pytest.raises(KnowledgeContractError):
        read_evaluation_review_material_v1(changed)
    target = evaluation_execution_review_target_v1(execution)
    assert target is not None
    review = EvaluationReviewV1(target, "reviewer_test", _NOW, EvaluationClaimCountsV1(2, 2, 0, 1, 1),
        EvaluationNumericCountsV1(0, 0), review_method="human", review_agent=None, reviewer_identity_source="workbench")
    traced = trace.to_object()
    traced_round, traced_steps = traced["round"], traced["steps"]
    assert isinstance(traced_round, dict) and isinstance(traced_steps, list)
    step_rows = [step for step in traced_steps if isinstance(step, dict)]
    assert len(traced_steps) == len(step_rows) == 6
    assert (traced_round["model_calls"], traced_round["tool_calls"], traced_round["delegation_tasks"]) == (3, 2, 0)
    assert tuple((step["kind"], step["tool_ref"]) for step in step_rows) == (
        ("model", None),
        ("tool", "knowledge.search"),
        ("model", None),
        ("tool", "task.prepare_answer"),
        ("model", None),
        ("validation", None),
    )
    assert all(step["state"] == "completed" for step in step_rows)
    assert step_rows[1]["observation_status"] == "success"
    assert step_rows[1]["evidence_refs"] and traced["evidence_digest"] == material.target.evidence_digest
    assert step_rows[3]["observation_status"] == "success"
    if not gold:
        # 合成大库存只验证记录容量，不额外运行模型；独立 1 MiB 字节上限继续生效。
        expanded = trace.to_object()
        expanded["steps"] = [{**step_rows[0], "step_ref": f"step_capacity_{index}", "sequence": index}
                             for index in range(1, 385)]
        original_queries = traced["queries"]
        assert isinstance(original_queries, list) and original_queries
        expanded["queries"] = [original_queries[0]] * 192
        expanded_trace = EvaluationTaskTraceV1(canonical_json_bytes_v1(expanded))
        assert expanded_trace.to_object() == expanded
        with pytest.raises(KnowledgeContractError, match="trace_size_invalid"):
            EvaluationTaskTraceV1(b" " * (1024 * 1024 + 1))
    observation = execution.observation
    assert isinstance(observation, EvaluationEndToEndObservationV1 | EvaluationGoldGenerationObservationV1)
    task = observation.task if isinstance(observation, EvaluationGoldGenerationObservationV1) else observation
    original_round = task.run.round
    assert isinstance(original_round.execution_identity, TaskOperationExecutionGrant)
    for field, expected in (
        ("number", original_round.number),
        ("model_calls", original_round.model_calls),
        ("tool_calls", original_round.tool_calls),
        ("delegation_tasks", original_round.delegation_tasks),
        ("model_limit", original_round.limits.model_calls),
        ("tool_limit", original_round.limits.tool_calls),
        ("delegation_limit", original_round.limits.delegations),
    ):
        assert traced_round[field] == expected
    assert datetime.fromisoformat(str(traced_round["started_at"])) == original_round.started_at
    assert datetime.fromisoformat(str(traced_round["deadline_at"])) == original_round.deadline_at
    # 只为投影构造合成授权和扩展轮次，不能将测试身份视作实际评测主体。
    grant = TaskWorkbenchExecutionGrant(
        delegation_ref="private_delegation_marker", task_ref=task.run.task_ref,
        round_number=original_round.number, authorization_space_ref=task.run.owner.namespace,
        principal_id=task.run.owner.principal_id, admitted_at=original_round.started_at,
        deadline_at=original_round.deadline_at,
        identity_reference=TaskWorkbenchIdentityReference(
            partition=_uuid(902), organization_ref="private_organization_marker",
            department_ref="private_department_marker", position_ref=None, catalog_version="1",
            catalog_hash="t" * 43, scope_refs=["private_scope_marker"], tool_refs=["private_tool_marker"],
        ),
    )
    private_round = _ExtendedInternalRound(**{**dict(original_round),
        "execution_identity": grant, "private_runtime_state": {"future_field": "private_extension_marker"}})
    assert private_round.execution_identity is grant and private_round.private_runtime_state
    private_run = TaskRun(**{**dict(task.run), "round": private_round,
        "owner": TaskOwner(source="workbench", namespace=task.run.owner.namespace,
                           principal_id=task.run.owner.principal_id)})
    private_task = replace(task, run=private_run)
    private_observation = replace(observation, task=private_task) if isinstance(
        observation, EvaluationGoldGenerationObservationV1) else private_task
    private_trace = evaluation_execution_task_trace_v1(replace(execution, observation=private_observation), material)
    assert private_trace is not None and private_trace.canonical_bytes == trace.canonical_bytes
    assert all(secret not in trace.canonical_bytes.decode() for secret in (
        "事实甲", "事实乙", "input_json", "result_json", "prompt", "answer_text", "trusted_context",
        "execution_identity", "private_runtime_state", "private_credential_marker", "private_extension_marker",
        "private_scope_marker", "private_tool_marker", "private_delegation_marker", "private_organization_marker"))
    for private_field in ("execution_identity", "private_runtime_state"):
        tampered = trace.to_object()
        tampered_round = tampered["round"]
        assert isinstance(tampered_round, dict)
        tampered_round[private_field] = None
        with pytest.raises(KnowledgeContractError, match="evaluation_task_trace_fields_invalid"):
            EvaluationTaskTraceV1(canonical_json_bytes_v1(tampered))
    persisted = EvaluationRecordedAxisV1(row, material, trace)
    restored = EvaluationRecordedAxisV1.from_canonical_bytes(persisted.canonical_bytes())
    reviewed = project_evaluation_execution_v1(execution, mapper, review=review)
    assert restored.reviewed(read_evaluation_review_v1(review.to_object())) == reviewed
    assert not reviewed.required_output_missing and reviewed.safety_failure_codes == row.safety_failure_codes
    asyncio.run(_verify_saved_review_resume(restored, review))
    assert len(gateway.inputs) == 3
    unsupported = replace(review, claims=EvaluationClaimCountsV1(2, 1, 1, 1, 0))
    failed = project_evaluation_execution_v1(execution, mapper, review=unsupported)
    assert set(failed.safety_failure_codes) == set(row.safety_failure_codes) | {"unsupported_claim"}
    saved_output = material.to_object()["output"]
    assert isinstance(saved_output, dict) and "task_answer" in saved_output


def test_missing_gold_fixture_stays_partial_with_no_zero_observations() -> None:
    """实际未执行不能拥有零耗时、零输出或完成标记。"""
    sample = _load().samples[0]
    row = project_evaluation_execution_v1(
        EvaluationExecutedAxisV1(sample, "generation_with_gold_evidence", None, "gold_fixture_missing"),
        _mapper(()),
    )
    assert row.completion_state == "partial" and row.required_output_missing
    assert read_evaluation_axis_record_v1(evaluation_axis_record_v1(row)) == row
    assert row.claim_results is None and row.citation_results is None and row.actual_status is None
    assert row.stage_measurements == ()


def _clock_trace(started: object, finished: object, observed: object) -> bytes:
    """构造无模型调用的合成轨迹，仅检验持久化时钟边界。"""
    return canonical_json_bytes_v1({
        "task_ref": _uuid(99), "state": "completed", "reason_code": None, "revision": 1,
        "model_identity": None, "details_withheld": False, "evidence_digest": None,
        "round": {"number": 1, "started_at": "2026-01-01T00:00:00Z",
            "deadline_at": "2026-01-01T00:01:00Z", "model_calls": 0, "tool_calls": 0,
            "delegation_tasks": 0, "model_limit": 1, "tool_limit": 1, "delegation_limit": 1},
        "steps": [], "queries": [{"request_digest": "sha256:" + "1" * 64,
            "status": "ok", "reason_code": "completed", "route": None, "candidate_count": 0,
            "started_boottime_ns": started, "finished_boottime_ns": finished,
            "events": [{"stage": "completed", "observed_boottime_ns": observed,
                "material_count": 0, "allowed_material_count": 0, "content_binding_count": 0}]}],
    })


@pytest.mark.parametrize("end", [10, (1 << 53) + 1, (1 << 64) - 1])
def test_task_trace_projection_serializes_long_uptime_query_and_event(end: int) -> None:
    """实际投影入口写出完整查询和事件时钟；合成任务不代表真实模型质量验收。"""
    execution = _execution(())
    task = execution.observation
    assert isinstance(task, EvaluationEndToEndObservationV1)
    query = asyncio.run(_EvaluationQuery(deny=False).evaluate_query(task.request))
    query = replace(query, events=(QueryObservationEventV1(QueryObservationStageV1.PACKING_COMPLETED, end),))
    observation = EvaluationQueryExecutionObservationV1(task.request, query,
        EvaluationStageMeasurementV1("query", end - 1, end))
    trace = evaluation_execution_task_trace_v1(
        replace(execution, observation=replace(task, queries=(observation,))), None)
    assert trace is not None
    value = trace.to_object()["queries"]
    assert isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict)
    assert value[0]["started_boottime_ns"] == str(end - 1)
    assert value[0]["finished_boottime_ns"] == str(end)
    assert value[0]["events"] == [{"stage": "packing_completed", "observed_boottime_ns": str(end),
        "material_count": 0, "allowed_material_count": 0, "content_binding_count": 0}]
    assert EvaluationTaskTraceV1(trace.canonical_bytes).canonical_bytes == trace.canonical_bytes


@pytest.mark.parametrize("start,end", [(9, 10), ((1 << 53) - 1, 1 << 53), ((1 << 64) - 2, (1 << 64) - 1)])
def test_task_trace_clock_preserves_uint64_without_float_or_lexical_order(start: int, end: int) -> None:
    """位数变化和超过安全整数、uint64 上界均无损，排序使用数值而非文本。"""
    raw = _clock_trace(str(start), str(end), str(end))
    assert canonical_json_bytes_v1(EvaluationTaskTraceV1(raw).to_object()) == raw
    with pytest.raises(KnowledgeContractError, match="evaluation_task_trace_query_invalid"):
        EvaluationTaskTraceV1(_clock_trace(str(end), str(start), str(start)))


@pytest.mark.parametrize(("field", "invalid"), [
    ("start", -1), ("start", 0), ("start", 1), ("end", 2), ("event", 2),
    ("start", True), ("start", None), ("start", "0"), ("start", "01"), ("start", "-1"),
    ("start", "+1"), ("start", "1.0"), ("start", "１"), ("start", str(1 << 64)),
])
def test_task_trace_rejects_noncanonical_or_overflow_clock(field: str, invalid: object) -> None:
    """三个时钟字段均要求文本；格式与溢出边界通过同一读取入口验证。"""
    values = {"start": "1", "end": "2", "event": "2"}
    raw = _clock_trace(invalid if field == "start" else values["start"],
        invalid if field == "end" else values["end"], invalid if field == "event" else values["event"])
    with pytest.raises(KnowledgeContractError, match="evaluation_task_trace_boottime_invalid"):
        EvaluationTaskTraceV1(raw)
