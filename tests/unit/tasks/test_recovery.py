"""暂时依赖失败按原预算恢复；续接只采用持久观察，不自动重放未知模型调用。"""

import asyncio
import json
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from time import monotonic
from unittest.mock import AsyncMock

import pytest
from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    HistoryReauthorizationRequestV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
)
from agent_contracts.runtime.execution_budget import ExecutionBudget, bind_execution_budget
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import (
    ReadingCoverage,
    TaskAnswerDeclaration,
    TaskFinish,
    TaskObservation,
    TaskUserInput,
)
from agent_contracts.tasks.sources import EvidenceSourceBinding, TaskSourceBinding
from agent_runtime.context import project_model_request
from agent_runtime.errors import ModelUnavailable
from agent_runtime.state import CallRecord, RuntimeEvent, RuntimeJob, RuntimeSnapshot, ToolResult
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.storage_errors import StorageCommitOutcomeUnknown, StorageUnavailableError
from app.application.tasks.authorization import authorize_task_sources, knowledge_deadline
from app.application.tasks.errors import TaskAuthorizationUnavailable, TaskDependencyUnavailable
from app.application.tasks.models import (
    QUESTION_OUTCOME,
    ExecutionRound,
    TaskOwner,
    TaskRun,
    TaskState,
    TaskStep,
)
from app.application.tasks.observation_references import validate_reread_step
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.recovery import recover_task_dependency
from app.application.tasks.runner import TaskRunner
from app.application.tasks.runtime_journal import ApplicationRuntimeJournal
from app.application.tasks.runtime_snapshot import RUNTIME_SNAPSHOT, close_runtime_snapshot
from app.application.tasks.runtime_tools import ApplicationRuntimeTools
from app.application.tasks.user import task_result
from app.infrastructure.task_store.validation import validate_task_run, validate_task_step_result
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.identity_access_test_support import build_test_trusted_context
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _Auth, _Query, _uuid
from tests.unit.tasks.support import (
    CITATION,
    OWNER,
    Authorization,
    Clock,
    ScriptModel,
    Tool,
    native_tool_turn,
    setup_run,
    source_binding,
    source_result,
    task_answer_turns,
)


@pytest.mark.parametrize("field", ["folded_message_indices", "omitted_message_indices"])
def test_runtime_restore_preserves_saved_context_projection(field: str) -> None:
    """原文回读索引与派发共同保存；键排序可变，缺字段不能让原正文重新进入模型请求。"""
    model = ScriptModel()
    runner, store, authorization, clock, run = asyncio.run(setup_run(model))
    marker = "synthetic_persisted_context_body"
    call = ToolCall(call_ref="call_original", tool_ref="knowledge.read")
    job = RuntimeJob(run.task_ref, run.goal, (ModelMessage(role=MessageRole.USER, content_text=run.goal),))
    job = replace(job, messages=(*job.messages,
        ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
        ModelMessage(role=MessageRole.TOOL, tool_ref=call.tool_ref, tool_call_ref=call.call_ref, content_text=marker),
    ), folded_message_indices=(2,) if field == "folded_message_indices" else (),
        omitted_message_indices=(1, 2) if field == "omitted_message_indices" else ())
    snapshot = RuntimeSnapshot(run.task_ref, run.round.deadline_at.timestamp(), run.round.limits, (job,))
    original = RUNTIME_SNAPSHOT.dump_json(snapshot).decode()
    document = json.loads(original)
    reordered = dumps_canonical_json(document)
    assert reordered != original
    run = run.model_copy(update={"runtime_state": reordered})
    journal = ApplicationRuntimeJournal(store, run, (), clock, catalog=runner.tools.catalog)
    business = ApplicationRuntimeTools(journal, runner.tools, authorization, runner.validator)
    restored = runner._snapshot(journal, business)
    assert restored == snapshot
    projected = project_model_request(restored.jobs[0], (), run.round.limits.input_bytes)
    assert marker not in dumps_canonical_json(asdict(projected.request))
    validate_task_run(run)
    paused = close_runtime_snapshot(run.model_copy(update={"state": TaskState.FAILED, "reason": "execution_failed"}))
    assert paused.runtime_state is not None
    assert getattr(RUNTIME_SNAPSHOT.validate_json(paused.runtime_state).jobs[0], field) == getattr(job, field)

    document["jobs"][0].pop(field)
    damaged = run.model_copy(update={"runtime_state": dumps_canonical_json(document)})
    journal.run = damaged
    for read in (
        lambda: runner._snapshot(journal, business),
        lambda: validate_task_run(damaged),
        lambda: close_runtime_snapshot(damaged.model_copy(update={"state": TaskState.FAILED})),
    ):
        with pytest.raises(RuntimeError, match="task_runtime_snapshot_invalid"):
            read()
    assert not model.requests and not store.journal[run.task_ref]


@pytest.mark.parametrize("location", ["job", "receipt", "finalize"])
def test_persisted_answer_declaration_keeps_limits_before_restore_and_delivery(location: str) -> None:
    """任务及准备回执中的原声明必须完整；缺限制不能恢复生成或成为无限制答案。"""
    async def scenario() -> None:
        model = ScriptModel()
        runner, store, authorization, clock, run = await setup_run(model)
        run = await store.claim(OWNER, run.task_ref, expected_revision=run.revision, claim_ref="claim",
                                now=clock(), lease_expires_at=run.round.deadline_at)
        declaration = TaskAnswerDeclaration(limitations=("资料仅覆盖本次查询。",))
        raw = TypeAdapter(TaskAnswerDeclaration).dump_json(declaration).decode()
        call = ToolCall(call_ref="prepare_original", tool_ref="task.prepare_answer",
                        arguments_json=json.dumps({"limitations": list(declaration.limitations)}))
        receipt = CallRecord(call, attempts=1, execution_ref="prepare_execution",
                             result=ToolResult("回答依据已确认。", response_context_json=raw))
        job = RuntimeJob(run.task_ref, run.goal, (
            ModelMessage(role=MessageRole.USER, content_text=run.goal),
            ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
            ModelMessage(role=MessageRole.TOOL, tool_ref=call.tool_ref, tool_call_ref=call.call_ref,
                         content_text="回答依据已确认。"),
        ), initial_message_count=1, calls=(receipt,), response_context_json=raw)
        run = run.model_copy(update={"round": run.round.model_copy(update={"tool_calls": 1})})
        snapshot = RuntimeSnapshot(run.task_ref, run.round.deadline_at.timestamp(), run.round.limits,
                                   (job,), tool_calls=1)
        run = run.model_copy(update={"runtime_state": RUNTIME_SNAPSHOT.dump_json(snapshot).decode()})
        journal = ApplicationRuntimeJournal(store, run, (), clock, catalog=runner.tools.catalog)
        journal.active_models[job.job_ref] = "model_original"
        business = ApplicationRuntimeTools(journal, runner.tools, authorization, runner.validator)
        assert runner._snapshot(journal, business) == snapshot
        message = ModelMessage(role=MessageRole.ASSISTANT, content_text="资料仅覆盖本次查询。")
        original = await business.finalize(job, message)
        assert json.loads(original.outcome_json or "{}")["limitations"] == list(declaration.limitations)
        document = json.loads(raw)
        document.pop("limitations")
        incomplete = dumps_canonical_json(document)
        damaged_job = replace(job, response_context_json=incomplete)
        if location == "finalize":
            with pytest.raises(RuntimeError, match="task_answer_declaration_invalid"):
                await business.finalize(damaged_job, message)
        else:
            if location == "receipt":
                damaged_job = replace(job, calls=(replace(receipt,
                    result=ToolResult("回答依据已确认。", response_context_json=incomplete)),))
            damaged = replace(snapshot, jobs=(damaged_job,))
            journal.run = run.model_copy(update={"runtime_state": RUNTIME_SNAPSHOT.dump_json(damaged).decode()})
            with pytest.raises(RuntimeError, match="task_answer_declaration_invalid"):
                runner._snapshot(journal, business)
        assert not model.requests

    asyncio.run(scenario())


def test_restart_after_checked_sources_delivers_supplement_without_a_model_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """准备回执已提交而尚未核验时，新的执行器使用该回执交付已核事实及补件请求。"""
    async def scenario() -> None:
        quote = "海梧公司2025年度场馆租金30000万元，同比增长20%。"
        source = replace(CITATION, quote=quote, source_label="场馆租金报告")

        async def read(_: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text=quote, citations=(source,))

        model = ScriptModel(native_tool_turn(("knowledge.search", {})), native_tool_turn(("task.prepare_answer", {
            "direct_quotes": [{"citation_id": source.citation_id, "text": quote}],
            "checks": [{"name": "场馆租金", "quotes": [0]}, {"name": "户外展演器材维护费", "quotes": []}],
            "limitations": ["尚缺维护明细表。"], "follow_up": "能否补充维护明细表原件？"})))
        runner, store, authorization, clock, run = await setup_run(
            model, tool=Tool(read))
        goal = ("海梧公司的报告期间为2025年度，金额单位为亿元。按约定的报告期间和金额单位，"
                "核对海梧公司的场馆租金、户外展演器材维护费；必须核查维护明细表原件，缺件时向我请求补件。")
        run = store._save_run(run.model_copy(update={"goal": goal}))
        with monkeypatch.context() as worker:
            worker.setattr(ApplicationRuntimeJournal, "begin_answer_validation",
                           AsyncMock(side_effect=asyncio.CancelledError))
            with pytest.raises(asyncio.CancelledError):
                await runner.run(run)
        saved = await store.get(OWNER, run.task_ref)
        assert saved.runtime_state and saved.lease_expires_at and saved.state is TaskState.RUNNING
        job = RUNTIME_SNAPSHOT.validate_json(saved.runtime_state).job(run.task_ref)
        receipt, = job.calls
        journal = ApplicationRuntimeJournal(
            store, saved, tuple(store.journal[saved.task_ref]), clock, catalog=runner.tools.catalog,
        )
        restored = ApplicationRuntimeTools(journal, runner.tools, authorization, runner.validator)
        assert receipt.result and restored.answers.prepared_without_text(job)
        assert not job.messages[-2].content_text
        assert job.response_context_json == receipt.result.response_context_json

        clock.now = saved.lease_expires_at + timedelta(microseconds=1)
        resumed_model = ScriptModel()
        resume = TaskRunner(store, resumed_model, runner.tools, authorization, clock=clock)
        save = ApplicationRuntimeJournal.save

        async def interrupt_after_receipt(journal: ApplicationRuntimeJournal, snapshot: RuntimeSnapshot,
                                          event: RuntimeEvent) -> None:
            await save(journal, snapshot, event)
            if event.kind == "job_finished":
                raise asyncio.CancelledError

        with monkeypatch.context() as worker:
            worker.setattr(ApplicationRuntimeJournal, "save", interrupt_after_receipt)
            with pytest.raises(asyncio.CancelledError):
                await resume.run(saved)
        adopted = await store.get(OWNER, run.task_ref)
        assert adopted.state is TaskState.RUNNING and adopted.result is None and adopted.lease_expires_at
        clock.now = adopted.lease_expires_at + timedelta(microseconds=1)
        outcome = await resume.run(adopted)
        assert not resumed_model.requests and outcome.round.model_calls == len(model.requests) == 2
        assert outcome.round.tool_calls == 2 and outcome.state is TaskState.WAITING_INPUT
        assert outcome.question and "维护明细表" in outcome.question
        assert outcome.result and all(text in outcome.result.text for text in ("3亿元", "增长20%", quote, "[^1]"))
        validate_task_run(outcome)
        assert outcome.result.partial_reason == "evidence_incomplete" and not task_result(outcome).available_formats
        assert outcome.result.citations == (source,) and any("维护明细表" in s for s in outcome.result.limitations)
        validation, = (s for s in store.journal[run.task_ref] if s.kind == "validation")
        assert outcome.question_step_ref == validation.step_ref and validation.input_json == job.response_context_json
        assert validation.result_json
        assert QUESTION_OUTCOME.validate_json(validation.result_json).report == outcome.result

    asyncio.run(scenario())


@pytest.mark.parametrize(("failure", "seconds", "failures", "calls", "delays"), [
    ("unavailable", 600, 2, 3, [0.5, 1.0]), ("unavailable", 600, 9, 3, [0.5, 1.0]),
    ("unavailable", 1, 9, 2, [0.5]), ("integrity_error", 600, 9, 1, []),
    ("resource_saturated", 600, 9, 3, [0.5, 1.0]), ("deadline_exhausted", 600, 9, 3, [0.5, 1.0]),
    ("partition_mismatch", 600, 9, 1, []), ("expired", 600, 9, 1, []),
    ("deadline", 600, 9, 1, []), ("invalid_clock", 600, 9, 1, []),
])
def test_recovery_uses_original_deadline_and_bounded_backoff(
    monkeypatch: pytest.MonkeyPatch, failure: str, seconds: int, failures: int, calls: int, delays: list[float],
) -> None:
    """来源授权区分预算耗尽与过期允许值；恢复不延长原截止，错配和完整性失败不重试。"""
    async def scenario() -> None:
        clock, actual_delays = Clock(), []
        attempts: list[datetime] = []
        invalid_clock = False
        clock.now = _NOW
        deadline = clock() + timedelta(seconds=seconds)
        query, auth = _Query(change_before_write=False), _Auth()
        scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
        material, evidence = query.materials[0], query.evidence[0]
        group = KnowledgeDependencyGroupV1(scope, _uuid(1), _uuid(6), 1, (
            KnowledgeHistoricalEvidenceBindingV1(
                KnowledgeHistoricalMaterialBindingV1(
                    material.source_ref, material.source_version_ref, material.material_ref, material.acl_policy,
                ),
                1, "CIT-01", evidence.evidence_unit_ref, "sha256:" + "3" * 64,
            ),
        ))
        runtime = KnowledgeConversationRuntime(
            query, auth, lambda: (clock(), -1 if invalid_clock else
                                 1_000_000_000 + int((clock() - _NOW).total_seconds() * 1_000_000_000)),
            lambda: _uuid(91), lambda _: None,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        original_deadline = knowledge_deadline(runtime, deadline)
        original = query.reauthorize

        async def reauthorize(request: HistoryReauthorizationRequestV1) -> KnowledgeReauthorizationResultV1:
            """只替换知识端结果；请求身份、时效校验和应用失败分流保持真实实现。"""
            nonlocal invalid_clock
            result = await original(request)
            assert result.authorization_expiry is not None
            expiry = min(
                result.authorization_expiry, request.caller_deadline.expires_at,
                request.user_access_snapshot.expires_at,
            )
            result = replace(result, authorization_expiry=expiry)
            if len(attempts) > failures:
                return result
            if failure == "partition_mismatch":
                return replace(result, knowledge_version_ref=_uuid(99))
            if failure == "expired":
                clock.now = expiry
                return result
            if failure == "deadline":
                clock.now = request.caller_deadline.expires_at
                return result
            if failure == "invalid_clock":
                invalid_clock = True
                return result
            if failure in {"resource_saturated", "deadline_exhausted"}:
                return replace(result, status=KnowledgeReauthorizationStatus.UNAVAILABLE,
                               authorization_expiry=None, materials=(), evidence_bindings=(),
                               failure_reason=KnowledgeResultReason(failure))
            return replace(result, status=KnowledgeReauthorizationStatus(failure), authorization_expiry=None,
                           materials=(), evidence_bindings=())

        monkeypatch.setattr(query, "reauthorize", reauthorize)
        context = build_test_trusted_context(scope_refs=("chat",), principal_id="user_test")

        async def operation() -> str:
            """每次重取身份并重核原证据绑定，不复用已失败的结果。"""
            attempts.append(clock())
            snapshot = await auth.current_knowledge_access_snapshot(context)
            await authorize_task_sources(runtime, snapshot, (EvidenceSourceBinding.from_group(group),),
                                         original_deadline)
            return "verified"

        async def sleep(delay: float) -> None:
            """仅推进原测试时钟，保持预算到期判断可复现。"""
            actual_delays.append(delay)
            clock.now += timedelta(seconds=delay)

        if failures < calls:
            result = await recover_task_dependency(operation, deadline_at=deadline, clock=clock, sleep=sleep)
            assert result == "verified"
        else:
            with pytest.raises(TaskDependencyUnavailable) as raised:
                await recover_task_dependency(operation, deadline_at=deadline, clock=clock, sleep=sleep)
            assert raised.value.reason_code == (
                "deadline_exhausted" if failure == "deadline"
                else "knowledge_resource_saturated" if failure == "resource_saturated"
                else "knowledge_query_timeout" if failure == "deadline_exhausted"
                else "knowledge_integrity_failed" if failure == "integrity_error" else "reauthorization_unavailable")
            assert raised.value.retryable is (failure in {"unavailable", "resource_saturated", "deadline_exhausted"})
        assert len(attempts) == calls and actual_delays == delays
        assert len(auth.snapshots) == len(query.checks) == calls
        assert all(request.caller_deadline == original_deadline for request in query.checks)
        assert all(value < deadline for value in attempts)
    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ("already_expired", "waiting", "late_return"))
def test_recovery_obeys_inherited_budget_before_call_and_after_cleanup(outcome: str) -> None:
    """原预算耗尽不再核权；等待到期和吞取消返回都不能交付允许结果。"""
    async def scenario() -> None:
        clock, calls, cancelled, finished = Clock(), 0, False, False

        async def operation() -> str:
            nonlocal calls, cancelled, finished
            calls += 1
            try:
                if outcome != "already_expired":
                    await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled = True
                if outcome != "late_return":
                    raise
            finally:
                finished = True
            return "late permission"

        budget = ExecutionBudget(monotonic() + (-1 if outcome == "already_expired" else 0.02))
        with bind_execution_budget(budget):
            async with asyncio.timeout(0.25):
                with pytest.raises(TaskDependencyUnavailable) as raised:
                    await recover_task_dependency(operation, deadline_at=clock() + timedelta(minutes=1), clock=clock)
        assert raised.value.reason_code == "deadline_exhausted" and not raised.value.retryable
        assert calls == int(outcome != "already_expired")
        assert cancelled is finished is (outcome != "already_expired")

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ("callback_timeout", "external_cancellation"))
def test_recovery_preserves_timeout_owner_and_external_cancellation(failure: str) -> None:
    """依赖自身的 TimeoutError 与调用方取消不冒充恢复边界到期，也不触发重试。"""
    async def scenario() -> None:
        clock, entered, calls = Clock(), asyncio.Event(), 0
        original_timeout = TimeoutError("dependency timeout")

        async def operation() -> None:
            nonlocal calls
            calls += 1
            entered.set()
            if failure == "callback_timeout":
                raise original_timeout
            await asyncio.Event().wait()

        with bind_execution_budget(ExecutionBudget(monotonic() + 10)):
            async with asyncio.timeout(0.25):
                worker = asyncio.create_task(recover_task_dependency(
                    operation, deadline_at=clock() + timedelta(minutes=1), clock=clock,
                ))
                await entered.wait()
                if failure == "external_cancellation":
                    worker.cancel("external stop")
                with pytest.raises(TimeoutError if failure == "callback_timeout" else asyncio.CancelledError) as raised:
                    await worker
        if failure == "callback_timeout":
            assert raised.value is original_timeout
        else:
            assert raised.value.args == ("external stop",)
        assert calls == 1 and worker.done()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_type", (StorageUnavailableError, StorageCommitOutcomeUnknown))
def test_recovery_stops_when_its_record_cannot_be_confirmed(
    failure_type: type[StorageUnavailableError] | type[StorageCommitOutcomeUnknown],
) -> None:
    """恢复登记不可用或提交未知时停止本组尝试，保留原授权原因及完整故障链。"""
    async def scenario() -> None:
        clock, calls, records, delays = Clock(), 0, [], []
        source = ValueError("source_unavailable")
        original = TaskAuthorizationUnavailable(
            "authorization_unavailable", retryable=True, reason_code="authorization_timeout",
        )
        storage = failure_type("recovery_record_unavailable")

        async def operation() -> None:
            nonlocal calls
            calls += 1
            raise original from source

        async def record(error: TaskDependencyUnavailable, attempt: int) -> None:
            assert error is original
            records.append(attempt)
            raise storage

        async def sleep(delay: float) -> None:
            delays.append(delay)

        with pytest.raises(TaskDependencyUnavailable) as caught:
            await recover_task_dependency(
                operation, deadline_at=clock() + timedelta(minutes=1), clock=clock, on_retry=record, sleep=sleep,
            )
        assert not caught.value.retryable and caught.value.reason_code == original.reason_code
        assert caught.value.__cause__ is storage and storage.__context__ is original
        assert original.__cause__ is source
        assert calls == 1 and records == [1] and not delays

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", (
    "authorization", "history_inspect", "history_bindings", "execution_bindings", "execution_bindings_unknown",
))
def test_runner_records_recovery_in_same_round_before_model_dispatch(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """核权恢复消费原轮预算；元数据不可读时暂停，未知提交不重试或全量保存正文。"""
    async def scenario() -> None:
        model = ScriptModel(task_answer_turns(TaskFinish(answer="已恢复。")))
        runner, store, _, clock, run = await setup_run(model)
        run = run.model_copy(update={"metadata": {
            **run.metadata, "history": [{"role": "assistant", "text": "private_history"}],
        }})
        store.runs[run.task_ref] = run
        inspect, bindings, save = store.inspect, store.bindings, store.save
        unknown = failure == "execution_bindings_unknown"
        storage_error = (StorageCommitOutcomeUnknown if unknown else StorageUnavailableError)("metadata_unavailable")
        binding_calls = failed_reads = 0
        recovered = False
        recover = store.recover
        failed_saves: list[TaskRun] = []

        async def recover_scheduled(owner: TaskOwner, task_ref: str, *, now: datetime) -> TaskRun:
            nonlocal recovered
            result = await recover(owner, task_ref, now=now)
            recovered = True
            return result

        async def inspect_metadata(owner: TaskOwner, task_ref: str) -> TaskRun:
            nonlocal failed_reads
            if failure == "history_inspect" and recovered:
                failed_reads += 1
                raise storage_error
            return await inspect(owner, task_ref)

        async def read_bindings(owner: TaskOwner, task_ref: str) -> tuple[TaskSourceBinding, ...]:
            nonlocal binding_calls, failed_reads
            binding_calls += 1
            if failure == "history_bindings" or (failure.startswith("execution_bindings") and binding_calls > 1):
                failed_reads += 1
                raise storage_error
            return await bindings(owner, task_ref)

        async def save_progress(current: TaskRun, *, expected_revision: int, claim_ref: str | None,
                                step: TaskStep | None = None) -> TaskRun:
            if failed_reads:
                failed_saves.append(current)
            return await save(current, expected_revision=expected_revision, claim_ref=claim_ref, step=step)

        class TemporaryAuthorization(Authorization):
            """授权服务故障只发生一次；存储故障由相应只读端口提供。"""

            async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
                """已验证调用次数确定一次暂时失败，后续沿真实授权替身重读。"""
                await super().authorize(run, source_bindings=source_bindings)
                if failure == "authorization" and len(self.calls) == 1:
                    raise TaskAuthorizationUnavailable("test_dependency", retryable=True)

        delays: list[float] = []

        async def sleep(delay: float) -> None:
            """推进同一原轮时钟，核对退避而不等待墙钟。"""
            delays.append(delay)
            clock.now += timedelta(seconds=delay)

        monkeypatch.setattr("app.application.tasks.recovery.asyncio.sleep", sleep)
        monkeypatch.setattr(store, "recover", recover_scheduled)
        monkeypatch.setattr(store, "inspect", inspect_metadata)
        monkeypatch.setattr(store, "bindings", read_bindings)
        monkeypatch.setattr(store, "save", save_progress)
        runner.authorization = TemporaryAuthorization()
        result = await runner.run(run)
        completed = failure == "authorization"
        assert result.state is (TaskState.COMPLETED if completed else TaskState.WAITING_INPUT)
        assert result.reason == (None if completed else "reauthorization_unavailable")
        assert len(model.requests) == result.round.model_calls == int(completed)
        assert delays == ([0.5] if completed else [] if unknown else [0.5, 1.0])
        assert result.round.deadline_at == run.round.deadline_at
        assert result.claim_ref is None and result.lease_expires_at is None
        assert store.runs[run.task_ref].metadata == run.metadata and not failed_saves
        recovery = [json.loads(step.input_json) for step in store.journal[run.task_ref]
                    if step.kind == "validation" and "dependency_recovery" in step.input_json]
        assert [item["attempt"] for item in recovery] == ([1] if completed else [] if unknown else [1, 2])
        if not completed:
            assert failed_reads == (1 if unknown else 3)
            assert len(runner.authorization.calls) == int(failure.startswith("execution_bindings"))
    asyncio.run(scenario())


@pytest.mark.parametrize(("safe", "failures", "calls", "completed"), [
    (True, 2, 3, True), (True, 9, 3, False), (False, 9, 1, False),
])
def test_tool_recovery_reauthorizes_and_never_replays_an_unsafe_call(
    monkeypatch: pytest.MonkeyPatch, safe: bool, failures: int, calls: int, completed: bool,
) -> None:
    """真实工具边界验证重试上限、重核次序和暂停原因，使用可控时钟避免退避等待。"""
    async def scenario() -> None:
        authorization_calls: list[int] = []

        async def read(context: TaskToolContext) -> TaskObservation:
            """暂时故障发生在工具内，重试必须先取得更新的任务授权。"""
            authorization_calls.append(len(authorization.calls))
            if len(authorization_calls) <= failures:
                raise TaskAuthorizationUnavailable("test_dependency", retryable=True,
                                                   reason_code="authorization_timeout")
            return await source_result(context)

        class RecoverableTool(Tool):
            """由工具所有者明确给出可安全重放的事实。"""

            @property
            def definition(self) -> ToolSpec:
                """恢复策略由同一工具定义表达，不能反射实现属性猜测。"""
                spec = super().definition
                return replace(spec, operations=(replace(spec.operations[0],
                    recovery="safe_retry" if safe else "block_unknown"),))

        tool = RecoverableTool(read)
        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
                            task_answer_turns(TaskFinish(answer="甲方案有前置条件。[^C1]", citation_ids=("C1",))))
        runner, store, authorization, clock, run = await setup_run(model, tool=tool)

        async def sleep(delay: float) -> None:
            """原轮时钟只前进，不改变任何额度或截止。"""
            clock.now += timedelta(seconds=delay)

        monkeypatch.setattr("app.application.tasks.recovery.asyncio.sleep", sleep)
        result = await runner.run(run)
        assert tool.calls == calls and result.round.tool_calls == (2 if completed else 1)
        assert authorization_calls == sorted(set(authorization_calls))
        assert result.round.deadline_at == run.round.deadline_at
        assert result.state is (TaskState.COMPLETED if completed else TaskState.WAITING_INPUT)
        assert result.reason == (None if completed else "authorization_timeout")
        steps = [step for step in store.journal[run.task_ref] if step.kind == "tool"]
        if not completed:
            assert all(step.state != "completed" and step.result_json is None for step in steps)
    asyncio.run(scenario())


@pytest.mark.parametrize("corruption", [None, "source_bindings", "unreadable_units", "duplicate_status"])
def test_continue_exposes_saved_cursor_and_rereads_original_observation(corruption: str | None) -> None:
    """原游标和来源随完整观察续接；缺字段或重复键不能重解释已采用事实。"""
    async def scenario() -> None:
        def unavailable(_request: ModelRequest) -> ModelTurn:
            """模拟已调用模型但无法获得结果的技术暂停。"""
            raise ModelUnavailable("model_result_unknown")

        async def read(context: TaskToolContext) -> TaskObservation:
            """返回持久化的原始阅读窗口及真实下一步游标。"""
            return replace(await source_result(context),
                data={"reading_ref": "reading_original", "next": {"unit_index": 180, "character_offset": 0}},
                source_bindings=(replace(source_binding(), material_refs=(), access_revision=7,
                    knowledge_version_ref="01940000-0000-7000-8000-000000000002"),),
                reading_coverage=(ReadingCoverage(reading_ref="reading_original", total_units=229,
                    start_unit=160, start_character=0, end_unit=180, end_character=0, read_characters=4000,
                    unreadable_units=(170,)),))

        model = ScriptModel(native_tool_turn(("knowledge.search", {})), unavailable)
        runner, store, authorization, clock, run = await setup_run(model, tool=Tool(read))
        waiting = await runner.run(run)
        assert waiting.state is TaskState.WAITING_INPUT and waiting.reason == "model_result_unknown"
        completed = [step for step in store.journal[run.task_ref] if step.kind == "tool" and step.state == "completed"]
        observation_ref = completed[0].step_ref
        if corruption is not None:
            original = completed[0]
            assert original.result_json is not None
            document = json.loads(original.result_json)
            assert document["source_bindings"] and document["reading_coverage"][0]["unreadable_units"] == [170]
            if corruption == "source_bindings":
                document.pop("source_bindings")
            elif corruption == "unreadable_units":
                document["reading_coverage"][0].pop("unreadable_units")
            raw = dumps_canonical_json(document)
            if corruption == "duplicate_status":
                raw = raw[:-1] + ',"status":"success"}'
            damaged = original.model_copy(update={"result_json": raw})
            journal = ApplicationRuntimeJournal(store, waiting, (original,), clock, catalog=runner.tools.catalog)
            assert journal.observations()[0].source_bindings
            journal.steps = [damaged]
            for restore in (journal.observations, lambda: validate_task_step_result(damaged)):
                with pytest.raises(RuntimeError, match="task_observation_invalid"):
                    restore()
            with pytest.raises(RuntimeError, match="task_observation_invalid"):
                await validate_reread_step(damaged, steps={}, source_scope=run.source_scope,
                                           maximum_depth=run.round.limits.delegation_depth)
            if corruption == "source_bindings":
                assert waiting.runtime_state is not None
                job = replace(RUNTIME_SNAPSHOT.validate_json(waiting.runtime_state).job(run.task_ref),
                    response_context_json=TypeAdapter(TaskAnswerDeclaration).dump_json(TaskAnswerDeclaration()).decode())
                journal.run = waiting.model_copy(update={"user_inputs": (TaskUserInput(
                    round_number=1, question_step_ref="question_original", question="原问题", answer="补充条件",
                ),)})
                journal.active_models[job.job_ref] = "model_original"
                tools = ApplicationRuntimeTools(journal, runner.tools, authorization, runner.validator)
                with pytest.raises(RuntimeError, match="task_observation_invalid"):
                    await tools.finalize(job, ModelMessage(role=MessageRole.ASSISTANT, content_text="原问题"))
            assert len(model.requests) == 2
            return
        continued = await store.control(OWNER, run.task_ref, expected_revision=waiting.revision,
            action="continue", now=clock(), new_round=ExecutionRound(
                time_calibration=TimeCalibrationSnapshot(),
                number=2, started_at=clock(), deadline_at=clock() + timedelta(seconds=600), limits=run.round.limits))
        model.turns.extend([
            native_tool_turn(("task.observe", {"observation_ref": observation_ref, "component": "text",
                                               "start": 0, "limit": 1000})),
            *task_answer_turns(TaskFinish(answer="甲方案有前置条件。[^C1]", citation_ids=("C1",))),
        ])
        result = await runner.run(continued)
        assert result.state is TaskState.COMPLETED and continued.round.number == 2
        continuation = next(message.content_text for message in model.requests[2].messages
                            if "incomplete_steps" in message.content_text)
        payload = json.loads(continuation.split("\n", 1)[1])
        original = next(item for item in payload["observations"] if item["observation_ref"] == observation_ref)
        assert original["next"] == {"unit_index": 180, "character_offset": 0}
        assert original["reading_coverage"][0]["end_unit"] == 180
        assert original["frozen_knowledge_versions"] == [["01940000-0000-7000-8000-000000000002", 7]]
        assert len(continuation.split("\n", 1)[1].encode()) <= run.round.limits.input_bytes // 4
        assert payload["incomplete_steps"]
        assert any("甲方案有前置条件" in message.content_text for message in model.requests[-1].messages)
    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["conversation_id", "user_message_id"])
@pytest.mark.parametrize("invalid", [1, False, [], {}, " ", ""])
def test_task_identity_rejects_non_text_or_empty_metadata(field: str, invalid: object) -> None:
    """数据库文本提取会把数字转为文本。写入及重读必须在此之前拒绝身份混淆。"""
    _, _, _, _, run = asyncio.run(setup_run(ScriptModel()))
    payload = run.model_dump()
    payload["metadata"][field] = invalid
    with pytest.raises(ValueError, match=f"task_{field}_invalid"):
        type(run).model_validate(payload)
