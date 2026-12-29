"""以小型真实 PostgreSQL 验证任务事务、竞争、恢复和正文归属，不运行模型或外部服务。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta, timezone
from hashlib import sha256
from typing import Literal

import pytest
from pydantic import JsonValue, TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
from agent_contracts.knowledge.reauthorization import (
    KnowledgeAclPolicyIdentityV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
)
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind
from agent_contracts.runtime.model_configuration import TaskModelBinding, initial_model_generations
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.tasks.models import (
    ResultPayload,
    TaskAnswer,
    TaskAskUser,
    TaskCalculation,
    TaskCallTool,
    TaskObservation,
)
from agent_contracts.tasks.outputs import markdown_output
from agent_contracts.tasks.sources import EvidenceSourceBinding, TaskSourceBinding
from agent_runtime.state import JobStatus, RuntimeJob, RuntimeSnapshot
from app.application.conversation.contracts import ConversationOperationAdmission, StoredConversation
from app.application.tasks.calculator import CalculatorTool
from app.application.tasks.errors import TaskConflict, TaskLeaseLost, TaskNotFound
from app.application.tasks.history import SOURCE_BINDING as _BINDING
from app.application.tasks.models import (
    QUESTION_OUTCOME,
    ExecutionRound,
    TaskQuestionOutcome,
    TaskRun,
    TaskState,
    TaskStep,
)
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.ports import TaskReadGuard
from app.application.tasks.runner import TaskRunner
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import (
    PostgresDatabase,
    PostgresError,
    PostgresRow,
    PostgresTransaction,
    utc_microseconds,
)
from app.infrastructure.postgres.catalog import catalog_fingerprint
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.integration.tasks.row_support import require_row
from tests.integration.tasks.support import (
    _NOW,
    _OWNER,
    AnswerModel,
    _claim,
    _dispatch,
    _finish_step,
    _run,
    _store,
    source_binding,
)

pytestmark = pytest.mark.anyio
_CALL: TypeAdapter[TaskCallTool] = TypeAdapter(TaskCallTool)
_SOURCE_BINDING: TypeAdapter[TaskSourceBinding] = TypeAdapter(TaskSourceBinding)
_SNAPSHOT = TypeAdapter(RuntimeSnapshot)
_OBSERVATION = TypeAdapter(TaskObservation)


@contextmanager
def _metadata_fetches(monkeypatch: pytest.MonkeyPatch, *private_markers: str) -> Iterator[None]:
    """仅在状态操作期间记录真实 SQL 返回值，正文不得跨出数据库边界。"""
    original_one, original_all = PostgresTransaction.fetch_one, PostgresTransaction.fetch_all
    returned: list[object] = []

    async def fetch_one(
        connection: PostgresTransaction, sql: str, params: tuple[object, ...] = (),
    ) -> PostgresRow | None:
        result = await original_one(connection, sql, params)
        returned.append(result)
        return result

    async def fetch_all(
        connection: PostgresTransaction, sql: str, params: tuple[object, ...] = (),
    ) -> list[PostgresRow]:
        result = await original_all(connection, sql, params)
        returned.append(result)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(PostgresTransaction, "fetch_one", fetch_one)
        patch.setattr(PostgresTransaction, "fetch_all", fetch_all)
        yield
    assert returned
    assert all(marker not in repr(returned) for marker in private_markers)


def _runtime_state(run: TaskRun, private_text: str) -> str:
    """建立與受理輪次、共享预算一致的私有原生快照。"""
    snapshot = RuntimeSnapshot(
        root_ref=run.task_ref,
        deadline_unix=run.round.deadline_at.timestamp(),
        limits=run.round.limits,
        jobs=(
            RuntimeJob(
                job_ref=run.task_ref,
                goal=run.goal,
                messages=(ModelMessage(role=MessageRole.USER, content_text=private_text),),
            ),
        ),
        model_calls=run.round.model_calls,
        tool_calls=run.round.tool_calls,
        delegations=run.round.delegation_tasks,
    )
    return _SNAPSHOT.dump_json(snapshot).decode("utf-8")


def _native_call(call_ref: str, tool_ref: str, arguments: dict[str, object]) -> ModelTurn:
    """构造完整的原生 assistant 工具调用轮次。"""
    return ModelTurn(
        message=ModelMessage(
            role=MessageRole.ASSISTANT,
            tool_calls=(
                ToolCall(
                    call_ref=call_ref,
                    tool_ref=tool_ref,
                    arguments_json=json.dumps(arguments, ensure_ascii=False, allow_nan=False),
                ),
            ),
        )
    )


async def _conversation(database: PostgresDatabase, owner: str, reference: str, deleted_at: int | None = None) -> None:
    """通过正式会话受理写入会话和操作准入记录，并按需标记删除时间。"""
    audit = "audit_" + sha256((owner + reference).encode()).hexdigest()[:24]
    store = PostgresConversationStore(database, storage_generation=database.profile.storage_generation)
    await store.add_operation_conversation(
        StoredConversation(
            conversation_id=reference,
            authorization_space_ref=owner,
            context_snapshot_ref="context_test",
            context_snapshot_hash="context_hash_test",
            audit_ref=audit,
            created_at=_NOW,
            updated_at=_NOW,
        ),
        ConversationOperationAdmission(
            audit_ref=audit,
            run_ref="01991e44-1122-7111-8111-000000000001",
            target_digest="sha256:" + "a" * 64,
            scenario_ref="01991e44-1122-7111-8111-000000000002",
            identity_source="workbench",
            principal_id=_OWNER.principal_id,
            auth_session_ref="session_test",
            organization_context_ref="organization_test",
            original_deadline=_NOW + timedelta(minutes=10),
        ),
    )
    if deleted_at is not None:
        async with database.transaction() as connection:
            await connection.execute(
                "UPDATE conversations SET deleted_at=%s WHERE authorization_space_ref=%s AND conversation_id=%s",
                (deleted_at, owner, reference),
            )


async def test_admission_replay_preserves_original_deadline_and_rejects_changed_input(
    factory: PostgresDatabase,
) -> None:
    store = _store(factory)
    original = await store.admit(_run())
    replay = _run(ref="task_other").model_copy(
        update={
            "created_at": _NOW + timedelta(seconds=60),
            "updated_at": _NOW + timedelta(seconds=60),
            "round": original.round.model_copy(
                update={"started_at": _NOW + timedelta(seconds=60), "deadline_at": _NOW + timedelta(seconds=660)}
            ),
        }
    )
    assert await store.admit(replay) == original
    with pytest.raises(TaskConflict):
        await store.admit(replay.model_copy(update={"input_digest": "b" * 64}))
    assert await store.list(_OWNER) == (original,)


async def test_list_selects_latest_created_tasks_before_limit_and_preserves_microseconds(
    factory: PostgresDatabase,
) -> None:
    """真实 SQL 先按创建时刻选最新任务；随机引用、后续更新和其他归属不能改变选页。"""
    store = _store(factory)
    same_second = _NOW + timedelta(seconds=2)
    latest_fraction = same_second + timedelta(microseconds=123999)
    cases = (
        ("task_z", _NOW),
        ("task_y", same_second + timedelta(microseconds=123001)),
        ("task_a", _NOW + timedelta(seconds=3)),
        ("task_b", same_second),
        ("task_c", latest_fraction),
        ("task_d", latest_fraction.astimezone(timezone(timedelta(hours=8)))),
    )
    for ref, created_at in cases:
        proposed = _run(ref=ref, key=ref)
        await store.admit(
            proposed.model_copy(
                update={
                    "created_at": created_at,
                    "updated_at": _NOW + timedelta(seconds=60) if ref == "task_z" else created_at,
                    "round": proposed.round.model_copy(
                        update={"started_at": created_at, "deadline_at": created_at + timedelta(seconds=600)}
                    ),
                }
            )
        )
    from pydantic import ValidationError

    invalid_owner = _OWNER.model_copy(update={"source": "business"})
    with pytest.raises(ValidationError):
        await store.admit(_run(owner=invalid_owner, ref="task_zz_source", key="task_zz_source"))
    for component, value in (("namespace", "other_space"), ("principal_id", "other_user")):
        ref = "task_zz_" + component
        created_at = _NOW + timedelta(seconds=30)
        proposed = _run(owner=_OWNER.model_copy(update={component: value}), ref=ref, key=ref)
        await store.admit(
            proposed.model_copy(
                update={
                    "created_at": created_at,
                    "updated_at": created_at,
                    "round": proposed.round.model_copy(
                        update={"started_at": created_at, "deadline_at": created_at + timedelta(seconds=600)}
                    ),
                }
            )
        )
    expected = ["task_a", "task_d", "task_c", "task_y", "task_b", "task_z"]
    for limit in (1, 3, 100):
        listed = await store.list(_OWNER, limit)
        assert [run.task_ref for run in listed] == expected[:limit]
        assert all(run.owner == _OWNER for run in listed)
    assert [run.task_ref for run in await store.list(_OWNER, 3)] == expected[:3]
    assert [run.task_ref for run in await store.list(_OWNER, 3, before_task_ref=expected[2])] == expected[3:]
    assert await store.list(_OWNER, 3, before_task_ref=expected[-1]) == ()
    with pytest.raises(TaskNotFound):
        await store.list(_OWNER, 3, before_task_ref="task_zz_namespace")


async def test_task_directory_reads_use_native_indexes(
    factory: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实目录 SQL 保留索引顺序及游标范围；不借 Python 逐行转换排序。"""
    store = _store(factory)
    await _conversation(factory, _OWNER.namespace, "conversation_indexed")
    refs = ("task_indexed_问", "task_indexed_1", "task_indexed_🧭", "task_indexed_10")
    for number, ref in enumerate(refs):
        await store.admit(
            _run(ref=ref, key=f"request_{number}").model_copy(
                update={"metadata": {"conversation_id": "conversation_indexed"}}
            )
        )
    queries: list[tuple[str, tuple[object, ...]]] = []
    fetch_all = PostgresTransaction.fetch_all

    async def measured(connection: PostgresTransaction, sql: str, params: tuple[object, ...] = ()) -> list[PostgresRow]:
        if sql.lstrip().startswith("SELECT") and "FROM agent_tasks t" in sql and " LIMIT " in sql:
            queries.append((sql, params))
        return await fetch_all(connection, sql, params)

    monkeypatch.setattr(PostgresTransaction, "fetch_all", measured)
    for conversation_id, active_only in (
        (None, False),
        ("conversation_indexed", False),
        ("conversation_indexed", True),
    ):
        queries.clear()
        first = await store.list(_OWNER, 2, conversation_id=conversation_id, active_only=active_only)
        second = await store.list(
            _OWNER, 2, conversation_id=conversation_id, before_task_ref=first[-1].task_ref, active_only=active_only
        )
        assert [run.task_ref for run in (*first, *second)] == sorted(refs, reverse=True)
        assert len(queries) == 2
        async with factory.transaction(read_only=True) as connection:
            await connection.execute("SET LOCAL enable_seqscan = off")
            await connection.execute("SET LOCAL enable_bitmapscan = off")
            for page, (sql, params) in enumerate(queries):
                rows = await connection.fetch_all("EXPLAIN (COSTS OFF) " + sql, params)
                plan = "\n".join(row["QUERY PLAN"] for row in rows)
                assert "Index Scan" in plan and "Sort" not in plan
                assert any(
                    name in plan
                    for name in (
                        "agent_tasks_owner_created",
                        "agent_tasks_conversation_created",
                        "agent_tasks_conversation_active",
                    )
                )
                if page:
                    assert "Index Cond" in plan and " < " in plan


@pytest.mark.parametrize("defect", ("missing", "altered", "unknown"))
async def test_schema_startup_rejects_index_drift_without_repair(
    factory: PostgresDatabase, postgres_admin_database: PostgresDatabase, defect: str
) -> None:
    """运行身份只核验结构；缺失、变形和多余索引均失败关闭且不修改业务记录。"""
    store = _store(factory)
    original = await store.admit(_run())
    await postgres_admin_database.astart()
    try:
        async with postgres_admin_database.transaction() as connection:
            if defect != "unknown":
                await connection.execute("DROP INDEX app_core.agent_tasks_owner_created")
            if defect == "altered":
                await connection.execute("CREATE INDEX agent_tasks_owner_created ON app_core.agent_tasks(state)")
            if defect == "unknown":
                await connection.execute("CREATE INDEX unowned_task_index ON app_core.agent_tasks(state)")
            before = await catalog_fingerprint(connection, "app_core")
        with pytest.raises(PostgresError):
            await store.astart()
        async with postgres_admin_database.transaction(read_only=True) as connection:
            assert await catalog_fingerprint(connection, "app_core") == before
        assert await store.get(_OWNER, original.task_ref) == original
    finally:
        await postgres_admin_database.aclose()


async def test_index_maintenance_failure_rolls_back_all_ddl(
    factory: PostgresDatabase, postgres_admin_database: PostgresDatabase
) -> None:
    """原生事务内第二步故障回滚第一个索引删除，业务数据和安装身份均保持不变。"""
    store = _store(factory)
    original = await store.admit(_run())
    await postgres_admin_database.astart()
    try:
        with pytest.raises(RuntimeError, match="controlled_index_failure"):
            async with postgres_admin_database.transaction() as connection:
                await connection.execute("DROP INDEX app_core.agent_tasks_owner_created")
                raise RuntimeError("controlled_index_failure")
        await store.astart()
        with pytest.raises(PostgresError):
            async with factory.transaction() as connection:
                await connection.execute("DROP INDEX app_core.agent_tasks_owner_created")
        await store.astart()
        assert await store.get(_OWNER, original.task_ref) == original
    finally:
        await postgres_admin_database.aclose()


async def test_owner_list_excludes_soft_deleted_conversation_tasks(factory: PostgresDatabase) -> None:
    """关联会话删除后阻断公开进度和正文，内部追溯及取消仍保留原任务。"""
    store = _store(factory)
    # 会话助手自行提交事务，外层空事务会占用连接并触发空闲超时。
    for values in [
        (_OWNER.namespace, "conversation_removed", None),
        (_OWNER.namespace, "conversation_kept", None),
        ("other_namespace", "conversation_kept", utc_microseconds(_NOW)),
    ]:
        await _conversation(factory, *values)
    for ref, conversation_id in (("task_removed", "conversation_removed"), ("task_kept", "conversation_kept")):
        await store.admit(_run(ref=ref, key=ref).model_copy(update={"metadata": {"conversation_id": conversation_id}}))
    inspected, bindings = await store.inspect_sources(_OWNER, "task_removed")
    guard = TaskReadGuard.capture(inspected, bindings)
    async with factory.transaction() as connection:
        await connection.execute(
            "UPDATE conversations SET deleted_at=%s WHERE authorization_space_ref=%s AND conversation_id=%s",
            (utc_microseconds(_NOW), _OWNER.namespace, "conversation_removed"),
        )
    assert [run.task_ref for run in await store.list(_OWNER)] == ["task_kept"]
    assert [run.task_ref for run in await store.list(_OWNER, conversation_id="conversation_kept")] == ["task_kept"]
    assert [
        run.task_ref for run in await store.list(_OWNER, conversation_id="conversation_kept", active_only=True)
    ] == ["task_kept"]
    with pytest.raises(TaskNotFound):
        await store.list(_OWNER, before_task_ref="task_removed")
    with pytest.raises(TaskNotFound):
        await store.list(_OWNER, conversation_id="conversation_removed", before_task_ref="task_kept")
    for read in (
        lambda: store.inspect_sources(_OWNER, "task_removed"),
        lambda: store.inspect_progress(_OWNER, "task_removed"),
        lambda: store.read_authorized(guard),
        lambda: store.read_round_authorized(guard, 1),
        lambda: store.steps_authorized(guard),
    ):
        with pytest.raises(TaskNotFound):
            await read()
    assert (await store.inspect_progress(_OWNER, "task_kept"))[0].task_ref == "task_kept"
    await store.admit(
        _run(ref="task_earlier", key="task_earlier").model_copy(
            update={
                "metadata": {"conversation_id": "conversation_kept"},
                "created_at": _NOW - timedelta(seconds=1),
                "updated_at": _NOW - timedelta(seconds=1),
                "round": _run().round.model_copy(
                    update={"started_at": _NOW - timedelta(seconds=1), "deadline_at": _NOW + timedelta(seconds=599)}
                ),
            }
        )
    )
    kept = await store.get(_OWNER, "task_kept")
    await store.control(_OWNER, kept.task_ref, expected_revision=kept.revision, action="cancel", now=_NOW)
    assert [
        run.task_ref
        for run in await store.list(
            _OWNER, conversation_id="conversation_kept", before_task_ref=kept.task_ref, active_only=True
        )
    ] == ["task_earlier"]
    assert [
        run.task_ref for run in await store.list(_OWNER, conversation_id="conversation_kept", active_only=True)
    ] == ["task_earlier"]
    assert (await store.get(_OWNER, "task_removed")).task_ref == "task_removed"
    assert [run.task_ref for run in await store.conversation_candidates(_OWNER, "conversation_removed")] == [
        "task_removed"
    ]
    async with factory.transaction() as connection:
        await connection.execute(
            "DELETE FROM conversations WHERE authorization_space_ref=%s AND conversation_id=%s",
            (_OWNER.namespace, "conversation_removed"),
        )
    assert [run.task_ref for run in await store.list(_OWNER)] == ["task_kept", "task_earlier"]
    with pytest.raises(TaskNotFound):
        await store.inspect_progress(_OWNER, "task_removed")
    await _conversation(factory, _OWNER.namespace, "missing_conversation")
    await store.admit(
        _run(ref="task_orphan", key="task_orphan").model_copy(
            update={"metadata": {"conversation_id": "missing_conversation"}}
        )
    )
    async with factory.transaction() as connection:
        await connection.execute(
            "DELETE FROM conversations WHERE authorization_space_ref=%s AND conversation_id=%s",
            (_OWNER.namespace, "missing_conversation"),
        )
    assert [run.task_ref for run in await store.list(_OWNER)] == ["task_kept", "task_earlier"]
    assert [run.task_ref for run in await store.conversation_candidates(_OWNER, "missing_conversation")] == [
        "task_orphan"
    ]
    with pytest.raises(TaskNotFound):
        await store.inspect_progress(_OWNER, "task_orphan")


async def test_history_candidates_select_recent_content_before_limit(factory: PostgresDatabase) -> None:
    """上下文候选依照真实更新时间，先排除消息代表轮与空轮，并保持归属和会话可见性。"""
    store = _store(factory)
    other_owner = _OWNER.model_copy(update={"principal_id": "other_user"})
    conversation_id = "conversation_history"
    async with factory.transaction() as connection:
        await _conversation(factory, _OWNER.namespace, conversation_id)
    cases = (
        ("task_old", _OWNER, _NOW, _NOW + timedelta(seconds=4, microseconds=123999)),
        ("task_new", _OWNER, _NOW + timedelta(seconds=2), _NOW + timedelta(seconds=4, microseconds=123001)),
        ("task_represented", _OWNER, _NOW + timedelta(seconds=3), _NOW + timedelta(seconds=5)),
        ("task_foreign", other_owner, _NOW + timedelta(seconds=4), _NOW + timedelta(seconds=6)),
    )
    for ref, owner, created_at, completed_at in cases:
        proposed = _run(ref=ref, key=ref, owner=owner)
        admitted = await store.admit(
            proposed.model_copy(
                update={
                    "created_at": created_at,
                    "updated_at": created_at,
                    "metadata": {"conversation_id": conversation_id},
                    "round": proposed.round.model_copy(
                        update={"started_at": created_at, "deadline_at": created_at + timedelta(seconds=600)}
                    ),
                }
            )
        )
        claimed = await store.claim(
            owner,
            ref,
            expected_revision=admitted.revision,
            claim_ref="claim_" + ref,
            now=created_at + timedelta(seconds=1),
            lease_expires_at=created_at + timedelta(seconds=60),
        )
        await store.save(
            claimed.model_copy(
                update={
                    "state": TaskState.COMPLETED,
                    "result": TaskAnswer(outputs=(markdown_output(ref),), citations=(), limitations=()),
                    "claim_ref": None,
                    "lease_expires_at": None,
                    "updated_at": completed_at.astimezone(timezone(timedelta(hours=8)))
                    if ref == "task_old"
                    else completed_at,
                }
            ),
            expected_revision=claimed.revision,
            claim_ref=claimed.claim_ref,
        )
    empty_created = _NOW + timedelta(seconds=7)
    proposed_empty = _run(ref="task_empty", key="task_empty")
    await store.admit(
        proposed_empty.model_copy(
            update={
                "metadata": {"conversation_id": conversation_id},
                "created_at": empty_created,
                "updated_at": empty_created,
                "round": proposed_empty.round.model_copy(
                    update={"started_at": empty_created, "deadline_at": empty_created + timedelta(seconds=600)}
                ),
            }
        )
    )
    excluded = (("task_represented", 1),)
    assert [
        run.task_ref
        for run in await store.history_candidates(_OWNER, conversation_id, limit=1, excluded_rounds=excluded)
    ] == ["task_old"]
    candidates = await store.history_candidates(_OWNER, conversation_id, limit=2, excluded_rounds=excluded)
    assert [run.task_ref for run in candidates] == ["task_old", "task_new"]
    assert all(run.result is None and run.question is None for run in candidates)
    assert [
        run.task_ref
        for run in await store.history_candidates(
            _OWNER, conversation_id, limit=1, excluded_rounds=(("task_represented", 2),)
        )
    ] == ["task_represented"]
    async with factory.transaction() as connection:
        await connection.execute(
            "UPDATE conversations SET deleted_at=%s WHERE conversation_id=%s", (utc_microseconds(_NOW), conversation_id)
        )
    assert await store.history_candidates(_OWNER, conversation_id, limit=2) == ()


async def test_task_progress_reads_latest_safe_event_without_history_list(factory: PostgresDatabase) -> None:
    """聊天卡只附带当前轮最新安全事件，详情仍保留有界事件列表。"""
    model_binding = TaskModelBinding(
        "test-model", "vllm_chat_http_v1", "model_config_progress", "model_resource_progress", 300.0, 1.0,
        revision=7, generation=initial_model_generations()[2],
    )
    store = _store(factory)
    await _conversation(factory, _OWNER.namespace, "conversation_progress")
    admitted = await store.admit(
        _run(ref="task_progress", key="request_progress").model_copy(
            update={"metadata": {"conversation_id": "conversation_progress"}, "model_binding": model_binding}
        )
    )
    claimed = await store.claim(
        _OWNER,
        admitted.task_ref,
        expected_revision=admitted.revision,
        claim_ref="claim_progress",
        now=_NOW + timedelta(seconds=1),
        lease_expires_at=_NOW + timedelta(seconds=60),
    )
    moment = claimed.updated_at + timedelta(seconds=1)
    validation = TaskStep(task_ref=claimed.task_ref, round_number=claimed.round.number, sequence=1,
        step_ref="step_validation", kind="validation", state="dispatched", created_at=moment,
        updated_at=moment, input_json="{}")
    advanced = await store.save(claimed.model_copy(update={"updated_at": moment}),
        expected_revision=claimed.revision, claim_ref=claimed.claim_ref, step=validation)
    full, events = await store.inspect_progress(_OWNER, advanced.task_ref)
    compact, none = await store.inspect_progress(_OWNER, advanced.task_ref, include_events=False)
    assert full == compact
    assert len(events) == 1
    assert none == ()
    assert compact.latest_event == events[-1]
    assert compact.latest_event.kind == "validation" and compact.latest_event.state == "dispatched"
    assert compact.revision == advanced.revision
    assert compact.model_binding == model_binding


async def test_concurrent_claim_has_one_winner_across_store_instances(factory: PostgresDatabase) -> None:
    first, second = (_store(factory), _store(factory))
    run = await first.admit(_run())
    barrier = asyncio.Barrier(2)

    async def claim(store: PostgresTaskStore, claim_ref: str) -> TaskRun | None:
        await asyncio.wait_for(barrier.wait(), timeout=5)
        try:
            return await store.claim(
                _OWNER,
                run.task_ref,
                expected_revision=1,
                claim_ref=claim_ref,
                now=_NOW + timedelta(seconds=1),
                lease_expires_at=_NOW + timedelta(seconds=60),
            )
        except TaskConflict:
            return None

    results = await asyncio.gather(claim(first, "claim_first"), claim(second, "claim_second"))
    winners = tuple(result for result in results if result is not None)
    assert len(winners) == 1
    assert await first.get(_OWNER, run.task_ref) == winners[0]
    assert winners[0].revision == 2
    winner = winners[0]
    assert winner.claim_ref is not None
    with pytest.raises(TaskConflict):
        await first.renew_execution(_OWNER, run.task_ref, expected_revision=run.revision,
                                    claim_ref=winner.claim_ref, now=winner.updated_at, reason=None)
    losing_claim = "claim_second" if winner.claim_ref == "claim_first" else "claim_first"
    with pytest.raises(TaskLeaseLost):
        await second.renew_execution(_OWNER, run.task_ref, expected_revision=winner.revision,
                                     claim_ref=losing_claim, now=winner.updated_at, reason=None)
    assert await first.get(_OWNER, run.task_ref) == winner


async def test_step_failure_rolls_back_task_revision_and_result_is_immutable(factory: PostgresDatabase) -> None:
    store = _store(factory)
    claimed = await _claim(store)
    current, step = await _dispatch(store, claimed)
    current, completed = await _finish_step(store, current, step)
    changed = current.model_copy(update={"updated_at": current.updated_at + timedelta(seconds=1)})
    with pytest.raises(TaskConflict, match="task_step_initial_record_invalid"):
        await store.save(
            changed, expected_revision=current.revision, claim_ref=current.claim_ref,
            step=completed.model_copy(update={"sequence": 2, "step_ref": "step_without_dispatch"}),
        )
    replacement = replace(_OBSERVATION.validate_json(completed.result_json or ""), text="替换原结果")
    with pytest.raises(TaskConflict, match="task_step_result_immutable"):
        await store.save(
            changed,
            expected_revision=current.revision,
            claim_ref=current.claim_ref,
            step=completed.model_copy(update={"result_json": _OBSERVATION.dump_json(replacement).decode("utf-8")}),
        )
    assert await store.get(_OWNER, current.task_ref) == current
    assert await store.steps(_OWNER, current.task_ref) == (completed,)
    validation = TaskStep(task_ref=current.task_ref, round_number=current.round.number, sequence=2,
        step_ref="step_validation", kind="validation", state="dispatched", created_at=changed.updated_at,
        updated_at=changed.updated_at, input_json="{}")
    current = await store.save(changed, expected_revision=current.revision,
                               claim_ref=current.claim_ref, step=validation)
    assert await store.steps(_OWNER, current.task_ref) == (completed, validation)
    validated = validation.model_copy(update={"state": "completed", "result_json": TypeAdapter(TaskAnswer).dump_json(
        TaskAnswer(outputs=(markdown_output("已核验"),), citations=(), limitations=())).decode()})
    current = await store.save(current, expected_revision=current.revision, claim_ref=current.claim_ref, step=validated)
    assert await store.steps(_OWNER, current.task_ref) == (completed, validated)
    with pytest.raises(TaskConflict, match="task_step_result_immutable"):
        await store.save(current, expected_revision=current.revision, claim_ref=current.claim_ref,
            step=validated.model_copy(update={"result_json": '{"answer":"替换结果"}'}))
    assert await store.get(_OWNER, current.task_ref) == current


async def test_cancel_and_complete_compete_for_one_terminal_revision(factory: PostgresDatabase) -> None:
    store = _store(factory)
    run = await _claim(store)
    barrier = asyncio.Barrier(2)
    moment = _NOW + timedelta(seconds=2)

    async def cancel() -> TaskRun | None:
        await asyncio.wait_for(barrier.wait(), timeout=5)
        try:
            return await store.control(
                _OWNER, run.task_ref, expected_revision=run.revision, action="cancel", now=moment
            )
        except TaskConflict:
            return None

    async def complete() -> TaskRun | None:
        await asyncio.wait_for(barrier.wait(), timeout=5)
        try:
            return await _store(factory).save(
                run.model_copy(
                    update={
                        "state": TaskState.COMPLETED,
                        "claim_ref": None,
                        "lease_expires_at": None,
                        "result": TaskAnswer(outputs=(markdown_output("完成"),), citations=(), limitations=()),
                        "updated_at": moment,
                    }
                ),
                expected_revision=run.revision,
                claim_ref=run.claim_ref,
            )
        except TaskConflict:
            return None

    results = await asyncio.gather(cancel(), complete())
    assert sum(item is not None for item in results) == 1
    final = await store.get(_OWNER, run.task_ref)
    assert final.state in {TaskState.COMPLETED, TaskState.CANCELLED}
    assert final.revision == run.revision + 1 and final.claim_ref is None


@pytest.mark.parametrize(
    ("kind", "dispatch", "expected_step_state", "expected_error"),
    (
        ("tool", None, "unknown", "result_unknown"),
        ("validation", None, "unknown", "result_unknown"),
        ("model", None, "completed", "model_not_dispatched"),
        (
            "model",
            ExternalCallDispatch(ExternalCallKind.MODEL, "call_unknown", "a" * 64),
            "unknown",
            "model_result_unknown",
        ),
    ),
)
async def test_recovery_closes_unadopted_attempt_from_dispatch_evidence(
    factory: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    kind: Literal["model", "tool", "validation"],
    dispatch: ExternalCallDispatch | None,
    expected_step_state: str,
    expected_error: str,
) -> None:
    """恢复以外呼登记区分未调用模型、结果未知模型及未采用的工具或核验结果。"""
    store = _store(factory)
    current = await _claim(store)
    moment = current.updated_at + timedelta(seconds=1)
    step_ref = "step_recovery_" + kind
    step = TaskStep(
        task_ref=current.task_ref,
        round_number=current.round.number,
        sequence=1,
        step_ref=step_ref,
        kind=kind,
        state="dispatched",
        created_at=moment,
        updated_at=moment,
        input_json=(_CALL.dump_json(TaskCallTool(tool_ref="knowledge.search",
                                               arguments={"query": "private_recovery_step"})).decode()
                    if kind == "tool" else "{}" if kind == "validation" else '{"text":"private_recovery_step"}'),
        dispatches=(),
    )
    budget_field = "tool_calls" if kind == "tool" else "model_calls"
    budget_updates = {} if kind == "validation" else {budget_field: getattr(current.round, budget_field) + 1}
    changed = current.model_copy(
        update={"updated_at": moment, "round": current.round.model_copy(update=budget_updates)}
    )
    private_state = _runtime_state(changed, "private_recovery_runtime")
    changed = changed.model_copy(update={"runtime_state": private_state})
    current = await store.save(changed, expected_revision=current.revision, claim_ref=current.claim_ref, step=step)
    if dispatch is not None:
        step = step.model_copy(update={"dispatches": (dispatch,), "updated_at": current.updated_at})
        current = await store.save(current, expected_revision=current.revision, claim_ref=current.claim_ref, step=step)
    with _metadata_fetches(monkeypatch, "private_recovery_step", "private_recovery_runtime"):
        recovered = await _store(factory).recover(_OWNER, current.task_ref, now=_NOW + timedelta(seconds=61))
    assert recovered.state is TaskState.QUEUED and recovered.reason is None
    assert recovered.round == current.round and recovered.claim_ref is None
    assert (await store.get(_OWNER, current.task_ref)).runtime_state == private_state
    journal = await store.steps(_OWNER, current.task_ref)
    assert len(journal) == 1 and journal[0].state == expected_step_state
    assert journal[0].error_code == expected_error and journal[0].step_ref == step_ref
    assert journal[0].input_json == step.input_json
    assert journal[0].dispatches == (() if dispatch is None else (dispatch,))
    with _metadata_fetches(monkeypatch, "private_recovery_step", "private_recovery_runtime"):
        assert await store.recover(_OWNER, current.task_ref, now=_NOW + timedelta(seconds=62)) == recovered
    with pytest.raises((TaskConflict, TaskLeaseLost)):
        await store.save(current, expected_revision=current.revision, claim_ref=current.claim_ref)


async def test_completed_step_survives_recovery_without_regeneration(factory: PostgresDatabase) -> None:
    store = _store(factory)
    current, step = await _dispatch(store, await _claim(store))
    current, completed = await _finish_step(store, current, step)
    validation = TaskStep(
        task_ref=current.task_ref, round_number=current.round.number, sequence=2, step_ref="step_validation",
        kind="validation", state="completed", created_at=current.updated_at, updated_at=current.updated_at,
        input_json="{}", result_json=TypeAdapter(TaskAskUser).dump_json(TaskAskUser(question="请确认范围。")).decode(),
    )
    current = await store.save(
        current, expected_revision=current.revision, claim_ref=current.claim_ref, step=validation,
    )
    recovered = await store.recover(_OWNER, current.task_ref, now=_NOW + timedelta(seconds=61))
    assert recovered.state is TaskState.QUEUED
    assert recovered.round == current.round
    assert await _store(factory).steps(_OWNER, current.task_ref) == (completed, validation)


async def test_actual_store_time_rejects_a_result_with_stale_caller_time(factory: PostgresDatabase) -> None:
    run = await _claim(_store(factory))
    late_store = PostgresTaskStore(factory, clock=lambda: _NOW + timedelta(seconds=61))
    stale_result = run.model_copy(update={"updated_at": _NOW + timedelta(seconds=2)})
    with pytest.raises(TaskLeaseLost):
        await late_store.save(stale_result, expected_revision=run.revision, claim_ref=run.claim_ref)
    assert run.claim_ref is not None
    with pytest.raises(TaskLeaseLost):
        await late_store.renew_execution(_OWNER, run.task_ref, expected_revision=run.revision,
                                         claim_ref=run.claim_ref, now=stale_result.updated_at, reason=None)
    assert await _store(factory).get(_OWNER, run.task_ref) == run


async def test_save_cannot_reset_round_deadline_or_consumed_budget(factory: PostgresDatabase) -> None:
    store = _store(factory)
    run = await _claim(store)
    moved = run.round.model_copy(
        update={"started_at": _NOW + timedelta(seconds=1), "deadline_at": _NOW + timedelta(seconds=601)}
    )
    with pytest.raises(TaskConflict):
        await store.save(
            run.model_copy(update={"round": moved}), expected_revision=run.revision, claim_ref=run.claim_ref
        )
    charged = await store.save(
        run.model_copy(update={"round": run.round.model_copy(update={"model_calls": 1})}),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
    )
    with pytest.raises(TaskConflict):
        await store.save(
            charged.model_copy(update={"round": charged.round.model_copy(update={"model_calls": 0})}),
            expected_revision=charged.revision,
            claim_ref=charged.claim_ref,
        )
    assert await store.get(_OWNER, run.task_ref) == charged


async def test_owner_limits_metadata_bindings_results_and_control(factory: PostgresDatabase) -> None:
    store = _store(factory)
    current, step = await _dispatch(store, await _claim(store))
    current, _ = await _finish_step(store, current, step)
    other = _OWNER.model_copy(update={"namespace": "other_namespace"})
    assert await store.list(other) == ()
    for read in (store.get, store.inspect, store.inspect_sources, store.bindings, store.steps):
        with pytest.raises(TaskNotFound):
            await read(other, current.task_ref)
    with pytest.raises(TaskNotFound):
        await store.control(other, current.task_ref, expected_revision=current.revision, action="cancel", now=_NOW)
    assert await store.bindings(_OWNER, current.task_ref) == (source_binding(),)


async def test_source_inspection_preserves_revision_without_loading_derived_body(factory: PostgresDatabase) -> None:
    """同事务元数据与来源属于实际已完成观察，结果和历史正文仍留在库中。"""
    store = _store(factory)
    run, step = await _dispatch(store, await _claim(store))
    run, _ = await _finish_step(store, run, step)
    final = await store.save(
        run.model_copy(
            update={
                "state": TaskState.COMPLETED,
                "result": TaskAnswer(outputs=(markdown_output("原观察派生结论"),), citations=(), limitations=()),
                "claim_ref": None,
                "lease_expires_at": None,
                "updated_at": run.updated_at + timedelta(seconds=1),
            }
        ),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
    )
    metadata, bindings = await store.inspect_sources(_OWNER, run.task_ref)
    assert metadata.revision == final.revision and metadata.result is None and (metadata.question is None)
    assert metadata.runtime_state is None
    assert bindings == (source_binding(),)
    assert await store.get(_OWNER, run.task_ref, expected_revision=metadata.revision) == final


async def test_metadata_projection_excludes_result_before_permission_check(factory: PostgresDatabase) -> None:
    store = _store(factory)
    run = await _claim(store)
    final = await store.save(
        run.model_copy(
            update={
                "state": TaskState.COMPLETED,
                "result": TaskAnswer(outputs=(markdown_output("合成资料派生答案"),), citations=(), limitations=()),
                "claim_ref": None,
                "lease_expires_at": None,
                "updated_at": _NOW + timedelta(seconds=2),
            }
        ),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
    )
    assert await store.get(_OWNER, run.task_ref) == final
    assert (await store.inspect(_OWNER, run.task_ref)).result is None
    assert (await store.list(_OWNER))[0].result is None
    inspected, bindings = await store.inspect_sources(_OWNER, run.task_ref)
    guard = TaskReadGuard.capture(inspected, bindings)
    assert (await store.round_metadata_authorized(guard, 1)).result is None
    assert (await store.read_round_authorized(guard, 1))[1].result == final.result
    with pytest.raises(TaskNotFound):
        await store.round_metadata_authorized(guard, 2)
    assert (await store.admit(_run(ref="task_retry"))).result is None


async def test_authorized_read_window_rejects_observations_added_after_inspection(factory: PostgresDatabase) -> None:
    store = _store(factory)
    current = await _claim(store)
    inspected = await store.inspect(_OWNER, current.task_ref)
    assert await store.bindings(_OWNER, current.task_ref) == ()
    current, step = await _dispatch(store, current)
    current, _ = await _finish_step(store, current, step)
    for read in (store.get, store.steps):
        with pytest.raises(TaskConflict):
            await read(_OWNER, current.task_ref, expected_revision=inspected.revision)
    assert await store.get(_OWNER, current.task_ref, expected_revision=current.revision) == current
    assert len(await store.steps(_OWNER, current.task_ref, expected_revision=current.revision)) == 1


async def test_round_read_authorizes_prior_sources_without_consuming_later_rounds(factory: PostgresDatabase) -> None:
    """续轮可采用此前观察；历史轮不能依赖未来来源，窄许可也不能读取后续正文或完整日志。"""
    store = _store(factory)
    current, first = await _dispatch(store, await _claim(store))
    current, first = await _finish_step(store, current, first)
    waiting = await store.control(
        _OWNER,
        current.task_ref,
        expected_revision=current.revision,
        action="wait",
        now=current.updated_at,
        reason="reauthorization_unavailable",
    )
    next_round = ExecutionRound(
        time_calibration=TimeCalibrationSnapshot(),
        number=2, started_at=current.updated_at, deadline_at=current.updated_at + timedelta(seconds=600)
    )
    queued = await store.control(
        _OWNER,
        current.task_ref,
        expected_revision=waiting.revision,
        action="continue",
        now=next_round.started_at,
        new_round=next_round,
    )
    current = await store.claim(
        _OWNER,
        queued.task_ref,
        expected_revision=queued.revision,
        claim_ref="claim_second",
        now=queued.updated_at,
        lease_expires_at=queued.updated_at + timedelta(seconds=60),
    )
    inspected, bindings = await store.inspect_sources(_OWNER, current.task_ref, through_round=1)
    guard = TaskReadGuard.capture(inspected, bindings, through_round=1)
    assert bindings == (source_binding(),)
    later = TaskObservation(
        tool_ref="knowledge.search",
        status="success",
        text="后续轮原文",
        source_bindings=(source_binding("later_source"),),
    )
    current, step = await _dispatch(store, current, sequence=first.sequence + 1)
    current, step = await _finish_step(store, current, step, later)
    assert (await store.round_metadata_authorized(guard, 1)).round.number == 2
    assert (await store.read_round_authorized(guard, 1))[1].round_number == 1
    assert (await store.inspect_sources(_OWNER, current.task_ref, through_round=2))[1] == (
        *bindings,
        *later.source_bindings,
    )
    assert await store.citation_bindings_authorized(guard, (first.step_ref, step.step_ref)) == {
        first.step_ref: bindings
    }
    for read in (
        lambda: store.read_authorized(guard),
        lambda: store.steps_authorized(guard),
        lambda: store.read_round_authorized(guard, 2),
        lambda: store.round_snapshot_authorized(guard, 2),
        lambda: store.round_metadata_authorized(guard, 2),
    ):
        with pytest.raises(TaskConflict, match="scope_mismatch"):
            await read()
    revoked = await store.control(
        _OWNER,
        current.task_ref,
        expected_revision=(await store.inspect(_OWNER, current.task_ref)).revision,
        action="revoke",
        now=current.updated_at,
    )
    assert revoked.state is TaskState.REVOKED
    with pytest.raises(TaskConflict, match="revoked"):
        await store.read_round_authorized(guard, 1)


async def test_binding_decode_reuses_only_identical_inputs_within_one_read(
    factory: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重复来源每次短读只校验一次；下一次读取重新核验，改动或损坏编码不能命中旧结果。"""
    store = _store(factory)
    current, step = await _dispatch(store, await _claim(store))
    binding = source_binding()
    observation = TaskObservation(
        tool_ref="knowledge.search", status="success", text="合成资料原文", source_bindings=(binding,) * 32
    )
    moment = current.updated_at + timedelta(seconds=1)
    completed = step.model_copy(
        update={"state": "completed", "updated_at": moment, "result_json": _OBSERVATION.dump_json(observation).decode()}
    )
    await store.save(
        current.model_copy(update={"updated_at": moment}),
        expected_revision=current.revision,
        claim_ref=current.claim_ref,
        step=completed,
    )
    original = _BINDING.validate_json
    calls: list[object] = []

    def validate(value: str, *, strict: bool) -> TaskSourceBinding:
        """测试替身：记录解码次数，仍委托真实来源合同执行完整校验。"""
        calls.append(value)
        return original(value, strict=strict)

    monkeypatch.setattr(_BINDING, "validate_json", validate)
    assert await store.bindings(_OWNER, current.task_ref) == (binding,) * 32 and len(calls) == 1
    assert await store.bindings(_OWNER, current.task_ref) == (binding,) * 32 and len(calls) == 2
    payload = completed.model_dump(mode="json")
    receipt = json.loads(payload["result_json"])
    bindings = receipt.pop("source_bindings")
    invalid = {"kind": "document", "authority_json": "{}", "range_inventory": []}
    for damaged in ({**receipt, "source_bindings": [*bindings[:-1], invalid]},
                    receipt, {**receipt, "source_bindings": dumps_canonical_json(bindings)}):
        payload["result_json"] = dumps_canonical_json(damaged)
        async with factory.transaction() as connection:
            await connection.execute(
                "UPDATE agent_task_steps SET step_json=%s WHERE task_ref=%s AND sequence=1",
                (dumps_canonical_json(payload), current.task_ref),
            )
        with pytest.raises(RuntimeError, match="task_source_bindings_invalid"):
            await store.bindings(_OWNER, current.task_ref)
    assert len(calls) == 4
    guard = TaskReadGuard.capture(await store.inspect(_OWNER, current.task_ref), observation.source_bindings)
    for corruption, read in (
        ("missing_result", lambda: store.inspect_sources(_OWNER, current.task_ref)),
        ("null_result", lambda: store.read_round_authorized(guard, 1)),
        ("duplicate_step", lambda: store.citation_bindings_authorized(guard, (step.step_ref,))),
        ("duplicate_result", lambda: store.bindings(_OWNER, current.task_ref)),
    ):
        damaged_step = completed.model_dump(mode="json")
        if corruption == "missing_result":
            damaged_step.pop("result_json")
        elif corruption == "null_result":
            damaged_step["result_json"] = None
        elif corruption == "duplicate_result":
            damaged_step["result_json"] = (completed.result_json or "{}")[:-1] + ',"source_bindings":[]}'
        raw = dumps_canonical_json(damaged_step)
        if corruption == "duplicate_step":
            raw = raw[:-1] + ',"result_json":null}'
        async with factory.transaction() as connection:
            await connection.execute(
                "UPDATE agent_task_steps SET step_json=%s WHERE task_ref=%s AND sequence=1", (raw, current.task_ref)
            )
        with (_metadata_fetches(monkeypatch, observation.text),
              pytest.raises(RuntimeError, match="task_snapshot_invalid")):
            await read()
    payload["result_json"] = _OBSERVATION.dump_json(replace(observation, source_bindings=())).decode()
    async with factory.transaction() as connection:
        await connection.execute(
            "UPDATE agent_task_steps SET step_json=%s WHERE task_ref=%s AND sequence=1",
            (dumps_canonical_json(payload), current.task_ref),
        )
    assert await store.bindings(_OWNER, current.task_ref) == ()
    guard = TaskReadGuard.capture(await store.inspect(_OWNER, current.task_ref), ())
    assert await store.citation_bindings_authorized(guard, (step.step_ref,)) == {step.step_ref: ()}
    await store.control(_OWNER, current.task_ref, expected_revision=guard.inspected.revision,
                        action="revoke", now=moment)
    assert await store.bindings(_OWNER, current.task_ref) == ()


async def test_authorized_read_guard_ignores_progress_but_rejects_source_changes(factory: PostgresDatabase) -> None:
    """进度 revision 可变；新观察来源必须使旧授权窗口失效。"""
    store = _store(factory)
    current = await _claim(store)
    inspected, bindings = await store.inspect_sources(_OWNER, current.task_ref)
    guard = TaskReadGuard.capture(inspected, bindings)
    progressed = await store.save(
        current.model_copy(
            update={
                "updated_at": current.updated_at + timedelta(seconds=1),
                "round": current.round.model_copy(update={"model_calls": current.round.model_calls + 1}),
            }
        ),
        expected_revision=current.revision,
        claim_ref=current.claim_ref,
    )
    assert progressed.revision > inspected.revision
    assert await store.read_authorized(guard) == progressed
    assert await store.steps_authorized(guard) == ()
    assert (await store.round_metadata_authorized(guard, 1)).result is None
    dispatched, step = await _dispatch(store, progressed)
    observed, _ = await _finish_step(store, dispatched, step)
    assert await store.bindings(_OWNER, observed.task_ref) == (source_binding(),)
    for read in (
        lambda: store.read_authorized(guard),
        lambda: store.steps_authorized(guard),
        lambda: store.round_snapshot_authorized(guard, 1),
        lambda: store.round_metadata_authorized(guard, 1),
        lambda: store.read_round_authorized(guard, 1),
    ):
        with pytest.raises(TaskConflict, match="authorization_changed"):
            await read()


async def test_authorized_read_guard_ignores_repeated_binding_from_later_observation(factory: PostgresDatabase) -> None:
    """后续计算观察可继承同一来源；重复记录不使并发中的授权读取失效。"""
    store = _store(factory)
    current, first_step = await _dispatch(store, await _claim(store), tool_ref="knowledge.read")
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    material = KnowledgeHistoricalMaterialBindingV1(
        "01940000-0000-7000-8000-000000000010",
        "01940000-0000-7000-8000-000000000020",
        "01940000-0000-7000-8000-000000000030",
        KnowledgeAclPolicyIdentityV1("01940000-0000-7000-8000-000000000040", 1, "sha256:" + "a" * 64),
    )
    target = KnowledgeHistoricalEvidenceBindingV1(
        material, 1, "CIT-01", "01940000-0000-7000-8000-000000000050", "sha256:" + "b" * 64
    )
    binding = EvidenceSourceBinding.from_group(
        KnowledgeDependencyGroupV1(
            scope, "01940000-0000-7000-8000-000000000001", "01940000-0000-7000-8000-000000000002", 1, (target,)
        )
    )
    first_observation = TaskObservation(
        tool_ref="knowledge.read", status="success", text="合成原文", source_bindings=(binding,)
    )
    observed_at = current.updated_at + timedelta(seconds=1)
    first_step = first_step.model_copy(
        update={
            "state": "completed",
            "result_json": _OBSERVATION.dump_json(first_observation).decode("utf-8"),
            "updated_at": observed_at,
        }
    )
    current = await store.save(
        current.model_copy(update={"updated_at": observed_at}),
        expected_revision=current.revision,
        claim_ref=current.claim_ref,
        step=first_step,
    )
    inspected, bindings = await store.inspect_sources(_OWNER, current.task_ref)
    guard = TaskReadGuard.capture(inspected, bindings)
    moment = current.updated_at + timedelta(seconds=1)
    second_step = TaskStep(
        task_ref=current.task_ref,
        round_number=1,
        sequence=2,
        step_ref="step_calculation",
        kind="tool",
        state="dispatched",
        created_at=moment,
        updated_at=moment,
        input_json=_CALL.dump_json(TaskCallTool(tool_ref="calculator.compute")).decode(),
    )
    dispatched = await store.save(
        current.model_copy(
            update={
                "updated_at": moment,
                "round": current.round.model_copy(update={"tool_calls": current.round.tool_calls + 1}),
            }
        ),
        expected_revision=current.revision,
        claim_ref=current.claim_ref,
        step=second_step,
    )
    observed_at = moment + timedelta(seconds=1)
    repeated = TaskObservation(
        tool_ref="calculator.compute", status="success", text="合成计算结果", source_bindings=bindings + bindings
    )
    second_step = second_step.model_copy(
        update={
            "state": "completed",
            "result_json": _OBSERVATION.dump_json(repeated).decode("utf-8"),
            "updated_at": observed_at,
        }
    )
    progressed = await store.save(
        dispatched.model_copy(update={"updated_at": observed_at}),
        expected_revision=dispatched.revision,
        claim_ref=dispatched.claim_ref,
        step=second_step,
    )
    assert await store.bindings(_OWNER, current.task_ref) == bindings + bindings + bindings
    assert await store.read_authorized(guard) == progressed


async def test_revoke_erases_observations_and_delete_cascades_owned_task(factory: PostgresDatabase) -> None:
    store = _store(factory)
    current, step = await _dispatch(store, await _claim(store))
    current, _ = await _finish_step(store, current, step)
    inspected, bindings = await store.inspect_sources(_OWNER, current.task_ref)
    guard = TaskReadGuard.capture(inspected, bindings)
    revoked = await store.control(
        _OWNER, current.task_ref, expected_revision=current.revision, action="revoke", now=_NOW + timedelta(seconds=4)
    )
    assert revoked.state is TaskState.REVOKED and revoked.result is None and (revoked.runtime_state is None)
    assert await store.bindings(_OWNER, current.task_ref) == ()
    revoked_read = await store.read_authorized(guard)
    assert revoked_read.state is TaskState.REVOKED and revoked_read.result is None
    assert revoked_read.question is None and revoked_read.runtime_state is None and (revoked_read.user_inputs == ())
    assert "history" not in revoked_read.metadata
    for read in (
        lambda: store.steps(_OWNER, current.task_ref),
        lambda: store.steps_authorized(guard),
        lambda: store.round_snapshot_authorized(guard, 1),
        lambda: store.read_round_authorized(guard, 1),
    ):
        with pytest.raises(TaskConflict, match="revoked"):
            await read()
    async with factory.transaction() as connection:
        assert "合成资料原文" not in str(
            (require_row(await connection.fetch_one("SELECT step_json FROM agent_task_steps")))["step_json"]
        )
    await store.delete(_OWNER, current.task_ref)
    with pytest.raises(TaskNotFound):
        await store.get(_OWNER, current.task_ref)
    with pytest.raises(TaskNotFound):
        await store.read_authorized(guard)
    async with factory.transaction() as connection:
        assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_task_steps")))["count"] == 0
        assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_task_rounds")))["count"] == 0


async def test_only_explicit_continuation_starts_new_round(factory: PostgresDatabase) -> None:
    store = _store(factory)
    run = await _claim(store)
    question = TaskQuestionOutcome(question="请补充回单。",
                                   report=TaskAnswer(outputs=(markdown_output("已核对合同金额，尚缺回单。"),)))
    question_ref = "step_question_test"
    moment = run.updated_at + timedelta(seconds=1)
    step = TaskStep(
        task_ref=run.task_ref,
        round_number=run.round.number,
        sequence=1,
        step_ref=question_ref,
        kind="validation",
        state="completed",
        created_at=moment,
        updated_at=moment,
        input_json="{}",
        result_json=QUESTION_OUTCOME.dump_json(question).decode(),
    )
    decided = await store.save(
        run.model_copy(
            update={
                "updated_at": moment,
                "round": run.round.model_copy(update={"model_calls": run.round.model_calls + 1}),
            }
        ),
        expected_revision=run.revision,
        claim_ref=run.claim_ref,
        step=step,
    )
    waiting = await store.save(
        decided.model_copy(
            update={
                "state": TaskState.WAITING_INPUT,
                "question": question.question,
                "result": question.report,
                "question_step_ref": question_ref,
                "reason": "user_input",
                "claim_ref": None,
                "lease_expires_at": None,
                "updated_at": moment + timedelta(seconds=1),
            }
        ),
        expected_revision=decided.revision,
        claim_ref=decided.claim_ref,
    )
    moment = _NOW + timedelta(seconds=700)
    new_round = ExecutionRound(
        time_calibration=TimeCalibrationSnapshot(),
        number=2, started_at=moment, deadline_at=moment + timedelta(seconds=600))
    answer = "回单已补交。"
    input_digest = "b" * 64
    receipt = await store.answer_input(
        _OWNER,
        run.task_ref,
        request_key="input_request_test",
        input_digest=input_digest,
        expected_revision=waiting.revision,
        round_number=waiting.round.number,
        question_step_ref=question_ref,
        answer=answer,
        now=moment,
        new_round=new_round,
    )
    assert receipt.accepted_round_number == 2 and receipt.question_step_ref == question_ref
    resumed = await store.get(_OWNER, run.task_ref)
    assert resumed.round == new_round and resumed.user_inputs[0].answer == answer
    assert resumed.state is TaskState.QUEUED and resumed.question is None and resumed.result is None
    guard = TaskReadGuard.capture(await store.inspect(_OWNER, run.task_ref), (), through_round=1)
    _, original, response = await store.read_round_authorized(guard, 1)
    assert original.result == question.report and original.question == question.question
    assert response is not None and response.answer == answer and response.answered_at == moment
    replay = await store.answer_input(
        _OWNER,
        run.task_ref,
        request_key="input_request_test",
        input_digest=input_digest,
        expected_revision=waiting.revision - 1,
        round_number=8,
        question_step_ref="stale_question_step",
        answer=answer,
        now=moment + timedelta(seconds=1),
        new_round=ExecutionRound(
            time_calibration=TimeCalibrationSnapshot(),
            number=9, started_at=moment + timedelta(seconds=1), deadline_at=moment + timedelta(seconds=601)
        ),
    )
    assert replay == receipt
    assert await store.input_receipt(_OWNER, run.task_ref, "input_request_test") == receipt
    assert (await store.read_round_authorized(guard, 1))[2] == response
    async with factory.transaction() as connection:
        await validate_task_records(connection)
    with pytest.raises(TaskConflict):
        await store.answer_input(
            _OWNER,
            run.task_ref,
            request_key="new_stale_input",
            input_digest="c" * 64,
            expected_revision=waiting.revision,
            round_number=waiting.round.number,
            question_step_ref=question_ref,
            answer="重复受理",
            now=moment,
            new_round=new_round,
        )


async def test_native_async_store_uses_shared_pool_for_complete_transactions(factory: PostgresDatabase) -> None:
    async def exercise() -> None:
        adapter = _store(factory)
        original = await adapter.admit(_run())
        assert await adapter.get(_OWNER, original.task_ref) == original
        assert (await adapter.list(_OWNER))[0].task_ref == original.task_ref
        assert await adapter.recovery_candidates(now=_NOW) == (original,)

    await exercise()


async def test_startup_candidates_keep_owner_and_hide_native_runtime_content(factory: PostgresDatabase) -> None:
    store = _store(factory)
    first = await _claim(store)
    private_state = _runtime_state(first, "受保护的原生模型轮次正文")
    first = await store.save(
        first.model_copy(update={"runtime_state": private_state}),
        expected_revision=first.revision,
        claim_ref=first.claim_ref,
    )
    other = _OWNER.model_copy(update={"principal_id": "other_user"})
    second = await store.admit(_run(owner=other, ref="task_second", key="request_second"))
    assert await store.recovery_candidates(now=_NOW + timedelta(seconds=59)) == (second,)
    candidates = await store.recovery_candidates(now=_NOW + timedelta(seconds=61))
    assert {item.owner.principal_id for item in candidates} == {"user_test", "other_user"}
    assert all(item.runtime_state is None and item.result is None for item in candidates)
    recovered = await store.recover(_OWNER, first.task_ref, now=_NOW + timedelta(seconds=61))
    assert recovered.runtime_state is None
    authorized = await store.get(_OWNER, first.task_ref)
    assert authorized.runtime_state == private_state
    assert "受保护的原生模型轮次正文" not in (await store.inspect(_OWNER, first.task_ref)).model_dump_json()


async def test_metadata_projection_hides_inherited_answer_history_but_keeps_its_binding(
    factory: PostgresDatabase,
) -> None:
    store = _store(factory)
    binding = _SOURCE_BINDING.dump_python(source_binding("old_source"), mode="json")
    metadata: dict[str, JsonValue] = {
        "history": [{"role": "assistant", "text": "旧资料派生答案"}],
        "inherited_bindings": [binding],
    }
    admitted = await store.admit(_run().model_copy(update={"metadata": metadata}))
    for projected in (
        await store.inspect(_OWNER, admitted.task_ref),
        (await store.list(_OWNER))[0],
        (await store.recovery_candidates(now=_NOW))[0],
        await store.admit(_run(ref="task_retry")),
    ):
        assert "history" not in projected.metadata
        assert projected.metadata["inherited_bindings"] == metadata["inherited_bindings"]
    assert (await store.get(_OWNER, admitted.task_ref)).metadata == metadata
    revoked = await store.control(
        _OWNER, admitted.task_ref, expected_revision=admitted.revision, action="revoke", now=_NOW
    )
    assert "history" not in revoked.metadata
    async with factory.transaction() as connection:
        assert "旧资料派生答案" not in str(
            (require_row(await connection.fetch_one("SELECT payload_json FROM agent_tasks")))["payload_json"]
        )


async def test_expired_queued_round_stops_without_creating_a_new_deadline(factory: PostgresDatabase) -> None:
    store = _store(factory)
    original = await store.admit(_run())
    recovered = await store.recover(_OWNER, original.task_ref, now=_NOW + timedelta(seconds=601))
    assert recovered.state is TaskState.WAITING_INPUT and recovered.reason == "deadline_exhausted"
    assert recovered.round == original.round and recovered.revision == original.revision + 1
    assert await store.recovery_candidates(now=_NOW + timedelta(seconds=601)) == ()
    async with factory.transaction() as connection:
        await validate_task_records(connection)


async def test_runner_persists_a_complete_tool_conversation_in_postgres(factory: PostgresDatabase) -> None:
    """真实 runner、算术能力和 PostgreSQL 配合完成任务，离线复核接受已保存的全部执行事实。"""

    class Model(AnswerModel):
        """两轮原生模型请求中选择计算并依据工具返回交付。"""

        def validate_request(self, request: ModelRequest) -> None:
            """请求 DTO 已检查 assistant 调用与工具返回批次。"""

        async def generate_turn(self, request: ModelRequest) -> ModelTurn:
            if not request.tools:
                return await self.generate_answer(request)
            result = next(
                (
                    message.content_text
                    for message in request.messages
                    if message.role is MessageRole.TOOL and message.tool_call_ref == "calculate"
                ),
                None,
            )
            if result is None:
                return _native_call(
                    "calculate",
                    "calculator.compute",
                    {"operation": "add", "operands": [{"constant": "2"}, {"constant": "3"}], "decimal_places": 0},
                )
            observation = _OBSERVATION.validate_json(result)
            calculation_ref = str(observation.data["calculation_ref"])
            return _native_call(
                "finish",
                "task.prepare_answer",
                self.declare_answer(
                    request,
                    "计算结果为 " + str(observation.data["result"]),
                    calculations=(
                        TaskCalculation(
                            calculation_ref=calculation_ref,
                            value=str(observation.data["result"]),
                            unit=str(observation.data["unit"]),
                        ),
                    ),
                ),
            )

    class Authorization:
        """仅用于无外部资料的合成运算任务，不替代真实资料权限实现。"""

        async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
            assert run.owner == _OWNER and (not source_bindings)

    async def exercise() -> None:
        store = _store(factory)
        original = await store.admit(_run())
        runner = TaskRunner(
            store, Model(), TaskToolBindings((CalculatorTool(),)), Authorization(), clock=lambda: _NOW
        )
        result = await runner.run(original)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == "计算结果为 5"
        assert result.round.deadline_at == original.round.deadline_at
        assert (result.round.model_calls, result.round.tool_calls) == (3, 2)
        steps = await store.steps(_OWNER, original.task_ref)
        assert [step.kind for step in steps] == ["model", "tool", "model", "tool", "model", "validation"]

    await exercise()
    async with factory.transaction() as connection:
        await validate_task_records(connection)


async def test_provider_dispatch_is_append_only_and_survives_completed_result(factory: PostgresDatabase) -> None:
    store = _store(factory)
    current, step = await _dispatch(store, await _claim(store))
    dispatch = ExternalCallDispatch(ExternalCallKind.MODEL, "call_test", "a" * 64)
    recorded = step.model_copy(update={"dispatches": (dispatch,), "updated_at": current.updated_at})
    current = await store.save(current, expected_revision=current.revision, claim_ref=current.claim_ref, step=recorded)
    assert (await store.steps(_OWNER, current.task_ref))[0].dispatches == (dispatch,)
    with pytest.raises(TaskConflict):
        await store.save(
            current,
            expected_revision=current.revision,
            claim_ref=current.claim_ref,
            step=recorded.model_copy(update={"dispatches": ()}),
        )
    with pytest.raises(TaskConflict):
        await store.save(
            current,
            expected_revision=current.revision,
            claim_ref=current.claim_ref,
            step=recorded.model_copy(update={"dispatches": (dispatch, dispatch)}),
        )
    current, completed = await _finish_step(store, current, recorded)
    assert (await store.steps(_OWNER, current.task_ref))[0].dispatches == completed.dispatches == (dispatch,)
    async with factory.transaction() as connection:
        await validate_task_records(connection)


async def test_temporary_authorization_wait_preserves_journal_and_original_budget(
    factory: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store(factory)
    admitted = await store.admit(_run().model_copy(update={"metadata": {
        "history": [{"role": "assistant", "text": "private_inherited_history"}], "marker": "safe_marker",
    }}))
    claimed = await store.claim(_OWNER, admitted.task_ref, expected_revision=admitted.revision,
                                claim_ref="claim_test", now=_NOW + timedelta(seconds=1),
                                lease_expires_at=_NOW + timedelta(seconds=60))
    current, step = await _dispatch(store, claimed)
    current, completed = await _finish_step(store, current, step)
    private_state = _runtime_state(current, "private_runtime_history")
    current = await store.save(
        current.model_copy(update={"runtime_state": private_state}),
        expected_revision=current.revision,
        claim_ref=current.claim_ref,
    )
    raw_query = (
        "SELECT t.payload_json,r.round_json,s.step_json FROM agent_tasks t "
        "JOIN agent_task_rounds r ON r.task_ref=t.task_ref AND r.round_number=t.current_round "
        "JOIN agent_task_steps s ON s.task_ref=t.task_ref AND s.sequence=%s WHERE t.task_ref=%s"
    )
    async with factory.transaction(read_only=True) as connection:
        before = require_row(await connection.fetch_one(raw_query, (completed.sequence, current.task_ref)))
    assert current.claim_ref is not None
    renewal_time = current.updated_at + timedelta(seconds=20)
    with _metadata_fetches(monkeypatch, "private_inherited_history", "private_runtime_history"):
        renewed = await store.renew_execution(_OWNER, current.task_ref, expected_revision=current.revision,
                                              claim_ref=current.claim_ref, now=renewal_time,
                                              reason="transient_recovery")
    assert renewed.revision == current.revision + 1 and renewed.updated_at == renewal_time
    assert renewed.lease_expires_at == min(renewal_time + timedelta(seconds=TASK_POLICY.lease_seconds),
                                           current.round.deadline_at)
    assert renewed.reason == "transient_recovery" and renewed.runtime_state is None
    assert renewed.metadata == {"marker": "safe_marker"}
    async with factory.transaction(read_only=True) as connection:
        after = require_row(await connection.fetch_one(raw_query, (completed.sequence, current.task_ref)))
    assert after["round_json"] == before["round_json"] and after["step_json"] == before["step_json"]
    before_json, after_json = before["payload_json"], after["payload_json"]
    assert isinstance(before_json, str) and isinstance(after_json, str)
    before_payload, after_payload = json.loads(before_json), json.loads(after_json)
    for field in ("revision", "updated_at", "lease_expires_at", "reason"):
        before_payload.pop(field)
        after_payload.pop(field)
    assert after_payload == before_payload
    current = await store.get(_OWNER, current.task_ref)
    assert current.runtime_state == private_state
    with _metadata_fetches(monkeypatch, "private_inherited_history", "private_runtime_history"):
        waiting = await store.control(
            _OWNER,
            current.task_ref,
            expected_revision=current.revision,
            action="wait",
            now=current.updated_at - timedelta(seconds=1),
            reason="reauthorization_unavailable",
        )
    assert waiting.state is TaskState.WAITING_INPUT and waiting.claim_ref is None
    assert waiting.updated_at == current.updated_at
    assert waiting.round == current.round and waiting.runtime_state is None
    assert waiting.metadata == {"marker": "safe_marker"}
    persisted = await store.get(_OWNER, current.task_ref)
    assert persisted.round == current.round and persisted.runtime_state is not None
    assert persisted.metadata == current.metadata
    original = _SNAPSHOT.validate_json(private_state)
    assert _SNAPSHOT.validate_json(persisted.runtime_state) == replace(original, jobs=(
        replace(original.job(current.task_ref), status=JobStatus.BLOCKED, reason="reauthorization_unavailable"),
    ))
    assert await store.steps(_OWNER, current.task_ref) == (completed,)
    async with factory.transaction() as connection:
        await validate_task_records(connection)


async def test_temporary_authorization_wait_closes_unadopted_dispatch_as_unknown(
    factory: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外呼后授权暂不可用会结束执行者，日志保留实际调用但不能仍声称执行中。"""
    store = _store(factory)
    current, step = await _dispatch(store, await _claim(store))
    dispatch = ExternalCallDispatch(ExternalCallKind.PLUGIN, "call_wait", "b" * 64)
    step = step.model_copy(update={"dispatches": (dispatch,)})
    current = await store.save(current, expected_revision=current.revision, claim_ref=current.claim_ref, step=step)
    with _metadata_fetches(monkeypatch, "knowledge.search"):
        waiting = await store.control(
            _OWNER,
            current.task_ref,
            expected_revision=current.revision,
            action="wait",
            now=current.updated_at,
            reason="reauthorization_unavailable",
        )
    unknown = (await store.steps(_OWNER, current.task_ref))[0]
    assert unknown.state == "unknown" and unknown.error_code == "result_unknown"
    assert unknown.dispatches == (dispatch,) and unknown.result_json is None
    assert unknown.input_json == step.input_json
    assert waiting.round == current.round and waiting.reason == "reauthorization_unavailable"
    next_round = ExecutionRound(
        time_calibration=TimeCalibrationSnapshot(),
        number=2, started_at=current.updated_at, deadline_at=current.updated_at + timedelta(seconds=600)
    )
    resumed = await store.control(
        _OWNER,
        current.task_ref,
        expected_revision=waiting.revision,
        action="continue",
        now=next_round.started_at,
        new_round=next_round,
    )
    assert resumed.round.number == 2 and (await store.steps(_OWNER, current.task_ref))[0] == unknown
    async with factory.transaction() as connection:
        await validate_task_records(connection)


async def test_tool_result_full_payload_is_adopted_reopened_scoped_and_deleted(factory: PostgresDatabase) -> None:
    """完整结果随原步骤采用；重开仍完整，跨归属、跨会话和软删除均不能回读。"""
    store = _store(factory)
    await _conversation(factory, _OWNER.namespace, "conversation_result")
    proposed = _run().model_copy(update={"source_scope": (), "metadata": {"conversation_id": "conversation_result"}})
    run = await store.admit(proposed)
    run = await store.claim(_OWNER, run.task_ref, expected_revision=run.revision, claim_ref="claim_result",
                            now=_NOW + timedelta(seconds=1), lease_expires_at=_NOW + timedelta(seconds=60))
    run, step = await _dispatch(store, run, tool_ref="records.lookup")
    with pytest.raises(TaskNotFound):
        await store.find_tool_result(_OWNER, "conversation_result", "result_complete")
    payload = ResultPayload(result_ref="result_complete", contract_ref="records.result.v1",
        operation_id="list_records", value={"module": "list_records", "records": [
            {"item_code": "MR-240205", "volume": index, "remark": "完整业务记录" * 50} for index in range(7)]})
    observation = TaskObservation(tool_ref="records.lookup", status="success", text="共7条记录",
                                  observation_ref=step.step_ref, result_payload=payload)
    moment = run.updated_at + timedelta(seconds=1)
    step = step.model_copy(update={"state": "completed", "result_json": _OBSERVATION.dump_json(observation).decode(),
                                   "updated_at": moment})
    run = await store.save(run.model_copy(update={"updated_at": moment}), expected_revision=run.revision,
                           claim_ref=run.claim_ref, step=step)
    reopened = _store(factory)
    location = await reopened.find_tool_result(_OWNER, "conversation_result", "result_complete")
    assert location.operation_id == "list_records" and location.round.number == 1
    inspected, bindings = await reopened.inspect_sources(_OWNER, run.task_ref, through_round=1)
    guard = TaskReadGuard.capture(inspected, bindings, through_round=1)
    adopted = await reopened.tool_result_authorized(guard, location.step_ref)
    assert adopted.result_json is not None
    assert _OBSERVATION.validate_json(adopted.result_json).result_payload == payload
    for owner, conversation in ((_OWNER.model_copy(update={"principal_id": "other_user"}), "conversation_result"),
                                (_OWNER, "other_conversation")):
        with pytest.raises(TaskNotFound):
            await reopened.find_tool_result(owner, conversation, "result_complete")
    async with factory.transaction() as connection:
        await connection.execute(
            "UPDATE conversations SET deleted_at=%s WHERE authorization_space_ref=%s AND conversation_id=%s",
            (utc_microseconds(_NOW), _OWNER.namespace, "conversation_result"))
    with pytest.raises(TaskNotFound):
        await reopened.find_tool_result(_OWNER, "conversation_result", "result_complete")
    with pytest.raises(TaskNotFound):
        await reopened.tool_result_authorized(guard, location.step_ref)
