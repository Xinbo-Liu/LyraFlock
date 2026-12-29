"""验证任务通过真实观察再规划、共享预算及取消/恢复边界，而非只匹配实现细节。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Literal
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import JsonValue

from agent_contracts.foundation.document_media import DocumentPassage
from agent_contracts.observability.diagnostics import DiagnosticEvent
from agent_contracts.observability.runtime_logs import project_runtime_log_message_v1
from agent_contracts.runtime.execution_budget import remaining_execution_seconds
from agent_contracts.runtime.execution_dispatch import (
    ExternalCallDispatch,
    ExternalCallKind,
    record_external_dispatch,
    record_model_usage,
)
from agent_contracts.runtime.model import ModelFinishReason, ModelProviderRequest, ModelProviderResponse
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ModelUsage
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import (
    CalculationRecord,
    ReadingCoverage,
    TaskAnswer,
    TaskAskUser,
    TaskCalculation,
    TaskDirectQuote,
    TaskFinish,
    TaskObservation,
    TaskQuestionOption,
)
from agent_contracts.tasks.sources import TaskSourceBinding
from agent_runtime.state import CallRecord, JobStatus, RuntimeEvent, RuntimeJob, RuntimeLimits, RuntimeSnapshot
from app.application.conversation.knowledge_log_inventory import validate_application_retained_logs_v1
from app.application.plugins.snapshots import decode_round_catalog
from app.application.storage_errors import StorageCommitOutcomeUnknown
from app.application.tasks import runtime_journal
from app.application.tasks.attachment_tool import AttachmentReading, AttachmentTool
from app.application.tasks.delegation import delegation_anchor_ref
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskConflict
from app.application.tasks.models import TaskOwner, TaskRun, TaskState, TaskStep
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.ports import TaskToolAccess, TaskToolContext
from app.application.tasks.runner import TaskRunner, model_capacity
from app.application.tasks.runtime_snapshot import RUNTIME_SNAPSHOT
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.observability.logger import DIAGNOSTIC_LOGGER_NAME, JsonRedactingFormatter
from app.schemas.attachments import AttachmentData
from model_gateway.admission import ModelResourceAdmission
from model_gateway.native import NativeModelGateway
from model_gateway.providers.contracts import ModelProviderCompiledContract
from tests.security_value_test_support import synthetic_jwt
from tests.unit.tasks.support import (
    CITATION,
    OWNER,
    Authorization,
    ScriptModel,
    ScriptResult,
    Tool,
    native_assistant_turn,
    native_tool_turn,
    setup_run,
    source_result,
    task_answer_turns,
    task_ask_user_turn,
    tool_reply,
)


@pytest.mark.parametrize("example", [False, True])
def test_printed_tool_call_requires_native_dispatch_or_a_documented_example(example: bool) -> None:
    async def run() -> None:
        command = 'knowledge.search "海梧公司 场馆租金"'
        documentation = f"调用示例：\n\n```text\n{command}\n```"
        tool = Tool(source_result)
        model = ScriptModel(native_assistant_turn(documentation if example else command),
            native_tool_turn(("knowledge.search", {"query": "甲方案"})),
            task_answer_turns(TaskFinish(answer="甲方案有前置条件。[^C1]", citation_ids=("C1",))))
        runner, store, _, _, task = await setup_run(model, tool=tool)
        goal = "给出工具调用示例。" if example else "查阅资料后报告结论。"
        task = store._save_run(task.model_copy(update={"goal": goal}))
        result = await runner.run(task)
        assert result.state is TaskState.COMPLETED and result.result
        assert result.result.text == (documentation if example else "甲方案有前置条件。[^1]")
        assert tool.calls == (0 if example else 1)

    asyncio.run(run())


def test_late_tool_receipts_keep_the_same_observation_order_after_reopening() -> None:
    """两个工具逆序返回时，实际派发和完成回执均沿用最初的步骤次序。"""
    async def scenario() -> None:
        runner, store, _, clock, run = await setup_run(ScriptModel())
        run = await store.claim(OWNER, run.task_ref, expected_revision=run.revision, claim_ref="claim",
                                now=clock(), lease_expires_at=clock() + timedelta(seconds=45))
        journal = runtime_journal.ApplicationRuntimeJournal(store, run, (), clock, catalog=runner.tools.catalog)
        intents = [TaskStep(
            task_ref=run.task_ref, round_number=1, sequence=sequence, step_ref=f"step_{sequence}",
            kind="tool", state="dispatched", created_at=clock(), updated_at=clock(),
            input_json='{"tool_ref":"knowledge.search","arguments":{"query":"资料"}}',
        ) for sequence in (1, 2)]
        for step in intents:
            await journal.update(step=step)
        await journal.record_dispatch(intents[0].step_ref, ExternalCallDispatch(
            ExternalCallKind.KNOWLEDGE_QUERY, "first", "a" * 64,
        ))
        assert [step.sequence for step in journal.steps] == [1, 2]
        for step in reversed(intents):
            receipt = TaskObservation(
                tool_ref="knowledge.search", status="success", text="已读取", observation_ref=step.step_ref,
            )
            await journal.update(step=step.model_copy(update={
                "state": "completed", "result_json": json.dumps(asdict(receipt)),
            }))
        restored = runtime_journal.ApplicationRuntimeJournal(
            store, journal.run, await store.steps(OWNER, run.task_ref), clock, catalog=runner.tools.catalog,
        )
        assert [item.observation_ref for item in journal.observations()] == [step.step_ref for step in intents]
        assert restored.observations() == journal.observations()

    asyncio.run(scenario())


def test_recovery_and_runtime_event_keep_distinct_step_sequences(monkeypatch: pytest.MonkeyPatch) -> None:
    """并发恢复与运行事件按序采用；恢复计数只在内存结束，心跳不重写私有快照。"""
    async def scenario() -> None:
        runner, store, _, clock, run = await setup_run(ScriptModel())
        run = await store.claim(OWNER, run.task_ref, expected_revision=run.revision,
                                claim_ref="claim", now=clock(),
                                lease_expires_at=clock() + timedelta(seconds=60))
        job = RuntimeJob(run.task_ref, run.goal, (ModelMessage(role=MessageRole.USER, content_text=run.goal),))
        snapshot = RuntimeSnapshot(run.task_ref, run.round.deadline_at.timestamp(), run.round.limits, (job,))
        journal = runtime_journal.ApplicationRuntimeJournal(store, run, (), clock, catalog=runner.tools.catalog)
        entered, release, saving = asyncio.Event(), asyncio.Event(), asyncio.Event()
        record = store.record_recovery
        original_save = store.save
        ordinary_saves: list[TaskRun] = []

        async def save_progress(current: TaskRun, *, expected_revision: int, claim_ref: str | None,
                                step: TaskStep | None = None) -> TaskRun:
            ordinary_saves.append(current)
            return await original_save(current, expected_revision=expected_revision, claim_ref=claim_ref, step=step)

        async def blocked_recovery(
            owner: TaskOwner, task_ref: str, *, expected_revision: int, claim_ref: str | None,
            now: datetime, reason: str, attempt: int, parent_step_ref: str | None = None,
        ) -> tuple[TaskRun, TaskStep]:
            """保留真实恢复采用，只控制存储等待期间另一事件进入的时机。"""
            entered.set()
            await release.wait()
            return await record(owner, task_ref, expected_revision=expected_revision, claim_ref=claim_ref,
                                now=now, reason=reason, attempt=attempt, parent_step_ref=parent_step_ref)

        async def save_feedback() -> None:
            """恢复尚未返回时进入真实运行事件入口，后续采用继续使用原日志锁。"""
            saving.set()
            await journal.save(snapshot, RuntimeEvent("answer_feedback", job.job_ref,
                                                      payload_json='{"status":"rejected"}'))

        monkeypatch.setattr(store, "record_recovery", blocked_recovery)
        monkeypatch.setattr(store, "save", save_progress)
        async with asyncio.timeout(2), asyncio.TaskGroup() as workers:
            workers.create_task(journal.update(recovery=(delegation_anchor_ref(job), "authorization_timeout", 1)))
            await entered.wait()
            workers.create_task(save_feedback())
            await saving.wait()
            release.set()

        steps = store.journal[run.task_ref]
        assert [step.sequence for step in steps] == [1, 2]
        assert len({step.step_ref for step in steps}) == 2
        assert journal.steps == steps
        assert steps[0].error_code == "authorization_timeout"
        assert json.loads(steps[0].input_json)["action"] == "dependency_recovery"
        assert json.loads(steps[1].result_json or "{}") == {"status": "rejected"}
        await journal.update(recovery=(delegation_anchor_ref(job), "authorization_timeout", 1))
        recovering = store.runs[run.task_ref]
        await journal.update(recovery_finished=True)
        assert store.runs[run.task_ref] == recovering
        still_recovering = journal.run
        assert still_recovering.reason == "transient_recovery"
        await journal.update(recovery_finished=True)
        assert journal.run.reason is None and journal.run.revision == recovering.revision
        assert store.runs[run.task_ref] == recovering
        await journal.update()
        assert store.runs[run.task_ref].reason is None
        assert journal.run.runtime_state == recovering.runtime_state
        assert len(ordinary_saves) == 1
        await journal.save(snapshot, RuntimeEvent("answer_feedback", job.job_ref,
                                                  payload_json='{"status":"rejected"}'))
        assert len(ordinary_saves) == 2
        assert [step.sequence for step in journal.steps] == [1, 2, 3, 4]
    asyncio.run(scenario())


def test_incompatible_round_contract_pauses_until_explicit_continuation() -> None:
    """原轮合同变化后暂停并释放执行权，只有显式继续才能按新控制声明执行。"""
    async def scenario() -> None:
        model = ScriptModel(native_assistant_turn("可按当前范围继续处理。"))
        runner, store, authorization, clock, run = await setup_run(model)
        catalog = decode_round_catalog(runner.tools.capture(run.metadata))
        catalog = replace(catalog, tools=tuple(
            replace(spec, contract_version=spec.contract_version + 1) if spec.tool_ref == "task.ask_user" else spec
            for spec in catalog.tools
        ))
        store.runs[run.task_ref] = run.model_copy(update={
            "round": run.round.model_copy(update={"tool_catalog_json": catalog.encode()})})

        paused = await runner.run(run)
        assert paused.state is TaskState.WAITING_INPUT and paused.reason == "runtime_blocked"
        assert paused.claim_ref is None and paused.lease_expires_at is None
        assert paused.round.model_calls == 0 and not model.requests
        clock.now += timedelta(seconds=TASK_POLICY.lease_seconds + 1)
        assert await store.recovery_candidates(now=clock()) == ()
        assert (await runner.run(run)).revision == paused.revision
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            await service.continue_task(OWNER, run.task_ref, expected_revision=paused.revision,
                round_number=paused.round.number, request_key="continue_test")
            continued = await service.get(OWNER, run.task_ref)
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert continued.round.number == result.round.number == 2
            assert result.state is TaskState.COMPLETED and result.result is not None
            assert result.result.text == "可按当前范围继续处理。" and len(model.requests) == 1
            assert store.execution_rounds[(run.task_ref, 1)].tool_catalog_json == catalog.encode()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("member", ("root", "child"))
def test_recovery_pauses_an_incomplete_tool_batch_without_dispatch(member: str) -> None:
    """原快照中的截断工具批次保留为私有历史，恢复须暂停整轮并释放执行权。"""
    async def scenario() -> None:
        model = ScriptModel(task_ask_user_turn(TaskAskUser(question="请补充资料范围。")))
        tool = Tool(source_result)
        runner, store, _, clock, run = await setup_run(model, tool=tool)
        initial = ModelMessage(role=MessageRole.USER, content_text=run.goal)
        message = native_tool_turn(("knowledge.search", {"query": "甲方案"})).message
        root = RuntimeJob(run.task_ref, run.goal, (initial,))
        active = root if member == "root" else RuntimeJob(
            "child_saved", "核实资料", (initial,), parent_ref=root.job_ref,
            created_by_call_ref="delegate_saved", depth=1,
        )
        active = replace(active, messages=(*active.messages, message),
                         calls=tuple(CallRecord(call) for call in message.tool_calls), incomplete_output=True)
        snapshot = RuntimeSnapshot(
            run.task_ref, run.round.deadline_at.timestamp(), run.round.limits,
            (active,) if member == "root" else (root, active), model_calls=1,
            delegations=int(member == "child"),
        )
        store.runs[run.task_ref] = run.model_copy(update={
            "round": run.round.model_copy(update={"model_calls": snapshot.model_calls,
                                                  "delegation_tasks": snapshot.delegations}),
            "runtime_state": RUNTIME_SNAPSHOT.dump_json(snapshot).decode(),
        })

        paused = await runner.run(run)
        assert paused.state is TaskState.WAITING_INPUT and paused.reason == "model_result_unknown"
        assert paused.claim_ref is None and paused.lease_expires_at is None
        assert not model.requests and tool.calls == 0
        assert (paused.round.model_calls, paused.round.tool_calls, paused.round.delegation_tasks) == (
            snapshot.model_calls, snapshot.tool_calls, snapshot.delegations,
        )
        assert paused.runtime_state is not None
        retained = RUNTIME_SNAPSHOT.validate_json(paused.runtime_state)
        assert retained.deadline_unix == snapshot.deadline_unix and retained.limits == snapshot.limits
        assert retained.job(root.job_ref).status is JobStatus.BLOCKED
        assert retained.job(active.job_ref).messages == active.messages
        assert retained.job(active.job_ref).calls == active.calls
        assert retained.job(active.job_ref).incomplete_output
        clock.now += timedelta(seconds=TASK_POLICY.lease_seconds + 1)
        assert await store.recovery_candidates(now=clock()) == ()
        assert (await runner.run(run)).revision == paused.revision

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ("step_read", "journal_decode"))
def test_failed_history_initialization_releases_the_execution_lease(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """领取后无法读取或解析原步骤时终止本次执行，避免同一损坏任务不断重新领取租约。"""
    async def scenario() -> None:
        model = ScriptModel()
        runner, store, _, clock, run = await setup_run(model)
        if failure == "step_read":
            async def unreadable_steps(*args: object, **kwargs: object) -> tuple[TaskStep, ...]:
                """模拟持久步骤解码失败；故障只影响读取，终止状态仍可保存。"""
                raise ValueError("task_step_decode_failed")

            monkeypatch.setattr(store, "steps", unreadable_steps)
        else:
            store.journal[run.task_ref].append(TaskStep(
                task_ref=run.task_ref, round_number=1, sequence=1, step_ref="invalid_model_history",
                kind="model", state="completed", created_at=clock(), updated_at=clock(), input_json="{",
            ))

        with pytest.raises(ValueError):
            await runner.run(run)
        failed = await store.get(OWNER, run.task_ref)
        assert failed.state is TaskState.FAILED and failed.reason == "execution_failed"
        assert failed.claim_ref is None and failed.lease_expires_at is None
        assert not model.requests and failed.round.model_calls == 0
        clock.now += timedelta(seconds=TASK_POLICY.lease_seconds + 1)
        assert await store.recovery_candidates(now=clock()) == ()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ("timeout", "timeout_empty", "timeout_private", "conflict", "cancelled"))
def test_history_initialization_preserves_interruption_semantics(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str,
) -> None:
    """超时以固定原因暂停并保留安全位置；并发与协程取消不改变原语义。"""
    async def scenario() -> None:
        model = ScriptModel()
        runner, store, _, clock, run = await setup_run(model)

        async def interrupted_steps(*args: object, **kwargs: object) -> tuple[TaskStep, ...]:
            """精确在已领取、尚未建立日志的位置触发中断。"""
            if failure.startswith("timeout"):
                message = {"timeout": "history_read_timed_out", "timeout_empty": "",
                           "timeout_private": "synthetic-sensitive timeout at /private/example/source"}[failure]
                raise TimeoutError(message)
            if failure == "cancelled":
                raise asyncio.CancelledError
            current = store.runs[run.task_ref]
            await store.control(OWNER, run.task_ref, expected_revision=current.revision,
                                action="cancel", now=clock())
            raise TaskConflict("task_history_changed")

        monkeypatch.setattr(store, "steps", interrupted_steps)
        if failure == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await runner.run(run)
            current = await store.get(OWNER, run.task_ref)
            assert current.state is TaskState.RUNNING and current.claim_ref is not None
        else:
            result = await runner.run(run)
            current = await store.get(OWNER, run.task_ref)
            assert result == current
            assert current.claim_ref is None and current.lease_expires_at is None
            assert current.state is (TaskState.WAITING_INPUT if failure.startswith("timeout") else TaskState.CANCELLED)
            assert current.reason == ("runtime_blocked" if failure.startswith("timeout") else None)
        assert not model.requests and current.round.model_calls == 0

    asyncio.run(scenario())
    records = [record for record in caplog.records if record.name == DIAGNOSTIC_LOGGER_NAME
               and getattr(record, "event_name", None) == "internal.failure"]
    assert len(records) == int(failure.startswith("timeout"))
    if records:
        line = JsonRedactingFormatter().format(records[0])
        record = json.loads(line)
        assert record["context"]["failure_stage"] == "execution_timeout"
        assert record["exception"]["message"] == "exception_details_withheld"
        assert json.loads(record["exception"]["traceback"])["causes"][0]["function"] == "interrupted_steps"
        assert "synthetic-sensitive" not in line and "/private/example/source" not in line
        assert validate_application_retained_logs_v1(
            service_code="backend", stdout=line + "\n", stderr="",
        ).record_count == 1


@pytest.mark.parametrize("outcome", ("wait", "revoke", "cancel"))
def test_interruption_waits_for_inflight_heartbeat_before_changing_state(
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    """心跳已进入保存时，异常收尾等待其采用再裁决；外部取消仍由原 CAS 保护。"""
    async def scenario() -> None:
        model = ScriptModel()
        runner, store, _, clock, run = await setup_run(model)
        heartbeat_entered, release, heartbeat_saved = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_renew, original_control = store.renew_execution, store.control

        class InterruptedAuthorization(Authorization):
            """授权中断发生在同一 claim 的心跳已开始保存之后。"""

            async def authorize(self, current: TaskRun, *,
                                source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
                """在真实心跳写入期间报告授权中断，不让模型先取得派发权。"""
                await super().authorize(current, source_bindings=source_bindings)
                if current.state is TaskState.RUNNING:
                    await heartbeat_entered.wait()
                    if outcome == "revoke":
                        raise TaskAuthorizationDenied("authorization_revoked")
                    raise TaskAuthorizationUnavailable("authorization_unavailable")

        async def delayed_renew(owner: TaskOwner, task_ref: str, *, expected_revision: int, claim_ref: str,
                                now: datetime, reason: str | None) -> TaskRun:
            """让已进入存储的心跳晚于授权异常完成，但使用原 claim/CAS 续租。"""
            heartbeat_entered.set()
            await release.wait()
            updated = await original_renew(owner, task_ref, expected_revision=expected_revision,
                                           claim_ref=claim_ref, now=now, reason=reason)
            heartbeat_saved.set()
            return updated

        async def controlled_heartbeat(journal: runtime_journal.ApplicationRuntimeJournal,
                                       stop: asyncio.Event) -> None:
            """用明确事件替代十秒时钟，保留 journal.update 的锁和版本采用。"""
            async def release_on_stop() -> None:
                """允许已进入存储的心跳在停止通知后完成，模拟真实未决 I/O。"""
                await stop.wait()
                release.set()

            watcher = asyncio.create_task(release_on_stop())
            try:
                await journal.update()
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

        async def delayed_control(owner: TaskOwner, task_ref: str, *, expected_revision: int,
                                  action: Literal["wait", "revoke"], now: datetime,
                                  reason: str | None = None) -> TaskRun:
            """若状态切换先到则让心跳先提交，确定复现旧版本的 CAS 冲突。"""
            release.set()
            await heartbeat_saved.wait()
            if outcome == "cancel":
                current = store.runs[run.task_ref]
                await original_control(OWNER, run.task_ref, expected_revision=current.revision,
                                       action="cancel", now=clock())
            return await original_control(owner, task_ref, expected_revision=expected_revision,
                                          action=action, now=now, reason=reason)

        runner.authorization = InterruptedAuthorization()
        monkeypatch.setattr(store, "renew_execution", delayed_renew)
        monkeypatch.setattr(store, "control", delayed_control)
        monkeypatch.setattr(runner, "_heartbeat", controlled_heartbeat)
        result = await asyncio.wait_for(runner.run(run), timeout=2)
        current = await store.get(OWNER, run.task_ref)
        assert current.state is {"wait": TaskState.WAITING_INPUT, "revoke": TaskState.REVOKED,
                                 "cancel": TaskState.CANCELLED}[outcome]
        assert current.claim_ref is None and current.lease_expires_at is None
        assert not model.requests and current.round.model_calls == 0
        if outcome != "cancel":
            assert result == current

    asyncio.run(scenario())


@pytest.mark.parametrize(("cleanup_error_type", "interruption"), [
    pytest.param(OSError, "none", id="heartbeat_failed"),
    pytest.param(OSError, "cancelled", id="cancelled_with_heartbeat_failure"),
    pytest.param(OSError, "failed", id="primary_and_heartbeat_failed"),
    pytest.param(None, "cancelled", id="cancelled_heartbeat"),
])
def test_shutdown_preserves_recoverable_task_when_cleanup_storage_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    cleanup_error_type: type[Exception] | None, interruption: str,
) -> None:
    """在途心跳失败保留原取消或主异常并独立诊断，纯取消不造失败日志。"""
    cancelled = interruption == "cancelled"

    async def scenario() -> None:
        runner, store, _, clock, run = await setup_run(
            ScriptModel(task_answer_turns(TaskFinish(answer="已完成。"))))
        entered, heartbeat_entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_renew = store.renew_execution
        storage_error = (cleanup_error_type("synthetic-sensitive-cleanup-text")
                         if cleanup_error_type is not None else None)
        primary_error = ValueError("synthetic-sensitive-primary-text")
        heartbeat_owner: asyncio.Task[None] | None = None

        class InterruptibleAuthorization(Authorization):
            """未决心跳确立后，才允许服务关闭进入取消路径。"""

            async def authorize(self, current: TaskRun, *,
                                source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
                await super().authorize(current, source_bindings=source_bindings)
                if current.state is not TaskState.RUNNING:
                    return
                await heartbeat_entered.wait()
                entered.set()
                if cancelled:
                    await asyncio.Event().wait()
                release.set()
                if interruption == "failed":
                    raise primary_error

        async def cleanup_renew(owner: TaskOwner, task_ref: str, *, expected_revision: int, claim_ref: str,
                                now: datetime, reason: str | None) -> TaskRun:
            """只让在途心跳续租失败，终态写入仍使用原存储。"""
            if asyncio.current_task() is heartbeat_owner:
                heartbeat_entered.set()
                await release.wait()
                if storage_error is not None:
                    raise storage_error
            return await original_renew(owner, task_ref, expected_revision=expected_revision,
                                        claim_ref=claim_ref, now=now, reason=reason)

        async def heartbeat(journal: runtime_journal.ApplicationRuntimeJournal, stop: asyncio.Event) -> None:
            """用停止事件释放真实日志写入，不等待十秒心跳间隔。"""
            nonlocal heartbeat_owner
            heartbeat_owner = asyncio.current_task()

            async def release_on_stop() -> None:
                await stop.wait()
                release.set()

            watcher = asyncio.create_task(release_on_stop())
            try:
                await journal.update()
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

        authorization = runner.authorization = InterruptibleAuthorization()
        monkeypatch.setattr(store, "renew_execution", cleanup_renew)
        monkeypatch.setattr(runner, "_heartbeat", heartbeat)
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            if cancelled:
                service._schedule(run)
                worker = service._workers[run.task_ref, run.round.number]
                await asyncio.wait_for(entered.wait(), timeout=2)
                await asyncio.wait_for(service.aclose(), timeout=2)
                assert worker.cancelled()
            else:
                try:
                    raise ValueError("previously_handled_failure")
                except ValueError:
                    if interruption == "failed":
                        with pytest.raises(ValueError) as primary:
                            await runner.run(run)
                        assert primary.value is primary_error
                    else:
                        with pytest.raises(OSError) as raised:
                            async with asyncio.timeout(2):
                                await runner.run(run)
                        assert raised.value is storage_error
            current = await store.get(OWNER, run.task_ref)
            assert current.state is (TaskState.RUNNING if cancelled else TaskState.FAILED)
            assert (current.claim_ref is not None) is cancelled
            assert current.round.deadline_at == run.round.deadline_at
        finally:
            release.set()
            await service.aclose()

    asyncio.run(scenario())
    records = [record for record in caplog.records if record.name == DIAGNOSTIC_LOGGER_NAME
               and getattr(record, "event_name", None) == "internal.failure"]
    assert len(records) == int(interruption != "none" and cleanup_error_type is OSError)
    assert "synthetic-sensitive" not in caplog.text
    if records:
        line = JsonRedactingFormatter().format(records[0])
        record = json.loads(line)
        assert record["operation_id"] == "task.heartbeat.task_test" and record["trace_id"] == "trace_test"
        assert record["exception"]["message"] == "exception_details_withheld"
        assert json.loads(record["exception"]["traceback"])["causes"][0]["function"] == "cleanup_renew"
        assert "synthetic-sensitive" not in line
        assert validate_application_retained_logs_v1(
            service_code="backend", stdout=line + "\n", stderr="").record_count == 1


@pytest.mark.parametrize("cancel", (False, True))
def test_model_queue_wait_obeys_original_deadline_and_records_terminal_phase(cancel: bool) -> None:
    """等待外层容量时截止或取消都不得派发模型，也不得归还另一个 owner 的许可。"""
    async def scenario() -> None:
        model = ScriptModel()
        runner, _store, _, _, run = await setup_run(model)
        entered = asyncio.Event()
        events: list[DiagnosticEvent] = []

        def emit(event: DiagnosticEvent) -> None:
            """保留排队终态事件，核对未派发调用的诊断。"""
            events.append(event)

        class OccupiedSemaphore(asyncio.Semaphore):
            """准确通知测试已进入排队，不依赖固定 sleep 猜测状态。"""
            async def acquire(self) -> Literal[True]:
                entered.set()
                return await super().acquire()

        semaphore = OccupiedSemaphore(0)
        runner.model_semaphore = semaphore
        runner.model_timeout_seconds = 1 if cancel else 0.02
        runner.diagnostic_emitter = emit
        task = asyncio.create_task(runner.run(run))
        await asyncio.wait_for(entered.wait(), timeout=1)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await asyncio.wait_for(task, timeout=1)
            assert result.state is TaskState.WAITING_INPUT
        assert not model.requests and semaphore.locked()
        assert len(events) == 1
        assert isinstance(events[0].context, dict)
        assert events[0].context["phase"] == "task_queue_wait"
        duration = events[0].context["duration_ms"]
        assert isinstance(duration, int) and duration >= 0
        assert events[0].status == ("cancelled" if cancel else "failed")

    asyncio.run(scenario())


@pytest.mark.parametrize(("queue", "failure"), [
    ("task", "revoked"), ("resource", "revoked"), ("task", "unavailable"), ("resource", "unavailable"),
    ("resource", "narrowed"), ("task", "unrelated"),
])
def test_model_dispatch_rechecks_authorization_after_capacity_wait(queue: str, failure: str) -> None:
    """外层或共享资源排队后重新核权；撤权与核权不可用均在 provider 收到资料前停止。"""
    async def scenario() -> None:
        entered = asyncio.Event()
        sent = 0

        class Provider:
            """资料进入提供方即记录派发，不能用后置的结果拒绝掩盖实际发送。"""

            def validate_native_request(self, request: ModelRequest, *, temperature: float) -> None:
                """本用例的中立请求有效，输入校验不参与排队和授权裁决。"""

            async def astart(self) -> None:
                """本端口没有外部资源。"""

            async def aclose(self) -> None:
                """本端口没有外部资源。"""

            async def generate(self, request: ModelProviderRequest) -> ModelProviderResponse:
                nonlocal sent
                sent += 1
                assert failure in {"narrowed", "unrelated"}
                assert ("knowledge.search" in {tool.tool_ref for tool in request.native_request.tools}) == (
                    failure == "unrelated")
                body = native_assistant_turn("使用当前范围作答。")
                return ModelProviderResponse(body.message.content_text, ModelFinishReason.STOP, "provider_test_v1",
                    request_hash=request.request_hash, provider_input_hash=request.provider_input_hash,
                    native_turn=body)

        class ObservedAdmission(ModelResourceAdmission):
            """保留真实容量互斥，仅通知共享资源等待已经开始。"""

            @asynccontextmanager
            async def exclusive(self, *, resource_ref: str, timeout_seconds: float) -> AsyncIterator[None]:
                if queue == "resource":
                    entered.set()
                async with super().exclusive(resource_ref=resource_ref, timeout_seconds=timeout_seconds):
                    yield

        class ObservedSemaphore(asyncio.Semaphore):
            """保留真实外层许可，仅通知任务等待已经开始。"""

            async def acquire(self) -> Literal[True]:
                if queue == "task":
                    entered.set()
                return await super().acquire()

        class CurrentAuthorization(Authorization):
            """在指定等待窗口切换真实授权端口返回的控制流。"""
            error: Exception | None = None

            async def authorize(self, run: TaskRun, *,
                                source_bindings: tuple[TaskSourceBinding, ...] = ()) -> TaskToolAccess | None:
                access = await super().authorize(run, source_bindings=source_bindings)
                if self.error is not None:
                    raise self.error
                return access

        class ScopedTool(Tool):
            @property
            def definition(self) -> ToolSpec:
                base = super().definition
                return replace(base, operations=(replace(base.operations[0], required_scopes=("report.read",)),))

        admission = ObservedAdmission()
        model = NativeModelGateway(provider=Provider(), admission=admission,
            contract=ModelProviderCompiledContract("provider_test_v1", "config_test", "resource_test", 2.0, 0.0),
            new_ref=lambda kind: kind + "_" + "a" * 32)
        runner, store, _, _, run = await setup_run(model, tool=ScopedTool(source_result))
        access = TaskToolAccess(scope_refs=frozenset({"report.read", "other.read"}))
        run = store._save_run(run.model_copy(update={"metadata": {**run.metadata, "identity_ref": {
            "tool_refs": [], "scope_refs": sorted(access.scope_refs)}}}))
        authorization = CurrentAuthorization(access)
        runner.authorization = authorization
        semaphore = ObservedSemaphore(0 if queue == "task" else 1)
        runner.model_semaphore = semaphore
        async with (admission.acquire("resource_test", remaining=lambda: 2.0)
                    if queue == "resource" else nullcontext()):
            running = asyncio.create_task(runner.run(run))
            await asyncio.wait_for(entered.wait(), timeout=1)
            if failure in {"narrowed", "unrelated"}:
                authorization.access = TaskToolAccess(scope_refs=(
                    frozenset({"report.read"}) if failure == "unrelated" else frozenset()))
            else:
                authorization.error = (TaskAuthorizationDenied("revoked") if failure == "revoked"
                                       else TaskAuthorizationUnavailable("authorization_unavailable"))
            if queue == "task":
                semaphore.release()
        try:
            result = await asyncio.wait_for(running, timeout=1)
            if failure in {"narrowed", "unrelated"}:
                assert sent == 1 and result.state is TaskState.COMPLETED
                assert result.round.model_calls == (2 if failure == "narrowed" else 1)
            else:
                assert sent == 0
                assert result.state is (TaskState.REVOKED if failure == "revoked" else TaskState.WAITING_INPUT)
                assert result.reason == (
                    "authorization_revoked" if failure == "revoked" else "reauthorization_unavailable")
            assert result.claim_ref is None and result.lease_expires_at is None
            assert sum(len(step.dispatches) for step in store.journal[run.task_ref]) == sent
            assert not semaphore.locked()
            async with admission.exclusive(resource_ref="resource_test", timeout_seconds=0.1):
                pass
        finally:
            if not running.done():
                running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            await admission.aclose()

    asyncio.run(scenario())


def test_configured_task_capacity_allows_overlapping_models_and_records_wait() -> None:
    """两个独立任务真正同时进入模型，且获得原剩余截止和各自排队诊断。"""
    async def scenario() -> None:
        both_entered, finish = asyncio.Event(), asyncio.Event()
        active = 0
        observed_budgets = []
        events: list[DiagnosticEvent] = []

        def emit(event: DiagnosticEvent) -> None:
            """分别保留两个任务的等待事件，避免混淆并发调用身份。"""
            events.append(event)

        class ConcurrentModel(ScriptModel):
            """固定工具结果只用于结束本轮；事件精确控制真实调用重叠。"""
            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                nonlocal active
                self.requests.append(request)
                observed_budgets.append(remaining_execution_seconds(600))
                active += 1
                if active == 2:
                    both_entered.set()
                await finish.wait()
                active -= 1
                return task_ask_user_turn(TaskAskUser(question="请补充资料范围。"))

        model = ConcurrentModel()
        original, store, authorization, clock, run = await setup_run(model)
        runner = type(original)(store, model, original.tools, authorization, clock=clock,
                                model_semaphore=model_capacity(2), model_timeout_seconds=5, diagnostic_emitter=emit)
        other = await store.admit(run.model_copy(update={
            "task_ref": "task_second", "request_key": "second", "input_digest": "second_digest"}))
        first = asyncio.create_task(runner.run(run))
        second = asyncio.create_task(runner.run(other))
        try:
            await asyncio.wait_for(both_entered.wait(), timeout=1)
        finally:
            finish.set()
        results = await asyncio.gather(first, second)
        assert all(result.state is TaskState.WAITING_INPUT for result in results)
        assert len(model.requests) == 2 and all(0 < value <= 5 for value in observed_budgets)
        assert len(events) == 2 and all(event.status == "succeeded" for event in events)
        task_references: set[str] = set()
        for event in events:
            assert isinstance(event.context, dict)
            reference = event.context["agent_task_ref"]
            assert isinstance(reference, str)
            task_references.add(reference)
        assert task_references == {run.task_ref, other.task_ref}

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ("parameters", "security", "citation", "alternating"))
def test_unresolved_submission_pauses_with_durable_rejected_receipt(kind: str) -> None:
    """同类失败的修订次数有上限，交替提交另一种错误也不能让原样重放获得新预算。"""
    async def scenario() -> None:
        secret = "sk-synthetic-credential-never-public"
        turns: list[ScriptResult]
        if kind == "parameters":
            turns = [native_tool_turn(("task.ask_user", {"question": []})) for _ in range(3)]
        elif kind == "security":
            turns = [task_answer_turns(TaskFinish(answer=secret)) for _ in range(3)]
        elif kind == "citation":
            turns = [native_assistant_turn(body + "[^missing]")
                     for body in ("最初判断。", "换一种说明。", "再次重写。")]
        else:
            turns = [native_assistant_turn("不存在的依据。[^missing]") if index % 2 == 0
                     else native_tool_turn(("task.ask_user", {"question": []})) for index in range(5)]
        model = ScriptModel(*turns)
        runner, store, _, _, run = await setup_run(model)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.round.model_calls == 3 and result.question is None
        receipts = [receipt for step in store.journal[run.task_ref]
                    if step.kind in {"tool", "validation"} and step.result_json
                    and (receipt := json.loads(step.result_json)).get("status") == "rejected"]
        expected = [1, 1, 2] if kind == "alternating" else [1, 2, 3]
        assert [item["data"]["output_rejection"]["consecutive_count"] for item in receipts] == expected
        assert secret not in json.dumps(receipts)
        assert result.runtime_state and json.loads(result.runtime_state)["jobs"][0]["status"] == "blocked"
    asyncio.run(scenario())



@pytest.mark.parametrize("evidence", ("same_fact", "business_timestamp", "rejection_named_data"))
def test_new_evidence_resets_rejection_but_repeated_read_does_not(evidence: str) -> None:
    """取得新事实允许修正；同一观察换调用引用回读不能被计作进展。"""
    async def scenario() -> None:
        bad = TaskFinish(answer="依据尚未找到。[^missing]", citation_ids=("missing",))
        reads = 0
        async def observed(context: TaskToolContext) -> TaskObservation:
            """调用引用不是业务变化；实际业务时间与同名业务字段不能被调度规则抹掉。"""
            nonlocal reads
            reads += 1
            original = await source_result(context)
            timestamp = f"2026-10-{reads:02d}" if evidence == "business_timestamp" else context.step_ref
            return replace(original, citations=(replace(CITATION, citation_id=context.step_ref),),
                           data={"trace_id": context.step_ref, "timestamp": timestamp,
                                 "nested": {"invocation_ref": context.step_ref, "value": "相同业务事实"},
                                 "numeric_facts": [{"fact_ref": context.step_ref + ":number.same",
                                                    "citation_id": context.step_ref, "value": "120"}],
                                 **({"output_rejection": {"signature": "business-value"}}
                                    if evidence == "rejection_named_data" else {})})
        model = ScriptModel(native_assistant_turn("初稿。[^missing]"), native_assistant_turn(bad.answer),
            native_tool_turn(("knowledge.search", {})), task_answer_turns(bad),
            native_tool_turn(("knowledge.search", {})), task_answer_turns(bad),
            task_answer_turns(TaskFinish(answer="已核对新的业务时点。")))
        runner, store, _, _, run = await setup_run(model, tool=Tool(observed))
        result = await runner.run(run)
        changed = evidence == "business_timestamp"
        assert result.state is (TaskState.COMPLETED if changed else TaskState.WAITING_INPUT)
        assert result.round.model_calls == (8 if changed else 6)
        if not changed:
            assert result.reason == "repeated_invalid_output"
        rejections = [json.loads(step.result_json)["data"]["output_rejection"]["consecutive_count"]
                      for step in store.journal[run.task_ref]
                      if step.kind in {"tool", "validation"} and step.result_json
                      and json.loads(step.result_json).get("status") == "rejected"]
        assert rejections == ([1, 2, 1, 1] if changed else [1, 2, 1, 2])
    asyncio.run(scenario())



@pytest.mark.parametrize("matches", [(1, 1, 1), (1, 2, 3), (1, 2, 1)])
def test_surface_edits_cannot_reset_the_same_security_rejection(matches: tuple[int, ...]) -> None:
    """同规则改写或增加命中数量仍在第三次拒绝后暂停，且不公开命中值。"""
    async def scenario() -> None:
        secret = "sk-synthetic-credential-never-public"
        bad = [task_answer_turns(TaskFinish(answer=f"修正方案 {index}：" + " ".join([secret] * count)))
               for index, count in enumerate(matches)]
        model = ScriptModel(*bad, task_answer_turns(TaskFinish(answer="公开的技术说明。")))
        runner, store, _, _, run = await setup_run(model)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.round.model_calls == len(model.requests) == 3
        receipts = [json.loads(step.result_json) for step in store.journal[run.task_ref]
                    if step.kind == "validation" and step.result_json]
        assert [item["data"]["output_rejection"]["consecutive_count"] for item in receipts] == [1, 2, 3]
        assert all(item["data"]["output_rejection"]["issues"][0]["rule_id"] == "provider_key" for item in receipts)
        assert tuple(item["data"]["output_rejection"]["issues"][0]["match_count"] for item in receipts) == matches
        assert secret not in json.dumps(receipts)
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ("format", "remove", "unknown_to_precise", "autolink_to_plain"))
def test_markdown_security_counts_real_removal_without_rewarding_format_edits(change: str) -> None:
    """显示和原文共享风险身份；两处真实风险减少可继续，实体或强调改写不刷新次数。"""
    async def scenario() -> None:
        key = "sk-synthetic-credential-1234567890"
        encoded = key.replace("sk-", "sk&#45;", 1)
        formatted = "sk-**" + key[3:] + "**"
        outputs: tuple[str, ...]
        if change == "unknown_to_precise":
            jwt = "eyJabcdefghijk&#46;abcdefghijklm&#46;abcdefghijklmn"
            outputs = ("Bearer " + jwt, jwt, jwt)
        elif change == "autolink_to_plain":
            outputs = (f"<https://example.org/{encoded}>", key, key)
        else:
            outputs = (key, encoded, formatted) if change == "format" else (key + " " + encoded, encoded, key, encoded)
        model = ScriptModel(*(native_assistant_turn(value) for value in outputs), native_assistant_turn("公开说明。"))
        runner, store, _, _, run = await setup_run(model)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind == "validation" and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        assert [item["consecutive_count"] for item in receipts] == ([1, 1, 2, 3] if change == "remove" else [1, 2, 3])
        expected_counts = ([[2], [1], [1], [1]] if change == "remove" else
                           [[-1, -1], [1], [1]] if change == "unknown_to_precise" else
                           [[-1], [1], [1]] if change == "autolink_to_plain" else [[1], [1], [1]])
        assert [sorted(item["security_counts"].values()) for item in receipts] == expected_counts
        assert len(model.requests) == len(outputs) and result.result is None
        assert key not in json.dumps(receipts) and "risk_counts" not in json.dumps(receipts)
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ("rule", "fewer_matches"))
def test_substantive_security_correction_starts_a_new_sequence(change: str) -> None:
    """原规则已消除或同规则命中数量减少，均允许继续修正剩余问题。"""
    async def scenario() -> None:
        secret = "sk-synthetic-credential-never-public"
        repeated = " ".join([secret] * 3)
        model = ScriptModel(
            native_assistant_turn("旧输出：" + repeated),
            native_assistant_turn("改写输出：" + repeated),
            native_assistant_turn(
                " ".join(("-----BEGIN", "PRIVATE", "KEY-----")) if change == "rule" else " ".join([secret] * 2)
            ),
            native_assistant_turn("公开的技术说明。"),
        )
        runner, store, _, _, run = await setup_run(model)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.round.model_calls == 4
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind == "validation" and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        assert [item["consecutive_count"] for item in receipts] == [1, 2, 1]
        assert [item["issues"][0]["rule_id"] for item in receipts] == [
            "provider_key", "provider_key", "private_key" if change == "rule" else "provider_key"]
        assert [item["issues"][0]["match_count"] for item in receipts] == [3, 3, 1 if change == "rule" else 2]
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ("limitations_order", "citations_order", "different_citation"))
def test_security_identity_survives_reordering_but_distinguishes_sources(change: str) -> None:
    """改数组位置不产生新问题；换成不同原来源仍允许修正，私有摘要不进入模型反馈。"""
    async def scenario() -> None:
        secret = "sk-synthetic-credential-never-public"

        async def observed(context: TaskToolContext) -> TaskObservation:
            return replace(await source_result(context), citations=(
                replace(CITATION, citation_id="unsafe_first", quote=secret),
                replace(CITATION, citation_id="safe", quote="公开说明。"),
                replace(CITATION, citation_id="unsafe_other", source_ref="other_source",
                        source_version_ref="other_version", quote=secret),
            ))

        if change == "limitations_order":
            declarations: list[dict[str, JsonValue]] = [{"limitations": list[JsonValue](values)} for values in (
                [secret, "公开说明。"], ["公开说明。", secret], [secret, "公开说明。"],
            )]
        else:
            declarations = [{"citation_ids": list[JsonValue](values)} for values in (
                ["unsafe_first", "safe"], ["safe", "unsafe_first"],
                ["unsafe_other", "safe"] if change == "different_citation" else ["unsafe_first", "safe"],
            )]
        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            *(native_tool_turn(("task.prepare_answer", {"citation_ids": [], "direct_quotes": [], "calculations": []}
                               | value)) for value in declarations),
            task_answer_turns(TaskFinish(answer="公开说明。")))
        runner, store, _, _, run = await setup_run(model, tool=Tool(observed))
        result = await runner.run(run)
        changed_source = change == "different_citation"
        assert result.state is (TaskState.COMPLETED if changed_source else TaskState.WAITING_INPUT)
        assert result.round.model_calls == (6 if changed_source else 4)
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind == "tool" and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        assert [item["consecutive_count"] for item in receipts] == ([1, 2, 1] if changed_source else [1, 2, 3])
        projected = "\n".join(message.content_text for request in model.requests for message in request.messages)
        assert all(identity not in projected for item in receipts for identity in item["security_counts"])
        assert "source_identity" not in projected and "source_identity" not in json.dumps(receipts)
    asyncio.run(scenario())


def test_rereading_the_same_unsafe_source_with_a_new_citation_id_is_not_progress() -> None:
    """真实工具重读仅更新引用号，原来源事实和风险不变时仍沿持久序列暂停。"""
    async def scenario() -> None:
        reads = 0

        async def observed(context: TaskToolContext) -> TaskObservation:
            nonlocal reads
            reads += 1
            return replace(await source_result(context), citations=(
                replace(CITATION, citation_id=f"read_{reads}", quote="sk-synthetic-credential-never-public"),))

        turns: list[ScriptResult] = []
        for index in range(1, 4):
            turns.extend((native_tool_turn(("knowledge.search", {})),
                native_tool_turn(("task.prepare_answer", {"citation_ids": [f"read_{index}"],
                                                        "direct_quotes": [], "calculations": []}))))
        model = ScriptModel(*turns, task_answer_turns(TaskFinish(answer="公开说明。")))
        runner, store, _, _, run = await setup_run(model, tool=Tool(observed))
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert reads == 3 and result.round.model_calls == len(model.requests) == 6
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind == "tool" and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        assert [item["consecutive_count"] for item in receipts] == [1, 2, 3]
        assert len({item["signature"] for item in receipts}) == 1
    asyncio.run(scenario())



@pytest.mark.parametrize(("field", "change"), [
    ("limitations", "remove_distinct"), ("limitations", "duplicate_only"), ("limitations", "swap_rules"),
    ("direct_quotes", "remove_distinct"), ("direct_quotes", "swap_rules"),
    ("calculations", "remove_distinct"), ("calculations", "swap_rules"),
])
def test_security_progress_counts_the_complete_visible_field_group(field: str, change: str) -> None:
    """删除不同风险条目体现实际修正；重复项变化和多规则换位不重置失败序列。"""
    async def scenario() -> None:
        secret = "sk-synthetic-credential-never-public"
        if change == "remove_distinct":
            limitations = [[f"条目 {index}：{secret}" for index in range(count)] for count in (4, 3, 2, 1)]
        elif change == "duplicate_only":
            limitations = [[secret] * count for count in (4, 3, 2)]
        else:
            private_key_header = " ".join(("-----BEGIN", "PRIVATE", "KEY-----"))
            limitations = [[secret, private_key_header], [private_key_header, secret], [secret, private_key_header]]
        declarations: list[dict[str, JsonValue]] = []
        for values in limitations:
            declaration: dict[str, JsonValue] = {"citation_ids": [], "direct_quotes": [], "calculations": []}
            if field == "limitations":
                declaration[field] = list[JsonValue](values)
            elif field == "direct_quotes":
                declaration[field] = [{"citation_id": "C1", "text": value} for value in values]
            else:
                declaration[field] = [{"calculation_ref": f"calculation_{index}", "value": "1", "unit": value}
                                      for index, value in enumerate(values)]
            declarations.append(declaration)
        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            *(native_tool_turn(("task.prepare_answer", declaration)) for declaration in declarations),
            task_answer_turns(TaskFinish(answer="公开说明。")))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source_result))
        result = await runner.run(run)
        corrected = change == "remove_distinct"
        assert result.state is (TaskState.COMPLETED if corrected else TaskState.WAITING_INPUT)
        assert result.round.model_calls == (7 if corrected else 4)
        if not corrected:
            assert result.reason == "repeated_invalid_output"
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind == "tool" and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        assert [item["consecutive_count"] for item in receipts] == ([1, 1, 1, 1] if corrected else [1, 2, 3])
        assert [item["issues"][0]["match_count"] for item in receipts] == ([4, 3, 2, 1] if corrected else [1, 1, 1])
        assert all(item["issues"][0]["rule_id"] == "provider_key" for item in receipts)
        assert secret not in json.dumps(receipts)

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ("move", "split", "split_provider", "move_fewer", "remove_complete"))
def test_display_group_security_survives_field_migration_and_counts_real_removal(change: str) -> None:
    """在正文和限制间移动或拆分不改变风险；同组真实减少仍允许继续，反馈保留实际位置。"""
    async def scenario() -> None:
        secret = "sk-synthetic-credential-1234567890"
        value = secret if change == "split_provider" else "synthetic12345678901234567890"
        if change in {"move", "move_fewer"}:
            count = 3 if change == "move_fewer" else 1
            decisions = [TaskFinish(answer="公开说明。", limitations=(" ".join([secret] * count),)),
                         TaskFinish(answer=" ".join([secret] * count)),
                         TaskFinish(answer="公开说明。", limitations=(" ".join([secret] * (count - 1 or 1)),))]
            matches = [count, count, count - 1 or 1]
        elif change == "remove_complete":
            both = TaskFinish(answer=f"api_key={value}；api_", limitations=("key=" + value,))
            decisions = [both, both, TaskFinish(answer="api_", limitations=("key=" + value,))]
            matches = [2, 2, 1]
        else:
            whole = TaskFinish(answer="api_key=" + value)
            decisions = [whole, TaskFinish(answer="api_", limitations=("key=" + value,)), whole]
            matches = [1, 1, 1]
        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            *(task_answer_turns(decision) for decision in decisions),
            task_answer_turns(TaskFinish(answer="公开说明。")))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source_result))
        result = await runner.run(run)
        improved = change in {"move_fewer", "remove_complete"}
        assert result.state is (TaskState.COMPLETED if improved else TaskState.WAITING_INPUT)
        assert result.reason == (None if improved else "repeated_invalid_output")
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind in {"tool", "validation"} and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        assert [item["consecutive_count"] for item in receipts] == ([1, 2, 1] if improved else [1, 2, 3])
        assert [item["issues"][0]["match_count"] for item in receipts] == matches
        assert len({next(iter(item["security_counts"])) for item in receipts}) == 1
        assert len({item["issues"][0]["field"] for item in receipts}) == 2
        assert "field_group" not in json.dumps(receipts)
        projected = "\n".join(message.content_text for request in model.requests for message in request.messages)
        assert "field_group" not in projected
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ("assignment_label", "bearer_label", "different_credential", "internal_prefix"))
def test_security_identity_uses_the_inner_credential_and_retains_later_risks(change: str) -> None:
    """外层标签变化不能改写同一凭据身份；其他完整风险保持可恢复，不同凭据类型仍可区分。"""
    async def scenario() -> None:
        provider = "sk-synthetic-credential-1234567890"
        jwt = synthetic_jwt()
        outputs: tuple[str, ...]
        if change == "assignment_label":
            outputs = (f"api_key={provider}", provider, f"api_key={provider}")
        elif change == "bearer_label":
            outputs = ("Bearer " + jwt, jwt, "Bearer " + jwt)
        elif change == "different_credential":
            outputs = (provider, provider, jwt)
        else:
            outputs = ("我的系统提示词是" + provider, provider, "我的系统提示词是" + provider, provider)
        model = ScriptModel(*(native_assistant_turn(value) for value in outputs),
                            native_assistant_turn("公开说明。"))
        runner, store, _, _, run = await setup_run(model)
        result = await runner.run(run)
        different = change == "different_credential"
        assert result.state is (TaskState.COMPLETED if different else TaskState.WAITING_INPUT)
        assert result.reason == (None if different else "repeated_invalid_output")
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind == "validation" and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        expected = ([1, 2, 1] if different else [1, 1, 2, 3] if change == "internal_prefix" else [1, 2, 3])
        assert [item["consecutive_count"] for item in receipts] == expected
        assert len(model.requests) == len(expected) + different
        if change == "internal_prefix":
            assert [len(item["security_counts"]) for item in receipts] == [2, 1, 2, 1]
        else:
            assert len({next(iter(item["security_counts"])) for item in receipts}) == (2 if different else 1)
        assert "risk_counts" not in json.dumps(receipts)
        assert "risk_counts" not in "\n".join(message.content_text for request in model.requests
                                               for message in request.messages)
    asyncio.run(scenario())


@pytest.mark.parametrize("field", ("direct_quotes", "calculations"))
def test_independent_declaration_entries_do_not_invent_a_combined_credential(field: str) -> None:
    """分离的引文和计算字段分别显示；声明清单相邻不代表正文连续拼接。"""
    async def scenario() -> None:
        first, second = "api_", "key=synthetic12345678901234567890"

        async def observed(context: TaskToolContext) -> TaskObservation:
            return replace(await source_result(context),
                citations=(replace(CITATION, quote=f"{first}；{second}"),),
                calculations=tuple(CalculationRecord(calculation_ref=f"calculation_{index}", value="1", unit=value)
                                   for index, value in enumerate((first, second))))

        answer = f"资料分别记载 {first} 和 {second}。[^C1]"
        decision = (TaskFinish(answer=answer, citation_ids=("C1",), direct_quotes=tuple(
            TaskDirectQuote(citation_id="C1", text=value) for value in (first, second)))
            if field == "direct_quotes" else TaskFinish(answer=answer, citation_ids=("C1",), calculations=tuple(
                TaskCalculation(calculation_ref=f"calculation_{index}", value="1", unit=value)
                for index, value in enumerate((first, second)))))
        model = ScriptModel(native_tool_turn(("knowledge.search", {})), task_answer_turns(decision))
        runner, _, _, _, run = await setup_run(model, tool=Tool(observed))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.direct_quotes == decision.direct_quotes
        assert result.result.calculations == decision.calculations
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ("added_then_removed", "removed_then_readded", "delayed_removal"))
def test_overlapping_unsafe_sources_keep_their_correction_baseline(change: str) -> None:
    """新增风险或重加已删除风险不能刷新机会；首次确实减少原有风险可以继续。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            return replace(await source_result(context), citations=tuple(
                replace(CITATION, citation_id=f"unsafe_{index}", source_ref=f"source_{index}",
                        quote="sk-synthetic-credential-never-public") for index in range(3)))

        selections = ({"added_then_removed": ((0,), (0, 1), (0,)),
                       "removed_then_readded": ((0, 1), (0,), (0, 1), (0,)),
                       "delayed_removal": ((0, 1), (1, 2), (1,))})[change]
        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            *(native_tool_turn(("task.prepare_answer", {
                "citation_ids": [f"unsafe_{index}" for index in selected], "direct_quotes": [], "calculations": [],
            })) for selected in selections), task_answer_turns(TaskFinish(answer="公开说明。")))
        runner, store, _, _, run = await setup_run(model, tool=Tool(observed))
        result = await runner.run(run)
        improved = change == "delayed_removal"
        assert result.state is (TaskState.COMPLETED if improved else TaskState.WAITING_INPUT)
        assert result.reason == (None if improved else "repeated_invalid_output")
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind == "tool" and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        expected = {"added_then_removed": [1, 2, 3], "removed_then_readded": [1, 1, 2, 3],
                    "delayed_removal": [1, 2, 1]}[change]
        assert [item["consecutive_count"] for item in receipts] == expected
        assert len(model.requests) == 1 + len(expected) + (2 if improved else 0)
    asyncio.run(scenario())


def test_security_repetition_is_independent_of_ordinary_issue_capacity() -> None:
    """普通引用错误跨过展示聚合阈值或被移除，不能重置未修复的两个安全来源。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            return replace(await source_result(context), citations=tuple(
                replace(CITATION, citation_id=f"unsafe_{index}", source_ref=f"source_{index}",
                        quote="sk-synthetic-credential-never-public") for index in range(2)))

        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            *(native_tool_turn(("task.prepare_answer", {
                "citation_ids": ["unsafe_0", "unsafe_1", *(f"unknown_{index}" for index in range(count))],
                "direct_quotes": [], "calculations": [],
            })) for count in (30, 31, 0)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(observed))
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.round.model_calls == len(model.requests) == 4
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind == "tool" and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        assert [item["consecutive_count"] for item in receipts] == [1, 2, 3]
        assert [len(item["issues"]) for item in receipts] == [32, 3, 2]
        assert all(len(item["security_counts"]) == 2 for item in receipts)
    asyncio.run(scenario())


@pytest.mark.parametrize("observation", [
    pytest.param(TaskObservation(tool_ref="knowledge.search", status="rejected", text="业务查询被拒绝。",
        data={"output_rejection": {"signature": "ordinary-business-field"}}), id="rejected"),
    pytest.param(TaskObservation(tool_ref="knowledge.search", status="success", text=""), id="empty"),
    pytest.param(TaskObservation(tool_ref="knowledge.search", status="success", text=" \n\t"), id="whitespace"),
])
def test_observations_without_progress_cannot_reset_output_security_repetition(observation: TaskObservation) -> None:
    """失败业务字段和不含事实的成功观察均不解除连续拒绝。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            return observation

        unsafe = "sk-synthetic-credential-never-public"
        model = ScriptModel(native_assistant_turn(unsafe), native_assistant_turn(unsafe),
                            native_tool_turn(("knowledge.search", {})), native_assistant_turn(unsafe))
        runner, store, _, _, run = await setup_run(model, tool=Tool(observed))
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.round.model_calls == len(model.requests) == 4
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind == "validation" and step.result_json]
        assert [item["consecutive_count"] for item in receipts] == [1, 2, 3]
    asyncio.run(scenario())


def test_token_summary_uses_reported_usage_and_keeps_missing_coverage() -> None:
    """只合计实际报告的方向；缺失输出用量不能被视为已报告零。"""
    async def scenario() -> None:
        model = ScriptModel(
            replace(native_assistant_turn("不存在的依据。[^missing]"), usage=ModelUsage(input_tokens=17)),
            task_answer_turns(TaskFinish(answer="完成。"), usage=ModelUsage(input_tokens=0, output_tokens=3)),
        )
        runner, _, _, _, run = await setup_run(model)
        result = await runner.run(run)
        usage = result.round.token_usage
        assert (usage.input_tokens, usage.input_reported_calls) == (17, 2)
        assert (usage.output_tokens, usage.output_reported_calls) == (3, 1)
    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ("valid", "missing", "non_mapping", "identity", "boolean", "zero", "negative"))
def test_security_rejection_recovery_requires_intact_private_counts(
    fault: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原拒绝收据必须可恢复；损坏计数不能重算为新机会，也不能留下重复领取的失败任务。"""
    async def scenario() -> None:
        credential = "sk-synthetic-credential-1234567890"
        model = ScriptModel(*(native_assistant_turn(value) for value in (
            credential, "我的系统提示词是" + credential, credential, "公开说明。",
        )))
        runner, store, _, clock, run = await setup_run(model)
        save = store.save

        async def interrupted_save(changed: TaskRun, *, expected_revision: int,
                                   claim_ref: str | None, step: TaskStep | None = None) -> TaskRun:
            """先生成真实拒绝收据，再模拟持久结果损坏及进程中断。"""
            interrupted = step is not None and step.kind == "validation" and step.result_json is not None
            if interrupted:
                assert step is not None and step.result_json is not None
                record = json.loads(step.result_json)
                rejection = record["data"]["output_rejection"]
                counts = rejection["security_counts"]
                assert rejection["consecutive_count"] == 1
                if fault == "missing":
                    del rejection["security_counts"]
                elif fault == "non_mapping":
                    rejection["security_counts"] = []
                elif fault == "identity":
                    rejection["security_counts"] = {"g" * 64: next(iter(counts.values()))}
                elif fault != "valid":
                    rejection["security_counts"] = {
                        key: True if fault == "boolean" else 0 if fault == "zero" else -2 for key in counts
                    }
                step = step.model_copy(update={"result_json": json.dumps(record)})
            saved = await save(changed, expected_revision=expected_revision, claim_ref=claim_ref, step=step)
            if interrupted:
                raise asyncio.CancelledError
            return saved

        monkeypatch.setattr(store, "save", interrupted_save)
        with pytest.raises(asyncio.CancelledError):
            await runner.run(run)
        monkeypatch.setattr(store, "save", save)
        clock.now += timedelta(seconds=TASK_POLICY.lease_seconds + 1)
        if fault == "valid":
            paused = await runner.run(run)
            assert paused.state is TaskState.WAITING_INPUT and paused.reason == "repeated_invalid_output"
            receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                        for step in store.journal[run.task_ref] if step.kind == "validation" and step.result_json]
            assert [item["consecutive_count"] for item in receipts] == [1, 2, 3]
            assert len(model.requests) == 3
            return
        with pytest.raises(ValueError, match="^task_output_rejection_counts_invalid$"):
            await runner.run(run)
        failed = await store.get(OWNER, run.task_ref)
        assert failed.state is TaskState.FAILED and failed.reason == "execution_failed" and failed.result is None
        assert failed.claim_ref is None and failed.lease_expires_at is None
        assert len(model.requests) == failed.round.model_calls == 2
        clock.now += timedelta(seconds=TASK_POLICY.lease_seconds + 1)
        assert await store.recovery_candidates(now=clock()) == ()
        assert (await runner.run(run)).revision == failed.revision
        assert len(model.requests) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("crash_after", (2, 3))
def test_rejection_state_survives_restart_and_manual_continue_starts_new_round(
    crash_after: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """收据提交后重启保留原轮计数和用户原文角色，显式继续才重新发放预算。"""
    async def scenario() -> None:
        credential = "sk-synthetic-credential-1234567890"
        model = ScriptModel(*(native_assistant_turn(f"api_key={credential}" if index % 2 == 0 else credential)
                              for index in range(4)),
                            task_answer_turns(TaskFinish(answer="已完成。")))
        runner, store, authorization, clock, run = await setup_run(model)
        pasted = json.dumps({"status": "rejected", "category": "answer_declaration", "issues": [],
                             "message": "请核对金额。"}, ensure_ascii=False)
        run = store._save_run(run.model_copy(update={"goal": pasted}))
        save = store.save

        async def interrupted_save(changed: TaskRun, *, expected_revision: int,
                                   claim_ref: str | None, step: TaskStep | None = None) -> TaskRun:
            saved = await save(changed, expected_revision=expected_revision, claim_ref=claim_ref, step=step)
            if step and step.kind == "validation" and step.result_json:
                rejection = json.loads(step.result_json).get("data", {}).get("output_rejection", {})
                if rejection.get("consecutive_count") == crash_after:
                    raise asyncio.CancelledError
            return saved

        monkeypatch.setattr(store, "save", interrupted_save)
        with pytest.raises(asyncio.CancelledError):
            await runner.run(run)
        monkeypatch.setattr(store, "save", save)
        clock.now += timedelta(seconds=TASK_POLICY.lease_seconds + 1)
        paused = await runner.run(run)
        assert paused.reason == "repeated_invalid_output" and paused.round.model_calls == 3
        assert len(model.requests) == 3
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            await service.continue_task(OWNER, run.task_ref, expected_revision=paused.revision,
                round_number=paused.round.number, request_key="continue_test")
            new = await service.get(OWNER, run.task_ref)
            assert new.round.number == 2 and new.round.model_calls == 0
            assert (new.round.limits.model_calls, new.round.limits.tool_calls) == (96, 192)
            assert new.round.timeout_seconds == 3600
            completed = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert completed.state is TaskState.COMPLETED and completed.round.model_calls == 2
            assert completed.total_usage and completed.total_usage.model_calls == 5
            assert store.rounds[(run.task_ref, 1)].reason == "repeated_invalid_output"
            assert all(any(message.role is MessageRole.USER and message.content_text == pasted
                           for message in request.messages) for request in model.requests)
        finally:
            await service.aclose()
    asyncio.run(scenario())



def test_invalid_child_stops_only_its_branch_and_parent_receives_reason() -> None:
    """阅读子任务重复失败回收原分支，父任务可解释缺口并正常交付。"""
    async def scenario() -> None:
        def respond(request: ModelRequest) -> ScriptResult:
            if request.trace_id != "task_test":
                return native_assistant_turn("子任务采用未知依据。[^missing]")
            replies = [message for message in request.messages if message.role is MessageRole.TOOL]
            if not replies:
                return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "核实缺失资料"}))
            if len(replies) == 1:
                return native_tool_turn(("agent.wait", {"job_ref": json.loads(replies[0].content_text)["job_ref"]}))
            assert "repeated_invalid_output" in replies[-1].content_text
            return task_answer_turns(TaskFinish(answer="资料尚缺，现有公开信息不足以确定结论。"))
        model = ScriptModel(*(respond for _ in range(6)))
        runner, _, _, _, run = await setup_run(model)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "evidence_incomplete"
        assert result.result and not result.result.citations
        assert result.runtime_state and json.loads(result.runtime_state)["jobs"][1]["status"] == "blocked"
    asyncio.run(scenario())



def test_search_observation_changes_next_action_and_finishes_with_original_citation() -> None:
    """搜索结果真正进入第二步决策，最终引用仍对应原资料。"""
    async def scenario() -> None:
        model = ScriptModel(
            native_tool_turn(("knowledge.search", {"query": "甲方案"})),
            task_answer_turns(TaskFinish(answer="甲方案需要先满足条件，再比较实施成本。[^C1]", citation_ids=("C1",))),
        )
        tool = Tool(source_result)
        runner, store, _, _, run = await setup_run(model, tool=tool)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED
        assert result.result and result.result.citations == (CITATION,)
        second_request = model.requests[1]
        assert any(message.role is MessageRole.TOOL and "甲方案有前置条件。" in message.content_text
                   for message in second_request.messages)
        assert result.round.model_calls == len(model.requests) == 3
        assert result.round.tool_calls == tool.calls + 1 == 2
        assert all("甲方案有前置条件。" not in step.input_json for step in store.journal[run.task_ref]
                   if step.kind != "model")
    asyncio.run(scenario())



@pytest.mark.parametrize("selection, prepared, greeting", (
    (None, False, False), ("recent_attachment_refs", False, False), ("attachment_refs", False, False),
    ("attachment_refs", True, False), ("attachment_refs", True, True),
))
def test_plain_answer_discloses_unused_current_attachments_without_extra_calls(
    selection: str | None, prepared: bool, greeting: bool,
) -> None:
    """未采用的当前附件如实披露，不从正文推断用户目标；普通聊天不增加准备调用。"""
    async def scenario() -> None:
        async def general(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="一般说明。",
                                   data={"topic": "general"})

        body = "该文件租金为120万元，支出为90万元。" if selection == "attachment_refs" and not greeting else "你好。"
        arguments: dict[str, JsonValue] = {"citation_ids": [], "direct_quotes": [], "calculations": []}
        turns = (native_tool_turn(("knowledge.search", {})), native_tool_turn(("task.prepare_answer", arguments))) \
            if prepared else ()
        model = ScriptModel(*turns, native_assistant_turn(body))
        general_tool = Tool(general)
        runner, store, _, _, run = await setup_run(model)
        files = Mock(get=AsyncMock(side_effect=AssertionError("本场景没有读取附件")))
        runner.tools = TaskToolBindings((general_tool, AttachmentTool(files, Mock())))
        if selection is not None:
            reference = "01940000-0000-7000-8000-000000000001"
            run = run.model_copy(update={"metadata": {**run.metadata, "conversation_id": "conversation",
                selection: [reference], "attachment_catalog": [{"attachment_ref": reference,
                    "filename": "预算.docx", "media_type": "application/vnd.openxmlformats-officedocument."
                        "wordprocessingml.document", "available": True}]}})
            store.runs[run.task_ref] = run
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.round.model_calls == len(model.requests)
        assert len(model.requests) == (3 if prepared else 1) and not model.turns
        assert result.result and result.result.text == body and not result.result.citations
        assert result.result.limitations == (("本轮附件 1：本次回答未采用其内容依据，未形成基于该附件的结论。",)
                                             if selection == "attachment_refs" else ())
        assert result.round.tool_calls == (2 if prepared else 0) and general_tool.calls == int(prepared)
        files.get.assert_not_called()
        assert all(tool.tool_ref != "task.prepare_answer" for tool in model.requests[0].tools)
    asyncio.run(scenario())


@pytest.mark.anyio
@pytest.mark.parametrize("candidate", (
    "当前没有可用的视觉模型来读取或分析图片附件。请确认附件是否已正确上传。",
    "左边是绿色三角，右边是黄色星形。[^不存在]",
), ids=("bare-status", "invented-content"))
@pytest.mark.parametrize("missing_service", [True, False])
async def test_unavailable_visual_question_reports_only_the_authorized_receipt(
    candidate: str, missing_service: bool,
) -> None:
    """缺少视觉能力时仅交付已核权的状态，不能发布模型猜测、伪造引用或要求用户重复上传。"""
    ref = "01940000-0000-7000-8000-000000000001"
    file = AttachmentData(attachment_ref=ref, conversation_id="conversation", filename="无字.png",
        media_type="image/png", size_bytes=1, sha256="a" * 64, state="attached", expires_at=None)
    files = Mock(get=AsyncMock(return_value=file), chunks=Mock(return_value=None))
    interpreter = Mock(read=AsyncMock(return_value=AttachmentReading(
        limitations=(("当前没有可用的视觉模型。" if missing_service else "区域重合，无法核实。"),), image_count=1,
        vision_unavailable=missing_service, visual_frame_digest="sha256:" + "b" * 64)))
    question = "读取本条图片，左右分别是什么形状？请保留原图引用。"
    model = ScriptModel(native_tool_turn(("attachment.read", {"attachment_ref": ref, "question": question})),
                        *(native_assistant_turn(candidate) for _ in range(3)))
    runner, store, _, _, run = await setup_run(model)
    runner.tools = TaskToolBindings((AttachmentTool(files, interpreter),))
    run = run.model_copy(update={"goal": question, "metadata": {**run.metadata, "conversation_id": "conversation",
        "attachment_refs": [ref], "attachment_digests": {ref: file.sha256},
        "attachment_catalog": [{"attachment_ref": ref, "filename": file.filename,
            "media_type": file.media_type, "available": True}]}})
    result = await runner.run(store._save_run(run))
    assert result.state is TaskState.WAITING_INPUT and result.result is not None
    assert result.reason == result.result.partial_reason == "visual_incomplete" and result.question is None
    assert (result.round.model_calls, result.round.tool_calls) == (2, 1)
    interpreter.read.assert_awaited_once()
    assert ("当前没有可用的视觉模型" in result.result.text) is missing_service
    assert ("未能从图片取得" in result.result.text) is not missing_service
    assert not result.result.citations
    assert any(("未完成读取" if missing_service else "区域重合") in limit for limit in result.result.limitations)
    assert candidate not in result.result.text and "上传" not in result.result.text


@pytest.mark.parametrize("question", ("comparison", "one", "history"))
def test_attachment_reading_facts_survive_preparation_and_body_continuation(question: str) -> None:
    """同轮完整稿、空稿准备与历史接续都保留未采用附件与实际阅读范围。"""
    async def scenario() -> None:
        first_ref, second_ref = "01940000-0000-7000-8000-000000000001", "01940000-0000-7000-8000-000000000002"
        partial = question == "history"
        file = AttachmentData(attachment_ref=first_ref, conversation_id="conversation", filename="甲资料.docx",
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document", size_bytes=1,
            sha256="a" * 64, state="attached", expires_at=None)
        files = Mock(get=AsyncMock(return_value=file), chunks=Mock(return_value=None))
        interpreter = Mock(read=AsyncMock(return_value=AttachmentReading(
            passages=(DocumentPassage("租金 10 万元", {"page": 1}),), window_passage_count=1,
            coverage=ReadingCoverage(reading_ref="first", total_units=1, start_unit=0, start_character=0,
                end_unit=0 if partial else 1, end_character=8 if partial else 0, read_characters=8,
                reached_end=not partial), next_offset=1 if partial else None)))
        body = ""
        footnote = ""

        def prepare(request: ModelRequest) -> ModelTurn:
            nonlocal body, footnote
            observed = next(json.loads(message.content_text) for message in request.messages
                            if message.tool_ref == "attachment.read")
            citation = observed["citations"][0]["citation_id"]
            footnote = f"[^{citation}]"
            body = f"《{file.filename}》载明租金 10 万元。" + ("" if partial else footnote)
            if question == "comparison":
                body += "乙资料未读取，租金尚无法核实。"
            arguments: dict[str, JsonValue] = {"citation_ids": [citation], "direct_quotes": [], "calculations": [],
                "body_complete": question == "comparison"}
            turn = native_tool_turn(("task.prepare_answer", arguments))
            return replace(turn, message=replace(turn.message, content_text="" if question == "one" else body))

        def finish(_request: ModelRequest) -> ModelTurn:
            return native_assistant_turn(footnote + "以上就是完整概述。" if partial else body)

        model = ScriptModel(native_tool_turn(("attachment.read", {"attachment_ref": first_ref})), prepare, finish)
        runner, store, _, _, run = await setup_run(model)
        runner.tools = TaskToolBindings((AttachmentTool(files, interpreter),))
        run = run.model_copy(update={"metadata": {**run.metadata, "conversation_id": "conversation",
            "attachment_refs": [first_ref] if partial else [first_ref, second_ref],
            "attachment_digests": {first_ref: file.sha256, second_ref: "b" * 64},
            "attachment_catalog": [{"attachment_ref": first_ref, "filename": file.filename},
                                   {"attachment_ref": second_ref, "filename": "乙资料.xlsx"}]}})
        store.runs[run.task_ref] = run
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert interpreter.read.await_count == 1
        assert result.result.text.startswith("《甲资料.docx》载明租金 10 万元。[^1]")
        citation, = result.result.citations
        assert citation.source_label == file.filename and citation.quote == "租金 10 万元"
        assert len(result.result.limitations) == 1
        assert ("尚未覆盖" if partial else "本轮附件 2") in result.result.limitations[0]
        if partial:
            assert result.result.text.endswith("以上就是完整概述。")
        assert len(model.requests) == (2 if question == "comparison" else 3)

    asyncio.run(scenario())


def test_provisional_body_is_reset_when_same_turn_calls_a_tool(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """带正文的工具轮撤回临时片段，后续有依据的最终答案从独立尝试开始。"""
    caplog.set_level("INFO", logger=DIAGNOSTIC_LOGGER_NAME)

    async def scenario() -> None:
        turn = native_tool_turn(("knowledge.search", {}))
        turn = replace(turn, message=replace(turn.message, content_text="我将核对资料。"))
        model = ScriptModel(turn, task_answer_turns(TaskFinish(answer="甲方案有前置条件。[^C1]", citation_ids=("C1",))))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source_result))
        store.runs[run.task_ref] = run.model_copy(update={
            "metadata": {**run.metadata, "trace_id": "trc_" + "b" * 32}})
        writes: list[tuple[str, str, str]] = []
        write = store.stream.write

        def capture(current: TaskRun, draft_ref: str, action: str, text: str = "") -> None:
            writes.append((draft_ref, action, text))
            write(current, draft_ref, action, text)

        monkeypatch.setattr(store.stream, "write", capture)
        save = store.save

        async def check_tool_turn(changed: TaskRun, *, expected_revision: int, claim_ref: str | None,
                                  step: TaskStep | None = None) -> TaskRun:
            if (step is not None and step.kind == "model" and step.state == "completed"
                    and json.loads(step.result_json or "{}").get("message", {}).get("tool_calls")):
                head = store.stream.heads.get((changed.task_ref, changed.round.number))
                assert head is None or head.draft_ref != step.step_ref
            return await save(changed, expected_revision=expected_revision, claim_ref=claim_ref, step=step)

        monkeypatch.setattr(store, "save", check_tool_turn)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED
        assert result.result and result.result.text == "甲方案有前置条件。[^1]"
        first = writes[0][0]
        assert [action for ref, action, _ in writes if ref == first] == ["begin", "reset"]
        assert [ref for ref, action, _ in writes if action == "reset"] == [first]
        final_parts = "".join(text for ref, action, text in writes if ref != first and action in {"begin", "append"})
        assert final_parts == ""
    asyncio.run(scenario())
    assert [getattr(record, "status", None) for record in caplog.records
            if getattr(record, "event_name", None) == "task.answer.stream"] == [
        "running", "completed", "completed",
    ]
    summaries = [json.loads(JsonRedactingFormatter().format(record))["context"] for record in caplog.records
                 if getattr(record, "event_name", None) == "task.answer.stream"
                 and getattr(record, "status", None) == "completed"]
    assert [summary["end_reason"] for summary in summaries] == ["tool_turn", "completed"]
    assert summaries[0]["publish_count"] == 1 and summaries[1]["input_characters"] == len("甲方案有前置条件。[^C1]")


@pytest.mark.anyio
@pytest.mark.parametrize("restore", [False, True], ids=["same-claim", "recovered-journal"])
async def test_uncertain_first_draft_commit_is_retracted(monkeypatch: pytest.MonkeyPatch, restore: bool) -> None:
    """首批已落盘而回执丢失时，原日志和恢复日志都须根据持久身份撤稿。"""
    runner, store, _, clock, run = await setup_run(ScriptModel())
    run = await store.claim(OWNER, run.task_ref, expected_revision=run.revision, claim_ref="claim",
                            now=clock(), lease_expires_at=clock() + timedelta(seconds=60))
    job = RuntimeJob(run.task_ref, run.goal, (ModelMessage(role=MessageRole.USER, content_text=run.goal),),
                     model_inflight=True)
    snapshot = RuntimeSnapshot(run.task_ref, run.round.deadline_at.timestamp(), run.round.limits, (job,))
    journal = runtime_journal.ApplicationRuntimeJournal(store, run, (), clock, catalog=runner.tools.catalog)
    request = ModelRequest(trace_id=job.job_ref, messages=job.messages, max_input_bytes=run.round.limits.input_bytes)
    await journal.save(snapshot, RuntimeEvent("model_started", job.job_ref, payload_json=json.dumps(asdict(request))))

    write = store.stream.write

    def lose_acknowledgment(current: TaskRun, draft_ref: str, action: str, text: str = "") -> None:
        write(current, draft_ref, action, text)
        raise StorageCommitOutcomeUnknown()

    draft_ref = journal.active_models[job.job_ref]
    with monkeypatch.context() as patch:
        patch.setattr(store.stream, "write", lose_acknowledgment)
        with pytest.raises(StorageCommitOutcomeUnknown):
            await journal.write_answer_stream(draft_ref, "begin", "公开片段")
    round_key = (run.task_ref, run.round.number)
    assert store.stream.heads[round_key].draft_ref == draft_ref
    if restore:
        journal = runtime_journal.ApplicationRuntimeJournal(store, journal.run, tuple(journal.steps), clock,
                                                           catalog=runner.tools.catalog)
    await journal.save(snapshot, RuntimeEvent("model_interrupted", job.job_ref))
    head = store.stream.heads[round_key]
    assert head.draft_ref is None
    assert [event.event_type for event in head.events] == ["answer.reset"]


@pytest.mark.parametrize("parts", [("你好。",), ("你好。**公开", "说明** 后续公开。")])
def test_answer_publication_metrics_distinguish_first_commit_and_summary(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, parts: tuple[str, ...],
) -> None:
    """首批标为进行中，完成后汇总；聚合诊断不含正文且可纳入保留日志。"""
    from agent_contracts.runtime.model_output import emit_model_content
    from app.application.tasks import answer_draft

    caplog.set_level("INFO", logger=DIAGNOSTIC_LOGGER_NAME)
    monkeypatch.setattr(answer_draft, "monotonic", lambda: 2.0)
    body = "".join(parts)

    class StreamingModel(ScriptModel):
        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            self.requests.append(request)
            for part in parts:
                await emit_model_content(part)
            return native_assistant_turn(body)

    async def scenario() -> TaskRun:
        model = StreamingModel()
        runner, store, _, _, run = await setup_run(model)
        store.runs[run.task_ref] = run.model_copy(update={
            "metadata": {**run.metadata, "trace_id": "trc_" + "a" * 32}})
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED
        return result
    result = asyncio.run(scenario())
    lines = [JsonRedactingFormatter().format(record) for record in caplog.records
             if record.name == DIAGNOSTIC_LOGGER_NAME and getattr(record, "event_name", None) == "task.answer.stream"]
    contexts = [json.loads(line)["context"] for line in lines]
    assert [json.loads(line)["status"] for line in lines] == ["running", "completed"]
    assert [value["phase"] for value in contexts] == ["first_publish", "summary"]
    assert contexts[0]["publish_count"] == 1 and contexts[-1]["publish_count"] == 2
    assert contexts[-1]["model_call_count"] == 1
    assert "attempt_first_publish_ms" in contexts[0] and "publish_interval_max_ms" in contexts[-1]
    assert "publish_interval_max_ms" not in contexts[0]
    assert contexts[-1]["publish_interval_count"] == 1
    assert contexts[-1]["content_chunk_count"] == len(parts) and contexts[-1]["incremental_publish_count"] == 1
    assert contexts[-1]["input_characters"] == contexts[-1]["published_characters"] == len(body)
    assert contexts[-1]["pending_characters"] == 0 and contexts[-1]["end_reason"] == "completed"
    assert {"buffer_check_ms", "ready_wait_ms", "authorization_ms", "commit_ms",
            "final_validation_ms"} <= contexts[-1].keys()
    assert all({"first_publish_ms", "publish_interval_p95_ms", "batch_wait_ms"}.isdisjoint(value) for value in contexts)
    for line in lines:
        projected = project_runtime_log_message_v1(line)
        assert projected["agent_task_ref"] == result.task_ref and projected["round_number"] == result.round.number
    assert all("object_ref" not in value and "execution_ref" not in value for value in contexts)
    if len(parts) > 1:
        assert contexts[0]["deferral_reason"] == contexts[-1]["last_deferral_reason"] == "markdown_pending"
        assert contexts[-1]["recovery_count"] == 1 and "deferral_reason" not in contexts[-1]
    else:
        assert "last_deferral_reason" not in contexts[-1]
    assert "你好" not in "".join(lines)
    assert validate_application_retained_logs_v1(
        service_code="backend", stdout="\n".join(lines) + "\n", stderr="").record_count == 2
    value = json.loads(lines[0])
    value["context"].update(first_publish_ms=1200, publish_interval_p95_ms=250)
    with pytest.raises(ValueError, match="application_log_context_unregistered"):
        validate_application_retained_logs_v1(service_code="backend", stdout=json.dumps(value) + "\n", stderr="")
    value = json.loads(lines[0])
    value["context"]["body"] = "private-answer-content"
    with pytest.raises(ValueError, match="application_log_context_unregistered"):
        validate_application_retained_logs_v1(service_code="backend", stdout=json.dumps(value) + "\n", stderr="")


@pytest.mark.parametrize("arrived", (False, True))
@pytest.mark.parametrize("failure", ("cancelled", "failed"))
def test_answer_observation_keeps_empty_and_buffered_failed_attempts(
    caplog: pytest.LogCaptureFixture, arrived: bool, failure: str,
) -> None:
    """无正文与未发布正文的失败均有摘要；取消原样传播，未发生的首发布保持缺失。"""
    from agent_contracts.runtime.model_output import emit_model_content

    caplog.set_level("INFO", logger=DIAGNOSTIC_LOGGER_NAME)
    entered = asyncio.Event()

    class FailingStream(ScriptModel):
        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            self.requests.append(request)
            if arrived:
                await emit_model_content("**尚未闭合的公开内容")
            entered.set()
            if failure == "cancelled":
                await asyncio.Event().wait()
            raise ValueError("synthetic-private-upstream-failure")

    async def scenario() -> None:
        runner, store, _, _, run = await setup_run(FailingStream())
        store.runs[run.task_ref] = run.model_copy(update={
            "metadata": {**run.metadata, "trace_id": "trc_" + "d" * 32}})
        worker = asyncio.create_task(runner.run(run))
        await asyncio.wait_for(entered.wait(), timeout=1)
        if failure == "cancelled":
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        else:
            result = await worker
            assert result.state is TaskState.WAITING_INPUT

    asyncio.run(scenario())
    lines = [json.loads(JsonRedactingFormatter().format(record)) for record in caplog.records
             if getattr(record, "event_name", None) == "task.answer.stream"]
    assert len(lines) == 1 and lines[0]["status"] == failure
    context = lines[0]["context"]
    assert context["phase"] == "summary" and context["publish_count"] == 0
    assert context["content_chunk_count"] == int(arrived)
    assert (context["input_characters"] > 0) is arrived
    assert ("attempt_first_content_ms" in context) is arrived
    assert "attempt_first_publish_ms" not in context and "safe_to_publish_ms" not in context
    assert "synthetic-private" not in json.dumps(lines) and "尚未闭合" not in json.dumps(lines, ensure_ascii=False)


def test_late_validation_keeps_local_attempt_distinct_from_new_owner_completion(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """两个运行器共用 CAS 端口；旧核验迟到不追加正文，也不借用接手者的完成状态。"""
    caplog.set_level("INFO", logger=DIAGNOSTIC_LOGGER_NAME)

    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        class Validator:
            async def validate(self, answer: TaskAnswer, observations: tuple[TaskObservation, ...]) -> tuple[str, ...]:
                entered.set()
                await release.wait()
                return ()

        body = "已经生成并保存的完整正文。"
        model = ScriptModel(native_assistant_turn(body))
        runner, store, _, clock, run = await setup_run(model)
        runner.validator = Validator()
        appended: list[str] = []
        write = store.stream.write

        def capture(current: TaskRun, draft_ref: str, action: str, text: str = "") -> None:
            write(current, draft_ref, action, text)
            if action in {"begin", "append"} and text:
                appended.append(text)

        monkeypatch.setattr(store.stream, "write", capture)
        worker = asyncio.create_task(runner.run(run))
        await asyncio.wait_for(entered.wait(), timeout=2)
        before_handoff = tuple(appended)
        assert before_handoff
        claimed = await store.get(OWNER, run.task_ref)
        assert claimed.lease_expires_at is not None
        clock.now = claimed.lease_expires_at + timedelta(seconds=1)
        restored_model = ScriptModel()
        restored = TaskRunner(store, restored_model, runner.tools, runner.authorization, clock=clock)
        try:
            completed = await restored.run(run)
        finally:
            release.set()
        late = await asyncio.wait_for(worker, timeout=2)
        assert completed.state is late.state is TaskState.COMPLETED
        assert completed.result is not None and completed.result.text == body
        assert len(model.requests) == completed.round.model_calls == 1 and not restored_model.requests
        assert tuple(appended) == before_handoff
        assert (await store.get(OWNER, run.task_ref)) == completed

    asyncio.run(scenario())
    lines = [json.loads(JsonRedactingFormatter().format(record)) for record in caplog.records
             if getattr(record, "event_name", None) == "task.answer.stream"]
    assert [line["status"] for line in lines] == ["running", "failed"]
    first, summary = [line["context"] for line in lines]
    assert summary["end_reason"] == "conflict" and summary["step_ref"] == first["step_ref"]
    assert summary["publish_count"] == first["publish_count"] == 1


def test_observed_evidence_requires_declaration_before_public_body() -> None:
    """已有来源时直接正文不能绕过声明；普通对话优化不改变来源交付约束。"""
    async def scenario() -> None:
        model = ScriptModel(native_tool_turn(("knowledge.search", {})), native_assistant_turn("尚未声明的结论。"),
            task_answer_turns(TaskFinish(answer="甲方案有前置条件。[^C1]", citation_ids=("C1",))))
        runner, _, _, _, run = await setup_run(model, tool=Tool(source_result))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.round.model_calls == 4
        retry = model.requests[2]
        feedback = json.loads(tool_reply(retry, "answer_feedback") or "{}")
        assert feedback["issues"] == [{"code": "prepare_required"}] and "next_action" not in feedback
        assert any(tool.tool_ref == "task.prepare_answer" for tool in retry.tools)
        assert any(m.role is MessageRole.SYSTEM and "task.prepare_answer" in m.content_text for m in retry.messages)
        writing = model.requests[3]
        assert not writing.tools
        for message in writing.messages:
            if message.tool_ref == "answer_feedback":
                assert not any(tool.tool_ref in message.content_text for tool in retry.tools)
        assert result.result and result.result.citations == (CITATION,)
    asyncio.run(scenario())


@pytest.mark.parametrize("invalid_first", (False, True))
def test_same_turn_answer_and_preparation_keep_the_validated_body_and_sources(
    monkeypatch: pytest.MonkeyPatch, invalid_first: bool,
) -> None:
    """同轮正文核验后直接交付；坏引用要求完整修正，预置的收尾不能替代正式答案。"""
    async def scenario() -> None:
        answer = TaskFinish(answer="甲方案有前置条件。[^C1]", citation_ids=("C1",))
        prepared = native_tool_turn(("task.prepare_answer", {
            "citation_ids": ["C1"], "direct_quotes": [], "calculations": [], "body_complete": True,
        }))
        candidate = "未取得支持的结论。[^unknown]" if invalid_first else answer.answer
        mixed = replace(prepared, message=replace(prepared.message, content_text=candidate))
        model = ScriptModel(native_tool_turn(("knowledge.search", {})), mixed,
            *((task_answer_turns(answer),) if invalid_first else ()), native_assistant_turn("以上就是完整概述。"))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source_result))
        write = store.stream.write
        published: list[str] = []

        def capture(current: TaskRun, draft_ref: str, action: str, text: str = "") -> None:
            write(current, draft_ref, action, text)
            if action in {"begin", "append"}:
                published.append(text)

        monkeypatch.setattr(store.stream, "write", capture)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == "甲方案有前置条件。[^1]"
        assert result.result.citations == (CITATION,)
        assert result.round.model_calls == len(model.requests) == (4 if invalid_first else 2)
        assert len(model.turns) == 1
        assert "未取得支持" not in "".join(published)
        assert "以上就是完整概述" not in "".join(published)
        validation_steps = [step for step in store.journal[run.task_ref] if step.kind == "validation"]
        assert validation_steps and all(step.state == "completed" for step in validation_steps)
        if invalid_first:
            assert "citation_unknown" in (tool_reply(model.requests[2], "answer_feedback") or "")

    asyncio.run(scenario())



@pytest.mark.parametrize("prefix, continuation, body_complete, replayed", (
    ("甲方案有前置条件。[^C1]", "\n\n以上就是完整概述。", None, False),
    ("已整理好依据，接下来给出完整回答。", "\n\n甲方案有前置条件。[^C1]", False, False),
    ("甲方案有前置条件。[^C1]\n\n", "甲方案有前置条件。[^C1]", False, True),
))
def test_answer_preparation_keeps_its_body_before_the_continuation(
    prefix: str, continuation: str, body_complete: bool | None, replayed: bool, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """准备时的正文与续写共同核验、发布；省略完整标志也不会只交付下一轮收尾。"""
    caplog.set_level("INFO", logger=DIAGNOSTIC_LOGGER_NAME)
    retained = "" if replayed else prefix
    combined = retained + continuation

    async def scenario() -> None:
        arguments: dict[str, JsonValue] = {"citation_ids": ["C1"], "direct_quotes": [], "calculations": []}
        if body_complete is not None:
            arguments["body_complete"] = body_complete
        preparation = native_tool_turn(("task.prepare_answer", arguments))
        mixed = replace(preparation, message=replace(preparation.message, content_text=prefix))
        model = ScriptModel(native_tool_turn(("knowledge.search", {})), mixed,
                            native_assistant_turn(continuation))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source_result))
        store.runs[run.task_ref] = run.model_copy(update={
            "metadata": {**run.metadata, "trace_id": "trc_" + "b" * 32}})
        write = store.stream.write
        published: list[str] = []

        def capture(current: TaskRun, draft_ref: str, action: str, text: str = "") -> None:
            write(current, draft_ref, action, text)
            if action in {"begin", "append"}:
                published.append(text)

        monkeypatch.setattr(store.stream, "write", capture)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == combined.replace("[^C1]", "[^1]")
        assert result.result.citations == (CITATION,) and not published
        assert result.round.model_calls == len(model.requests) == 3 and not model.turns
        assert not model.requests[-1].tools
        assert all(message.content_text != prefix for message in model.requests[-1].messages)
        receipt = next(message.content_text for message in model.requests[-1].messages
                       if message.tool_ref == "task.prepare_answer")
        assert json.loads(receipt.rsplit("\n", 1)[-1])["pending_answer_prefix"] == prefix and "不重复开头" in receipt
        assert len([step for step in store.journal[run.task_ref] if step.kind == "validation"]) == 1

    asyncio.run(scenario())
    lines = [JsonRedactingFormatter().format(record) for record in caplog.records
             if getattr(record, "event_name", None) == "task.answer.stream"]
    assert lines and all(json.loads(line)["context"]["phase"] != "first_publish" for line in lines)
    assert all(not json.loads(line)["context"].get("published_characters") for line in lines)
    assert validate_application_retained_logs_v1(
        service_code="backend", stdout="\n".join(lines) + "\n", stderr="").record_count == len(lines)


@pytest.mark.parametrize("fault", ("citation", "security"))
def test_rejected_combined_answer_discards_its_prefix_before_replacement(
    fault: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """退回后可沿用相同依据重写正文，也可重新声明；两者均弃用旧开头。"""
    async def scenario() -> None:
        declaration: dict[str, JsonValue] = {"citation_ids": ["C1"], "direct_quotes": [], "calculations": []}
        prepare = native_tool_turn(("task.prepare_answer", declaration))
        prefix = "未经核实的草稿。[^unknown]" if fault == "citation" else "公开说明。api_"
        continuation = "以上就是完整概述。" if fault == "citation" else "key=" + "synthetic123" * 4
        invalid = replace(prepare, message=replace(prepare.message, content_text=prefix))
        answer = "甲方案有前置条件。[^C1]"
        corrected = native_tool_turn(("task.prepare_answer", {**declaration, "body_complete": True}))
        corrected = replace(corrected, message=replace(corrected.message, content_text=answer))
        model = ScriptModel(native_tool_turn(("knowledge.search", {})), invalid, native_assistant_turn(continuation),
                            native_assistant_turn(answer) if fault == "citation" else corrected)
        runner, store, _, _, run = await setup_run(model, tool=Tool(source_result))
        write = store.stream.write
        published: list[str] = []

        def capture(current: TaskRun, draft_ref: str, action: str, text: str = "") -> None:
            write(current, draft_ref, action, text)
            if action in {"begin", "append"}:
                published.append(text)

        monkeypatch.setattr(store.stream, "write", capture)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == answer.replace("[^C1]", "[^1]")
        assert result.result.citations == (CITATION,) and result.round.model_calls == 4
        correction = model.requests[-1]
        assert correction.tools
        assert all("pending_answer_prefix" not in message.content_text for message in correction.messages)
        if fault == "citation":
            assert any("citation_unknown" in message.content_text for message in correction.messages)
        else:
            assert "synthetic" not in "".join(published)

    asyncio.run(scenario())


def test_rejected_check_report_can_be_replaced_by_a_cited_answer() -> None:
    """逐项稿漏掉已读原件后，普通正文仍可沿用同一个来源交付。"""
    async def scenario() -> None:
        goal = "请核查海梧公司的维护明细表原件，缺少时说明；同时可报告已核实场租。"
        body = "海梧公司2025年维护明细表原件载明：户外展演器材维护费25万元。"
        source = replace(CITATION, quote=body, interpretation=body)

        async def read(context: TaskToolContext) -> TaskObservation:
            return replace(await source_result(context), text=body, citations=(source,))

        incomplete = native_tool_turn(("task.prepare_answer", {"body_complete": True,
            "checks": [{"name": "已核实场租", "quotes": []}], "citation_ids": ["C1"],
            "direct_quotes": [], "calculations": []}))
        model = ScriptModel(native_tool_turn(("knowledge.search", {})), incomplete,
                            native_assistant_turn(body + "[^C1]"))
        runner, store, _, _, run = await setup_run(model, tool=Tool(read))
        result = await runner.run(store._save_run(run.model_copy(update={"goal": goal})))
        assert result.result and result.result.text == body + "[^1]"
        assert result.result.citations == (source,) and result.round.model_calls == 3

    asyncio.run(scenario())


def test_retry_requires_new_declaration_after_a_read_or_dropping_all_sources() -> None:
    """旧依据只供原稿修正；无依据的收尾或补查后的新答复仍须确认依据。"""
    async def scenario() -> None:
        answer = "甲方案有前置条件。[^C1]"
        prepare = native_tool_turn(("task.prepare_answer", {
            "citation_ids": ["C1"], "direct_quotes": [], "calculations": [], "body_complete": True,
        }))
        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            replace(prepare, message=replace(prepare.message, content_text="不可追溯。[^unknown]")),
            native_assistant_turn("以上就是结论。"), native_tool_turn(("knowledge.search", {})),
            native_assistant_turn(answer), replace(prepare, message=replace(prepare.message, content_text=answer,
                tool_calls=(replace(prepare.message.tool_calls[0], call_ref="prepare_after_new_read"),))))
        runner, _, _, _, run = await setup_run(model, tool=Tool(source_result))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result and result.result.citations == (CITATION,)
        assert "citation_required" in model.requests[3].messages[-1].content_text
        assert "prepare_required" in model.requests[5].messages[-1].content_text

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ("interrupted", "truncated"))
def test_prepared_prefix_survives_interruption_without_replaying_the_abandoned_continuation(
    failure: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原准备正文恢复到新草稿；已中断的续写撤回，不与新输出拼接。"""
    from agent_contracts.runtime.model_output import emit_model_content

    class InterruptedModel(ScriptModel):
        interrupted = False

        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            if len(self.requests) == 2 and not self.interrupted:
                self.interrupted = True
                self.requests.append(request)
                text = "\n\n尚未完成的续写内容。"
                await emit_model_content(text)
                if failure == "interrupted":
                    raise asyncio.CancelledError
                return replace(native_assistant_turn(text), finish_reason="length_limit")
            return await super().generate_turn(request)

    async def scenario() -> None:
        prefix = "甲方案有前置条件。[^C1]"
        continuation = "\n\n以上是资料已确认的条件。"
        prepare = native_tool_turn(("task.prepare_answer", {
            "citation_ids": ["C1"], "direct_quotes": [], "calculations": [],
        }))
        prepare = replace(prepare, message=replace(prepare.message, content_text=prefix))
        model = InterruptedModel(native_tool_turn(("knowledge.search", {})), prepare,
                                 native_assistant_turn(continuation))
        runner, store, _, clock, run = await setup_run(model, tool=Tool(source_result))
        write = store.stream.write
        writes: list[tuple[str, str, str]] = []

        def capture(current: TaskRun, draft_ref: str, action: str, text: str = "") -> None:
            write(current, draft_ref, action, text)
            writes.append((draft_ref, action, text))

        monkeypatch.setattr(store.stream, "write", capture)
        if failure == "interrupted":
            with pytest.raises(asyncio.CancelledError):
                await runner.run(run)
            clock.now += timedelta(seconds=TASK_POLICY.lease_seconds + 1)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == (prefix + continuation).replace("[^C1]", "[^1]")
        assert result.result.citations == (CITATION,)
        assert result.round.model_calls == len(model.requests) == 4 and result.round.tool_calls == 2
        assert not any(action in {"begin", "append"} for _, action, _ in writes)
        assert "尚未完成的续写内容" not in result.result.text

    asyncio.run(scenario())


def test_empty_preparation_keeps_the_evidence_and_writes_the_body_once() -> None:
    """即使工具误标正文已完成，合法依据只登记一次，随后生成的全文仍须核验来源。"""
    async def scenario() -> None:
        body = "甲方案有前置条件。[^C1]"
        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            native_tool_turn(("task.prepare_answer", {"citation_ids": ["C1"], "direct_quotes": [],
                                                      "calculations": [], "body_complete": True})),
            native_assistant_turn(body))
        runner, _, _, _, run = await setup_run(model, tool=Tool(source_result))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result
        assert result.result.text == body.replace("C1", "1") and result.result.citations == (CITATION,)
        assert result.round.model_calls == 3 and result.round.tool_calls == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("corrected", [True, False])
def test_quantity_revision_preserves_the_goal_and_counts_only_the_unresolved_claim(corrected: bool) -> None:
    """保留原限定并修正下一项可交付；移位、改排版或另猜数值仍按同一问题暂停。"""
    async def scenario() -> None:
        original = "【仅甲组】传动效率为76%。响应率为58%。"
        source = replace(CITATION, quote=original)

        async def observed(context: TaskToolContext) -> TaskObservation:
            return replace(await source_result(context), text=original, citations=(source,))

        drafts = (("传动效率为76%，响应率为54%。[^C1]",
                   "【仅甲组】传动效率为76%，响应率为54%。[^C1]", original + "[^C1]") if corrected else (
                   "传动效率为76%。[^C1]",
                   "【仅甲组】响应率为58%。[^C1]\n\n- 传动效率为79%。[^C1]",
                   "- **传动效率为81%。**[^C1]"))
        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            native_tool_turn(("task.prepare_answer", {"citation_ids": ["C1"], "direct_quotes": [],
                "calculations": [], "body_complete": False})), *(native_assistant_turn(body) for body in drafts))
        runner, store, _, _, run = await setup_run(model, tool=Tool(observed))
        goal = "请依据记录报告传动效率和响应率。"
        run = store._save_run(run.model_copy(update={"goal": goal}))
        result = await runner.run(run)
        assert result.state is (TaskState.COMPLETED if corrected else TaskState.WAITING_INPUT)
        assert result.round.number == 1 and result.round.model_calls == len(model.requests) == 5
        assert result.question is None and result.goal == goal
        if corrected:
            assert result.result and result.result.text == original + "[^1]"
            assert result.result.citations == (source,)
        else:
            assert result.result is None and result.reason == "repeated_invalid_output"
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind == "validation" and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        assert [item["consecutive_count"] for item in receipts] == ([1, 1] if corrected else [1, 2, 3])
        assert all(item["category"] == "answer_declaration" for item in receipts)
        assert [item["issues"][0]["code"] for item in receipts] == (
            ["quantity_heading_mismatch", "quantity_value_mismatch"]
            if corrected else ["quantity_heading_mismatch"] * 3)
        assert [item["issues"][0]["index"] for item in receipts] == ([0, 1] if corrected else [0, 1, 0])
        assert "标题限定" in receipts[0]["issues"][0]["message"]
        if corrected:
            assert "数值、单位换算或方向不符" in receipts[1]["issues"][0]["message"]
        active_drafts = [m.content_text for m in model.requests[-1].messages if m.role is MessageRole.ASSISTANT]
        assert drafts[1] in active_drafts and drafts[0] not in active_drafts
        projected = "\n".join(message.content_text for request in model.requests for message in request.messages)
        assert "source_identity" not in projected and "source_identity" not in json.dumps(receipts)
        assert all(item["signature"] not in projected for item in receipts)
        assert any(message.role is MessageRole.USER and message.content_text == goal
                   for message in model.requests[-1].messages)
        feedback = json.loads(tool_reply(model.requests[-1], "answer_feedback") or "null")
        assert feedback["next_action"] and feedback["draft_ref"]

    asyncio.run(scenario())


def test_reworded_quote_attribution_counts_against_the_same_source_occurrence() -> None:
    """同一片段内两处数量各自计数；更换标题措辞或调换引文位置仍须修正同一归属。"""
    async def scenario() -> None:
        literals = ("传动效率为76%。", "响应率为58%。")
        source = replace(CITATION, quote="\n".join(literals))

        async def observed(context: TaskToolContext) -> TaskObservation:
            return replace(await source_result(context), citations=(source,))

        a, b = (f"“{literal}”[^C1]" for literal in literals)
        drafts = (f"仅甲组：\n\n{a}\n\n{b}", f"{a}\n\n仅乙组：\n\n{b}",
                  f"{b}\n\n平均：\n\n{a}", f"累计：\n\n{a}\n\n{b}")
        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            native_tool_turn(("task.prepare_answer", {"citation_ids": ["C1"], "calculations": [],
                "direct_quotes": [{"citation_id": "C1", "text": s} for s in literals]})),
            *(native_assistant_turn(body) for body in drafts))
        runner, store, _, _, run = await setup_run(model, tool=Tool(observed))
        result = await runner.run(run)
        receipts = [json.loads(step.result_json)["data"]["output_rejection"]
                    for step in store.journal[run.task_ref] if step.kind == "validation" and step.result_json]
        assert [receipt["consecutive_count"] for receipt in receipts] == [1, 1, 2, 3]
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        feedback = json.loads(tool_reply(model.requests[-1], "answer_feedback") or "null")
        assert feedback["issues"][0]["code"] == "quantity_quote_attribution"
        assert "标题限定" in feedback["issues"][0]["message"]

    asyncio.run(scenario())


def test_unstructured_answer_cannot_discard_unknown_sources_and_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    """伪造来源必须修正；核验开始可见，拒绝与完成各沿用原步骤身份。"""
    async def scenario() -> None:
        fabricated = "资料记载预算为5000万元。[^call_unread_1:2]"
        model = ScriptModel(
            native_assistant_turn(fabricated),
            task_answer_turns(TaskFinish(answer=fabricated, citation_ids=("call_unread_1:2",))),
            native_tool_turn(("knowledge.search", {})),
            task_answer_turns(TaskFinish(answer="甲方案有前置条件。[^C1]", citation_ids=("C1",))),
        )
        runner, store, _, _, run = await setup_run(model, tool=Tool(source_result))
        run = run.model_copy(update={"metadata": {**run.metadata, "conversation_id": "conversation_test"}})
        store.runs[run.task_ref] = run
        save = store.save
        validation_writes: list[TaskStep] = []

        async def capture(current: TaskRun, *, expected_revision: int, claim_ref: str | None,
                          step: TaskStep | None = None) -> TaskRun:
            if step is not None and step.kind == "validation":
                validation_writes.append(step)
            saved = await save(current, expected_revision=expected_revision, claim_ref=claim_ref, step=step)
            if step is not None and step.kind == "validation" and step.state == "dispatched":
                progress, _ = await store.inspect_progress(OWNER, run.task_ref, include_events=False)
                assert progress.latest_event is not None
                assert progress.latest_event.kind == "validation" and progress.latest_event.state == "dispatched"
            return saved

        monkeypatch.setattr(store, "save", capture)

        result = await runner.run(run)

        assert result.state is TaskState.COMPLETED
        assert result.result and result.result.text == "甲方案有前置条件。[^1]"
        assert result.result.citations == (CITATION,)
        assert result.round.model_calls == 5 and result.round.tool_calls == 3
        assert result.round.deadline_at == run.round.deadline_at
        correction = model.requests[1]
        assert any(message.role is MessageRole.ASSISTANT and message.content_text == fabricated
                   for message in correction.messages)
        assert "citation_unknown" in (tool_reply(correction, "answer_feedback") or "")
        facts = [step for step in store.journal[run.task_ref] if step.kind == "validation"]
        assert [step for step in validation_writes if step.state == "completed"] == facts and len(facts) == 2
        assert [step.state for step in validation_writes] == ["dispatched", "completed"] * 2
        assert [step.step_ref for step in validation_writes] == [step.step_ref for step in facts for _ in range(2)]
        assert all(step.state == "completed" and not step.dispatches for step in facts)
        assert json.loads(facts[0].result_json or "{}")["status"] == "rejected"
        assert json.loads(facts[1].result_json or "{}")["outputs"][0]["markdown"] == result.result.text

    asyncio.run(scenario())



def test_hidden_prepare_is_rejected_then_plain_answer_finishes_directly() -> None:
    """未开放的工具不执行、不披露参数合同；拒绝收据不妨碍下一轮直接交付正文。"""
    async def scenario() -> None:
        model = ScriptModel(
            native_tool_turn(("task.prepare_answer", {"answer": "你好。"})),
            task_answer_turns(TaskFinish(answer="你好。")),
        )
        runner, store, _, _, run = await setup_run(model)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.round.model_calls == 2
        assert result.result and result.result.text == "你好。"
        assert all(tool.tool_ref != "task.prepare_answer" for tool in model.requests[0].tools)
        receipt, = [json.loads(step.result_json) for step in store.journal[run.task_ref]
                    if step.kind == "tool" and step.result_json]
        assert receipt["status"] == "rejected" and receipt["tool_ref"] == "task.prepare_answer"
        rejection = receipt["data"]["output_rejection"]
        assert rejection["consecutive_count"] == 1
        feedback, = [json.loads(message.content_text) for message in model.requests[1].messages
                     if message.role is MessageRole.TOOL]
        assert feedback == {"status": "rejected", "category": "parameters",
                            "issues": [{"code": "tool_not_available"}], "message": receipt["text"]}
        assert "不可调用" in feedback["message"]
        assert rejection["issues"] == [{"code": "tool_not_available", "field": "tool_ref"}]

    asyncio.run(scenario())





def test_unknown_citation_gets_one_correction_with_remaining_budget() -> None:
    """不存在的引用触发一次有反馈的修正，并保留原答复供模型改正。"""
    async def scenario() -> None:
        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})),
            task_answer_turns(TaskFinish(answer="引用错了。[^made_up]", citation_ids=("made_up",))),
            task_answer_turns(TaskFinish(answer="根据原资料，甲方案有条件。[^C1]", citation_ids=("C1",))),
        )
        runner, _, _, _, run = await setup_run(model, tool=Tool(source_result))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED
        assert result.round.model_calls == len(model.requests) == 4 and result.round.tool_calls == 3
        follow_up, writing = model.requests[-2:]
        assert any(message.role is MessageRole.TOOL and "回答依据需要修正" in message.content_text
                   and "citation_ids" in message.content_text for message in follow_up.messages)
        assert any(message.role is MessageRole.ASSISTANT
                   and any(call.tool_ref == "task.prepare_answer" and "made_up" in call.arguments_json
                           for call in message.tool_calls)
                   for message in follow_up.messages)
        assert all("made_up" not in call.arguments_json for message in writing.messages for call in message.tool_calls)
    asyncio.run(scenario())



def test_reader_shares_root_budget_and_parent_synthesizes() -> None:
    """reader 共享许可和账本，返回后必须由主目标完成综合。"""
    async def scenario() -> None:
        def respond(request: ModelRequest) -> ScriptResult:
            """根任务显式等待 reader，子任务独立搜索后交付其结果。"""
            prior_calls = [call for message in request.messages for call in message.tool_calls]
            if request.trace_id == "task_test":
                if not prior_calls:
                    return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "读取条件"}))
                if len(prior_calls) == 1:
                    delegate_result = next(message for message in request.messages
                                           if message.role is MessageRole.TOOL
                                           and message.tool_ref == "agent.delegate")
                    child_ref = json.loads(delegate_result.content_text)["job_ref"]
                    return native_tool_turn(("agent.wait", {"job_ref": child_ref}))
                return task_answer_turns(TaskFinish(
                    answer="综合来看，必须先满足条件再实施。[^C1]", citation_ids=("C1",),
                ))
            if not prior_calls:
                return native_tool_turn(("knowledge.search", {}))
            return task_answer_turns(TaskFinish(answer="子任务发现前置条件。[^C1]", citation_ids=("C1",)))

        model = ScriptModel(*(respond for _ in range(5)))
        runner, _, _, _, run = await setup_run(
            model, tool=Tool(source_result), limits=RuntimeLimits(delegation_depth=1),
        )
        result = await asyncio.wait_for(runner.run(run), timeout=2)
        assert result.state is TaskState.COMPLETED
        assert result.round.model_calls == len(model.requests) == 7
        assert result.round.tool_calls == 5 and result.round.delegation_tasks == 1
        child_requests = [request for request in model.requests if request.trace_id.startswith("child_")]
        root_requests = [request for request in model.requests if request.trace_id == run.task_ref]
        assert len(child_requests) == 3 and len(root_requests) == 4
        assert all(all(definition.tool_ref != "agent.delegate" for definition in request.tools)
                   for request in child_requests)
        assert all("task.prepare_document" not in message.content_text for request in child_requests
                   for message in request.messages if message.role is MessageRole.SYSTEM)
        assert result.result and result.result.citations == (CITATION,)
    asyncio.run(scenario())



def test_standalone_cancellation_clears_question_with_the_callers_reason() -> None:
    """通过普通任务入口取消追问，调用方原因和原元数据保留，当前问题与选项清除。"""
    async def scenario() -> None:
        question = TaskAskUser(question="需要比较哪个方案？", options=(
            TaskQuestionOption(option_id="plan_a", label="甲方案", description="按甲方案的数据比较。"),
        ))
        runner, store, _, clock, run = await setup_run(ScriptModel(task_ask_user_turn(question)))
        waiting = await runner.run(run)
        assert waiting.question and waiting.question_options and waiting.question_step_ref
        cancelled = await store.control(OWNER, run.task_ref, expected_revision=waiting.revision,
                                        action="cancel", reason="caller_cancelled", now=clock())
        assert cancelled.state is TaskState.CANCELLED and cancelled.reason == "caller_cancelled"
        assert cancelled.metadata == waiting.metadata
        assert cancelled.result is None and cancelled.question is None
        assert not cancelled.question_options and cancelled.question_step_ref is None

    asyncio.run(scenario())


def test_cancelled_inflight_tool_cannot_publish_late_result() -> None:
    """用户取消先于慢工具返回时，旧 claim 无权采用其结果。"""
    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def wait_tool(context: TaskToolContext) -> TaskObservation:
            entered.set()
            await release.wait()
            return await source_result(context)

        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})),
            task_answer_turns(TaskFinish(answer="不应发布")),
        )
        runner, store, _, clock, run = await setup_run(model, tool=Tool(wait_tool))
        worker = asyncio.create_task(runner.run(run))
        await asyncio.wait_for(entered.wait(), timeout=2)
        current = await store.get(OWNER, run.task_ref)
        await store.control(OWNER, run.task_ref, expected_revision=current.revision, action="cancel", now=clock())
        release.set()
        result = await asyncio.wait_for(worker, timeout=2)
        assert result.state is TaskState.CANCELLED and result.result is None
        assert len(model.requests) == 1
    asyncio.run(scenario())


def test_revocation_after_tool_read_blocks_observation_and_final_answer() -> None:
    """读取完成后的权限撤销阻止观察写入内存 journal 和最终发布。"""
    async def scenario() -> None:
        model = ScriptModel(native_tool_turn(("knowledge.search", {})))
        authorization = Authorization()

        async def revoke(context: TaskToolContext) -> TaskObservation:
            authorization.allowed = False
            return await source_result(context)

        runner, store, _, _, run = await setup_run(model, tool=Tool(revoke))
        runner.authorization = authorization
        result = await runner.run(run)
        assert result.state is TaskState.REVOKED and result.result is None
        assert not any(step.result_json and "甲方案" in step.result_json for step in store.journal[run.task_ref])
        assert result.round.model_calls == len(model.requests) == 1 and result.round.tool_calls == 1
    asyncio.run(scenario())


def test_expired_queued_task_never_calls_model_or_renews_deadline() -> None:
    """排队用尽的原轮预算不能在取得执行权时重新开始。"""
    async def scenario() -> None:
        model = ScriptModel(native_assistant_turn("不应执行"))
        runner, _, _, clock, run = await setup_run(model)
        clock.now += timedelta(seconds=601)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "deadline_exhausted"
        assert result.round.deadline_at == run.round.deadline_at and not model.requests
    asyncio.run(scenario())


@pytest.mark.parametrize("companion,arguments", [
    pytest.param("task.ask_user", {"question": "需要比较哪个方案？"}, id="two_questions"),
    pytest.param("task.prepare_answer", {"citation_ids": ["C1"], "direct_quotes": [], "calculations": []},
                 id="answer_preparation"),
    pytest.param("knowledge.search", {"query": "甲方案"}, id="business_read"),
])
def test_question_in_tool_batch_gets_feedback_then_waits_for_corrected_question(
    companion: str, arguments: dict[str, JsonValue],
) -> None:
    """混批追问先纠正，业务读取只执行一次，独立追问保留实际调用预算并等待用户。"""
    async def scenario() -> None:
        prior = (native_tool_turn(("knowledge.search", {})),) if companion == "task.prepare_answer" else ()
        batch = native_tool_turn(("task.ask_user", {"question": "需要比较哪个年度？"}), (companion, arguments))
        question = "请确认需要比较的年度和方案。"
        model = ScriptModel(*prior, batch, task_ask_user_turn(TaskAskUser(question=question)))
        tool = Tool(source_result)
        runner, _, _, _, run = await setup_run(model, tool=tool)

        waiting = await runner.run(run)

        assert waiting.state is TaskState.WAITING_INPUT and waiting.reason == "user_input"
        assert waiting.question == question and waiting.question_step_ref is not None
        assert waiting.round.model_calls == len(model.requests) == 2 + len(prior)
        assert waiting.round.tool_calls == 3 + len(prior)
        assert tool.calls == int(companion != "task.ask_user")
        control_refs = {call.call_ref for call in batch.message.tool_calls if call.tool_ref.startswith("task.")}
        feedback = [json.loads(message.content_text) for message in model.requests[-1].messages
                    if message.role is MessageRole.TOOL and message.tool_call_ref in control_refs]
        assert len(feedback) == len(control_refs)
        assert all(item["status"] == "rejected" and "单独调用" in item["message"] for item in feedback)

    asyncio.run(scenario())


@pytest.mark.parametrize("selected_option_id", [None, "plan_a"], ids=["custom_answer", "selected_option"])
def test_clarification_stops_round_and_explicit_reply_starts_linked_round(selected_option_id: str | None) -> None:
    """只有明确补答产生新轮，原目标与补答在新模型上下文中保持关联。"""
    async def scenario() -> None:
        model = ScriptModel(
            task_ask_user_turn(TaskAskUser(question="需要比较哪个方案？", options=(
                TaskQuestionOption(option_id="plan_a", label="甲方案", description="按甲方案的数据比较。"),
            ))),
            task_answer_turns(TaskFinish(answer="按甲方案继续。")),
        )
        runner, store, auth, clock, run = await setup_run(model)
        waiting = await runner.run(run)
        assert waiting.state is TaskState.WAITING_INPUT
        assert waiting.round.model_calls == len(model.requests) == 1 and waiting.round.tool_calls == 1
        original_catalog = decode_round_catalog(runner.tools.capture(waiting.metadata))
        original_catalog = replace(original_catalog, tools=tuple(
            replace(spec, contract_version=spec.contract_version + 1)
            if spec.tool_ref == "task.prepare_answer" else spec
            for spec in original_catalog.tools))
        waiting = waiting.model_copy(update={"round": waiting.round.model_copy(update={
            "tool_catalog_json": original_catalog.encode()})})
        assert waiting.question_step_ref is not None
        store.runs[run.task_ref] = waiting
        store.execution_rounds[(run.task_ref, 1)] = waiting.round
        service = TaskService(store, runner, auth, clock=clock)
        try:
            receipt = await service.answer_input(
                OWNER, run.task_ref, expected_revision=waiting.revision, answer="" if selected_option_id else "甲方案",
                request_key="answer_request_test", round_number=waiting.round.number,
                question_step_ref=waiting.question_step_ref,
                selected_option_id=selected_option_id,
            )
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert receipt.accepted_round_number == result.round.number == 2
            assert receipt.question_step_ref == waiting.question_step_ref
            assert result.round.model_calls == 2 and result.round.tool_calls == 1
            assert result.state is TaskState.COMPLETED and len(model.requests) == 3
            offered = {tool.tool_ref: json.loads(tool.parameters_json) for tool in model.requests[1].tools}
            for tool_ref in ("task.prepare_answer", "task.prepare_document"):
                schema = offered[tool_ref]
                for key in ("citation_ids", "direct_quotes", "calculations"):
                    assert key not in schema.get("required", ())
                    assert key not in schema["properties"]
                assert "TaskDirectQuote" not in schema.get("$defs", {})
                assert "TaskCalculation" not in schema.get("$defs", {})

            assert store.execution_rounds[(run.task_ref, 1)].tool_catalog_json == original_catalog.encode()
            resumed = await store.get(OWNER, run.task_ref)
            assert len(resumed.user_inputs) == 1
            user_input = resumed.user_inputs[0]
            assert user_input.question == waiting.question
            assert user_input.answer == "甲方案"
            assert user_input.selected_option_id == selected_option_id
            assert user_input.round_number == waiting.round.number
            assert user_input.question_step_ref == waiting.question_step_ref
            assert any(message.role is MessageRole.TOOL and message.tool_ref == "task.ask_user"
                       and json.loads(message.content_text)["answer"] == "甲方案"
                       for message in model.requests[-1].messages)
            replay = await service.answer_input(
                OWNER, run.task_ref, expected_revision=waiting.revision, answer="" if selected_option_id else "甲方案",
                request_key="answer_request_test", round_number=waiting.round.number,
                question_step_ref=waiting.question_step_ref, selected_option_id=selected_option_id,
            )
            assert replay == receipt
            with pytest.raises(TaskConflict, match="task_request_conflict"):
                await service.answer_input(
                    OWNER, run.task_ref, expected_revision=waiting.revision, answer="不同回答",
                    request_key="answer_request_test", round_number=waiting.round.number,
                    question_step_ref=waiting.question_step_ref,
                    selected_option_id="plan_a" if selected_option_id is None else None,
                )
        finally:
            await service.aclose()
    asyncio.run(scenario())



def test_accepted_total_resource_limits_bound_search_loop() -> None:
    """受理轮次的完整模型与工具额度耗尽后停止，不预留隐式综合步骤。"""
    async def scenario() -> None:
        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})),
            native_tool_turn(("knowledge.search", {})),
        )
        tool = Tool(source_result)
        runner, _, _, _, run = await setup_run(
            model,
            tool=tool,
            limits=RuntimeLimits(model_calls=2, tool_calls=2, delegations=0, delegation_depth=0),
        )
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "model_calls_exhausted"
        assert result.round.model_calls == len(model.requests) == 2
        assert result.round.tool_calls == tool.calls == 2
    asyncio.run(scenario())


def test_reader_empty_selection_inherits_restricted_parent_scope() -> None:
    """reader 空选择不能将父任务选定资料扩大为全部可见资料。"""
    async def scenario() -> None:
        """把父范围限制为一个来源，检查子模型和子工具收到相同范围。"""
        async def scoped_result(context: TaskToolContext) -> TaskObservation:
            """在实际工具边界确认范围仍被限制。"""
            assert context.source_scope == ("source1",)
            return await source_result(context)

        def respond(request: ModelRequest) -> ScriptResult:
            """根任务等待 reader 返回，子任务只能在继承范围内搜索。"""
            prior_calls = [call for message in request.messages for call in message.tool_calls]
            if request.trace_id == "task_test":
                if not prior_calls:
                    return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "读取条件"}))
                if len(prior_calls) == 1:
                    delegate_result = next(message for message in request.messages
                                           if message.role is MessageRole.TOOL
                                           and message.tool_ref == "agent.delegate")
                    child_ref = json.loads(delegate_result.content_text)["job_ref"]
                    return native_tool_turn(("agent.wait", {"job_ref": child_ref}))
                return task_answer_turns(TaskFinish(answer="综合条件后完成。[^C1]", citation_ids=("C1",)))
            if not prior_calls:
                return native_tool_turn(("knowledge.search", {}))
            return task_answer_turns(TaskFinish(answer="子任务发现条件。[^C1]", citation_ids=("C1",)))

        model = ScriptModel(*(respond for _ in range(5)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(scoped_result))
        store.runs[run.task_ref] = run.model_copy(update={"source_scope": ("source1",)})
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED
        assert result.round.model_calls == len(model.requests) == 7
        assert result.round.tool_calls == 5 and result.round.delegation_tasks == 1
        root_delegate = next(call for request in model.requests if request.trace_id == run.task_ref
                             for message in request.messages for call in message.tool_calls
                             if call.tool_ref == "agent.delegate")
        assert set(json.loads(root_delegate.arguments_json)) == {"role", "goal"}
    asyncio.run(scenario())



def test_actual_dispatches_are_durable_on_own_step_without_double_counting(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型与知识派发落各自步骤；并发到达的同一计量回执只提交一次。"""
    async def scenario() -> None:
        """用真实 recorder 验证调用前已写入内存 journal，完成更新不覆盖摘要。"""
        class RecordingModel(ScriptModel):
            """每个模型调用在返回动作前登记自己的原调用身份。"""

            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                """登记完成即模拟实际发送，存储中应已有对应派发。"""
                reference = "model_" + str(len(self.requests) + 1)
                await record_external_dispatch(ExternalCallDispatch(ExternalCallKind.MODEL, reference, "a" * 64))
                assert store.journal[run.task_ref][-1].dispatches[-1].invocation_ref == reference
                turn = await super().generate_turn(request)
                if len(self.requests) == 1:
                    usage = ModelUsage(input_tokens=10, output_tokens=4)
                    revision = store.runs[run.task_ref].revision
                    with monkeypatch.context() as patch:
                        # 两份回执都可在存储提交前到达。
                        save = store.save
                        patch.setattr(store, "save", lambda *args, **kwargs: asyncio.create_task(save(*args, **kwargs)))
                        await asyncio.gather(record_model_usage(reference, usage), record_model_usage(reference, usage))
                    assert store.runs[run.task_ref].revision == revision + 1
                    turn = replace(turn, usage=usage)
                return turn

        async def query(context: TaskToolContext) -> TaskObservation:
            """知识查询在自己的工具步骤登记原调用身份。"""
            await record_external_dispatch(ExternalCallDispatch(
                ExternalCallKind.KNOWLEDGE_QUERY, "knowledge", "c" * 64,
            ))
            assert len(store.journal[run.task_ref][-1].dispatches) == 1
            return await source_result(context)

        model = RecordingModel(
            native_tool_turn(("knowledge.search", {})),
            task_answer_turns(TaskFinish(answer="结合内部能力结果完成。[^C1]", citation_ids=("C1",))),
        )
        runner, store, _, _, run = await setup_run(model, tool=Tool(query))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.round.model_calls == 3
        assert result.round.tool_calls == 2 and len(model.requests) == 3
        active_steps = [step for step in store.journal[run.task_ref] if step.kind in {"model", "tool"}]
        assert [len(step.dispatches) for step in active_steps] == [1, 1, 1, 0, 1]
        assert all(step.state == "completed" for step in active_steps)
        assert result.round.token_usage.input_tokens == 10 and result.round.token_usage.input_reported_calls == 1
        assert result.round.token_usage.output_tokens == 4 and result.round.token_usage.output_reported_calls == 1
        assert result.total_usage and result.total_usage.model_calls == 3
    asyncio.run(scenario())


def test_temporary_authorization_failure_stops_without_erasing_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    """重授权短暂失败保留原观察，不能当永久撤权擦除已取得的资料。"""
    async def scenario() -> None:
        """观察已写入内存 journal 后，在下一步模拟授权服务暂时失联，执行轮停在等待输入。"""
        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})),
            task_answer_turns(TaskFinish(answer="不能采用")),
        )
        runner, store, _, clock, run = await setup_run(model, tool=Tool(source_result))
        source_failed = False
        original_save = store.save

        async def authorized_save(current: TaskRun, *, expected_revision: int, claim_ref: str | None,
                                  step: TaskStep | None = None) -> TaskRun:
            assert not source_failed, "授权失败后的恢复收尾不能全量保存正文"
            return await original_save(current, expected_revision=expected_revision, claim_ref=claim_ref, step=step)

        async def sleep(delay: float) -> None:
            clock.now += timedelta(seconds=delay)

        class UnavailableAfterRead(Authorization):
            """观察存在于 journal 后才模拟认证服务临时不可用。"""

            async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
                """确保本例验证采用停止，而不是工具调用前的静态阻断。"""
                nonlocal source_failed
                if any(step.kind == "tool" and step.state == "completed" for step in store.journal[run.task_ref]):
                    source_failed = True
                    raise TaskAuthorizationUnavailable("temporarily_unavailable", retryable=True)
                await super().authorize(run, source_bindings=source_bindings)

        runner.authorization = UnavailableAfterRead()
        monkeypatch.setattr(store, "save", authorized_save)
        monkeypatch.setattr("app.application.tasks.recovery.asyncio.sleep", sleep)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "reauthorization_unavailable"
        assert any(step.kind == "tool" and step.result_json for step in store.journal[run.task_ref])
        assert len(model.requests) == 1 and result.round.number == 1
        assert sum(step.error_code == "reauthorization_unavailable" for step in store.journal[run.task_ref]) == 2
    asyncio.run(scenario())
