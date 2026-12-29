"""回读收据必须与真实原日志、任务执行层和继承来源范围闭合。"""

from dataclasses import replace
from datetime import timedelta

import pytest
from pydantic import TypeAdapter

from agent_contracts.tasks.models import TaskCallTool, TaskObservation
from app.application.tasks.errors import TaskConflict
from app.application.tasks.models import ExecutionRound, TaskRun, TaskStep
from app.application.tasks.observation_paging import reread_receipt
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, PostgresRow
from app.infrastructure.task_store.rows import step_payload, task_payload
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.unit.tasks.support import CITATION, OWNER, Clock, source_binding

pytestmark = pytest.mark.anyio

_OBSERVATION = TypeAdapter(TaskObservation)
_CALL: TypeAdapter[TaskCallTool] = TypeAdapter(TaskCallTool)


def _multi_source(*, display_sources: bool = True) -> TaskObservation:
    """正式绑定明确两源；目录展示字段可为空，权限范围不能据此变为空集合。"""
    return TaskObservation(
        tool_ref="knowledge.search",
        status="success",
        text="第一来源条件；第二来源条件。",
        data={"documents": [{"source_ref": "source1"}, {"source_ref": "source2"}]},
        source_bindings=(
            replace(source_binding(), source_versions=(("source1", "version1"), ("source2", "version2"))),
        ),
        citations=(CITATION, replace(CITATION, citation_id="C2", source_ref="source2")) if display_sources else (),
        source_refs=("source1", "source2") if display_sources else (),
    )


async def test_child_reread_requires_an_observation_after_its_own_delegation(
    factory: PostgresDatabase
) -> None:
    """子任务不能回读父任务观察，给早于委派的步骤标上同一父引用也不能采用。"""
    store, run, _child_original, reread = await _world(
        factory, child=True, target="step_original", display_sources=False
    )
    root_original = next(step for step in (await store.steps(OWNER, run.task_ref)) if step.step_ref == "step_original")
    receipt = reread_receipt(
        _OBSERVATION.validate_json(root_original.result_json or "{}"), observation_ref=reread.step_ref
    )
    completed = reread.model_copy(
        update={"state": "completed", "result_json": _OBSERVATION.dump_json(receipt).decode()}
    )
    with pytest.raises(TaskConflict, match="reread"):
        await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=completed)
    before_delegation = root_original.model_copy(update={"parent_step_ref": reread.parent_step_ref})
    async with factory.transaction() as connection:
        await connection.execute("UPDATE agent_task_steps SET step_json=%s WHERE task_ref=%s AND step_ref=%s",
                                 (step_payload(before_delegation), run.task_ref, root_original.step_ref))
    with pytest.raises(TaskConflict, match="reread"):
        await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=completed)
    assert (await store.inspect(OWNER, run.task_ref)).revision == run.revision
    assert (await store.steps(OWNER, run.task_ref))[-1].state == "dispatched"


async def _dispatch(
    store: PostgresTaskStore,
    run: TaskRun,
    *,
    sequence: int,
    reference: str,
    call: TaskCallTool,
    parent: str | None = None,
    delegation: bool = False,
) -> tuple[TaskRun, TaskStep]:
    """只通过真实保存端口登记意图，关系损坏测试不绕过调用先登记的现有规则。"""
    step = TaskStep(
        task_ref=run.task_ref,
        round_number=1,
        sequence=sequence,
        step_ref=reference,
        kind="delegation" if delegation else "tool",
        state="dispatched",
        created_at=run.updated_at,
        updated_at=run.updated_at,
        input_json=_CALL.dump_json(call).decode(),
        parent_step_ref=parent,
    )
    counter = {"tool_calls": run.round.tool_calls + 1}
    if delegation:
        counter["delegation_tasks"] = run.round.delegation_tasks + 1
    changed = await store.save(
        run.model_copy(update={"round": run.round.model_copy(update=counter)}),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
        step=step,
    )
    return changed, step


async def _world(
    database: PostgresDatabase,
    *,
    child: bool,
    root_scope: tuple[str, ...] = ("source1", "source2"),
    target: str | None = None,
    display_sources: bool = True,
) -> tuple[PostgresTaskStore, TaskRun, TaskStep, TaskStep]:
    """在当前数据库创建原生 goal/role 委派及同任务或跨任务回读意图。"""
    clock = Clock()
    store = PostgresTaskStore(database, clock=clock)
    run = TaskRun(
        task_ref="task_receipt",
        owner=OWNER,
        request_key="receipt_key",
        input_digest="receipt_digest",
        goal="回读所选事实",
        created_at=clock(),
        updated_at=clock(),
        round=ExecutionRound(
            time_calibration=TimeCalibrationSnapshot(),
            number=1, started_at=clock(), deadline_at=clock() + timedelta(seconds=600)),
        source_scope=root_scope,
    )
    run = await store.admit(run)
    run = await store.claim(
        OWNER,
        run.task_ref,
        expected_revision=run.revision,
        claim_ref="claim_receipt",
        now=clock(),
        lease_expires_at=clock() + timedelta(seconds=45),
    )
    run, original = await _dispatch(
        store,
        run,
        sequence=1,
        reference="step_original",
        call=TaskCallTool(tool_ref="knowledge.search", arguments={"query": "原查询"}),
    )
    original = original.model_copy(
        update={
            "state": "completed",
            "result_json": _OBSERVATION.dump_json(
                replace(_multi_source(display_sources=display_sources), observation_ref=original.step_ref)
            ).decode(),
        }
    )
    run = await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=original)
    if child:
        run, parent = await _dispatch(
            store,
            run,
            sequence=2,
            reference="step_parent",
            delegation=True,
            call=TaskCallTool(tool_ref="agent.delegate", arguments={"role": "reader", "goal": "阅读子任务原观察"}),
        )
        run, local_original = await _dispatch(
            store,
            run,
            sequence=3,
            reference="step_child_original",
            parent=parent.step_ref,
            call=TaskCallTool(tool_ref="knowledge.search", arguments={"query": "子任务原查询"}),
        )
        local_original = local_original.model_copy(
            update={
                "state": "completed",
                "result_json": _OBSERVATION.dump_json(
                    replace(_multi_source(display_sources=display_sources), observation_ref=local_original.step_ref)
                ).decode(),
            }
        )
        run = await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=local_original)
    else:
        parent = None
        local_original = original
    run, reread = await _dispatch(
        store,
        run,
        sequence=4 if child else 2,
        reference="step_reread",
        parent=None if parent is None else parent.step_ref,
        call=TaskCallTool(
            tool_ref="task.observe",
            arguments={
                "observation_ref": target or local_original.step_ref,
                "component": "data",
                "data_path": ["documents"],
            },
        ),
    )
    return store, run, local_original, reread


@pytest.mark.parametrize("fault", ("dangling", "input_mismatch", "future", "source_out_of_scope"))
async def test_postgres_rejects_invalid_reread_receipt_before_result_adoption(
    factory: PostgresDatabase, fault: str
) -> None:
    """保存事务拒绝悬空、错配、未来及超出根范围的回读。"""
    target = {"dangling": "step_missing", "future": "step_reread"}.get(fault)
    store, run, original, reread = await _world(
        factory,
        child=False,
        root_scope=("source1",) if fault == "source_out_of_scope" else ("source1", "source2"),
        target=target,
    )
    original_value = _OBSERVATION.validate_json(original.result_json or "{}")
    receipt = reread_receipt(original_value, observation_ref=reread.step_ref)
    if target is not None:
        receipt = replace(receipt, reread_of=target)
    elif fault == "input_mismatch":
        receipt = replace(receipt, reread_of="step_parent")
    completed = reread.model_copy(
        update={"state": "completed", "result_json": _OBSERVATION.dump_json(receipt).decode()}
    )
    with pytest.raises(TaskConflict, match="reread"):
        (await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=completed))
    assert (await store.inspect(OWNER, run.task_ref)).revision == run.revision
    assert (await store.steps(OWNER, run.task_ref))[-1].state == "dispatched"


@pytest.mark.parametrize("child", (False, True), ids=("root", "child"))
async def test_postgres_full_validation_rejects_corrupt_reread_link_without_rewriting_it(
    factory: PostgresDatabase, child: bool
) -> None:
    """分别建立根与子任务的有效回读，逐项核对损坏原因和只读复核后的原始记录。"""
    store, run, original, reread = await _world(factory, child=child)
    source = _OBSERVATION.validate_json(original.result_json or "{}")
    receipt = reread_receipt(source, observation_ref=reread.step_ref)
    completed = reread.model_copy(update={
        "state": "completed", "result_json": _OBSERVATION.dump_json(receipt).decode(),
    })
    run = await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=completed)
    async with factory.transaction(read_only=True) as transaction:
        await validate_task_records(transaction)

    async def snapshot() -> PostgresRow:
        """在同一条只读查询中取得该任务的原始载荷和有序步骤。"""
        async with factory.transaction(read_only=True) as connection:
            row = await connection.fetch_one(
                "SELECT t.payload_json, ARRAY(SELECT s.step_json FROM agent_task_steps s "
                "WHERE s.task_ref=t.task_ref ORDER BY s.sequence) AS steps FROM agent_tasks t WHERE t.task_ref=%s",
                (run.task_ref,),
            )
        assert row is not None and row["steps"]
        return row

    async def assert_rejected(reason: str) -> None:
        """从独立只读事务复核已提交的损坏记录，逐字比较任务和全部步骤。"""
        before = await snapshot()
        with pytest.raises(ValueError, match=reason):
            async with factory.transaction(read_only=True) as transaction:
                await validate_task_records(transaction)
        assert await snapshot() == before, reason

    if child:
        root = next(step for step in await store.steps(OWNER, run.task_ref) if step.step_ref == "step_original")
        parent_result = _OBSERVATION.validate_json(root.result_json or "{}")
        parent_receipt = reread_receipt(parent_result, observation_ref=reread.step_ref)
        cases = [("不能直接采用其他任务的观察", root.step_ref, parent_receipt)]
    else:
        cases = [
            ("原引用悬空", "step_missing", replace(receipt, reread_of="step_missing")),
            ("与原请求引用不一致", original.step_ref, replace(receipt, reread_of="step_parent")),
            ("不在旧轮前序", reread.step_ref, replace(receipt, reread_of=reread.step_ref)),
            ("必须绑定真实原调用身份", original.step_ref, replace(source, observation_ref=reread.step_ref)),
        ]
    call = _CALL.validate_json(completed.input_json)
    update_step = "UPDATE agent_task_steps SET step_json=%s WHERE task_ref=%s AND step_ref=%s"
    for reason, target, result in cases:
        changed_call = replace(call, arguments={**call.arguments, "observation_ref": target})
        changed = completed.model_copy(update={
            "input_json": _CALL.dump_json(changed_call).decode(),
            "result_json": _OBSERVATION.dump_json(result).decode(),
        })
        async with factory.transaction() as connection:
            await connection.execute(update_step, (step_payload(changed), run.task_ref, reread.step_ref))
        await assert_rejected(reason)

    if not child:
        # 根范围单独收窄，回读步骤使用原先已通过校验的内容。
        async with factory.transaction() as connection:
            await connection.execute(update_step, (step_payload(completed), run.task_ref, reread.step_ref))
            narrowed = run.model_copy(update={"source_scope": ("source1",)})
            await connection.execute(
                "UPDATE agent_tasks SET payload_json=%s WHERE task_ref=%s", (task_payload(narrowed), run.task_ref),
            )
        await assert_rejected("超出本执行层来源范围")


async def test_member_reread_receipt_is_accepted_and_reopens_with_original_call(
    factory: PostgresDatabase,
) -> None:
    """真实原生 goal/role 委派继承范围；child 可回读自身原观察并经完整持久校验。"""
    store, run, original, reread = await _world(factory, child=True)
    original_value = _OBSERVATION.validate_json(original.result_json or "{}")
    receipt = reread_receipt(original_value, observation_ref=reread.step_ref)
    completed = reread.model_copy(
        update={"state": "completed", "result_json": _OBSERVATION.dump_json(receipt).decode()}
    )
    saved = await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=completed)
    reopened = PostgresConversationStore(
        factory, storage_generation=factory.profile.storage_generation
    )
    await reopened.astart()
    async with factory.transaction(read_only=True) as transaction:
        await validate_task_records(transaction)
    restored = await PostgresTaskStore(reopened.database).steps(OWNER, run.task_ref)
    assert saved.revision == run.revision + 1 and restored[-1] == completed
    assert restored[0].step_ref == "step_original" and restored[-2] == original
    assert restored[-1].parent_step_ref == "step_parent"


async def test_reread_adoption_requires_a_receipt_and_matching_original_call(
    factory: PostgresDatabase,
) -> None:
    """回读必须提交收据，且原观察对应已登记工具调用；每次拒绝都保留原修订。"""
    store, run, original, reread = await _world(factory, child=False)
    source = _OBSERVATION.validate_json(original.result_json or "{}")
    for tool_ref in ("task.observe", source.tool_ref):
        copied = replace(source, tool_ref=tool_ref, observation_ref=reread.step_ref)
        completed = reread.model_copy(
            update={"state": "completed", "result_json": _OBSERVATION.dump_json(copied).decode()}
        )
        with pytest.raises(TaskConflict, match="reread"):
            await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=completed)
        assert (await store.inspect(OWNER, run.task_ref)).revision == run.revision, tool_ref

    call = replace(_CALL.validate_json(original.input_json), tool_ref="knowledge.read")
    changed = original.model_copy(update={"input_json": _CALL.dump_json(call).decode()})
    async with factory.transaction() as connection:
        await connection.execute("UPDATE agent_task_steps SET step_json=%s WHERE task_ref=%s AND step_ref=%s",
                                 (step_payload(changed), run.task_ref, original.step_ref))
    receipt = reread_receipt(source, observation_ref=reread.step_ref)
    completed = reread.model_copy(update={
        "state": "completed", "result_json": _OBSERVATION.dump_json(receipt).decode(),
    })
    with pytest.raises(TaskConflict, match="reread"):
        await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=completed)
    assert (await store.inspect(OWNER, run.task_ref)).revision == run.revision
