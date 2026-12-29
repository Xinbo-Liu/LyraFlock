"""真实 PostgreSQL 验证会话/任务原子性、并发准入、游标和撤权；不运行模型。"""

import asyncio
from datetime import timedelta

import pytest
from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.tasks.sources import CatalogSourceBinding, TaskSourceBinding
from app.application.conversation.contracts import ConversationOperationAdmission, StoredConversation
from app.application.request_governance import LocalRequestGovernanceConfig, RequestGovernanceLease
from app.application.tasks.errors import TaskAuthorizationDenied, TaskConflict, TaskLeaseLost
from app.application.tasks.models import ExecutionRound, TaskMessageCommit, TaskOwner, TaskRun, TaskState
from app.application.tasks.ports import TaskReadGuard
from app.infrastructure.conversation_store.request_governance import PostgresRequestGovernanceStore
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, PostgresIntegrityError, PostgresTransaction
from app.infrastructure.task_store.answer_stream import append_answer
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.integration.tasks.row_support import require_row
from tests.integration.tasks.support import NOW, _stores

_SOURCE_ADAPTER: TypeAdapter[TaskSourceBinding] = TypeAdapter(TaskSourceBinding)

OWNER = TaskOwner(source="workbench", namespace="namespace_test", principal_id="user_test")


def _run(reference: str = "task_test", request: str = "request_test", **updates: object) -> TaskRun:
    run = TaskRun(
        task_ref=reference,
        owner=OWNER,
        request_key=request,
        input_digest="a" * 64,
        goal="比较资料，并保留原始 Unicode 文本",
        created_at=NOW,
        updated_at=NOW,
        state=TaskState.QUEUED,
        round=ExecutionRound(
            time_calibration=TimeCalibrationSnapshot(),
            number=1, started_at=NOW, deadline_at=NOW + timedelta(seconds=600)),
        metadata={},
        source_scope=("source_test",),
        user_inputs=(),
    )
    return run.model_copy(update=updates)


async def _create_conversation(
    conversations: PostgresConversationStore, *, scope: KnowledgeScopeV1 | None = None,
) -> None:
    await conversations.add_operation_conversation(
        StoredConversation(
            conversation_id="conversation_test",
            authorization_space_ref=OWNER.namespace,
            context_snapshot_ref="context_test",
            context_snapshot_hash="context_hash_test",
            audit_ref="audit_test",
            knowledge_scope=scope,
            created_at=NOW,
            updated_at=NOW,
        ),
        ConversationOperationAdmission(
            audit_ref="audit_test",
            run_ref="01991e44-1122-7111-8111-000000000001",
            target_digest="sha256:" + "a" * 64,
            scenario_ref="01991e44-1122-7111-8111-000000000002",
            identity_source="workbench",
            principal_id=OWNER.principal_id,
            auth_session_ref="session_test",
            organization_context_ref="organization_test",
            original_deadline=NOW + timedelta(minutes=10),
        ),
    )


def test_postgres_concurrent_admission_keeps_raw_json_and_microseconds(
    postgres_core_database: PostgresDatabase,
) -> None:
    async def scenario() -> None:
        async with _stores(postgres_core_database) as (conversations, tasks):
            await _create_conversation(conversations)
            run = _run(metadata={"conversation_id": "conversation_test", "history": ["隐藏历史"], "marker": "中文"})
            results = await asyncio.gather(*(tasks.admit(run) for _ in range(8)))
            assert {item.task_ref for item in results} == {run.task_ref}
            inspected = await tasks.inspect(OWNER, run.task_ref)
            assert inspected.created_at == NOW
            assert inspected.metadata == {"conversation_id": "conversation_test", "marker": "中文"}
            assert (await tasks.list(OWNER, conversation_id="conversation_test"))[0].task_ref == run.task_ref
            assert (await tasks.inspect_progress(OWNER, run.task_ref))[0].created_at == NOW
            async with postgres_core_database.transaction() as conn:
                row = await conn.fetch_one(
                    "SELECT payload_json,created_at_us FROM agent_tasks WHERE task_ref=%s", (run.task_ref,)
                )
                assert require_row(row)["payload_json"] == dumps_canonical_json(
                    run.model_dump(mode="json", exclude={"round"})
                )
                assert require_row(row)["created_at_us"] % 1_000_000 == 456789
            assert [item.task_ref for item in await tasks.recovery_candidates(now=NOW)] == [run.task_ref]

    asyncio.run(scenario())


def test_postgres_claim_race_and_answer_stream_sequence(postgres_core_database: PostgresDatabase) -> None:
    async def scenario() -> None:
        async with _stores(postgres_core_database) as (_, tasks):
            run = await tasks.admit(_run())
            outcomes = await asyncio.gather(
                *(
                    tasks.claim(
                        OWNER,
                        run.task_ref,
                        expected_revision=1,
                        claim_ref=f"claim_{index}",
                        now=NOW,
                        lease_expires_at=NOW + timedelta(seconds=60),
                    )
                    for index in range(8)
                ),
                return_exceptions=True,
            )
            accepted = [item for item in outcomes if isinstance(item, TaskRun)]
            assert len(accepted) == 1
            assert sum(isinstance(item, TaskConflict) for item in outcomes) == 7
            claimed = accepted[0]
            assert claimed.claim_ref is not None
            await tasks.write_answer_stream(
                OWNER, run.task_ref, round_number=1, claim_ref=claimed.claim_ref, draft_ref="draft_test", action="begin"
            )
            await asyncio.gather(
                *(
                    tasks.write_answer_stream(
                        OWNER,
                        run.task_ref,
                        round_number=1,
                        claim_ref=claimed.claim_ref,
                        draft_ref="draft_test",
                        action="append",
                        text=str(index),
                    )
                    for index in range(8)
                )
            )
            guard = TaskReadGuard.capture(await tasks.inspect(OWNER, run.task_ref), ())
            page = await tasks.read_answer_stream(guard, 1, None)
            assert len(page.events) == 1
            events = list(page.events)
            for _ in range(8):
                page = await tasks.read_answer_stream(guard, 1, page.events[-1].event_id)
                assert len(page.events) == 1
                events.extend(page.events)
            assert [event.sequence for event in events] == list(range(1, 10))
            assert {event.delta_text for event in events[1:]} == set("01234567")
            assert not (await tasks.read_answer_stream(guard, 1, page.events[-1].event_id)).events
            with pytest.raises(RuntimeError, match="rollback_probe"):
                async with postgres_core_database.transaction() as conn:
                    await conn.lock("task", run.task_ref)
                    await append_answer(conn, claimed, "draft_test", "不应持久化", NOW)
                    raise RuntimeError("rollback_probe")
            await tasks.write_answer_stream(
                OWNER,
                run.task_ref,
                round_number=1,
                claim_ref=claimed.claim_ref,
                draft_ref="draft_test",
                action="append",
                text="提交后",
            )
            next_page = await tasks.read_answer_stream(guard, 1, page.events[-1].event_id)
            assert [(event.sequence, event.delta_text) for event in next_page.events] == [(10, "提交后")]
            with pytest.raises(TaskLeaseLost):
                await tasks.write_answer_stream(
                    OWNER,
                    run.task_ref,
                    round_number=1,
                    claim_ref="claim_old",
                    draft_ref="draft_test",
                    action="append",
                    text="迟到",
                )

    asyncio.run(scenario())


@pytest.mark.anyio
async def test_postgres_scope_constraint_preserves_canonical_knowledge_contract(
    conversation_database: PostgresConversationStore, factory: PostgresDatabase,
) -> None:
    """创建接受规范范围，拒绝非规范编码；已存范围即使原值回写也受保护。"""
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    await _create_conversation(conversation_database, scope=scope)
    valid = scope.canonical_bytes().decode()
    async with factory.transaction(read_only=True) as conn:
        assert await conn.fetch_one(
            "SELECT knowledge_scope_json FROM conversations WHERE conversation_id='conversation_test'"
        ) == {"knowledge_scope_json": valid}
    with pytest.raises(PostgresIntegrityError) as insert_error:
        async with factory.transaction() as conn:
            await conn.execute(
                """INSERT INTO conversations(authorization_space_ref, conversation_id, context_snapshot_ref,
                          context_snapshot_hash, audit_ref, created_at, updated_at, next_sequence, knowledge_scope_json)
                   SELECT authorization_space_ref, 'conversation_invalid', context_snapshot_ref, context_snapshot_hash,
                          'audit_invalid', created_at, updated_at, next_sequence, %s
                   FROM conversations WHERE conversation_id='conversation_test'""",
                (valid.replace('"schema_version":1', '"schema_version":1.0'),),
            )
    assert insert_error.value.sqlstate == "23514"
    with pytest.raises(PostgresIntegrityError) as update_error:
        async with factory.transaction() as conn:
            await conn.execute(
                "UPDATE conversations SET knowledge_scope_json=knowledge_scope_json "
                "WHERE conversation_id='conversation_test'"
            )
    assert update_error.value.sqlstate == "23514"


def test_postgres_task_message_is_rolled_back_with_failed_admission(postgres_core_database: PostgresDatabase) -> None:
    async def scenario() -> None:
        async with _stores(postgres_core_database) as (conversations, tasks):
            await _create_conversation(conversations)
            metadata = {"conversation_id": "conversation_test"}
            await tasks.admit(_run(metadata=metadata))
            second = _run(reference="task_second", request="conversation_test:message_test",
                          metadata={**metadata, "user_message_id": "message_test"})

            async def failing_writer(
                connection: PostgresTransaction, owner: TaskOwner, submission: TaskMessageCommit
            ) -> None:
                """先执行真实消息写入，再模拟同一业务工作单元的后续失败。"""
                await conversations.commit_task_message(connection, owner, submission)
                raise RuntimeError("task_admission_after_message")

            failing_tasks = PostgresTaskStore(postgres_core_database, clock=lambda: NOW, message_writer=failing_writer)
            message = TaskMessageCommit(
                conversation_id="conversation_test",
                message_id="message_test",
                text=second.goal,
                created_at=NOW,
                execution_ref="execution_test",
            )
            with pytest.raises(RuntimeError, match="task_admission_after_message"):
                await failing_tasks.admit(second, message=message)
            assert (
                await conversations.get_message(
                    authorization_space_ref=OWNER.namespace,
                    conversation_id="conversation_test",
                    message_id="message_test",
                )
                is None
            )
            assert await tasks.find_request(OWNER, second.request_key) is None
            first = await conversations.get_conversation(
                authorization_space_ref=OWNER.namespace, conversation_id="conversation_test"
            )
            assert first is not None
            assert first.created_at == NOW and first.messages == [] and first.title == "新对话"

    asyncio.run(scenario())


def test_postgres_global_budget_and_expired_lease_cannot_revive(postgres_core_database: PostgresDatabase) -> None:
    async def scenario() -> None:
        async with _stores(postgres_core_database):
            governance = PostgresRequestGovernanceStore(postgres_core_database)
            config = LocalRequestGovernanceConfig(100, 100, 60, 2, 1, 10)
            responses = await asyncio.gather(
                *(
                    governance.acquire_message_send(
                        config=config,
                        account_key=f"actor_{index}",
                        conversation_id=f"conversation_{index}",
                        now_seconds=NOW.timestamp(),
                        lease_id=f"lease_{index}",
                    )
                    for index in range(8)
                )
            )
            leases = [item for item in responses if isinstance(item, RequestGovernanceLease)]
            assert len(leases) == 2
            assert not await governance.renew_message_send(
                lease_id=leases[0].lease_id, now_seconds=NOW.timestamp() + 10, lease_seconds=10
            )
            assert not await governance.renew_message_send(
                lease_id=leases[0].lease_id, now_seconds=NOW.timestamp() - 100, lease_seconds=10
            )
            async with postgres_core_database.transaction() as conn:
                assert (require_row(await conn.fetch_one("SELECT COUNT(*) AS count FROM request_concurrency_leases")))[
                    "count"
                ] == 2

    asyncio.run(scenario())


def test_postgres_revocation_rejects_old_inherited_binding(postgres_core_database: PostgresDatabase) -> None:
    async def scenario() -> None:
        async with _stores(postgres_core_database) as (_, tasks):
            source = CatalogSourceBinding(
                scope_json=KnowledgeScopeV1(
                    KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"
                )
                .canonical_bytes()
                .decode(),
                space_ref="01991e44-1122-7111-8111-000000000003",
                source_versions=(("source_test", "version_test"),),
                material_refs=None,
                access_revision=None,
            )
            async with postgres_core_database.transaction() as conn:
                await conn.lock("knowledge-projection", "all")
                await conn.execute(
                    "INSERT INTO knowledge_revocations VALUES (%s,'source',%s,1)", (source.space_ref, "source_test")
                )
            with pytest.raises(TaskAuthorizationDenied):
                await tasks.admit(
                    _run(metadata={"inherited_bindings": [_SOURCE_ADAPTER.dump_python(source, mode="json")]})
                )
            assert await tasks.find_request(OWNER, "request_test") is None

    asyncio.run(scenario())
