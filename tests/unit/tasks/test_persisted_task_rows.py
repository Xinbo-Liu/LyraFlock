"""任务、执行轮、步骤及回执的持久形状和元数据投影。"""

import asyncio
import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta, timezone
from unittest.mock import AsyncMock, create_autospec

import pytest
from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind
from agent_contracts.tasks.models import (
    ReadingCoverage,
    SourceCitation,
    TaskAnswer,
    TaskObservation,
)
from agent_contracts.tasks.outputs import markdown_output
from agent_runtime.state import RuntimeLimits
from app.application.tasks.errors import TaskConflict
from app.application.tasks.history_views import TaskHistoryEvent
from app.application.tasks.models import (
    ExecutionRound,
    TaskInputReceipt,
    TaskRoundSnapshot,
    TaskRun,
    TaskState,
    TaskStep,
)
from app.application.tasks.observation_references import read_task_observation
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction, utc_microseconds
from app.infrastructure.task_store.history_reads import read_event_history, read_round_history
from app.infrastructure.task_store.rows import (
    ROUND_SNAPSHOT_BODY_FIELDS,
    outcome_from_json,
    outcome_payload,
    round_payload,
    step_from_row,
    step_payload,
    task_from_row,
    task_payload,
)
from app.infrastructure.task_store.store import (
    PostgresTaskStore,
    _read_round_snapshot,
    _save_step,
    redact_round_outcomes,
)
from app.schemas.time_calibration import TimeCalibrationConfiguration, TimeCalibrationSnapshot
from tests.unit.tasks.support import (
    CITATION,
    OWNER,
    Clock,
)


def _frozen_policy_run() -> TaskRun:
    """无原生运行快照的任务仍须保留原轮预算和停用的时间策略。"""
    now = Clock()()
    return TaskRun(task_ref="task_frozen", owner=OWNER, request_key="key", input_digest="digest", goal="核对原轮",
        created_at=now, updated_at=now, round=ExecutionRound(
            number=1, started_at=now, deadline_at=now + timedelta(seconds=30), model_calls=1,
            limits=RuntimeLimits(model_calls=2, tool_calls=1, delegations=0),
            time_calibration=TimeCalibrationSnapshot(revision=7, configuration=TimeCalibrationConfiguration(
                enabled=False, timezone="UTC", template="原轮时间：{timestamp}",
            )),
        ))


def _task_row(run: TaskRun, payload: str) -> dict[str, object]:
    """从同一任务构造查询使用的索引列、独立轮次与待核对载荷。"""
    return {
        "task_ref": run.task_ref, "owner_source": run.owner.source, "owner_namespace": run.owner.namespace,
        "principal_id": run.owner.principal_id, "request_key": run.request_key, "input_digest": run.input_digest,
        "state": run.state.value, "revision": run.revision, "current_round": run.round.number,
        "claim_ref": run.claim_ref,
        "lease_expires_at": None if run.lease_expires_at is None else utc_microseconds(run.lease_expires_at),
        "payload_json": payload, "round_json": round_payload(run.round),
    }


@pytest.mark.parametrize("missing", [
    ("limits",), ("limits", "model_calls"), ("model_calls",),
    ("time_calibration", "revision"), ("time_calibration", "configuration"),
    ("time_calibration", "configuration", "enabled"),
])
def test_persisted_round_rejects_missing_frozen_values(missing: tuple[str, ...]) -> None:
    """完整轮可往返；缺失原预算、预约消耗或时间策略时，不能补默认值后执行。"""
    run = _frozen_policy_run()
    assert run.state is TaskState.QUEUED and run.runtime_state is None
    row = _task_row(run, task_payload(run))
    assert task_from_row(row) == run
    document = run.round.model_dump(mode="json")
    target = document
    for field in missing[:-1]:
        target = target[field]
    target.pop(missing[-1])
    row["round_json"] = dumps_canonical_json(document)
    with pytest.raises(RuntimeError, match="task_round_snapshot_incomplete"):
        task_from_row(row)


def test_round_history_keeps_identity_projection_without_refilling_budget() -> None:
    """历史目录允许省略私有执行身份，其余持久预算仍须完整。"""
    run = _frozen_policy_run()
    budget = run.round.model_dump(mode="json", exclude={"execution_identity"})
    outcome = TaskRoundSnapshot.from_run(run).model_dump(mode="json", exclude=set(ROUND_SNAPSHOT_BODY_FIELDS))
    current = run.model_copy(update={"round": run.round.model_copy(update={"number": 2})})
    row = {"round_number": 1, "budget": dumps_canonical_json(budget), "outcome": dumps_canonical_json(outcome),
           "reason": None}
    connection = AsyncMock(spec=PostgresTransaction)
    connection.fetch_all.return_value = [row]
    item = asyncio.run(read_round_history(connection, current, None)).items[0]
    assert item.round_number == 1 and item.limits == run.round.limits and item.usage.model_calls == 1
    for changed in (
        {"budget": dumps_canonical_json({**budget, "number": 2})},
        {"outcome": dumps_canonical_json({**outcome, "task_ref": "task_unrelated"})},
        {"outcome": dumps_canonical_json({**outcome, "round_number": 2})},
        {"outcome": dumps_canonical_json({k: v for k, v in outcome.items() if k != "revision"})},
        {"outcome": dumps_canonical_json(outcome).replace('"state":"queued"', '"state":"completed","state":"queued"')},
    ):
        connection.fetch_all.return_value = [{**row, **changed}]
        with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
            asyncio.run(read_round_history(connection, current, None))
    budget.pop("limits")
    connection.fetch_all.return_value = [{**row, "budget": dumps_canonical_json(budget)}]
    with pytest.raises(RuntimeError, match="task_round_snapshot_incomplete"):
        asyncio.run(read_round_history(connection, current, None))


@pytest.mark.parametrize("case", ["complete", "null_message", "duplicate", "missing_message", "identity", "round"])
def test_persisted_receipt_keeps_original_acceptance(case: str) -> None:
    """重放保留原轮、请求和显式空消息身份；坏记录不成为新受理或请求字段错误。"""
    receipt = TaskInputReceipt(task_ref="task_receipt", request_key="request_receipt", input_digest="digest",
        question_step_ref="question_receipt", answered_round_number=1, accepted_round_number=2,
        accepted_revision=7, user_message_id=None if case == "null_message" else "message_receipt")
    document = receipt.model_dump(mode="json")
    if case == "missing_message":
        document.pop("user_message_id")
    elif case == "identity":
        document["task_ref"], document["request_key"] = "other_task", "other_request"
    elif case == "round":
        document["accepted_round_number"] = 3
    raw = dumps_canonical_json(document)
    if case == "duplicate":
        raw = raw.replace('"accepted_round_number":2', '"accepted_round_number":2,"accepted_round_number":3')
    connection = AsyncMock(spec=PostgresTransaction)
    connection.fetch_one.return_value = {"receipt_json": raw}
    if case in {"complete", "null_message"}:
        loaded = asyncio.run(PostgresTaskStore._input_receipt(connection, receipt.task_ref, receipt.request_key))
        assert loaded == receipt
    else:
        with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
            asyncio.run(PostgresTaskStore._input_receipt(
                connection, receipt.task_ref, receipt.request_key))
    if case in {"null_message", "missing_message"}:
        return
    database = create_autospec(PostgresDatabase, instance=True)
    database.transaction.return_value.__aenter__.return_value = connection
    connection.fetch_all.side_effect = [[], [{"task_ref": receipt.task_ref, "receipt_json": raw}]]
    backend = PostgresTaskStore(database)
    work = backend.message_binding(OWNER, "conversation_receipt", "message_receipt",
                                   "outer_digest", receipt.request_key)
    if case == "complete":
        assert asyncio.run(work) == (receipt.task_ref, 2)
    else:
        with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
            asyncio.run(work)
    connection.execute.assert_not_awaited()


@pytest.mark.parametrize("case", ["complete", "metadata", "duplicate", "missing_question", "identity"])
def test_persisted_outcome_keeps_original_body_and_metadata_projection(case: str) -> None:
    """原轮结果保持非 UTC 时间及正文；核权投影只读取安全元数据。"""
    now = Clock()().astimezone(timezone(timedelta(hours=5, minutes=45))).replace(microsecond=123456)
    snapshot = TaskRoundSnapshot(task_ref="task_outcome", round_number=1, revision=7,
        state=TaskState.WAITING_INPUT, updated_at=now, question="原问题", question_step_ref="question_outcome")
    document = snapshot.model_dump(mode="json")
    if case == "metadata":
        document = {key: document[key] for key in ("task_ref", "round_number", "revision", "state", "updated_at")}
    elif case == "missing_question":
        document.pop("question")
    elif case == "identity":
        document["round_number"] = 2
    raw = dumps_canonical_json(document)
    if case == "duplicate":
        raw = raw.replace('"question":"原问题"', '"question":"原问题","question":"另一问题"')
    connection = AsyncMock(spec=PostgresTransaction)
    connection.fetch_one.return_value = {"outcome_json": raw}
    work = _read_round_snapshot(connection, snapshot.task_ref, snapshot.round_number, metadata_only=case == "metadata")
    if case in {"complete", "metadata"}:
        loaded = asyncio.run(work)
        assert loaded.updated_at.isoformat() == now.isoformat()
        assert loaded.question == (None if case == "metadata" else snapshot.question)
        assert loaded.task_ref == snapshot.task_ref and loaded.revision == 7
    else:
        with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
            asyncio.run(work)
        if case == "duplicate":
            connection.fetch_all.return_value = [{"round_number": 1, "outcome_json": raw}]
            with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
                asyncio.run(redact_round_outcomes(connection, snapshot.task_ref, now=now))


@pytest.mark.parametrize("case", [
    "complete", "missing_dispatches", "duplicate", "identity", "input", "result", "escaped_surrogate",
    "completed_without_result",
])
def test_persisted_step_keeps_dispatches_and_rejects_ambiguous_inner_json(case: str) -> None:
    """原外呼登记决定中断终态，内层输入和结果也不能丢失重复键事实。"""
    now = Clock()()
    step = TaskStep(task_ref="task_step", round_number=1, sequence=1, step_ref="step_original",
        kind="model", state="dispatched", created_at=now, updated_at=now, input_json='{"value":"original"}',
        dispatches=(ExternalCallDispatch(ExternalCallKind.MODEL, "call_original", "a" * 64),))
    document = step.model_dump(mode="json")
    if case == "missing_dispatches":
        document.pop("dispatches")
    elif case == "identity":
        document["sequence"] = 2
    elif case == "input":
        document["input_json"] = '{"value":"original","value":"changed"}'
    elif case == "escaped_surrogate":
        document["input_json"] = r'{"value":"\ud800"}'
    elif case == "result":
        document.update(kind="validation", state="completed", result_json='{"value":"original","value":"changed"}')
    elif case == "completed_without_result":
        document["state"] = "completed"
    raw = dumps_canonical_json(document)
    if case == "duplicate":
        raw = raw.replace('"sequence":1', '"sequence":1,"sequence":1')
    row = {"task_ref": step.task_ref, "round_number": 1, "sequence": 1, "step_ref": step.step_ref, "step_json": raw}

    async def read() -> TaskStep:
        return step_from_row(row)

    if case == "complete":
        loaded = asyncio.run(read())
        assert step_payload(loaded) == raw and loaded == step
        assert loaded.interrupted(now).state == "unknown"
    else:
        with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
            asyncio.run(read())


@pytest.mark.parametrize("terminal", ["completed", "unknown"])
def test_validation_store_records_start_and_preserves_terminal_identity(terminal: str) -> None:
    """执行正式步骤转换；SQL 端口仅返回原行，事务提交与恢复由集成用例验证。"""
    run = _frozen_policy_run()
    started = TaskStep(task_ref=run.task_ref, round_number=run.round.number, sequence=1,
        step_ref="step_validation", kind="validation", state="dispatched", created_at=run.updated_at,
        updated_at=run.updated_at, input_json="{}")
    finished = (started.model_copy(update={"state": "completed", "result_json": '{"answer":"已核验"}'})
                if terminal == "completed" else started.interrupted(run.updated_at))
    row = {"task_ref": run.task_ref, "round_number": run.round.number, "sequence": 1,
           "step_ref": started.step_ref, "step_json": step_payload(started)}

    async def scenario() -> None:
        connection = create_autospec(PostgresTransaction, instance=True, spec_set=True)
        connection.fetch_one.side_effect = [None, {"last": 0}]
        await _save_step(connection, run, started)
        inserted = connection.execute.call_args.args[1][-1]
        assert step_from_row({**row, "step_json": inserted}) == started
        connection.fetch_one.side_effect = None
        connection.fetch_one.return_value = row
        await _save_step(connection, run, finished)
        updated = connection.execute.call_args.args[1][0]
        assert step_from_row({**row, "step_json": updated}) == finished
        connection.fetch_one.return_value = {**row, "step_json": updated}
        with pytest.raises(TaskConflict, match="task_step_result_immutable"):
            await _save_step(connection, run, finished.model_copy(update={
                "state": "completed", "result_json": '{"answer":"替换结果"}'}))
        assert connection.execute.await_count == 2
        if terminal == "completed":
            # 澄清等没有开始阶段的控制结果仍可首次直接保存完成事实。
            connection.fetch_one.side_effect = [None, {"last": 1}]
            direct = finished.model_copy(update={"sequence": 2, "step_ref": "step_control"})
            await _save_step(connection, run, direct)
            assert connection.execute.await_count == 3

    asyncio.run(scenario())


def test_task_payload_keeps_source_scope_and_permits_private_metadata_projection() -> None:
    """任务载荷保留来源范围，执行轮只来自独立记录；元数据投影可省去私有字段。"""
    run = _frozen_policy_run().model_copy(update={"source_scope": ("source_original",)})
    raw = task_payload(run)
    row = _task_row(run, raw)
    assert task_from_row(row) == run
    payload = json.loads(raw)
    payload.pop("source_scope")
    with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
        task_from_row({**row, "payload_json": dumps_canonical_json(payload)})
    payload = json.loads(raw)
    for field in ("result", "question", "question_options", "user_inputs", "runtime_state"):
        payload.pop(field)
    projected = task_from_row({**row, "payload_json": dumps_canonical_json(payload)}, metadata_only=True)
    assert projected.source_scope == run.source_scope and projected.round == run.round
    for metadata_only, fields in ((False, json.loads(raw)), (True, payload)):
        fields["round"] = {"number": 17}
        with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
            task_from_row({**row, "payload_json": dumps_canonical_json(fields)}, metadata_only=metadata_only)


@pytest.mark.parametrize("surface", ("observation", "task", "round"))
def test_persisted_citation_fields_are_complete(surface: str) -> None:
    """完整引用可读，缺失解读或摘录字段、非规范外层均按损坏快照拒绝。"""
    citations = (CITATION, replace(CITATION, citation_id="visual", quote=None, interpretation="蓝色柱体较高。"))
    observation = TaskObservation(tool_ref="attachment.read", status="success", text="已读取", citations=citations)
    run = _frozen_policy_run().model_copy(update={
        "state": TaskState.COMPLETED,
        "result": TaskAnswer(outputs=(markdown_output("已保存的结论。"),), citations=citations),
    })
    raw = (TypeAdapter(TaskObservation).dump_json(observation).decode() if surface == "observation"
           else task_payload(run) if surface == "task" else outcome_payload(run))
    document = json.loads(raw)
    stored_citations = document["citations"] if surface == "observation" else document["result"]["citations"]

    def decode(value: str) -> tuple[SourceCitation, ...]:
        if surface == "observation":
            return read_task_observation(value).citations
        if surface == "round":
            result = outcome_from_json(value, task_ref=run.task_ref, round_number=run.round.number).result
        else:
            result = task_from_row(_task_row(run, value)).result
        assert result is not None
        return result.citations

    assert decode(dumps_canonical_json(document)) == citations
    if surface != "observation":
        with pytest.raises(RuntimeError):
            decode(json.dumps(document, ensure_ascii=False))
    interpretation = stored_citations[0].pop("interpretation")
    with pytest.raises(RuntimeError):
        decode(dumps_canonical_json(document))
    stored_citations[0]["interpretation"] = interpretation
    stored_citations[0].pop("quote")
    with pytest.raises(RuntimeError):
        decode(dumps_canonical_json(document))


@pytest.fixture
def history_event() -> Iterator[Callable[..., TaskHistoryEvent]]:
    """复用一份步骤元数据行，在读取历史事件时替换指定字段。"""
    run = _frozen_policy_run()
    connection = AsyncMock(spec=PostgresTransaction)
    row = {"sequence": 1, "parent_sequence": None, "round_number": 1, "kind": "tool", "state": "completed",
           "created_at": run.created_at.isoformat(), "updated_at": run.updated_at.isoformat(),
           "error_code": None, "model_usage": "{}", "model_calls": 0, "tool_ref": "knowledge.read",
           "result_status": "success", "reading_coverage": None, "rejection": None,
           "attachment_number": None, "attachment_filename": None, "result_type": "string", "error_type": "null",
           "step_valid": True, "result_valid": True}

    def project(**fields: object) -> TaskHistoryEvent:
        connection.fetch_all.side_effect = [[{**row, **fields}], []]
        return asyncio.run(read_event_history(connection, run, 1, None)).items[0]

    yield project
    connection.execute.assert_not_awaited()


def test_history_event_preserves_model_usage(history_event: Callable[..., TaskHistoryEvent]) -> None:
    """模型计量保留已报告的输入数与未报告的输出数，每份计量都须完整。"""
    model = {"kind": "model", "tool_ref": None, "result_status": None, "model_calls": 1}
    report = {"input_tokens": 1, "output_tokens": None}
    event = history_event(**model, model_usage=dumps_canonical_json({"call": report}))
    assert event.token_usage.input_tokens == event.token_usage.input_reported_calls == 1
    assert event.token_usage.output_reported_calls == 0 and event.rejection_category is None
    for raw in (None, '{"call":{"input_tokens":1,"input_tokens":99,"output_tokens":null}}',
                dumps_canonical_json({"call": {**report, "extra": 0}}),
                '{"call":{"input_tokens":1}}', '{"call":{"output_tokens":null}}'):
        with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
            history_event(**model, model_usage=raw)


def test_history_event_preserves_rejection_receipt(history_event: Callable[..., TaskHistoryEvent]) -> None:
    """拒绝事件保留登记的诊断和正整数次数。"""
    validation = {"kind": "validation", "tool_ref": None, "result_status": "rejected"}
    details = {"category": "completion_protocol", "issues": []}
    receipt = {**details, "consecutive_count": 3}
    event = history_event(**validation, rejection=dumps_canonical_json(receipt))
    assert event.rejection_category == "completion_protocol" and event.rejection_count == 3
    assert event.token_usage.input_reported_calls == event.token_usage.output_reported_calls == 0
    for invalid in (details, {**receipt, "consecutive_count": 0}, {**receipt, "consecutive_count": True},
                    {**receipt, "consecutive_count": "3"}, {**receipt, "issues": [None]}):
        with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
            history_event(**validation, rejection=dumps_canonical_json(invalid))
    duplicate = dumps_canonical_json(receipt).replace('"category":', '"category":"changed","category":')
    with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
        history_event(**validation, rejection=duplicate)


def test_history_event_preserves_reading_coverage(history_event: Callable[..., TaskHistoryEvent]) -> None:
    """阅读位置、不可读单元及是否到末尾取自完整观察。"""
    coverage = ReadingCoverage(reading_ref="reading_original", total_units=2, start_unit=0, start_character=0,
                              end_unit=1, end_character=0, read_characters=1, unreadable_units=(1,), reached_end=False)
    record = TypeAdapter(ReadingCoverage).dump_python(coverage, mode="json")
    raw = dumps_canonical_json([record])
    event = history_event(reading_coverage=raw)
    assert event.reading_coverage == (coverage,) and event.rejection_count is None
    for missing in ("unreadable_units", "reached_end"):
        with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
            history_event(reading_coverage=dumps_canonical_json([{k: v for k, v in record.items() if k != missing}]))
    for invalid in ("", raw.replace('"read_characters":1', '"read_characters":1,"read_characters":9')):
        with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
            history_event(reading_coverage=invalid)
    with pytest.raises(RuntimeError, match="task_snapshot_invalid"):
        history_event(result_type=None, result_valid=None)
