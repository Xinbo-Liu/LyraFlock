"""任务软删除竞争、保留期和永久资料删除使用真实 PostgreSQL 与产品事务。"""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta

import pytest
from pydantic import TypeAdapter

from agent_contracts.tasks.models import TaskAnswer, TaskAskUser, TaskObservation
from agent_contracts.tasks.outputs import markdown_output
from agent_contracts.tasks.sources import CatalogSourceBinding, TaskSourceBinding
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.application.conversation.service import ConversationService
from app.application.tasks.authorization import task_owner
from app.application.tasks.errors import TaskAuthorizationDenied, TaskConflict, TaskNotFound
from app.application.tasks.models import TaskRun, TaskState, TaskStep
from app.application.tasks.ports import TaskReadGuard
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, PostgresError, utc_microseconds
from app.infrastructure.task_store.knowledge_maintenance import (
    affected_task_refs,
    revoke_knowledge_tasks,
    verify_knowledge_tasks,
)
from app.infrastructure.task_store.lifecycle import cancel_conversation_tasks, purge_expired_tasks
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from app.schemas.window import ConversationCreateRequest
from tests.identity_access_test_support import build_test_trusted_context
from tests.integration.tasks import support
from tests.integration.tasks.row_support import require_row

pytestmark = pytest.mark.anyio
_SOURCE_BINDING: TypeAdapter[TaskSourceBinding] = TypeAdapter(TaskSourceBinding)
_OBSERVATION = TypeAdapter(TaskObservation)


@pytest.mark.parametrize("original_state", (TaskState.QUEUED, TaskState.RUNNING, TaskState.WAITING_INPUT))
async def test_conversation_soft_delete_invalidates_claim_and_refuses_new_admission(
    factory: PostgresDatabase, original_state: TaskState
) -> None:
    """正式会话删除事务取消未完任务；不靠任务补偿，旧 claim 结果及删除后的新受理均无法写入。"""

    database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    await database.astart()
    conversation = ConversationService(database, UuidReferenceFactory())
    from app.schemas.context import TrustedContext, conversation_owner_partition_ref

    fields = build_test_trusted_context(
        scope_refs=("ai.conversations.create", "ai.conversations.write")
    ).model_dump()
    fields.update(
        identity_source="workbench",
        identity_partition_ref="A" * 22,
        authorization_space_ref=conversation_owner_partition_ref("workbench", "A" * 22),
    )
    trusted = TrustedContext.model_validate(fields)
    store = PostgresTaskStore(database.database, clock=lambda: support._NOW)
    created = await conversation.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
    proposed = support._run(owner=task_owner(trusted)).model_copy(
        update={"metadata": {"conversation_id": created.conversation_id}}
    )
    queued = await store.admit(proposed)
    active = queued
    if original_state is not TaskState.QUEUED:
        active = await store.claim(
            queued.owner,
            queued.task_ref,
            expected_revision=1,
            claim_ref="claim",
            now=support._NOW,
            lease_expires_at=support._NOW + timedelta(seconds=40),
        )
    if original_state is TaskState.WAITING_INPUT:
        completed_question = TaskStep(
            task_ref=active.task_ref,
            round_number=1,
            sequence=1,
            step_ref="question_step",
            kind="validation",
            state="completed",
            created_at=support._NOW,
            updated_at=support._NOW,
            input_json="{}",
            result_json=TypeAdapter(TaskAskUser).dump_json(TaskAskUser(question="请补充分析期间")).decode(),
        )
        active = await store.save(
            active.model_copy(
                update={
                    "state": TaskState.WAITING_INPUT,
                    "question": "请补充分析期间",
                    "claim_ref": None,
                    "updated_at": completed_question.updated_at,
                    "question_step_ref": completed_question.step_ref,
                    "reason": "user_input",
                    "lease_expires_at": None,
                }
            ),
            expected_revision=active.revision,
            claim_ref="claim",
            step=completed_question,
        )
    with pytest.raises(RuntimeError, match="controlled_rollback"):
        async with database.database.transaction() as connection:
            assert (
                await cancel_conversation_tasks(
                    connection,
                    namespace=queued.owner.namespace,
                    conversation_id=created.conversation_id,
                    now=support._NOW + timedelta(seconds=10),
                )
                == 1
            )
            raise RuntimeError("controlled_rollback")
    assert await store.get(queued.owner, queued.task_ref) == active
    await conversation.delete_conversation(created.conversation_id, trusted_context=trusted)
    current = await store.get(queued.owner, queued.task_ref)
    assert current.state is TaskState.CANCELLED and current.reason == "conversation_deleted"
    assert current.claim_ref is None
    assert (await store.conversation_candidates(queued.owner, created.conversation_id))[
        0
    ].task_ref == current.task_ref
    with pytest.raises(TaskConflict):
        late = active.model_copy(
            update={
                "state": TaskState.COMPLETED,
                "result": TaskAnswer(outputs=(markdown_output("迟到"),)),
                "claim_ref": None,
                "lease_expires_at": None,
                "question": None,
                "question_step_ref": None,
            }
        )
        await store.save(late, expected_revision=active.revision, claim_ref=active.claim_ref)
    with pytest.raises(TaskConflict, match="origin_conversation"):
        await store.admit(proposed.model_copy(update={"task_ref": "task_new", "request_key": "request_new"}))
    await conversation.recycle.restore(trusted, created.conversation_id)
    assert (await store.get(queued.owner, queued.task_ref)).state is TaskState.CANCELLED
    with pytest.raises(TaskConflict):
        await store.save(late, expected_revision=active.revision, claim_ref=active.claim_ref)
    assert (
        await store.admit(proposed.model_copy(update={"task_ref": "task_new", "request_key": "request_new"}))
    ).state is TaskState.QUEUED
    async with database.database.transaction() as connection:
        await validate_task_records(connection)


async def test_retention_removes_all_task_bodies_only_after_original_deadline_cutoff(factory: PostgresDatabase) -> None:
    """保留期使用真实 UTC 微秒边界，删任务时轮次与步骤同事务级联删除。"""
    store = support._store(factory)
    run, step = await support._dispatch(store, await support._claim(store))
    run, _ = await support._finish_step(store, run, step)
    cancelled = await store.control(
        run.owner,
        run.task_ref,
        expected_revision=run.revision,
        action="cancel",
        now=run.updated_at + timedelta(seconds=1),
    )
    async with factory.transaction() as connection:
        assert (
            await purge_expired_tasks(
                connection,
                cutoff=cancelled.updated_at - timedelta(microseconds=1),
                now=run.round.deadline_at + timedelta(days=7),
                limit=1,
            )
            == 0
        )
    async with factory.transaction() as connection:
        assert (
            await purge_expired_tasks(
                connection, cutoff=cancelled.updated_at, now=run.round.deadline_at + timedelta(days=7), limit=1
            )
            == 1
        )
        assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_task_rounds")))["count"] == 0
        assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_task_steps")))["count"] == 0
    with pytest.raises(TaskNotFound):
        await store.get(run.owner, run.task_ref)


@pytest.mark.parametrize("recycled", (False, True))
async def test_linked_old_answer_and_source_steps_survive_task_retention(
    factory: PostgresDatabase, conversation_database: PostgresConversationStore, recycled: bool
) -> None:
    """保留期超过七天的答案和授权步骤随正常或可恢复聊天存活，不被任务独立清理提前删除。"""
    store = support._store(factory)
    trusted = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
    service = ConversationService(conversation_database, UuidReferenceFactory())
    created = await service.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
    proposed = support._run(owner=task_owner(trusted)).model_copy(
        update={"metadata": {"conversation_id": created.conversation_id}}
    )
    queued = await store.admit(proposed)
    run = await store.claim(
        queued.owner,
        queued.task_ref,
        expected_revision=queued.revision,
        claim_ref="claim",
        now=support._NOW,
        lease_expires_at=support._NOW + timedelta(seconds=60),
    )
    run, step = await support._dispatch(store, run)
    run, step = await support._finish_step(store, run, step)
    run = await store.save(
        run.model_copy(
            update={
                "state": TaskState.COMPLETED,
                "claim_ref": None,
                "lease_expires_at": None,
                "result": TaskAnswer(outputs=(markdown_output("保留的历史回答"),)),
            }
        ),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
    )
    now = support._NOW + timedelta(days=40)
    async with factory.transaction() as connection:
        if recycled:
            await connection.execute(
                "UPDATE conversations SET deleted_at=%s", (utc_microseconds(now - timedelta(days=1)),)
            )
        assert await purge_expired_tasks(connection, cutoff=now - timedelta(days=7), now=now, limit=10) == 0
        assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_task_steps")))["count"] == 1
    retained = await store.get(run.owner, run.task_ref)
    assert retained.result == run.result
    async with factory.transaction() as connection:
        await connection.execute("DELETE FROM conversations")
        assert await purge_expired_tasks(connection, cutoff=now - timedelta(days=7), now=now, limit=10) == 1


@pytest.mark.parametrize("fraction", (500000, 999999))
async def test_retention_preserves_microsecond_boundary(factory: PostgresDatabase, fraction: int) -> None:
    """更新时间和轮次期限均含截止点，任一字段晚一微秒都须保留。"""
    cutoff = support._NOW + timedelta(seconds=20, microseconds=fraction)
    now = cutoff + timedelta(seconds=10)
    cases = (
        ("updated_before", -1, 0), ("deadline_before", 0, -1), ("at_boundary", 0, 0),
        ("updated_after", 1, 0), ("deadline_after", 0, 1),
    )
    store = support._store(factory)
    admitted = []
    for ref, updated_offset, deadline_offset in cases:
        deadline = now + timedelta(microseconds=deadline_offset)
        started = deadline - timedelta(seconds=600)
        proposed = support._run(ref=ref, key=ref)
        run = await store.admit(proposed.model_copy(update={
            "created_at": started, "updated_at": cutoff + timedelta(microseconds=updated_offset),
            "round": proposed.round.model_copy(update={"started_at": started, "deadline_at": deadline}),
        }))
        admitted.append(run)
    async with factory.transaction() as connection:
        assert await purge_expired_tasks(connection, cutoff=cutoff, now=now, limit=len(cases)) == 3
    for run in admitted:
        if run.task_ref in {"updated_after", "deadline_after"}:
            assert await store.get(run.owner, run.task_ref) == run
        else:
            with pytest.raises(TaskNotFound):
                await store.get(run.owner, run.task_ref)


async def test_retention_preserves_seconds_order_tie_break_limit_and_delete_rollback(factory: PostgresDatabase) -> None:
    """候选按原整秒和任务引用排序，批量上限及调用方回滚仍控制真实级联删除。"""
    store = support._store(factory)
    for ref, seconds in (("task_b", 0), ("task_c", 1), ("task_a", 0)):
        await store.admit(
            support._run(ref=ref, key=ref).model_copy(update={"updated_at": support._NOW + timedelta(seconds=seconds)})
        )
    with pytest.raises(RuntimeError, match="controlled_rollback"):
        async with factory.transaction() as connection:
            assert (
                await purge_expired_tasks(
                    connection,
                    cutoff=support._NOW + timedelta(seconds=2),
                    now=support._NOW + timedelta(seconds=601),
                    limit=1,
                )
                == 1
            )
            assert [
                row["task_ref"]
                for row in await connection.fetch_all("SELECT task_ref FROM agent_tasks ORDER BY task_ref")
            ] == ["task_b", "task_c"]
            assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_task_rounds")))["count"] == 2
            raise RuntimeError("controlled_rollback")
    for ref in ("task_a", "task_b", "task_c"):
        assert (await store.get(support._OWNER, ref)).task_ref == ref
    async with factory.transaction() as connection:
        assert (
            await purge_expired_tasks(
                connection,
                cutoff=support._NOW + timedelta(seconds=2),
                now=support._NOW + timedelta(seconds=601),
                limit=1,
            )
            == 1
        )
    with pytest.raises(TaskNotFound):
        await store.get(support._OWNER, "task_a")
    assert (await store.get(support._OWNER, "task_b")).task_ref == "task_b"
    assert (await store.get(support._OWNER, "task_c")).task_ref == "task_c"


async def test_invalid_retention_timestamp_is_rejected_without_changing_task(
    factory: PostgresDatabase, subtests: pytest.Subtests,
) -> None:
    """非法或缺失时间由 PostgreSQL 类型与非空约束拒绝，事务不改变原任务。"""
    store = support._store(factory)
    run = await store.admit(support._run())
    for table, column, field in (
        ("agent_tasks", "payload_json", "updated_at"), ("agent_task_rounds", "round_json", "deadline_at"),
    ):
        for invalid in ("not-a-date", "2026-10-08T25:00:00Z", None):
            with subtests.test(field=field, value=invalid), pytest.raises(PostgresError):
                async with factory.transaction() as connection:
                    await connection.execute(
                        f"UPDATE {table} SET {column}=patch_json_fields({column},"
                        "ARRAY[%s]::text[],ARRAY[%s]::text[]) WHERE task_ref=%s",
                        (field, json.dumps(invalid), run.task_ref),
                    )
    assert await store.get(run.owner, run.task_ref) == run
    async with factory.transaction() as connection:
        assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_tasks")))["count"] == 1
        assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_task_rounds")))["count"] == 1


async def test_empty_retention_records_no_physical_erasure_obligation(factory: PostgresDatabase) -> None:
    """空库也执行完整原生维护 SQL，没有实际清理就不虚构物理擦除义务。"""
    async with factory.transaction() as connection:
        assert await purge_expired_tasks(connection, cutoff=support._NOW, now=support._NOW, limit=1) == 0
        assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM physical_erasure_obligations")))[
            "count"
        ] == 0


@pytest.mark.parametrize("inherited", (False, True))
async def test_permanent_source_deletion_erases_task_observations_answers_and_history(
    factory: PostgresDatabase, inherited: bool
) -> None:
    """目录事实及后续轮继承目录都纳入永久删除，撤权后的持久记录仍通过离线复核。"""
    space = "01991e44-1122-7111-8111-000000000001"
    source = "01991e44-1122-7111-8111-000000000002"
    version = "01991e44-1122-7111-8111-000000000003"
    catalog_binding = support.source_binding(source, version_ref=version, space_ref=space)
    catalog = _SOURCE_BINDING.dump_python(catalog_binding, mode="json")
    store = support._store(factory)
    proposed = support._run().model_copy(
        update={
            "metadata": {
                "history": [{"role": "assistant", "text": "派生秘密"}],
                "inherited_bindings": [catalog] if inherited else [],
            }
        }
    )
    admitted = await store.admit(proposed)
    run = await store.claim(
        admitted.owner,
        admitted.task_ref,
        expected_revision=1,
        claim_ref="claim",
        now=support._NOW,
        lease_expires_at=support._NOW + timedelta(seconds=45),
    )
    run, step = await support._dispatch(store, run, tool_ref="knowledge.catalog")
    observed = step.model_copy(
        update={
            "state": "completed",
            "result_json": _OBSERVATION.dump_json(
                TaskObservation(
                    tool_ref="knowledge.catalog",
                    status="success",
                    text="资料秘密名称",
                    source_bindings=() if inherited else (catalog_binding,),
                )
            ).decode("utf-8"),
            "updated_at": run.updated_at,
        }
    )
    run = await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=observed)
    await store.save(
        run.model_copy(
            update={
                "state": TaskState.COMPLETED,
                "result": TaskAnswer(outputs=(markdown_output("秘密综合"),)),
                "claim_ref": None,
                "lease_expires_at": None,
            }
        ),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
    )
    inspected, observed_bindings = await store.inspect_sources(run.owner, run.task_ref)
    read_guard = TaskReadGuard.capture(inspected, observed_bindings)
    operation = "01991e44-1122-7111-8111-000000000080"
    binding = ApplicationKnowledgeDeletionBindingV1(
        space,
        "01991e44-1122-7111-8111-000000000081",
        operation,
        "source_lineage",
        source,
        "grounded_answer",
        source,
        "committed_access_change",
        "01991e44-1122-7111-8111-000000000082",
        "sha256:" + "a" * 64,
        11,
        support._NOW,
        "source",
        source,
    )
    async with factory.transaction() as connection:
        assert await revoke_knowledge_tasks(
            connection, binding, observed_at=support._NOW + timedelta(seconds=10)
        ) == [run.task_ref]
        assert await verify_knowledge_tasks(connection, binding) == [run.task_ref]
        await validate_task_records(connection)
    revoked = await store.get(run.owner, run.task_ref)
    assert revoked.state is TaskState.REVOKED and revoked.result is None and ("history" not in revoked.metadata)
    revoked_read = await store.read_authorized(read_guard)
    assert revoked_read.state is TaskState.REVOKED and revoked_read.result is None
    assert revoked_read.question is None and revoked_read.user_inputs == ()
    assert "history" not in revoked_read.metadata
    with pytest.raises(TaskConflict, match="revoked"):
        await store.steps(run.owner, run.task_ref)


async def _complete_catalog_task(
    store: PostgresTaskStore, binding: CatalogSourceBinding, *, task_ref: str, inherited: bool = False
) -> TaskRun:
    """写入真实持久化目录观察或继承目录的已完成任务，供撤销闭包断言使用。"""
    catalog = _SOURCE_BINDING.dump_python(binding, mode="json")
    metadata = {
        "history": [{"role": "assistant", "text": f"历史秘密 {task_ref}"}],
        "inherited_bindings": [catalog] if inherited else [],
    }
    admitted = await store.admit(
        support._run(ref=task_ref, key=f"request_{task_ref}").model_copy(update={"metadata": metadata})
    )
    run = await store.claim(
        admitted.owner,
        admitted.task_ref,
        expected_revision=admitted.revision,
        claim_ref=f"claim_{task_ref}",
        now=support._NOW,
        lease_expires_at=support._NOW + timedelta(seconds=45),
    )
    run, step = await support._dispatch(store, run, tool_ref="knowledge.catalog")
    observed = TaskObservation(
        tool_ref="knowledge.catalog",
        status="success",
        text=f"目录观察秘密 {task_ref}",
        source_bindings=() if inherited else (binding,),
    )
    moment = run.updated_at + timedelta(seconds=1)
    step = step.model_copy(
        update={
            "state": "completed",
            "result_json": _OBSERVATION.dump_json(observed).decode("utf-8"),
            "updated_at": moment,
        }
    )
    run = await store.save(
        run.model_copy(update={"updated_at": moment}),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
        step=step,
    )
    return await store.save(
        run.model_copy(
            update={
                "state": TaskState.COMPLETED,
                "result": TaskAnswer(outputs=(markdown_output(f"答案秘密 {task_ref}"),)),
                "claim_ref": None,
                "lease_expires_at": None,
            }
        ),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
    )


def _material_operation_binding(
    *, space_ref: str, operation_ref: str, material_ref: str
) -> ApplicationKnowledgeDeletionBindingV1:
    """构造材料对象变更的原治理受理绑定，版本修订明确早于其生效修订。"""
    return ApplicationKnowledgeDeletionBindingV1(
        space_ref,
        "01991e44-1122-7111-8111-000000000091",
        operation_ref,
        "operation",
        operation_ref,
        "grounded_answer",
        operation_ref,
        "committed_access_change",
        "01991e44-1122-7111-8111-000000000092",
        "sha256:" + "b" * 64,
        11,
        support._NOW,
        "material",
        material_ref,
    )


def _knowledge_version_deletion_binding(
    *, space_ref: str, operation_ref: str, knowledge_version_ref: str
) -> ApplicationKnowledgeDeletionBindingV1:
    """构造按原知识版本定位的正式删除义务。"""
    return ApplicationKnowledgeDeletionBindingV1(
        space_ref,
        "01991e44-1122-7111-8111-000000000093",
        operation_ref,
        "knowledge_version",
        knowledge_version_ref,
        "grounded_answer",
        knowledge_version_ref,
        "version_delete_accepted",
        operation_ref,
        "sha256:" + "c" * 64,
        11,
        support._NOW,
        "knowledge_version",
        knowledge_version_ref,
    )


@pytest.mark.parametrize("object_kind", ("material", "source"))
@pytest.mark.parametrize("pre_revoked", (False, True))
async def test_policy_operation_revokes_only_matching_catalog_inventory_and_inherited_tasks(
    factory: PostgresDatabase, object_kind: str, pre_revoked: bool
) -> None:
    """材料按引用、来源按全部版本定位目录和继承历史；其他空间不受影响，保留未知材料语义。"""
    space = "01991e44-1122-7111-8111-000000000001"
    other_space = "01991e44-1122-7111-8111-000000000009"
    source_a = "01991e44-1122-7111-8111-000000000002"
    source_c = "01991e44-1122-7111-8111-000000000003"
    version_a = "01991e44-1122-7111-8111-000000000004"
    version_c = "01991e44-1122-7111-8111-000000000005"
    material_a = "01991e44-1122-7111-8111-000000000084"
    material_c = "01991e44-1122-7111-8111-000000000083"
    store = support._store(factory)
    bindings = {
        "task_catalog_a": support.source_binding(
            source_a,
            version_ref=version_a,
            space_ref=space,
            material_refs=(material_a,),
            access_revision=10,
            knowledge_version_ref="01991e44-1122-7111-8111-000000000006",
        ),
        "task_catalog_c": support.source_binding(
            source_c,
            version_ref=version_c,
            space_ref=space,
            material_refs=(material_c,),
            access_revision=10,
            knowledge_version_ref="01991e44-1122-7111-8111-000000000006",
        ),
        "task_child_inherits_c": support.source_binding(
            source_c,
            version_ref=version_c,
            space_ref=space,
            material_refs=(material_c,),
            access_revision=10,
            knowledge_version_ref="01991e44-1122-7111-8111-000000000006",
        ),
        "task_catalog_unknown": support.source_binding(source_c, version_ref=version_c, space_ref=space),
        "task_other_source_unknown": support.source_binding(source_a, version_ref=version_a, space_ref=space),
        "task_same_source_other_version": support.source_binding(
            source_c,
            version_ref=version_a,
            space_ref=space,
            material_refs=(material_a,),
            access_revision=10,
            knowledge_version_ref="01991e44-1122-7111-8111-000000000006",
        ),
        "task_catalog_empty": support.source_binding(
            source_c,
            version_ref=version_c,
            space_ref=space,
            material_refs=(),
            access_revision=10,
            knowledge_version_ref="01991e44-1122-7111-8111-000000000006",
        ),
        "task_catalog_cross_space": support.source_binding(
            source_c,
            version_ref=version_c,
            space_ref=other_space,
            material_refs=(material_c,),
            access_revision=10,
            knowledge_version_ref="01991e44-1122-7111-8111-000000000006",
        ),
    }
    originals = {}
    for task_ref, source in bindings.items():
        run = await _complete_catalog_task(
            store, source, task_ref=task_ref, inherited=task_ref == "task_child_inherits_c"
        )
        if pre_revoked:
            run = await store.control(
                run.owner, task_ref, expected_revision=run.revision, action="revoke", now=run.updated_at
            )
        originals[task_ref] = run
    operation_ref = "01991e44-1122-7111-8111-000000000080"
    deletion = _material_operation_binding(space_ref=space, operation_ref=operation_ref, material_ref=material_c)
    if object_kind == "source":
        deletion = replace(deletion, change_object_kind="source", change_object_ref=source_c)
    expected = tuple(
        sorted(
            (
                "task_catalog_c",
                "task_child_inherits_c",
                "task_catalog_unknown",
                *(
                    ("task_catalog_empty", "task_same_source_other_version")
                    if object_kind == "source"
                    else ("task_other_source_unknown",)
                ),
            )
        )
    )
    async with factory.transaction() as connection:
        assert await affected_task_refs(connection, deletion) == expected
        assert await revoke_knowledge_tasks(
            connection, deletion, observed_at=support._NOW + timedelta(seconds=10)
        ) == list(expected)
        assert await verify_knowledge_tasks(connection, deletion) == list(expected)
        await validate_task_records(connection)
    for task_ref in expected:
        revoked = await store.get(support._OWNER, task_ref)
        assert revoked.state is TaskState.REVOKED
        assert revoked.result is None and "history" not in revoked.metadata
        assert revoked.question is None and revoked.user_inputs == () and (revoked.runtime_state is None)
        with pytest.raises(TaskConflict, match="revoked"):
            await store.steps(support._OWNER, task_ref)
    for task_ref in bindings.keys() - set(expected):
        preserved = await store.get(support._OWNER, task_ref)
        assert preserved == originals[task_ref]


@pytest.mark.parametrize("object_kind", ("material", "source"))
async def test_catalog_inventory_after_access_change_remains_available(
    factory: PostgresDatabase, object_kind: str
) -> None:
    """新权限下取得的来源和材料目录保持可用，不阻止在线清理旧修订。"""
    space = "01991e44-1122-7111-8111-000000000001"
    material = "01991e44-1122-7111-8111-000000000083"
    store = support._store(factory)
    run = await _complete_catalog_task(
        store,
        support.source_binding(
            "01991e44-1122-7111-8111-000000000003",
            version_ref="01991e44-1122-7111-8111-000000000005",
            space_ref=space,
            material_refs=(material,),
            access_revision=12,
            knowledge_version_ref="01991e44-1122-7111-8111-000000000006",
        ),
        task_ref="task_newer_catalog_revision",
    )
    deletion = _material_operation_binding(
        space_ref=space, operation_ref="01991e44-1122-7111-8111-000000000080", material_ref=material
    )
    if object_kind == "source":
        deletion = replace(
            deletion, change_object_kind="source", change_object_ref="01991e44-1122-7111-8111-000000000003"
        )
    async with factory.transaction() as connection:
        assert await revoke_knowledge_tasks(
            connection, deletion, observed_at=support._NOW + timedelta(seconds=10)
        ) == []
        assert await verify_knowledge_tasks(connection, deletion) == []
    preserved = await store.get(run.owner, run.task_ref)
    assert preserved.state is TaskState.COMPLETED and preserved.result is not None
    assert preserved.result.text == f"答案秘密 {run.task_ref}"


async def test_knowledge_version_deletion_only_revokes_catalog_for_deleted_version(factory: PostgresDatabase) -> None:
    """删除旧知识版本不擦除绑定新活动版本的目录；无材料身份仍保守撤销。"""
    space = "01991e44-1122-7111-8111-000000000001"
    other_space = "01991e44-1122-7111-8111-000000000009"
    source = "01991e44-1122-7111-8111-000000000003"
    source_version = "01991e44-1122-7111-8111-000000000005"
    old_version = "01991e44-1122-7111-8111-000000000006"
    active_version = "01991e44-1122-7111-8111-000000000007"
    material = "01991e44-1122-7111-8111-000000000083"
    store = support._store(factory)
    bindings = {
        "task_catalog_old_version": support.source_binding(
            source,
            version_ref=source_version,
            space_ref=space,
            material_refs=(material,),
            access_revision=10,
            knowledge_version_ref=old_version,
        ),
        "task_catalog_new_active_version": support.source_binding(
            source,
            version_ref=source_version,
            space_ref=space,
            material_refs=(material,),
            access_revision=10,
            knowledge_version_ref=active_version,
        ),
        "task_catalog_no_active_version": support.source_binding(
            source, version_ref=source_version, space_ref=space, material_refs=(), access_revision=10
        ),
        "task_catalog_unknown_version": support.source_binding(source, version_ref=source_version, space_ref=space),
        "task_catalog_other_space": support.source_binding(
            source,
            version_ref=source_version,
            space_ref=other_space,
            material_refs=(material,),
            access_revision=10,
            knowledge_version_ref=old_version,
        ),
    }
    for task_ref, binding in bindings.items():
        await _complete_catalog_task(store, binding, task_ref=task_ref)
    deletion = _knowledge_version_deletion_binding(
        space_ref=space, operation_ref="01991e44-1122-7111-8111-000000000080", knowledge_version_ref=old_version
    )
    expected = tuple(sorted(("task_catalog_old_version", "task_catalog_unknown_version")))
    async with factory.transaction() as connection:
        assert await affected_task_refs(connection, deletion) == expected
        assert await revoke_knowledge_tasks(
            connection, deletion, observed_at=support._NOW + timedelta(seconds=10)
        ) == list(expected)
        assert await verify_knowledge_tasks(connection, deletion) == list(expected)
        await validate_task_records(connection)
    for task_ref in expected:
        revoked = await store.get(support._OWNER, task_ref)
        assert revoked.state is TaskState.REVOKED and revoked.result is None
    for task_ref in {"task_catalog_new_active_version", "task_catalog_no_active_version", "task_catalog_other_space"}:
        preserved = await store.get(support._OWNER, task_ref)
        assert preserved.state is TaskState.COMPLETED and preserved.result is not None
        assert preserved.result.text == f"答案秘密 {task_ref}"


@pytest.mark.parametrize("commit", (False, True))
async def test_online_cleanup_atomically_fences_late_content_and_preserves_current_revision(
    factory: PostgresDatabase, commit: bool
) -> None:
    """真实 PostgreSQL 事务核对清理提交/回滚、迟到工具结果、迟到历史继承和新修订继续写入。"""
    from app.infrastructure.task_store.knowledge_revocations import record_knowledge_revocation

    space = "01991e44-1122-7111-8111-000000000001"
    material = "01991e44-1122-7111-8111-000000000083"
    source = "01991e44-1122-7111-8111-000000000003"
    old = support.source_binding(source, material_refs=(material,), access_revision=10)
    deletion = _material_operation_binding(
        space_ref=space, operation_ref="01991e44-1122-7111-8111-000000000080", material_ref=material
    )
    store = support._store(factory)
    completed = await _complete_catalog_task(store, old, task_ref="task_existing_content")
    active = await support._claim(store)
    active, step = await support._dispatch(store, active, tool_ref="knowledge.catalog")

    async def apply_cleanup() -> None:
        async with factory.transaction() as connection:
            await record_knowledge_revocation(connection, deletion)
            await revoke_knowledge_tasks(connection, deletion, observed_at=support._NOW + timedelta(seconds=10))
            if not commit:
                raise RuntimeError("controlled_rollback")

    with nullcontext() if commit else pytest.raises(RuntimeError, match="controlled_rollback"):
        await apply_cleanup()
    assert (await store.get(completed.owner, completed.task_ref)).state is (
        TaskState.REVOKED if commit else TaskState.COMPLETED
    )
    observation = TaskObservation(
        tool_ref="knowledge.catalog", status="success", text="迟到旧内容", source_bindings=(old,)
    )
    completed_step = step.model_copy(
        update={
            "state": "completed",
            "result_json": _OBSERVATION.dump_json(observation).decode("utf-8"),
            "updated_at": active.updated_at + timedelta(seconds=1),
        }
    )

    async def save_late() -> None:
        await store.save(
            active.model_copy(update={"updated_at": completed_step.updated_at}),
            expected_revision=active.revision,
            claim_ref=active.claim_ref,
            step=completed_step,
        )

    inherited = support._run(ref="task_late_history", key="late_history").model_copy(
        update={
            "metadata": {
                "history": [{"role": "assistant", "text": "迟到历史内容"}],
                "inherited_bindings": [_SOURCE_BINDING.dump_python(old, mode="json")],
            }
        }
    )
    if commit:
        with pytest.raises(TaskAuthorizationDenied, match="knowledge_source_revoked"):
            await save_late()
        with pytest.raises(TaskAuthorizationDenied, match="knowledge_source_revoked"):
            await store.admit(inherited)
        assert (await store.get(active.owner, active.task_ref)).revision == active.revision
        assert (await store.steps(active.owner, active.task_ref))[-1].result_json is None
    else:
        await save_late()
        assert (await store.admit(inherited)).state is TaskState.QUEUED
    current = replace(old, access_revision=deletion.effect_revision)
    fresh = await _complete_catalog_task(store, current, task_ref="task_current_permission")
    unrelated = replace(old, material_refs=("01991e44-1122-7111-8111-000000000084",))
    other = await _complete_catalog_task(store, unrelated, task_ref="task_unrelated_material")
    if commit:
        async with factory.transaction() as connection:
            await record_knowledge_revocation(connection, replace(deletion, target_kind="cache"))
            await revoke_knowledge_tasks(connection, deletion, observed_at=support._NOW + timedelta(seconds=10))
            assert (require_row(await connection.fetch_one("SELECT count(*) FROM knowledge_revocations")))["count"] == 1
    assert (await store.get(fresh.owner, fresh.task_ref)).result == fresh.result
    assert (await store.get(other.owner, other.task_ref)).result == other.result


@pytest.mark.parametrize("kind", ("space", "source_lineage", "source_version", "knowledge_version"))
async def test_permanent_deletion_cannot_be_bypassed_by_later_access_revision(
    factory: PostgresDatabase, kind: str
) -> None:
    """永久删除的对象不能随无关 ACL 修订恢复；迟到历史必须在真实入库事务中拒绝。"""
    from app.infrastructure.task_store.knowledge_revocations import record_knowledge_revocation

    source = "01991e44-1122-7111-8111-000000000003"
    version = "01991e44-1122-7111-8111-000000000005"
    knowledge_version = "01991e44-1122-7111-8111-000000000006"
    binding = support.source_binding(
        source,
        version_ref=version,
        access_revision=100,
        material_refs=("01991e44-1122-7111-8111-000000000083",),
        knowledge_version_ref=knowledge_version,
    )
    reference = {
        "space": binding.space_ref,
        "source_lineage": source,
        "source_version": version,
        "knowledge_version": knowledge_version,
    }[kind]
    deletion = _knowledge_version_deletion_binding(
        space_ref=binding.space_ref,
        operation_ref="01991e44-1122-7111-8111-000000000080",
        knowledge_version_ref=knowledge_version,
    )
    if kind != "knowledge_version":
        deletion = replace(
            deletion,
            trigger_object_kind=kind,
            trigger_object_ref=reference,
            target_ref=reference,
            effect_kind="committed_access_change",
            change_object_kind="space" if kind == "space" else "source",
            change_object_ref=binding.space_ref if kind == "space" else source,
        )
    async with factory.transaction() as connection:
        await record_knowledge_revocation(connection, deletion)
    inherited = support._run(ref="task_deleted_history", key="deleted_history").model_copy(
        update={
            "metadata": {
                "history": [{"role": "assistant", "text": "已删除资料的迟到历史"}],
                "inherited_bindings": [_SOURCE_BINDING.dump_python(binding, mode="json")],
            }
        }
    )
    with pytest.raises(TaskAuthorizationDenied, match="knowledge_source_revoked"):
        await support._store(factory).admit(inherited)
