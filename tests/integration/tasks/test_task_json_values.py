"""原生模型轮次及任务元数据在真实 PostgreSQL 中保真，非法 JSON 不能推进事务。"""

import json
import math
from datetime import timedelta

import pytest
from pydantic import TypeAdapter

from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelTurn, ToolCall, read_json_object
from agent_runtime.state import CallRecord, RuntimeJob, RuntimeSnapshot
from app.application.tasks.models import ExecutionRound, TaskRun, TaskStep
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.unit.tasks.support import OWNER, Clock

pytestmark = pytest.mark.anyio
_TURN = TypeAdapter(ModelTurn)
_SNAPSHOT = TypeAdapter(RuntimeSnapshot)


def _task(clock: Clock) -> TaskRun:
    """冻结同一归属、原截止和初始额度，只有测试明确指定的通用 JSON 字段参与数值验证。"""
    return TaskRun(
        task_ref="task_json",
        owner=OWNER,
        request_key="json_key",
        input_digest="json_digest",
        goal="核对工具参数",
        created_at=clock(),
        updated_at=clock(),
        round=ExecutionRound(
            time_calibration=TimeCalibrationSnapshot(),
            number=1, started_at=clock(), deadline_at=clock() + timedelta(seconds=600)),
    )


async def test_native_turn_and_metadata_roundtrip_preserves_numeric_types_and_values(factory: PostgresDatabase) -> None:
    """完整助手轮次、待执行调用及元数据的 float 在产品库重开后保持原类型、值和负零。"""
    clock = Clock()
    store = PostgresTaskStore(factory, clock=clock)
    original = _task(clock).model_copy(update={"metadata": {"ratio": 0.0, "weight": 1.25, "nested": {"offset": -0.0}}})
    run = await store.admit(original)
    run = await store.claim(
        OWNER,
        run.task_ref,
        expected_revision=run.revision,
        claim_ref="claim_float",
        now=clock(),
        lease_expires_at=clock() + timedelta(seconds=45),
    )
    arguments = {"ratio": 0.0, "weight": 1.25, "offset": -0.0}
    call = ToolCall(
        call_ref="call_float", tool_ref="knowledge.search", arguments_json=json.dumps(arguments, allow_nan=False)
    )
    turn = ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)))
    intent = TaskStep(
        task_ref=run.task_ref,
        round_number=1,
        sequence=1,
        step_ref="step_float",
        kind="model",
        state="dispatched",
        created_at=clock(),
        updated_at=clock(),
        input_json='{"context_digest":"float_case"}',
    )
    run = await store.save(
        run.model_copy(update={"round": run.round.model_copy(update={"model_calls": 1})}),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
        step=intent,
    )
    completed = intent.model_copy(update={"state": "completed", "result_json": _TURN.dump_json(turn).decode()})
    snapshot = RuntimeSnapshot(
        root_ref=run.task_ref,
        deadline_unix=run.round.deadline_at.timestamp(),
        limits=run.round.limits,
        model_calls=1,
        jobs=(
            RuntimeJob(
                job_ref=run.task_ref,
                goal=run.goal,
                messages=(ModelMessage(role=MessageRole.USER, content_text=run.goal), turn.message),
                calls=(CallRecord(call=call),),
                initial_message_count=1,
            ),
        ),
    )
    saved = await store.save(
        run.model_copy(update={"runtime_state": _SNAPSHOT.dump_json(snapshot).decode()}),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
        step=completed,
    )
    await factory.aclose()
    await factory.astart()
    restored_store = PostgresTaskStore(factory, clock=clock)
    restored = await restored_store.get(OWNER, run.task_ref)
    assert restored == saved and restored.metadata == original.metadata
    restored_snapshot = _SNAPSHOT.validate_json(restored.runtime_state or "{}", strict=True)
    assert restored_snapshot == snapshot
    restored_call = restored_snapshot.job(restored.task_ref).calls[0]
    assert restored_call.state == "pending" and restored_call.result is None
    restored_arguments = read_json_object(restored_call.call.arguments_json)
    assert restored_arguments == arguments
    for field in ("ratio", "weight", "offset"):
        value, expected = (restored_arguments[field], arguments[field])
        assert type(value) is float and type(expected) is float
        assert value.hex() == expected.hex()
    offset = restored.metadata["nested"]
    assert isinstance(offset, dict)
    offset_value = offset["offset"]
    assert type(offset_value) is float and math.copysign(1.0, offset_value) == -1.0
    assert type(restored.metadata["ratio"]) is float and type(restored.metadata["weight"]) is float
    assert await restored_store.steps(OWNER, run.task_ref) == (completed,)
    assert _TURN.validate_json(completed.result_json or "{}", strict=True) == turn


async def test_task_invalid_json_value_rejects_without_replacing_it_or_advancing_transaction(
    factory: PostgresDatabase,
) -> None:
    """禁止 Pydantic JSON 输出把 NaN/Infinity 转成 null、把非法 Unicode 转成替代字后继续采用。"""
    clock = Clock()
    values = (float("nan"), float("inf"), float("-inf"), "\ud800")
    store = PostgresTaskStore(factory, clock=clock)
    run = await store.admit(_task(clock))
    run = await store.claim(
        OWNER,
        run.task_ref,
        expected_revision=run.revision,
        claim_ref="claim_invalid",
        now=clock(),
        lease_expires_at=clock() + timedelta(seconds=45),
    )
    for value in values:
        with pytest.raises(ValueError):
            await store.save(
                run.model_copy(update={"metadata": {"value": value}}),
                expected_revision=run.revision,
                claim_ref=run.claim_ref,
            )
        assert await store.get(OWNER, run.task_ref) == run
        assert await store.steps(OWNER, run.task_ref) == ()
    intent = TaskStep(
        task_ref=run.task_ref,
        round_number=1,
        sequence=1,
        step_ref="step_invalid",
        kind="model",
        state="dispatched",
        created_at=clock(),
        updated_at=clock(),
        input_json="{}",
    )
    run = await store.save(
        run.model_copy(update={"round": run.round.model_copy(update={"model_calls": 1})}),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
        step=intent,
    )
    for value in values:
        call = {
            "call_ref": "call_invalid", "tool_ref": "knowledge.search", "arguments_json": json.dumps({"value": value}),
        }
        with pytest.raises(ValueError):
            ToolCall(**call)
        raw_turn = json.dumps({"message": {"role": "assistant", "tool_calls": [call]}})
        with pytest.raises(ValueError):
            await store.save(
                run, expected_revision=run.revision, claim_ref=run.claim_ref,
                step=intent.model_copy(update={"state": "completed", "result_json": raw_turn}),
            )
        assert await store.get(OWNER, run.task_ref) == run
        assert await store.steps(OWNER, run.task_ref) == (intent,)
    async with factory.transaction(read_only=True) as connection:
        await validate_task_records(connection)
