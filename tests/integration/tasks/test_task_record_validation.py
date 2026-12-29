"""从受理到撤权复核任务、执行轮和步骤，核对损坏原因以及复核后的原始记录。"""

import json
from datetime import timedelta

import pytest

from agent_contracts.foundation.strict_json import dumps_canonical_json
from app.application.tasks.models import ExecutionRound
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.rows import task_payload
from app.infrastructure.task_store.validation import validate_task_records
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.integration.tasks.support import _NOW, _OWNER, _claim, _dispatch, _finish_step, _run, _store

pytestmark = pytest.mark.anyio


async def test_durable_validation_rejects_corrupted_task_facts_without_repair(factory: PostgresDatabase) -> None:
    """每次只改变一个持久事实，用 PostgreSQL 保存点恢复同一任务的有效记录。"""
    store = _store(factory)
    snapshot_sql = (
        "SELECT (SELECT jsonb_agg(t ORDER BY task_ref) FROM agent_tasks t) AS tasks,"
        "(SELECT jsonb_agg(r ORDER BY task_ref,round_number) FROM agent_task_rounds r) AS rounds,"
        "(SELECT jsonb_agg(s ORDER BY task_ref,sequence) FROM agent_task_steps s) AS steps"
    )

    async def rejects(sql: str, reason: str, params: tuple[object, ...] = (),
                      error: type[Exception] = ValueError) -> None:
        """事务允许写入，验证器拒绝后仍须保留所见的任务、预算与步骤原值。"""
        async with factory.transaction() as connection:
            await connection.execute("SAVEPOINT original_record")
            assert await connection.execute(sql, params) == 1
            before = await connection.fetch_one(snapshot_sql)
            assert before is not None and before["tasks"]
            with pytest.raises(error, match=reason):
                await validate_task_records(connection)
            assert await connection.fetch_one(snapshot_sql) == before, reason
            await connection.execute("ROLLBACK TO SAVEPOINT original_record")

    queued = await store.admit(_run())
    damaged = queued.model_copy(update={"metadata": {"inherited_bindings": ["invalid_binding"]}})
    await rejects("UPDATE agent_tasks SET payload_json=%s", "task_source_bindings_invalid",
                  (task_payload(damaged),), RuntimeError)

    current, step = await _dispatch(store, await _claim(store))
    current, _ = await _finish_step(store, current, step)
    async with factory.transaction(read_only=True) as connection:
        await validate_task_records(connection)
    await rejects("UPDATE agent_tasks SET principal_id='wrong_owner'", "task_snapshot_invalid", error=RuntimeError)
    await rejects("UPDATE agent_tasks SET current_round=2", "任务缺少其当前执行轮")
    change_step = "UPDATE agent_task_steps SET step_json=patch_json_fields(step_json,ARRAY[%s],ARRAY[%s]::text[])"
    await rejects(change_step, "task_observation_invalid", ("result_json", json.dumps('{"tool_ref":"broken"}')),
                  RuntimeError)
    await rejects(change_step, "父调用缺失或跨执行轮", ("parent_step_ref", '"missing"'))
    await rejects(
        "UPDATE agent_task_rounds SET round_json=patch_json_fields(round_json,ARRAY['tool_calls'],ARRAY['0'])",
        "超过持久预算消耗",
    )
    future = current.model_copy(update={"created_at": _NOW + timedelta(seconds=100)})
    await rejects("UPDATE agent_tasks SET payload_json=patch_json_fields(payload_json,ARRAY['created_at'],ARRAY[%s])",
                  "时间逆序", (dumps_canonical_json(future.model_dump(mode="json")["created_at"]),))

    moment = current.updated_at + timedelta(seconds=1)
    current = await store.control(_OWNER, current.task_ref, expected_revision=current.revision,
                                  action="wait", reason="fixture_pause", now=moment)
    moment += timedelta(seconds=1)
    current = await store.control(
        _OWNER, current.task_ref, expected_revision=current.revision, action="continue", now=moment,
        new_round=ExecutionRound(time_calibration=TimeCalibrationSnapshot(), number=2,
                                 started_at=moment, deadline_at=moment + timedelta(seconds=600)),
    )
    change_outcome = (
        "UPDATE agent_task_rounds SET outcome_json=patch_json_fields(outcome_json,ARRAY[%s],ARRAY[%s]) "
        "WHERE task_ref=%s AND round_number=1"
    )
    await rejects(change_outcome, "没有问题但保留原步骤或选项",
                  ("question_step_ref", dumps_canonical_json(step.step_ref), current.task_ref))
    await store.control(_OWNER, current.task_ref, expected_revision=current.revision,
                        action="revoke", now=moment + timedelta(seconds=1))
    options = [{"option_id": "choice", "label": "已撤权的历史选项正文", "description": None}]
    await rejects(change_outcome, "没有问题但保留原步骤或选项",
                  ("question_options", dumps_canonical_json(options), current.task_ref))
    async with factory.transaction(read_only=True) as connection:
        await validate_task_records(connection)
