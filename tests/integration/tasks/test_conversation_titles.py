"""首问消息事务确定会话标题；模型只负责任务结果和补充问题。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.contracts import StoredConversationSummary, StoredMessage
from app.application.conversation.queries import normalize_conversation_message_history_preview_text
from app.application.conversation.service import ConversationService
from app.application.conversation.titles import first_question_title
from app.application.tasks.authorization import TaskExecutionAuthorization, task_owner
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction
from app.infrastructure.task_store.lifecycle import purge_expired_tasks
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.common import now_utc
from app.schemas.conversation import (
    AnswerTaskInteraction,
    ConversationMessageCreate,
    MessageFinishReason,
    TaskQuestionAnswerInput,
)
from app.schemas.conversation import MessageRole as PublicMessageRole
from app.schemas.window import ConversationCreateRequest
from tests.identity_access_test_support import build_test_trusted_context
from tests.integration.tasks.support import AnswerModel
from tests.unit.conversation.conversation_api_test_support import _ConversationTaskAuthorization

pytestmark = pytest.mark.anyio


def _call(ref: str, tool: str, arguments: dict[str, object]) -> ModelTurn:
    """构造一轮真实原生 assistant 工具调用。"""
    return ModelTurn(
        message=ModelMessage(
            role=MessageRole.ASSISTANT,
            tool_calls=(
                ToolCall(
                    call_ref=ref,
                    tool_ref=tool,
                    arguments_json=json.dumps(arguments, ensure_ascii=False, allow_nan=False),
                ),
            ),
        )
    )


async def _latest_summary(store: PostgresConversationStore, authorization_space_ref: str) -> StoredConversationSummary:
    """从会话列表首项读取持久化标题、消息数和预览。"""
    page = await store.list_conversations_page(
        authorization_space_ref=authorization_space_ref, limit=1, before_conversation_id=None,
    )
    return page.items[0]


async def test_first_title_survives_followups_retry_restart_and_task_purge(factory: PostgresDatabase) -> None:
    """首问标题不随追问、重放或清理改变；正常聊天关联的任务仍须保留。"""

    async def scenario() -> None:
        database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        await database.astart()
        tasks_store = PostgresTaskStore(factory, message_writer=database.commit_task_message)
        trusted = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
        first_question = "  光伏项目\n 风险应如何核对？  "
        expected_title = first_question_title(first_question)

        class Model(AnswerModel):
            """按原生工具合同追问并交付；会话标题不由模型生成。"""

            def __init__(self) -> None:
                super().__init__()
                self.requests: list[ModelRequest] = []

            def validate_request(self, request: ModelRequest) -> None:
                """请求 DTO 已校验工具批次和可见能力。"""

            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                self.requests.append(request)
                if not request.tools:
                    return await self.generate_answer(request)
                if len(self.requests) == 1:
                    summary = await _latest_summary(database, trusted.authorization_space_ref)
                    assert summary.title == expected_title
                    return _call("ask_user", "task.ask_user", {"question": "采用第一个还是第二个版本？"})
                return await self.answer_turn(request, "已核对所选口径。", call_ref="finish")

        model = Model()
        authorization = _ConversationTaskAuthorization(tasks_store, now_utc)
        tasks = TaskService(
            tasks_store,
            TaskRunner(tasks_store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization)),
            authorization, round_admission=authorization,
        )
        conversations = ConversationService(
            database, UuidReferenceFactory(), task_service=tasks, task_authorization=authorization
        )
        try:
            created = await conversations.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
            conversation_id = created.conversation_id
            empty = await _latest_summary(database, trusted.authorization_space_ref)
            assert empty.title == "新对话"
            first = ConversationMessageCreate(message_text=first_question, idempotency_key_ref="first_request")
            response = await conversations.send_message(
                conversation_id, first, trusted.trace_id, trusted_context=trusted, execution_ref="execution_first"
            )
            assert response.display.cards[0].task_ref is not None
            task_ref = response.display.cards[0].task_ref
            waiting = await tasks.wait(task_owner(trusted), task_ref, timeout_seconds=3)
            assert waiting.question_step_ref is not None
            await conversations.send_message(
                conversation_id,
                ConversationMessageCreate(
                    idempotency_key_ref="answer_request",
                    interaction=AnswerTaskInteraction(
                        answer=TaskQuestionAnswerInput(text="第二个"),
                        task_ref=task_ref,
                        round_number=1,
                        question_step_ref=waiting.question_step_ref,
                        expected_revision=waiting.revision,
                    ),
                ),
                trusted.trace_id,
                trusted_context=trusted,
                execution_ref="execution_answer",
            )
            await tasks.wait(task_owner(trusted), task_ref, timeout_seconds=3)
            replay = await conversations.send_message(
                conversation_id, first, trusted.trace_id, trusted_context=trusted, execution_ref="execution_retry"
            )
            assert replay == response and len(model.requests) == 3
            later = await conversations.send_message(
                conversation_id,
                ConversationMessageCreate(message_text="现在讨论风电收益", idempotency_key_ref="later_request"),
                trusted.trace_id,
                trusted_context=trusted,
                execution_ref="execution_later",
            )
            summary = await _latest_summary(database, trusted.authorization_space_ref)
            assert summary.title == expected_title
            assert summary.last_message_preview == normalize_conversation_message_history_preview_text(
                role=PublicMessageRole.ASSISTANT,
                content_text=later.answer,
                finish_reason=later.finish_reason,
            )
            async with database.database.transaction() as connection:
                run = await tasks_store.get(task_owner(trusted), task_ref)
                assert (
                    await purge_expired_tasks(
                        connection,
                        cutoff=run.updated_at + timedelta(days=1),
                        now=run.round.deadline_at + timedelta(days=1),
                        limit=10,
                    )
                    == 0
                )
            assert (await tasks.get(task_owner(trusted), task_ref)).result == run.result
            reopened = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
            await reopened.astart()
            reloaded = await _latest_summary(reopened, trusted.authorization_space_ref)
            assert reloaded.title == expected_title
        finally:
            await tasks.aclose()

    await scenario()


async def test_failed_and_competing_first_messages_seed_title_atomically(
    factory: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首问标题与消息同事务：标题更新后故障全部回滚，竞争提交仅选一个首问。"""
    trusted = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
    database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    await database.astart()
    service = ConversationService(database, UuidReferenceFactory())
    conversation_id = (
        await service.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
    ).conversation_id
    now = datetime.now(UTC)

    async def append(index: int, text: str) -> None:
        """每次正式追加独立占用连接，验证同会话的跨连接首问竞争。"""
        await database.append_user_message_and_bind_idempotency(
            authorization_space_ref=trusted.authorization_space_ref,
            conversation_id=conversation_id,
            message=StoredMessage(
                message_id=f"message_first_{index}",
                role=PublicMessageRole.USER,
                created_at=now + timedelta(milliseconds=index),
                finish_reason=MessageFinishReason.COMPLETED,
                content_text=text,
            ),
            operation=None,
            idempotency_key_ref=None,
            request_hash=None,
            execution_ref=f"execution_{index}",
        )

    execute = PostgresTransaction.execute

    async def reject_after_title_update(
        connection: PostgresTransaction, sql: str, params: tuple[object, ...] = ()
    ) -> int:
        """真实消息及标题都写入后故障，验证产品事务退出确实回滚两者。"""
        changed = await execute(connection, sql, params)
        if sql.startswith("UPDATE conversations SET title="):
            raise RuntimeError("controlled_title_failure")
        return changed

    with monkeypatch.context() as patch:
        patch.setattr(PostgresTransaction, "execute", reject_after_title_update)
        with pytest.raises(RuntimeError, match="controlled_title_failure"):
            await append(0, "会回滚的首问")
    empty = await _latest_summary(database, trusted.authorization_space_ref)
    assert empty.title == "新对话" and empty.message_count == 0

    questions = ((1, "首问甲：预算如何核对？"), (2, "首问乙：发布条件是什么？"))
    await asyncio.gather(*(append(*item) for item in questions))
    async with factory.transaction(read_only=True) as connection:
        row = await connection.fetch_one(
            "SELECT title,title_seed_message_id FROM conversations "
            "WHERE authorization_space_ref=%s AND conversation_id=%s",
            (trusted.authorization_space_ref, conversation_id),
        )
        assert row is not None
        seed = await connection.fetch_one(
            "SELECT content_text FROM messages WHERE authorization_space_ref=%s AND conversation_id=%s "
            "AND message_id=%s",
            (trusted.authorization_space_ref, conversation_id, row["title_seed_message_id"]),
        )
        count = await connection.fetch_one(
            "SELECT COUNT(*) AS n FROM messages WHERE authorization_space_ref=%s AND conversation_id=%s",
            (trusted.authorization_space_ref, conversation_id),
        )
    assert seed is not None and count is not None and count["n"] == 2
    assert row["title"] == first_question_title(seed["content_text"])
    assert seed["content_text"] in {question for _, question in questions}
