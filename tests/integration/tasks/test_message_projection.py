"""真实 PostgreSQL 消息回答、幂等、SSE 及永久删除必须共享原轮次授权。"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest

from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.conversation.contracts import StoredConversationSummaryPage, StoredMessage
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.application.conversation.message_actor import http_message_actor
from app.application.conversation.message_execution import MessageExecutionCoordinator
from app.application.conversation.titles import first_question_title
from app.application.request_governance import LocalRequestGovernor, default_local_request_governance_config
from app.application.tasks.authorization import task_owner
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable
from app.application.tasks.models import TaskRun
from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.conversation_store.knowledge_maintenance import (
    apply_application_knowledge_revocation,
    observe_application_knowledge_revocation,
)
from app.infrastructure.conversation_store.request_governance import PostgresRequestGovernanceStore
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.conversation_store.validation import validate_durable_records
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_locks import lock_knowledge_projection
from app.infrastructure.task_store.knowledge_revocations import record_knowledge_revocation
from app.schemas.conversation import ConversationMessageCreate, MessageFinishReason
from app.schemas.conversation import MessageRole as PublicMessageRole
from app.schemas.response import ErrorCode
from app.schemas.window import ConversationCreateRequest
from tests.integration.tasks import message_projection_support
from tests.integration.tasks.message_projection_support import FACT, SOURCE, SPACE, World, message_projection_world
from tests.integration.tasks.row_support import require_row

pytestmark = pytest.mark.anyio


@pytest.fixture
async def world(factory: PostgresDatabase) -> AsyncIterator[World]:
    """复用真实消息投影环境，并由共享构造器收口后台资源。"""
    async with message_projection_world(factory) as result:
        yield result


@pytest.mark.parametrize("answer", [FACT, '示例：OpenAI(base_url="http://localhost:11434/v1", api_key="ollama")'])
async def test_actual_answer_history_replay_and_sse_share_one_text(
    world: World, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """受理回执不含正文；历史和结果读同一正式答案，终态流清理草稿。"""
    monkeypatch.setattr(message_projection_support, "FACT", answer)
    response = await world.send()
    assert response.finish_reason is MessageFinishReason.TASK_HANDOFF
    card = response.display.cards[0]
    assert card.task_ref and card.task_round_number == 1
    result = await world.service.tasks.result(world.trusted, card.task_ref)
    assert result.text == answer + "[^1]"
    detail = await world.service.get_conversation(world.conversation_id, trusted_context=world.trusted)
    assert detail.messages[-1].text == result.text and detail.messages[-1].citation_count == 1
    page = await world.tasks.read_answer_stream(task_owner(world.trusted), card.task_ref, 1, None)
    assert page.events[-1].event_type == "round.finished" and page.events[-1].state == "completed"
    assert all(event.delta_text is None for event in page.events)
    assert await world.send() == response and world.model.calls == 3
    async with world.database.database.transaction() as connection:
        assert all(
            answer not in row["content_text"]
            for row in await connection.fetch_all("SELECT content_text FROM messages WHERE role='assistant'")
        )


async def test_navigation_stays_available_without_exposing_protected_previews(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多会话目录不依赖知识服务；旧派生标题不进入导航，正式预览和详情仍实时核权。"""
    for _ in range(51):
        await world.service.create_conversation(ConversationCreateRequest(), trusted_context=world.trusted)
    await world.send()
    detail = await world.service.get_conversation(world.conversation_id, trusted_context=world.trusted)
    question = next(message.text for message in detail.messages if message.role is PublicMessageRole.USER)
    async with world.database.database.transaction() as connection:
        await connection.execute(
            "UPDATE conversations SET title=%s WHERE conversation_id=%s", (FACT, world.conversation_id)
        )
    calls: list[str] = []

    async def unavailable(run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
        """测试替身：模拟资料授权服务不可用，不替代会话分页或真实任务来源检查。"""
        calls.append(run.task_ref)
        raise TaskAuthorizationUnavailable("fixture_knowledge_unavailable")

    monkeypatch.setattr(world.authorization, "authorize", unavailable)
    first = await world.service.list_conversations(trusted_context=world.trusted, include_preview=False)
    assert len(first.conversations) == 50 and first.has_more and first.next_before_conversation_id
    original = next(item for item in first.conversations if item.conversation_id == world.conversation_id)
    assert original.title == first_question_title(question) and original.message_count == 2
    second = await world.service.list_conversations(
        trusted_context=world.trusted, before_conversation_id=first.next_before_conversation_id, include_preview=False
    )
    assert len(second.conversations) == 2 and (not second.has_more) and (calls == [])
    assert all(item.last_message_preview == "" for item in (*first.conversations, *second.conversations))
    assert FACT not in first.model_dump_json() and FACT not in second.model_dump_json()
    for read in (
        lambda: world.service.list_conversations(trusted_context=world.trusted),
        lambda: world.service.get_conversation(world.conversation_id, trusted_context=world.trusted),
    ):
        with pytest.raises(ConversationServiceError) as failure:
            await read()
        assert failure.value.code is ErrorCode.SERVICE_NOT_READY
    assert len(calls) == 2


@pytest.mark.parametrize("entry", ["history", "stream", "replay", "send"])
async def test_public_projection_reauthorizes_after_revocation(world: World, entry: str) -> None:
    """已存回答不是读取许可，四个公开副本入口必须拒绝实时撤权。"""
    await world.send()
    world.authorization.allowed = False
    if entry == "stream":
        (run,) = await world.tasks.list(task_owner(world.trusted), conversation_id=world.conversation_id)
        with pytest.raises(TaskAuthorizationDenied):
            await world.tasks.read_answer_stream(run.owner, run.task_ref, 1, None)
        return
    with pytest.raises(ConversationServiceError) as failure:
        if entry == "history":
            await world.service.get_conversation(world.conversation_id, trusted_context=world.trusted)
        elif entry == "replay":
            coordinator = MessageExecutionCoordinator(
                world.service,
                LocalRequestGovernor(default_local_request_governance_config(),
                                     PostgresRequestGovernanceStore(world.database.database)),
                actor_for=http_message_actor,
            )
            await coordinator.execute(
                conversation_id=world.conversation_id,
                request=ConversationMessageCreate(
                    message_text="请说明原始预算。", idempotency_key_ref="request_projection"),
                trace_id=world.trusted.trace_id,
                trusted_context=world.trusted,
            )
        else:
            await world.send()
    assert failure.value.code is ErrorCode.PERMISSION_DENIED and world.model.calls == 3
    summaries = await world.service.list_conversations(trusted_context=world.trusted)
    assert summaries.conversations[0].last_message_preview == ""


@pytest.mark.parametrize("answer", [FACT, "示例：curl http://localhost:11434/api/tags；模型 llama3.2"])
async def test_prepared_answer_recovery_rechecks_permissions(
    world: World, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """最终事务中断后，只能采用当前仍授权的原计划，不重新调用模型。"""
    monkeypatch.setattr(message_projection_support, "FACT", answer)
    append = world.store.append_assistant_message_and_complete_idempotency

    async def fail_commit(**kwargs: object) -> None:
        raise RuntimeError("controlled_commit_failure")

    monkeypatch.setattr(world.store, "append_assistant_message_and_complete_idempotency", fail_commit)
    with pytest.raises(RuntimeError, match="controlled_commit_failure"):
        await world.send()
    monkeypatch.setattr(world.store, "append_assistant_message_and_complete_idempotency", append)
    await world.finish()
    world.authorization.allowed = False
    with pytest.raises(ConversationServiceError) as failure:
        await world.send()
    assert failure.value.code is ErrorCode.PERMISSION_DENIED and world.model.calls == 3
    async with world.database.database.transaction() as connection:
        assert (require_row(await connection.fetch_one("SELECT count(*) FROM messages WHERE role='assistant'")))[
            "count"
        ] == 0
    world.authorization.allowed = True
    assert (await world.send()).finish_reason is MessageFinishReason.TASK_HANDOFF
    history = await world.service.get_conversation(world.conversation_id, trusted_context=world.trusted)
    assert history.messages[-1].text == answer + "[^1]"
    assert world.model.calls == 3


async def test_summary_replacement_does_not_authorize_old_preview_by_new_message(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """列表页和上下文之间换头时，不能用新用户消息的权限交付旧助手答案。"""
    await world.send()
    read_page = world.store.list_conversations_page
    new_text = "新问题：今天的任务情况？"

    async def change_after_page(
        *, authorization_space_ref: str, limit: int, before_conversation_id: str | None, include_preview: bool = True
    ) -> StoredConversationSummaryPage:
        page = await read_page(
            authorization_space_ref=authorization_space_ref,
            limit=limit,
            before_conversation_id=before_conversation_id,
            include_preview=include_preview,
        )
        assert FACT not in page.items[0].last_message_preview
        world.authorization.allowed = False
        await world.store.append_user_message_and_bind_idempotency(
            authorization_space_ref=world.trusted.authorization_space_ref,
            conversation_id=world.conversation_id,
            message=StoredMessage(
                message_id="message_new_user",
                role=PublicMessageRole.USER,
                created_at=datetime.now(UTC),
                finish_reason=MessageFinishReason.COMPLETED,
                content_text=new_text,
            ),
            operation=None,
            idempotency_key_ref=None,
            request_hash=None,
            execution_ref="execution_new_user",
        )
        return page

    monkeypatch.setattr(world.store, "list_conversations_page", change_after_page)
    summaries = await world.service.list_conversations(trusted_context=world.trusted)
    assert summaries.conversations[0].last_message_preview == new_text
    assert FACT not in summaries.model_dump_json()


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("pre_revoked", [False, True])
@pytest.mark.parametrize("scope", ["space", "source"])
async def test_permanent_delete_erases_all_answer_projections(
    world: World, prepared: bool, pre_revoked: bool, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """永久删除擦除消息、任务草稿事件和回执；重新授权的旧 task 链接仍不可交付旧文本。"""
    if prepared:
        append = world.store.append_assistant_message_and_complete_idempotency

        async def fail_commit(**kwargs: object) -> None:
            raise RuntimeError("controlled_commit_failure")

        monkeypatch.setattr(world.store, "append_assistant_message_and_complete_idempotency", fail_commit)
        with pytest.raises(RuntimeError, match="controlled_commit_failure"):
            await world.send()
        monkeypatch.setattr(world.store, "append_assistant_message_and_complete_idempotency", append)
        await world.finish()
    else:
        await world.send()
    if pre_revoked:
        (run,) = await world.tasks.list(task_owner(world.trusted), conversation_id=world.conversation_id)
        await world.tasks.revoke(run.owner, run.task_ref, expected_revision=run.revision)
    operation = "01991e44-1122-7111-8111-000000000004"
    binding = ApplicationKnowledgeDeletionBindingV1(
        space_ref=SPACE,
        obligation_ref="01991e44-1122-7111-8111-000000000005",
        governance_operation_ref=operation,
        trigger_object_kind="space" if scope == "space" else "operation",
        trigger_object_ref=SPACE if scope == "space" else operation,
        target_kind="grounded_answer",
        target_ref=SPACE if scope == "space" else operation,
        effect_kind="committed_access_change",
        effect_ref="01991e44-1122-7111-8111-000000000006",
        effect_digest="sha256:" + "b" * 64,
        effect_revision=1,
        effective_at=datetime.now(UTC),
        change_object_kind=scope,
        change_object_ref=SPACE if scope == "space" else SOURCE,
    )
    async with world.database.database.transaction() as connection:
        await lock_knowledge_projection(connection)
        if pre_revoked:
            await record_knowledge_revocation(connection, binding)
            with pytest.raises(ConversationSchemaError, match="正文|计划"):
                await observe_application_knowledge_revocation(connection, binding)
        await apply_application_knowledge_revocation(connection, binding, observed_at=datetime.now(UTC))
        for table, field in [
            ("messages", "content_text"),
            ("agent_task_answer_events", "event_json"),
            ("message_idempotency_records", "response_json"),
            ("message_idempotency_records", "prepared_finalization_json"),
            ("agent_task_rounds", "outcome_json"),
            ("agent_task_steps", "step_json"),
        ]:
            assert all(
                FACT not in str(row[field]) for row in await connection.fetch_all(f"SELECT {field} FROM {table}")
            )
    async with world.database.database.transaction() as connection:
        observed = await observe_application_knowledge_revocation(connection, binding)
        assert observed["remaining_matches"] == 0 and observed["physical_erasure_state"] == "pending"
        await validate_durable_records(connection)
    reopened = PostgresConversationStore(
        world.database.database, storage_generation=world.database.database.profile.storage_generation
    )
    await reopened.astart()
    with pytest.raises(ConversationServiceError) as failure:
        await world.send()
    assert failure.value.code is ErrorCode.PERMISSION_DENIED and world.model.calls == 3
