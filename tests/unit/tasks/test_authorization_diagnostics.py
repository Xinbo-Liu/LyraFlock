"""任务授权不可用诊断保持内部可定位且不泄露异常正文。"""

from __future__ import annotations

import asyncio
import io
import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, NoReturn, TypeVar, overload

import pytest
from pydantic import JsonValue

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, KnowledgeReadUnavailable
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    HistoryReauthorizationRequestV1,
    KnowledgePermanentRevocationV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
)
from agent_contracts.observability import knowledge_read
from agent_contracts.observability.runtime_logs import project_runtime_log_message_v1
from agent_contracts.observability.task_authorization import is_task_authorization_measurement_v1
from agent_contracts.tasks.sources import CatalogSourceBinding, EvidenceSourceBinding, TaskSourceBinding
from app.application.conversation.knowledge_dependencies import KnowledgeDependencyCheckV1
from app.application.conversation.knowledge_log_inventory import validate_application_retained_logs_v1
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.storage_errors import StorageCommitOutcomeUnknown
from app.application.tasks import authorization_diagnostics
from app.application.tasks.authorization import TaskKnowledgeAuthorization, authorize_task_sources
from app.application.tasks.errors import TaskAuthorizationUnavailable, TaskDependencyUnavailable
from app.application.tasks.models import TaskOwner, TaskState
from app.observability import diagnostics as diagnostic_observability
from app.observability import logger as logging_observability
from app.observability.diagnostics import emit_internal_failure
from app.observability.health import ObservabilityEmitResult
from app.observability.logger import JsonRedactingFormatter
from app.schemas.context import TrustedContext
from tests.identity_access_test_support import build_test_trusted_context
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _dependency_group, _Query, _uuid
from tests.unit.knowledge_base.agent_tools.reading_support import _ReadingWorld, _setup
from tests.unit.tasks.identity_support import CredentialReader, identity_run
from tests.unit.tasks.support import Clock, ScriptModel, setup_run

_PRIVATE_IDENTITY_ACCESS_BODY = "private-authority-response-test-marker"
_TRACE_ID = "trace_task_authorization_diagnostics"
_Default = TypeVar("_Default")


def test_read_measurement_preserves_submillisecond_work_and_nested_ownership(monkeypatch: pytest.MonkeyPatch) -> None:
    """每次读取的纳秒累计后换算，失败仍计数；内层不自动归入外层，完整计量须有版本。"""
    clock = iter((0, 400_000, 500_000, 800_000, 900_000, 1_000_000))
    monkeypatch.setattr(knowledge_read, "perf_counter_ns", lambda: next(clock))
    with knowledge_read.collect_knowledge_read_metrics() as outer:
        with knowledge_read.measure_knowledge_read("body_read"):
            pass
        with (
            knowledge_read.collect_knowledge_read_metrics() as inner,
            knowledge_read.measure_knowledge_read("identity"),
        ):
            pass
        with pytest.raises(ValueError), knowledge_read.measure_knowledge_read("body_read"):
            raise ValueError("合成读取失败")
    assert outer.snapshot()["body_read_count"] == 2 and outer.snapshot()["body_read_ms"] == 0.5
    assert outer.snapshot()["identity_count"] == 0 and inner.snapshot()["identity_count"] == 1
    context = {**outer.snapshot(), "measurement_version": 2, "component": "task.authorization",
        "phase": "read_sources", "object_ref": "task_measurement", "execution_ref": "task_measurement.round.1",
        "attempt_count": 0, "duration_ms": 0}
    measurement = {"event_name": "task.authorization", "operation_id": "task.authorization", "status": "completed",
        "context": context}
    assert is_task_authorization_measurement_v1(measurement)
    context.pop("measurement_version")
    assert not is_task_authorization_measurement_v1(measurement)


def _install_diagnostic_sink(
    monkeypatch: pytest.MonkeyPatch,
    stream: io.StringIO,
) -> io.StringIO:
    """把真实诊断 formatter 接到本用例的内存 sink。"""

    handler = logging_observability._FailOpenStreamHandler(stream)
    handler.setFormatter(JsonRedactingFormatter())
    monkeypatch.setattr(diagnostic_observability._LOGGER, "handlers", [handler])
    monkeypatch.setattr(diagnostic_observability._LOGGER, "propagate", False)
    return stream


def _diagnostic_rows(stream: io.StringIO) -> list[dict[str, Any]]:
    """读取真实 formatter 生成的 JSON 行，而非检查 logging 捕获的原始异常对象。"""

    return [json.loads(line) for line in stream.getvalue().splitlines()]


def _validated_runtime_rows(stream: io.StringIO) -> list[dict[str, Any]]:
    """先核完整 backend 原始日志，再逐行运行工作台使用的安全投影。"""

    retained_logs = stream.getvalue()
    inventory = validate_application_retained_logs_v1(
        service_code="backend",
        stdout=retained_logs,
        stderr="",
    )
    assert inventory.record_count == len(retained_logs.splitlines())
    return [project_runtime_log_message_v1(line) for line in retained_logs.splitlines()]


def _trusted_context() -> TrustedContext:
    """使用运行日志查询合同能关联的稳定 trace 引用。"""

    return build_test_trusted_context(scope_refs=("business.read",)).model_copy(
        update={"trace_id": _TRACE_ID}
    )


def _capture_emitter_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[BaseException, dict[str, Any]]]:
    """观察内部诊断投影并继续调用真实 emitter。"""

    captured: list[tuple[BaseException, dict[str, Any]]] = []
    original = emit_internal_failure

    def capture(
        exception: BaseException | None,
        *,
        trace_id: str,
        operation_id: str,
        context: Mapping[str, object] | None = None,
    ) -> ObservabilityEmitResult | None:
        """记录 helper 交给中央安全 emitter 的固定参数。"""

        if exception is not None:
            captured.append((exception, {
                "trace_id": trace_id,
                "operation_id": operation_id,
                "context": context,
            }))
        return original(exception, trace_id=trace_id, operation_id=operation_id, context=context)

    monkeypatch.setattr(authorization_diagnostics, "emit_internal_failure", capture)
    return captured


@pytest.mark.parametrize(
    ("method_name", "phase", "sink_failure"),
    (("authorize", "read_sources", False), ("authorize_execution", "execution_sources", False),
     ("history_bindings", "execution_sources", False), ("runtime_bindings", "execution_sources", False),
     ("runtime_bindings", "execution_sources", True)),
)
def test_authorization_boundaries_emit_safe_diagnostic_and_preserve_error_chain(
    method_name: str,
    phase: str,
    sink_failure: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """读端及执行端按原故障记录一次安全定位；元数据失败和 sink 故障均保持安全暂停。"""

    caplog.set_level(logging.INFO, logger=diagnostic_observability._LOGGER.name)

    async def scenario() -> None:
        stream = _install_diagnostic_sink(monkeypatch, io.StringIO())
        captured = _capture_emitter_arguments(monkeypatch)
        if sink_failure:
            def fail_write(_value: str) -> NoReturn:
                raise OSError("synthetic logger sink failure")

            monkeypatch.setattr(stream, "write", fail_write)
        metadata_failure = method_name.endswith("_bindings")
        if metadata_failure:
            model = ScriptModel()
            runner, store, _, _, run = await setup_run(model)
            run = run.model_copy(update={"metadata": {
                **run.metadata, "trace_id": _TRACE_ID,
                "history": [{"role": "assistant", "text": _PRIVATE_IDENTITY_ACCESS_BODY}],
            }})
            store.runs[run.task_ref] = run
            storage_error = StorageCommitOutcomeUnknown(_PRIVATE_IDENTITY_ACCESS_BODY)
            original_bindings, calls = store.bindings, 0

            async def read_bindings(owner: TaskOwner, task_ref: str) -> tuple[TaskSourceBinding, ...]:
                nonlocal calls
                calls += 1
                if method_name == "history_bindings" or calls > 1:
                    raise storage_error
                return await original_bindings(owner, task_ref)

            monkeypatch.setattr(store, "bindings", read_bindings)
            result = await runner.run(run)
            assert result.state is TaskState.WAITING_INPUT and result.reason == "reauthorization_unavailable"
            assert not model.requests and calls == (1 if method_name == "history_bindings" else 2)
            expected_error: BaseException = storage_error
        else:
            run = identity_run(Clock(), _trusted_context())
            authorization = TaskKnowledgeAuthorization(None)
            unavailable = TaskAuthorizationUnavailable("task_identity_unavailable")
            source_error = RuntimeError(_PRIVATE_IDENTITY_ACCESS_BODY)

            async def fail_authorization(
                _run: object,
                *,
                source_bindings: tuple[object, ...],
                execution: bool,
            ) -> None:
                """模拟源故障，保持实际 authorization wrapper 与日志边界。"""
                _ = source_bindings, execution
                try:
                    raise source_error
                except RuntimeError as caught_source:
                    raise unavailable from caught_source

            monkeypatch.setattr(authorization, "_authorize", fail_authorization)
            with pytest.raises(TaskAuthorizationUnavailable) as raised:
                await getattr(authorization, method_name)(run)
            assert raised.value is unavailable
            assert raised.value.__cause__ is source_error
            expected_error = unavailable

        assert len(captured) == 1
        recorded_error, event = captured[0]
        assert recorded_error is expected_error
        assert event["trace_id"] == run.metadata["trace_id"]
        assert event["operation_id"] == "task.authorization"
        context = event["context"]
        assert context == {
            "component": "task.authorization",
            "phase": phase,
            "failure_code": "task_authorization_unavailable",
            "object_ref": run.task_ref,
            "execution_ref": f"{run.task_ref}.round.{run.round.number}",
            "duration_ms": context["duration_ms"],
        }
        assert type(context["duration_ms"]) is int and context["duration_ms"] >= 0
        if sink_failure:
            assert stream.getvalue() == ""
            return

        rows = _diagnostic_rows(stream)
        assert len(rows) == (1 if metadata_failure else 2)
        row = rows[0]
        assert row["event_name"] == "internal.failure"
        assert row["trace_id"] == run.metadata["trace_id"]
        assert row["operation_id"] == "task.authorization"
        assert row["context"]["component"] == "task.authorization"
        assert row["context"]["phase"] == phase
        assert row["context"]["failure_code"] == "task_authorization_unavailable"
        assert row["context"]["object_ref"] == run.task_ref
        assert row["context"]["duration_ms"] == context["duration_ms"]
        assert row["exception"]["exception_type"] == (
            "app.application.storage_errors.StorageCommitOutcomeUnknown" if metadata_failure
            else "app.application.tasks.errors.TaskAuthorizationUnavailable")
        assert row["exception"]["message"] == "exception_details_withheld"
        assert row["exception"]["traceback"]
        assert _PRIVATE_IDENTITY_ACCESS_BODY not in stream.getvalue()

        runtime_rows = _validated_runtime_rows(stream)
        assert len(runtime_rows) == len(rows)
        projected = runtime_rows[0]
        assert projected["event"] == "internal.failure"
        assert projected["trace_id"] == run.metadata["trace_id"]
        assert projected["phase"] == phase
        assert projected["reason"] == "task_authorization_unavailable"
        assert projected["duration_ms"] == context["duration_ms"]
        assert projected["locations"]
        assert _PRIVATE_IDENTITY_ACCESS_BODY not in repr(projected)
        if not metadata_failure:
            measurement = runtime_rows[1]
            assert measurement["event"] == "task.authorization"
            assert measurement["phase"] == phase and measurement["state"] == "failed"
            assert measurement["authorization_metrics"]["full_guard_count"] == 0
            assert measurement["authorization_metrics"]["attempt_count"] == 0

    asyncio.run(scenario())


def test_retrieved_row_in_a_new_round_still_requires_the_original_access_revision() -> None:
    """同一原行重排后只使用当前引用，访问修订或知识版本改变不能沿用行级候选。"""
    from agent_contracts.knowledge.table_reading import parsed_table_row_reading_v1
    from agent_contracts.tasks.models import SourceCitation, TaskObservation
    from app.application.answers.table_evidence import read_rows

    query = _Query(change_before_write=False)
    group = _dependency_group(query)
    doc = group.targets[0].material_binding
    reading = parsed_table_row_reading_v1({
        "sheet": "发放", "row_start": 3, "row_end": 3, "headers": [],
        "cells": [["A3", "LA-51", None, "General", False, 1, 1]],
    })

    def lookup(value: KnowledgeDependencyGroupV1, ref: str) -> TaskObservation:
        row = SourceCitation(citation_id=ref, source_ref=doc.source_ref, source_version_ref=doc.source_version_ref,
            space_ref=group.space_ref, quote=reading.text, sheet="发放", row=3,
            locator=json.dumps(query.evidence[0].locator.to_object()), content_digest=query.evidence[0].content_digest)
        return TaskObservation(tool_ref="knowledge.search", status="success", text="已读", observation_ref=ref,
            source_refs=(doc.source_ref,), source_bindings=(EvidenceSourceBinding.from_group(value),), citations=(row,),
            data={"evidence_views": [{"citation_id": ref, "row_cells": [list(c) for c in reading.cell_text_ranges]}]})

    prior = lookup(group, "old")

    def match(current: KnowledgeDependencyGroupV1) -> list[str]:
        return [ref for ref, row in read_rows((prior, lookup(current, "now"))).items() if row]

    assert match(group) == ["now"]
    assert not match(replace(group, access_revision=group.access_revision + 1))
    assert not match(replace(group, knowledge_version_ref=_uuid(17)))


@pytest.mark.anyio
async def test_completed_answer_reads_covered_selection_when_directory_is_unavailable() -> None:
    """原证据可独立核权；选了其他未取证文件时仍需查目录。"""
    clock = Clock()
    clock.now = _NOW
    reader = CredentialReader(clock)
    query = _Query(change_before_write=False)
    group = _dependency_group(query)
    binding = EvidenceSourceBinding.from_group(group)
    source = group.targets[0].material_binding.source_ref
    run = identity_run(clock, reader.context)
    run = run.model_copy(update={"state": TaskState.COMPLETED, "source_scope": (source,),
        "metadata": {**run.metadata, "knowledge_scope": json.loads(group.knowledge_scope.canonical_bytes()),
                     "space_ref": group.space_ref}})
    runtime = KnowledgeConversationRuntime(query, reader, lambda: (clock(), 1_000_000_000),
        lambda: _uuid(91), lambda _: None, use_policy=GENERAL_KNOWLEDGE_POLICY_V1)
    authorization = TaskKnowledgeAuthorization(runtime)
    authorization.bind(reader.context)
    await authorization.authorize(run, source_bindings=(binding,))
    with pytest.raises(TaskAuthorizationUnavailable, match="task_selection_unavailable"):
        await authorization.authorize(run.model_copy(update={"source_scope": (source, _uuid(908))}),
                                      source_bindings=(binding,))


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["expired", "revised"])
async def test_task_cannot_deliver_sources_across_expiry_or_access_revision(
    change: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    clock.now = _NOW
    reader = CredentialReader(clock)
    snapshot = await reader.current_knowledge_access_snapshot(reader.context)
    query = _Query(change_before_write=False)
    original = query.reauthorize
    first = _dependency_group(query)
    second = replace(first, knowledge_version_ref=_uuid(7))
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=3), 4_000_000_000)

    async def read(request: HistoryReauthorizationRequestV1) -> KnowledgeReauthorizationResultV1:
        result = await original(request)
        if request.knowledge_version_ref == first.knowledge_version_ref:
            return replace(result, authorization_expiry=_NOW + timedelta(milliseconds=100)
                           if change == "expired" else deadline.expires_at)
        clock.now += timedelta(seconds=1)
        return replace(result, knowledge_version_ref=second.knowledge_version_ref, observed_at=clock(),
                       authorization_expiry=deadline.expires_at,
                       current_access_revision=2 if change == "revised" else 1)

    monkeypatch.setattr(query, "reauthorize", read)
    runtime = KnowledgeConversationRuntime(query, reader, lambda: (clock(), 1_000_000_000),
        lambda: _uuid(91), lambda _: None, use_policy=GENERAL_KNOWLEDGE_POLICY_V1)
    with pytest.raises(TaskAuthorizationUnavailable):
        await authorize_task_sources(runtime, snapshot, tuple(EvidenceSourceBinding.from_group(group)
                                     for group in (first, second)), deadline)
    checked_versions = []
    for request in query.checks:
        assert isinstance(request, HistoryReauthorizationRequestV1)
        checked_versions.append(request.knowledge_version_ref)
    assert checked_versions == [
        first.knowledge_version_ref, second.knowledge_version_ref,
    ]


@pytest.mark.parametrize(("status", "failure_reason", "reason", "retryable", "elapsed_seconds"), [
    (KnowledgeReauthorizationStatus.UNAVAILABLE, KnowledgeResultReason.RESOURCE_SATURATED,
     "knowledge_resource_saturated", True, 0),
    (KnowledgeReauthorizationStatus.UNAVAILABLE, KnowledgeResultReason.DEADLINE_EXHAUSTED,
     "knowledge_query_timeout", True, 0),
    (KnowledgeReauthorizationStatus.INTEGRITY_ERROR, None, "knowledge_integrity_failed", False, 3),
    (KnowledgeReauthorizationStatus.UNAVAILABLE, None, "reauthorization_unavailable", True, 0),
])
def test_reauthorization_reason_survives_authorization_and_safe_log_projection(
    status: KnowledgeReauthorizationStatus,
    failure_reason: KnowledgeResultReason | None,
    reason: str,
    retryable: bool,
    elapsed_seconds: int,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """真实来源重核保留已知失败类别；原始日志、计量和工作台安全投影采用相同原因。"""
    caplog.set_level(logging.INFO, logger=diagnostic_observability._LOGGER.name)

    async def scenario() -> None:
        stream = _install_diagnostic_sink(monkeypatch, io.StringIO())
        clock = Clock()
        clock.now = _NOW
        reader = CredentialReader(clock)
        context = reader.context.model_copy(update={"trace_id": _TRACE_ID})
        run = identity_run(clock, context).model_copy(update={"goal": _PRIVATE_IDENTITY_ACCESS_BODY})
        query = _Query(change_before_write=False)
        group = _dependency_group(query)

        async def unavailable(request: HistoryReauthorizationRequestV1) -> KnowledgeReauthorizationResultV1:
            """仅替换知识端的失败事实，原请求身份、期限、任务转换和日志边界保持实际实现。"""
            query.checks.append(request)
            result = KnowledgeReauthorizationResultV1(
                status, request.space_ref, request.knowledge_version_ref, None, clock(),
                None, (), (), (), None, failure_reason=failure_reason,
            )
            clock.now += timedelta(seconds=elapsed_seconds)
            return result

        monkeypatch.setattr(query, "reauthorize", unavailable)
        runtime = KnowledgeConversationRuntime(
            query, reader, lambda: (clock(), 1_000_000_000), lambda: _uuid(91), lambda _: None,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        authorization = TaskKnowledgeAuthorization(runtime)
        authorization.bind(context)
        with pytest.raises(TaskDependencyUnavailable) as raised:
            await authorization.authorize(run, source_bindings=(EvidenceSourceBinding.from_group(group),))
        assert raised.value.reason_code == reason and raised.value.retryable is retryable
        unknown = reason == "reauthorization_unavailable"
        assert isinstance(raised.value, TaskAuthorizationUnavailable) is unknown
        assert len(query.checks) == len(reader.frontend_calls) == 1

        rows = _diagnostic_rows(stream)
        assert [row["event_name"] for row in rows] == ["internal.failure", "task.authorization"]
        for row in rows:
            assert row["context"]["phase"] == "read_sources"
            assert row["context"]["object_ref"] == run.task_ref
            assert row["context"]["execution_ref"] == f"{run.task_ref}.round.{run.round.number}"
            if unknown:
                assert "reason_code" not in row["context"]
            else:
                assert row["context"]["reason_code"] == reason
        assert rows[1]["context"]["dependency_count"] == 1
        assert rows[0]["exception"]["message"] == "exception_details_withheld"

        projected = _validated_runtime_rows(stream)
        assert projected[0]["reason"] == ("task_authorization_unavailable" if unknown else reason)
        assert projected[1].get("reason") == (None if unknown else reason)
        assert projected[1]["authorization_metrics"]["dependency_count"] == 1
        assert projected[1]["authorization_metrics"]["attempt_count"] == 0
        assert _PRIVATE_IDENTITY_ACCESS_BODY not in stream.getvalue() + repr(projected)

    asyncio.run(scenario())


@pytest.mark.anyio
@pytest.mark.parametrize(("prior_status", "denied_status"), (
    (None, KnowledgeReauthorizationStatus.INTEGRITY_ERROR),
    (KnowledgeReauthorizationStatus.ALLOWED, KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE),
    (KnowledgeReauthorizationStatus.UNAVAILABLE, KnowledgeReauthorizationStatus.TEMPORARILY_DENIED),
))
async def test_dependency_denial_stops_reads_without_granting_partial_access(
    prior_status: KnowledgeReauthorizationStatus | None,
    denied_status: KnowledgeReauthorizationStatus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """确定拒绝保留真实前缀及原证明；未查来源不能借此形成完整许可。"""
    clock = Clock()
    clock.now = _NOW
    reader = CredentialReader(clock)
    snapshot = await reader.current_knowledge_access_snapshot(reader.context)
    query = _Query(change_before_write=False)
    original = query.reauthorize
    group = _dependency_group(query)
    groups = (group, replace(group, knowledge_version_ref=_uuid(7)), replace(group, knowledge_version_ref=_uuid(8)))
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=3), 4_000_000_000)
    requests: list[HistoryReauthorizationRequestV1] = []
    results: list[KnowledgeReauthorizationResultV1] = []

    async def reauthorize(request: HistoryReauthorizationRequestV1) -> KnowledgeReauthorizationResultV1:
        requests.append(request)
        if len(requests) == 1 and prior_status is not None:
            if prior_status is KnowledgeReauthorizationStatus.ALLOWED:
                result = replace(await original(request), authorization_expiry=deadline.expires_at)
            else:
                result = KnowledgeReauthorizationResultV1(
                    prior_status, request.space_ref, request.knowledge_version_ref, None, clock(),
                    None, (), (), (), None,
                )
        else:
            assert len(requests) == (1 if prior_status is None else 2)
            revocation = (KnowledgePermanentRevocationV1(
                "permanent_revocation", _uuid(801), _uuid(802), clock(), "material", query.materials[0].material_ref,
            ) if denied_status is KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE else None)
            result = KnowledgeReauthorizationResultV1(
                denied_status, request.space_ref, request.knowledge_version_ref, None, clock(),
                None, (), (), (), revocation,
            )
            clock.now += timedelta(seconds=3)
        results.append(result)
        return result

    monkeypatch.setattr(query, "reauthorize", reauthorize)
    runtime = KnowledgeConversationRuntime(
        query, reader, lambda: (clock(), 1_000_000_000 + int((clock() - _NOW).total_seconds() * 1_000_000_000)),
        lambda: _uuid(91), lambda _: None, use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    check = await runtime.authorize_dependencies(groups, snapshot, deadline)
    assert check.groups == groups and len(check.observations) == len(requests) < len(groups)
    assert requests == [item.request(snapshot, deadline) for item in groups[:len(requests)]]
    assert check.status is denied_status and check.observations[-1].result is results[-1]
    with pytest.raises(KnowledgeContractError, match="knowledge_dependency_not_allowed"):
        check.require_allowed(*runtime.clock())
    changed = replace(check.observations[-1], result=replace(results[-1], space_ref=_uuid(999)))
    with pytest.raises(KnowledgeContractError, match="knowledge_reauthorization_partition_mismatch"):
        replace(check, observations=(*check.observations[:-1], changed)).verify_at(*runtime.clock())
    if prior_status is not None:
        partial = replace(check, observations=check.observations[:1])
        with pytest.raises(KnowledgeContractError, match="knowledge_dependency_check_incomplete"):
            partial.verify_at(_NOW, 1_000_000_000)
    if prior_status is KnowledgeReauthorizationStatus.ALLOWED:
        allowed = KnowledgeDependencyCheckV1((group,), check.observations[:1])
        allowed.require_allowed(_NOW, 1_000_000_000)
        with pytest.raises(KnowledgeReadUnavailable):
            allowed.require_allowed(*runtime.clock())


@pytest.mark.parametrize("entry", ("execution_context", "knowledge_tool"))
def test_execution_context_direct_identity_failure_is_observed(
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    """无 grant 的执行上下文及知识工具身份回读记录一次 execution_identity，不伪造任务关联。"""

    async def scenario() -> None:
        stream = _install_diagnostic_sink(monkeypatch, io.StringIO())
        captured = _capture_emitter_arguments(monkeypatch)
        context = _trusted_context()
        run = identity_run(Clock(), context)
        with pytest.raises(TaskAuthorizationUnavailable, match="task_execution_identity_missing") as raised:
            if entry == "execution_context":
                authorization = TaskKnowledgeAuthorization(None)
                await authorization.execution_context(run.owner, run.metadata, None)
            else:
                world = _ReadingWorld(nodes=1)
                tool, tool_context, runtime = _setup(world)
                tool_context = replace(tool_context, origin=replace(tool_context.origin, trace_id=_TRACE_ID))
                tool.authorization = TaskKnowledgeAuthorization(runtime)
                await tool.execute({}, tool_context)

        assert raised.value.__cause__ is None
        if entry == "knowledge_tool":
            assert not world.calls and not raised.value.retryable
        assert len(captured) == 1
        recorded_error, event = captured[0]
        assert recorded_error is raised.value
        assert event["trace_id"] == run.metadata["trace_id"]
        assert event["operation_id"] == "task.authorization"
        assert event["context"]["component"] == "task.authorization"
        assert event["context"]["phase"] == "execution_identity"
        assert event["context"]["failure_code"] == "task_authorization_unavailable"
        assert "object_ref" not in event["context"]
        assert "execution_ref" not in event["context"]

        rows = _diagnostic_rows(stream)
        assert len(rows) == 1
        assert rows[0]["trace_id"] == run.metadata["trace_id"]
        assert rows[0]["context"]["phase"] == "execution_identity"
        assert rows[0]["exception"]["message"] == "exception_details_withheld"

        runtime_rows = _validated_runtime_rows(stream)
        assert len(runtime_rows) == 1
        projected = runtime_rows[0]
        assert projected["event"] == "internal.failure"
        assert projected["trace_id"] == run.metadata["trace_id"]
        assert projected["phase"] == "execution_identity"
        assert projected["reason"] == "task_authorization_unavailable"
        assert projected["duration_ms"] == rows[0]["context"]["duration_ms"]
        assert projected["locations"]
        assert "task_ref" not in projected
        assert _PRIVATE_IDENTITY_ACCESS_BODY not in repr(projected)

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ("emitter", "metadata", "duration", "logger"))
def test_diagnostic_failures_do_not_replace_original_authorization_error(
    fault: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """诊断构造、时间读取和 sink 故障均不替换正在传播的授权异常。"""

    class UnreadableMetadata(dict[str, JsonValue]):
        """模拟 trace 读取本身失败。"""

        @overload
        def get(self, key: str, default: None = None, /) -> JsonValue | None:
            ...

        @overload
        def get(self, key: str, default: JsonValue, /) -> JsonValue:
            ...

        @overload
        def get(self, key: str, default: _Default, /) -> JsonValue | _Default:
            ...

        def get(
            self, key: str, default: _Default | None = None, /
        ) -> JsonValue | _Default | None:
            """不泄露或格式化任何值，只注入元数据读取故障。"""

            _ = key, default
            raise RuntimeError("synthetic metadata read failure")

    if fault == "emitter":
        def fail_emitter(
            _exception: BaseException | None,
            *,
            trace_id: str,
            operation_id: str,
            context: Mapping[str, object] | None = None,
        ) -> NoReturn:
            """模拟 emitter 入口本身意外抛错。"""

            _ = trace_id, operation_id, context
            raise RuntimeError("synthetic emitter failure")

        monkeypatch.setattr(authorization_diagnostics, "emit_internal_failure", fail_emitter)
    elif fault == "duration":
        def fail_clock(_started_at_ns: int | None) -> int | None:
            """模拟单调时钟观察故障。"""

            raise RuntimeError("synthetic clock failure")

        monkeypatch.setattr(authorization_diagnostics, "try_monotonic_duration_ms", fail_clock)
    elif fault == "logger":
        class FailingStream(io.StringIO):
            """只让结构化诊断的最终 stdout sink 失败。"""

            def write(self, value: str) -> int:
                """模拟同步日志写入失败。"""

                _ = value
                raise OSError("synthetic logger sink failure")

        _install_diagnostic_sink(monkeypatch, FailingStream())

    metadata: dict[str, JsonValue] = (
        UnreadableMetadata(trace_id="trace_unit") if fault == "metadata" else {"trace_id": "trace_unit"}
    )
    unavailable = TaskAuthorizationUnavailable("task_identity_unavailable")
    source_error = RuntimeError(_PRIVATE_IDENTITY_ACCESS_BODY)
    with pytest.raises(TaskAuthorizationUnavailable) as raised:
        try:
            raise unavailable from source_error
        except TaskAuthorizationUnavailable as caught:
            authorization_diagnostics._record_authorization_unavailable(
                caught,
                metadata=metadata,
                task_ref="task_diagnostic",
                round_number=4,
                phase="execution_sources",
                started_at_ns=1,
            )
            raise

    assert raised.value is unavailable
    assert raised.value.__cause__ is source_error


def test_cancellation_is_not_recorded_as_authorization_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """取消保持取消语义，授权观察 wrapper 不生成普通失败诊断。"""

    caplog.set_level(logging.INFO, logger=diagnostic_observability._LOGGER.name)

    async def scenario() -> None:
        stream = _install_diagnostic_sink(monkeypatch, io.StringIO())
        run = identity_run(Clock(), _trusted_context())
        authorization = TaskKnowledgeAuthorization(None)

        async def cancel_authorization(
            _run: object,
            *,
            source_bindings: tuple[object, ...],
            execution: bool,
        ) -> None:
            """模拟任务授权调用收到 asyncio 取消。"""

            _ = source_bindings, execution
            raise asyncio.CancelledError

        monkeypatch.setattr(authorization, "_authorize", cancel_authorization)
        with pytest.raises(asyncio.CancelledError):
            await authorization.authorize_execution(run)
        assert stream.getvalue() == ""

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "mutation",
    (
        "extra_body_key",
        "unknown_phase",
        "wrong_failure_code",
        "orphan_object_ref",
        "orphan_execution_ref",
        "mismatched_task_round_ref",
        "boolean_duration",
        "missing_exception",
        "wrong_operation",
    ),
)
def test_retained_log_inventory_rejects_invalid_task_authorization_diagnostics(
    mutation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完整原始日志清单逐项拒绝正文键及不满足授权失败闭集的近似事件。"""

    stream = _install_diagnostic_sink(monkeypatch, io.StringIO())
    error = TaskAuthorizationUnavailable("task_identity_unavailable")
    try:
        raise error
    except TaskAuthorizationUnavailable as caught:
        authorization_diagnostics._record_authorization_unavailable(
            caught,
            metadata={"trace_id": _TRACE_ID},
            task_ref="task_inventory_probe",
            round_number=7,
            phase="execution_sources",
            started_at_ns=1,
        )

    rows = _diagnostic_rows(stream)
    assert len(rows) == 1
    candidate = json.loads(json.dumps(rows[0], ensure_ascii=False))
    assert validate_application_retained_logs_v1(
        service_code="backend",
        stdout=stream.getvalue(),
        stderr="",
    ).record_count == 1
    context = candidate["context"]

    if mutation == "extra_body_key":
        context["body"] = _PRIVATE_IDENTITY_ACCESS_BODY
    elif mutation == "unknown_phase":
        context["phase"] = "unregistered_authorization_phase"
    elif mutation == "wrong_failure_code":
        context["failure_code"] = "task_authorization_denied"
    elif mutation == "orphan_object_ref":
        context.pop("execution_ref")
    elif mutation == "orphan_execution_ref":
        context.pop("object_ref")
    elif mutation == "mismatched_task_round_ref":
        context["execution_ref"] = "task_other.round.7"
    elif mutation == "boolean_duration":
        context["duration_ms"] = True
    elif mutation == "missing_exception":
        candidate.pop("exception")
    else:
        candidate["operation_id"] = "knowledge_message_execution"

    serialized = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
    if mutation == "extra_body_key":
        projected = project_runtime_log_message_v1(serialized)
        assert _PRIVATE_IDENTITY_ACCESS_BODY not in repr(projected)
        assert projected.get("parse_status") == "registered"

    with pytest.raises(ValueError, match="application_log_context_unregistered"):
        validate_application_retained_logs_v1(
            service_code="backend",
            stdout=serialized + "\n",
            stderr="",
        )


@pytest.mark.anyio
async def test_catalog_source_authorization_rechecks_snapshot_after_read_scope() -> None:
    """目录读取跨越身份快照有效期时，不得把过期授权用于结果交付。"""
    current = [_NOW]
    snapshot = CurrentUserAccessSnapshotV1(
        user_account_ref=_uuid(501),
        organization_context_ref=_uuid(502),
        department_refs=(),
        position_refs=(),
        effective_scope_refs=(),
        auth_session_ref=_uuid(503),
        created_at=_NOW,
        expires_at=_NOW + timedelta(seconds=1),
        identity_source="workbench",
    )
    scope = KnowledgeScopeV1(
        KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance",
    )
    space_ref, source_ref, version_ref, material_ref, knowledge_version_ref = (
        _uuid(number) for number in (504, 505, 506, 507, 508)
    )

    async def describe_documents(**_kwargs: object) -> tuple[SimpleNamespace, ...]:
        current[0] = snapshot.expires_at + timedelta(milliseconds=1)
        return (SimpleNamespace(
            source_ref=source_ref,
            source_version_ref=version_ref,
            material_refs=(material_ref,),
            access_revision=1,
            knowledge_version_ref=knowledge_version_ref,
            canonical_document_refs=(),
        ),)

    runtime = KnowledgeConversationRuntime(
        query=_Query(change_before_write=False),
        authenticator=None,
        clock=lambda: (current[0], 1_000_000_000),
        new_uuidv7=lambda: _uuid(509),
        as_of_label=lambda _material: None,
        analysis=SimpleNamespace(describe_documents=describe_documents),
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    binding = CatalogSourceBinding(
        scope_json=scope.canonical_bytes().decode("utf-8"),
        space_ref=space_ref,
        source_versions=((source_ref, version_ref),),
        material_refs=(material_ref,),
        access_revision=1,
        knowledge_version_ref=knowledge_version_ref,
    )
    deadline = KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=10), 10_000_000_000)

    with pytest.raises(TaskAuthorizationUnavailable, match="task_source_check_invalid"):
        await authorize_task_sources(runtime, snapshot, (binding,), deadline)
