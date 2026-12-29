"""轴调度边界回归；实际外部执行为明确替身，只证明独立调用、去标签和停止语义。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest
from agent_contracts.knowledge.reauthorization import (
    FinalizationReauthorizationRequestV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
)
from app.application.knowledge_access import EvaluationKnowledgeAccessReaderPort
from app.evaluation import calibration as evaluation_calibration
from app.evaluation.axes import EvaluationExecutedAxisV1, execute_evaluation_axes_v1
from app.evaluation.calibration import execute_calibration_samples_v1
from app.evaluation.execution import execute_persisted_evaluation_v1
from app.evaluation.flow import EvaluationApplicationFlowV1
from knowledge_base.application.evaluation.dataset_context import EvaluationDatasetSessionV1
from knowledge_base.application.query.evaluation import EvaluationQuerySessionV1
from knowledge_base.evaluation.dataset import load_evaluation_dataset_v1
from knowledge_base.evaluation.execution_input import EvaluationAuthoritySourceV1, EvaluationRunDescriptorV1
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1
from knowledge_base.ports.evaluation_storage import (
    EvaluationDefinitionRepositoryPortV1,
    EvaluationRunRecordV1,
    EvaluationRunRepositoryPortV1,
)
from tests.unit.knowledge_base.evaluation._calibration_test_support import _observed
from tests.unit.knowledge_base.evaluation._evaluation_aggregation_test_support import _policy, _target
from tests.unit.knowledge_base.evaluation._evaluation_dataset_test_support import (
    _atom,
    _context,
    _load,
    _manifest,
    _model_binding,
    _object,
    _ref,
    _sample,
    _signed,
    _stored_definition,
)


@pytest.mark.parametrize("failure", ["none", "query", "authorization"])
def test_each_axis_calls_original_flow_once_and_only_gold_receives_business_targets(failure: str) -> None:
    """相邻前两轴不能共用结果，异常停止且不重试，Gold 参数不含原子标签或标准声明。

    参数:
        failure（str）表示第二轴在权限检查或外部查询处失败，或正常执行。
    """
    dataset = _load()
    flow = AsyncMock(spec=EvaluationApplicationFlowV1)
    marker = object()
    flow.execute_query.side_effect = [marker, RuntimeError("fixture failure") if failure == "query" else marker]
    authorize = AsyncMock(return_value=None)
    if failure == "authorization":
        authorize.side_effect = [None, PermissionError("current_access_denied")]
    flow.execute_gold.return_value = marker
    flow.execute_end_to_end.return_value = marker
    deadlines: list[KnowledgeCallerDeadlineV1] = []
    results: list[EvaluationExecutedAxisV1] = []
    started: list[tuple[str, str]] = []

    def new_deadline() -> KnowledgeCallerDeadlineV1:
        """每次实际调用用不同明确原截止，不从先前轴或结果续期。"""
        value = KnowledgeCallerDeadlineV1(
            datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=40 + len(deadlines)),
            40_000_000_000 + len(deadlines),
        )
        deadlines.append(value)
        return value

    async def scenario() -> None:
        """调度不保存正文，只接收当前一项并继续下一项。"""
        async for result in execute_evaluation_axes_v1(
            # 故障注入替身：用带正式 spec 的异步调用记录器注入第二轴失败并核对停止语义。
            dataset, cast(EvaluationApplicationFlowV1, flow), new_deadline=new_deadline,
            record_started=lambda sample_ref, axis: started.append((sample_ref, axis)),
            authorize_sample=authorize,
        ):
            results.append(result)

    if failure == "authorization":
        with pytest.raises(PermissionError, match="current_access_denied"):
            asyncio.run(scenario())
        assert len(results) == len(deadlines) == 1
        assert started == [(dataset.samples[0].sample_ref, EVALUATION_AXES_V1[0])]
        flow.execute_gold.assert_not_called()
        flow.execute_end_to_end.assert_not_called()
    elif failure == "query":
        with pytest.raises(RuntimeError, match="fixture failure"):
            asyncio.run(scenario())
        assert len(results) == 1 and len(deadlines) == 2
        assert started == [(dataset.samples[0].sample_ref, axis) for axis in EVALUATION_AXES_V1[:2]]
        flow.execute_gold.assert_not_called()
        flow.execute_end_to_end.assert_not_called()
    else:
        asyncio.run(scenario())
        assert tuple(item.axis_code for item in results) == EVALUATION_AXES_V1
        assert len(deadlines) == 4 and all(item.observation is marker for item in results)
        assert started == [(dataset.samples[0].sample_ref, axis) for axis in EVALUATION_AXES_V1]
        gold = flow.execute_gold.call_args.args
        assert len(gold) == 5 and gold[0] == dataset.samples[0].query_text and gold[2] == _ref(60)
        assert len(gold[4]) == 1
        target, original = gold[4][0], dataset.evidence_atoms[0].expected
        assert target.source_ref == original.source_ref and target.locator == original.locator
        assert not hasattr(target, "evidence_atom_ref") and not hasattr(target, "normalized_claim")
        assert flow.execute_gold.call_args.kwargs == {"source_refs": dataset.samples[0].selected_source_refs}
        assert flow.execute_end_to_end.call_args.kwargs == {
            "source_refs": dataset.samples[0].selected_source_refs,
            "user_replies": dataset.samples[0].user_replies,
        }
        flow.execute_gold.assert_called_once()
        flow.execute_end_to_end.assert_called_once()
    assert flow.execute_query.call_count == (1 if failure == "authorization" else 2)
    assert authorize.await_count == (4 if failure == "none" else 2)
    for index, call in enumerate(flow.execute_query.call_args_list):
        assert len(call.args) == 4 and call.args[0] == dataset.samples[0].query_text
        assert call.args[3] is deadlines[index]
        assert call.kwargs == {"source_refs": dataset.samples[0].selected_source_refs}


def test_end_to_end_axis_forwards_only_explicit_replies_alongside_gold_fixture() -> None:
    """端到端输入逐条使用冻结补答；标准声明和 Gold fixture 不生成用户消息。"""
    reply = "请把刚补充的付款期限也纳入核对。"
    sample_value = _object(_sample())
    sample_value["user_replies"] = [reply]
    sample_value["axis_codes"] = ["end_to_end", "generation_with_gold_evidence"]
    sample_raw = _signed(sample_value, "sample_digest")
    dataset = _load(sample=sample_raw, manifest=_manifest(sample_raw, _atom()))
    flow = AsyncMock(spec=EvaluationApplicationFlowV1)
    marker = object()
    flow.execute_end_to_end.return_value = marker
    flow.execute_gold.return_value = marker
    deadline = KnowledgeCallerDeadlineV1(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=40), 40_000_000_000)

    async def execute() -> None:
        async for _result in execute_evaluation_axes_v1(
            dataset,
            # 故障注入替身：spec AsyncMock 仅记录轴路由调用，不实现被测 flow。
            cast(EvaluationApplicationFlowV1, flow), new_deadline=lambda: deadline,
            record_started=lambda *_args: None, authorize_sample=AsyncMock(return_value=None),
        ):
            pass

    asyncio.run(execute())

    assert flow.execute_gold.call_args.kwargs == {"source_refs": dataset.samples[0].selected_source_refs}
    assert flow.execute_end_to_end.call_args.kwargs == {
        "source_refs": dataset.samples[0].selected_source_refs,
        "user_replies": (reply,),
    }
    assert _object(sample_raw)["user_replies"] == [reply]
    assert flow.execute_query.await_count == 0


@pytest.mark.parametrize("fail_first_batch", [False, True])
def test_retrieval_axis_uses_four_bounded_requests_and_joins_every_task(fail_first_batch: bool) -> None:
    """八份原冻结样本分两批四请求；失败不启动第二批且退出无悬挂任务。

    参数:
        fail_first_batch（bool）表示第一批首请求是否实际抛出测试外部错误。
    """
    axis = "retrieval_authorization_sufficiency"
    originals = {}
    for index in range(8):
        sample = _object(_sample())
        sample.update(sample_ref=_ref(10 + index), query_text=f"合成问题{index}", axis_codes=[axis],
                      gold_generation_fixture=None)
        originals[_ref(10 + index)] = _signed(sample, "sample_digest")
    manifest = _object(_manifest(_sample(), _atom()))
    manifest["samples"] = [{"sample_ref": ref, "sample_digest": _object(raw)["sample_digest"]}
                           for ref, raw in originals.items()]
    cohorts, split = manifest["cohort_inventory"], manifest["split_and_near_duplicate_result"]
    assert isinstance(cohorts, dict) and isinstance(split, dict)
    for members in cohorts.values():
        for member, refs in members.items():
            members[member] = list(originals) if refs else []
    original_assignment = split["assignments"][0]
    split["assignments"] = [dict(original_assignment, sample_ref=ref) for ref in originals]
    dataset = load_evaluation_dataset_v1(
        _signed(manifest, "dataset_identity_digest"), sample_objects=originals,
        evidence_atom_objects={_ref(5): _atom()},
        qualification_canonical_bytes=None, expected_context=_context(),
        counterpart_manifests=(_manifest(_sample(), _atom(), counterpart=True),),
    )
    active = peak = calls = 0
    observed: list[int] = []
    flow = AsyncMock(spec=EvaluationApplicationFlowV1)
    started: list[tuple[str, str]] = []
    results: list[EvaluationExecutedAxisV1] = []

    async def query(*args: object, **_kwargs: object) -> object:
        """外部替身只挂起一次事件循环，实际四个请求同时在途，不进行网络等待。"""
        nonlocal active, peak, calls
        calls += 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            if fail_first_batch and args[0] == "合成问题0":
                raise RuntimeError("fixture failure")
            return object()
        finally:
            active -= 1

    flow.execute_query.side_effect = query

    async def scenario() -> None:
        """消费原固定顺序，同时核真实批次在取消传播后已全部退出。"""
        async for result in execute_evaluation_axes_v1(
            # 故障注入替身：只替代外部轴执行，控制首批失败并观察原调度的任务回收。
            dataset, cast(EvaluationApplicationFlowV1, flow),
            new_deadline=lambda: KnowledgeCallerDeadlineV1(datetime(2026, 1, 1, tzinfo=UTC), 40_000_000_000),
            record_started=lambda ref, code: started.append((ref, code)),
            authorize_sample=AsyncMock(return_value=None),
            observe_retrieval_concurrency=observed.append,
        ):
            results.append(result)

    if fail_first_batch:
        with pytest.raises(ExceptionGroup) as failed:
            asyncio.run(scenario())
        assert all(isinstance(error, RuntimeError) for error in failed.value.exceptions)
        assert calls == len(started) == 4 and not results
    else:
        asyncio.run(scenario())
        assert calls == len(started) == len(results) == 8
        assert [item.sample.sample_ref for item in results] == list(originals)
    assert active == 0 and peak == 4
    assert max(observed) == peak and observed[-1] == active
    flow.execute_gold.assert_not_called()
    flow.execute_end_to_end.assert_not_called()


@pytest.mark.parametrize("failure", [None, "storage", "canceled", "finish_unknown"])
def test_persisted_run_closes_resources_before_finish_and_retransmission_does_not_generate(
    failure: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """替代外部轴执行和存储，只验证真实资源编排、部分结果保留及响应丢失后的重传行为。"""
    definition = _stored_definition({})
    target = _target()
    descriptor = EvaluationRunDescriptorV1(_ref(700), target, definition.dataset_ref,
                                          definition.identity_digest, EvaluationAuthoritySourceV1.WORKBENCH,
        model_binding=_model_binding())
    now = datetime(2026, 1, 1, tzinfo=UTC)
    actor = CurrentUserAccessSnapshotV1("review_user", "org_test", (), (), (), "run_session",
                                        now, now + timedelta(seconds=60), identity_source="workbench")
    run = EvaluationRunRecordV1(descriptor.run_ref, definition.dataset_ref, definition.identity_digest,
                               target, _policy(), "workbench", actor.user_account_ref, now, None, None,
                               created_by_identity_source="workbench")
    runs = AsyncMock(spec=EvaluationRunRepositoryPortV1)
    runs.begin.side_effect = [True, False]
    runs.read_run.side_effect = lambda **_kw: run
    flow = AsyncMock(spec=EvaluationApplicationFlowV1)
    monkeypatch.setattr("app.evaluation.execution.load_authorized_evaluation_dataset_v1",
        AsyncMock(return_value=EvaluationDatasetSessionV1(_load(), AsyncMock(return_value=None))))
    lifecycle: list[str] = []
    saved: list[object] = []

    @asynccontextmanager
    async def resources() -> AsyncIterator[EvaluationApplicationFlowV1]:
        lifecycle.append("open")
        try:
            # 故障注入替身：AsyncMock 按正式 flow spec 创建，只用于记录资源生命周期与轴调用。
            yield cast(EvaluationApplicationFlowV1, flow)
        finally:
            lifecycle.append("closed")

    async def axes(*_args: object, **_kwargs: object) -> AsyncIterator[EvaluationExecutedAxisV1]:
        # 单独的轴调度与投影测试已覆盖外部执行；这里故意只发未形成正文的原缺件。
        for axis in EVALUATION_AXES_V1:
            yield EvaluationExecutedAxisV1(_load().samples[0], axis, None, "fixture_not_executed")

    async def save(**kwargs: object) -> str:
        if failure is not None and saved:
            if failure == "canceled":
                raise asyncio.CancelledError
            raise OSError("storage_fixture_interrupted")
        saved.append(kwargs["record"])
        return "sha256:" + "a" * 64

    async def finish(**kwargs: object) -> None:
        nonlocal run
        assert lifecycle == ["open", "closed"]
        if failure == "finish_unknown":
            raise ConnectionError("finish_fixture_unavailable")
        reason = kwargs["failure_code"]
        assert reason is None or isinstance(reason, str)
        run = replace(run, execution_finished_at=now + timedelta(seconds=1), failure_code=reason)

    monkeypatch.setattr("app.evaluation.execution.execute_evaluation_axes_v1", axes)
    runs.save_axis.side_effect, runs.finish.side_effect = save, finish

    async def execute() -> EvaluationRunRecordV1:
        return await execute_persisted_evaluation_v1(
            descriptor, definition, policy_canonical_bytes=_policy(),
            definitions=AsyncMock(spec=EvaluationDefinitionRepositoryPortV1), runs=runs,
            source_catalog=AsyncMock(), utc_now=lambda: now,
            scope=KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"),
            current_operator=AsyncMock(return_value=actor), open_flow=resources,
            new_deadline=lambda: KnowledgeCallerDeadlineV1(now + timedelta(seconds=40), 40_000_000_000),
            record_started=lambda *_args: None,
        )

    if failure is None:
        assert asyncio.run(execute()).failure_code is None
        assert len(saved) == 4
    else:
        with pytest.raises(asyncio.CancelledError if failure == "canceled" else OSError,
                           match=None if failure == "canceled" else "storage_fixture_interrupted") as failed:
            asyncio.run(execute())
        assert len(saved) == 1
        if failure == "finish_unknown":
            assert run.execution_finished_at is None
            assert failed.value.__notes__ == ["evaluation_finish_requires_reconciliation"]
        else:
            assert run.failure_code == (
                "evaluation_canceled" if failure == "canceled" else "evaluation_execution_failed")
    if failure == "finish_unknown":
        with pytest.raises(ValueError, match="evaluation_run_requires_reconciliation"):
            asyncio.run(execute())
    else:
        assert asyncio.run(execute()) == run
    assert lifecycle == ["open", "closed"] and runs.finish.await_count == 1


def test_calibration_current_sample_denial_stops_query_and_storage() -> None:
    """原样本撤权必须先于实际查询，不能继续读取资料或保存观察。"""
    authorize = AsyncMock(side_effect=PermissionError("current_access_denied"))
    session = EvaluationDatasetSessionV1(_load(), authorize)
    query = AsyncMock(spec=EvaluationQuerySessionV1)
    authority = AsyncMock(spec=EvaluationKnowledgeAccessReaderPort)
    record = AsyncMock()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    deadline = KnowledgeCallerDeadlineV1(now + timedelta(seconds=40), 40_000_000_000)
    with pytest.raises(PermissionError, match="current_access_denied"):
        asyncio.run(execute_calibration_samples_v1(
            session, cast(EvaluationQuerySessionV1, query), space_ref=_ref(1),
            authority=cast(EvaluationKnowledgeAccessReaderPort, authority), deadline=deadline,
            clock=lambda: (now, 1), new_uuidv7=lambda: _ref(2), new_ref=lambda _prefix: "unused",
            record_sample=record,
        ))
    authorize.assert_awaited_once_with(session.dataset.samples[0])
    query.evaluate_query.assert_not_called()
    query.reauthorize_candidate.assert_not_called()
    authority.current_snapshot.assert_not_called()
    record.assert_not_called()


@pytest.mark.parametrize("failure", (None, "revoked", "wrong_binding"))
def test_calibration_reauthorizes_the_same_query_without_model_or_followup(
    monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    """只查询原问题一次；新快照核原完整材料，失败不能借模型重查或保存通过观察。"""
    from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _Query

    sample_value = _object(_sample())
    sample_value["user_replies"] = ["请同时核对补充的验收时间。"]
    sample_raw = _signed(sample_value, "sample_digest")
    dataset = _load(sample=sample_raw, manifest=_manifest(sample_raw, _atom()))
    session = EvaluationDatasetSessionV1(dataset, AsyncMock())
    core = _Query(change_before_write=False)
    query = AsyncMock(spec=EvaluationQuerySessionV1)
    requests = []

    async def evaluate(request: KnowledgeQueryRequest) -> SimpleNamespace:
        """查询端替身提供真正的合同依据；调度不能把它换成第二次查询的材料。"""
        requests.append(request)
        return SimpleNamespace(envelope=await core.query(request), sufficiency=_observed())

    async def reauthorize(request: FinalizationReauthorizationRequestV1) -> KnowledgeReauthorizationResultV1:
        """注入与原空间不符的返回，验证调用者确实核验返回对象绑定。"""
        result = await core.reauthorize(request)
        return replace(result, space_ref=_ref(999)) if failure == "wrong_binding" else result

    query.evaluate_query.side_effect = evaluate
    query.reauthorize_candidate.side_effect = reauthorize
    authority = AsyncMock(spec=EvaluationKnowledgeAccessReaderPort)
    original = CurrentUserAccessSnapshotV1(
        "review_user", "org_test", (), (), (), "run_session", _NOW, _NOW + timedelta(seconds=60),
        identity_source="workbench",
    )
    current = replace(original, created_at=_NOW - timedelta(seconds=1), expires_at=_NOW + timedelta(seconds=59))
    authority.current_snapshot.side_effect = [original,
        PermissionError("current_access_denied") if failure == "revoked" else current]
    marker = object()
    monkeypatch.setattr(evaluation_calibration, "project_query_axis_result_v1", lambda *_args: marker)
    record = AsyncMock()
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=40), 40_000_000_000)
    message_refs = iter((_ref(30), _ref(31)))

    async def run() -> None:
        await execute_calibration_samples_v1(
            session, cast(EvaluationQuerySessionV1, query), space_ref=_ref(1),
            authority=cast(EvaluationKnowledgeAccessReaderPort, authority), deadline=deadline,
            clock=lambda: (_NOW, 1), new_uuidv7=lambda: _ref(29), new_ref=lambda _prefix: next(message_refs),
            record_sample=record,
        )

    if failure is None:
        asyncio.run(run())
        assert record.await_args is not None
        assert record.await_args.args[0].result is marker
        assert record.await_args.args[0].authorization_status is KnowledgeReauthorizationStatus.ALLOWED
    else:
        with pytest.raises(PermissionError if failure == "revoked" else KnowledgeContractError):
            asyncio.run(run())
        record.assert_not_called()
    query.evaluate_query.assert_awaited_once()
    assert requests[0].query_text == dataset.samples[0].query_text
    assert requests[0].source_refs == dataset.samples[0].selected_source_refs
    assert authority.current_snapshot.await_count == 2
    if failure != "revoked":
        assert core.envelope is not None
        assert isinstance(core.checks[0], FinalizationReauthorizationRequestV1)
        assert core.checks[0].basis is core.envelope.finalization_basis
        assert core.checks[0].user_access_snapshot is current
        assert core.checks[0].caller_deadline is deadline
