"""会话引用入口仅投影当前任务原引用，使用真实 PostgreSQL 及任务执行链。"""

import asyncio
import json
from contextlib import suppress
from dataclasses import asdict

import pytest

from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from agent_contracts.tasks.models import SourceCitation, TaskFinish, TaskObservation
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.service import ConversationService
from app.application.tasks.authorization import TaskExecutionAuthorization, task_owner
from app.application.tasks.errors import TaskAuthorizationDenied
from app.application.tasks.models import TaskRun, TaskState
from app.application.tasks.ports import TaskToolAccess, TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.common import now_utc
from app.schemas.conversation import (
    ConversationMessageCreate,
    ConversationMessageData,
    MessageFinishReason,
    MessageRole,
)
from app.schemas.response import ErrorCode
from app.schemas.window import ConversationCreateRequest
from tests.identity_access_test_support import build_test_trusted_context
from tests.integration.tasks.support import collect_answer_stream
from tests.unit.conversation.conversation_api_test_support import (
    _ConversationTaskAuthorization,
    _postgres_store,
)
from tests.unit.conversation.conversation_api_test_support import (
    postgres_conversation_context as postgres_conversation_context,
)
from tests.unit.tasks.support import ScriptModel, Tool, native_tool_turn, task_answer_turn, task_answer_turns


class _Authorization(_ConversationTaskAuthorization):
    """保留真实任务 owner 校验，显式控制当前读取是否已撤销。"""

    revoked = False

    async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> TaskToolAccess:
        """任务完成后撤权仍阻断对应的会话引用读取。"""
        if self.revoked:
            raise TaskAuthorizationDenied("current_access_revoked")
        return await super().authorize(run, source_bindings=source_bindings)


def test_citations_keep_original_ids_and_current_task_authorization() -> None:
    """冲突草稿不出流，修正后的 14 条引用持久回读保留身份；跨 owner、缺失消息及撤权均不可读。"""

    async def scenario() -> None:
        """先真实执行观察和模型选择，再通过消息引用读取唯一任务结果。"""
        citations = tuple(
            SourceCitation(
                citation_id=f"original-citation-{index}",
                source_ref="source_one",
                source_version_ref="version_one",
                locator=f"原资料位置 {index}",
                interpretation="该图蓝色柱体高于灰色柱体。" if index == 2 else None,
            )
            for index in range(14)
        )
        source_task_ref = ""

        async def read(_context: TaskToolContext) -> TaskObservation:
            """只模拟叶子来源内容；结果持久化、模型选择和查询归属使用产品实现。"""
            nonlocal source_task_ref
            source_task_ref = _context.task_ref
            return TaskObservation(
                tool_ref="knowledge.search", status="success", text="原资料片段。", citations=citations
            )

        class CorrectingModel(ScriptModel):
            """第二次准备前从真实持久流核对草稿从未发布，有限脚本不允许新增重试循环。"""

            checked_feedback = False

            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                if len(self.requests) == 3:
                    feedback = json.loads(request.messages[-1].content_text)
                    assert feedback["category"] == "answer_declaration"
                    assert [(issue["code"], issue["field"]) for issue in feedback["issues"]] == [
                        ("citation_conflict", "answer")]
                    async with database.database.transaction() as connection:
                        page = await collect_answer_stream(connection, source_task_ref, 1, None)
                    assert not page.terminal
                    # 引用内容须先验证。首稿没有进入用户流，也不应产生无来源的撤回事件。
                    assert not page.events
                    self.checked_feedback = True
                return await super().generate_turn(request)

        referenced = (*citations, *citations[:3])
        body = "已按原资料回答。" + "".join(f"[^{citation.citation_id}]" for citation in referenced)
        definitions = "\n".join(f"[^{citation.citation_id}]: /source-{index}"
                                for index, citation in enumerate(citations))
        model = CorrectingModel(native_tool_turn(("knowledge.search", {})),
            task_answer_turns(TaskFinish(answer=f"{body}\n\n{definitions}",
                                        citation_ids=tuple(c.citation_id for c in citations))),
            task_answer_turns(TaskFinish(answer=body, citation_ids=tuple(c.citation_id for c in citations))))
        database = _postgres_store()
        await database.database.astart()
        await database.astart()
        store = database
        task_store = PostgresTaskStore(database.database, message_writer=database.commit_task_message)
        authorization = _Authorization(task_store, now_utc)
        tasks = TaskService(
            task_store,
            TaskRunner(task_store, model, TaskToolBindings((Tool(read),)), TaskExecutionAuthorization(authorization)),
            authorization, round_admission=authorization,
        )
        conversation = ConversationService(
            store, UuidReferenceFactory(), task_service=tasks, task_authorization=authorization
        )
        trusted = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
        await tasks.astart()
        try:
            created = await conversation.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
            message = await conversation.send_message(
                created.conversation_id,
                ConversationMessageCreate(message_text="读取资料。", idempotency_key_ref="request_citations"),
                trusted.trace_id,
                trusted_context=trusted,
                execution_ref="execution_citations",
            )
            reference = message.display.cards[0].task_ref
            assert reference is not None
            completed = await tasks.wait(task_owner(trusted), reference, timeout_seconds=3)
            assert completed.state is TaskState.COMPLETED and completed.result is not None
            assert model.checked_feedback and completed.round.model_calls == len(model.requests) == 5
            assert completed.round.tool_calls == 3
            reopened = PostgresTaskStore(database.database, message_writer=database.commit_task_message)
            assert (await reopened.get(task_owner(trusted), reference)).result == completed.result
            async with database.database.transaction() as connection:
                page = await collect_answer_stream(connection, reference, 1, None)
            assert page.terminal and [event.event_type for event in page.events] == ["round.finished"]
            result = await conversation.get_conversation_citations(
                created.conversation_id, message.message_id, trusted_context=trusted
            )
            assert completed.result.text == "已按原资料回答。" + "".join(
                f"[^{number}]" for number in (*range(1, 15), 1, 2, 3))
            assert result.citation_count == 14
            assert result.model_dump()["citations"] == [
                {key: value for key, value in asdict(item).items() if key != "requires_context"} for item in citations
            ]
            other = build_test_trusted_context(
                principal_id="different_owner", authorization_space_ref="B" * 22, scope_refs=("ai.conversations.read",)
            )
            for context, message_id in ((other, message.message_id), (trusted, "missing_message")):
                with pytest.raises(ConversationServiceError) as denied:
                    await conversation.get_conversation_citations(
                        created.conversation_id, message_id, trusted_context=context
                    )
                assert denied.value.code is ErrorCode.CONVERSATION_NOT_FOUND
            authorization.revoked = True
            with pytest.raises(ConversationServiceError) as revoked:
                await conversation.get_conversation_citations(
                    created.conversation_id, message.message_id, trusted_context=trusted
                )
            assert revoked.value.code is ErrorCode.PERMISSION_DENIED
        finally:
            await tasks.aclose()
            await database.database.aclose()

    asyncio.run(scenario())


def test_cancelled_task_keeps_admission_and_updates_authorized_history() -> None:
    """任务取消应收口为已提交的 CANCELLED 助手消息，而非中断前台消息请求。"""

    class BlockedModel:
        """让原生模型调用停在可控异步点，供真实 PostgreSQL 消息执行链取消。"""

        def __init__(self) -> None:
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        def validate_request(self, _request: ModelRequest) -> None:
            """测试模型接受产品构造的原生请求。"""

        async def generate_turn(self, _request: ModelRequest) -> ModelTurn:
            """暂停到任务取消，或在测试放行后返回正常助手响应。"""
            self.entered.set()
            await self.release.wait()
            return await task_answer_turn(_request, TaskFinish(answer="正常完成。"))

    async def scenario() -> None:
        model = BlockedModel()
        database = _postgres_store()
        await database.database.astart()
        await database.astart()
        store = database
        task_store = PostgresTaskStore(database.database, message_writer=database.commit_task_message)
        authorization = _ConversationTaskAuthorization(task_store, now_utc)
        tasks = TaskService(
            task_store, TaskRunner(task_store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization)),
            authorization, round_admission=authorization,
        )
        conversation = ConversationService(
            store, UuidReferenceFactory(), task_service=tasks, task_authorization=authorization
        )
        trusted = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
        send_task: asyncio.Task[ConversationMessageData] | None = None
        await tasks.astart()
        try:
            created = await conversation.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
            request_key = "foreground_cancel_message"
            request = ConversationMessageCreate(message_text="执行一个可取消任务。", idempotency_key_ref=request_key)
            send_task = asyncio.create_task(
                conversation.send_message(
                    created.conversation_id,
                    request,
                    trusted.trace_id,
                    trusted_context=trusted,
                    execution_ref=UuidReferenceFactory.new_ref("execution"),
                )
            )
            await asyncio.wait_for(model.entered.wait(), timeout=3)
            candidates = await tasks.list(task_owner(trusted), conversation_id=created.conversation_id)
            assert len(candidates) == 1 and candidates[0].state is TaskState.RUNNING
            cancelled = await tasks.cancel(
                candidates[0].owner, candidates[0].task_ref, expected_revision=candidates[0].revision
            )
            assert cancelled.state is TaskState.CANCELLED
            response = await asyncio.wait_for(send_task, timeout=3)
            assert response.finish_reason is MessageFinishReason.TASK_HANDOFF
            detail = await conversation.get_conversation(created.conversation_id, trusted_context=trusted)
            assert [message.role for message in detail.messages] == [MessageRole.USER, MessageRole.ASSISTANT]
            assistant = detail.messages[-1]
            assert assistant.message_id == response.message_id
            assert assistant.finish_reason is MessageFinishReason.CANCELLED
            submission = await conversation.read_message_submission(
                created.conversation_id, request_key, trusted_context=trusted
            )
            assert submission is not None and submission.status == "completed"
            assert submission.assistant_message_id == response.message_id
        finally:
            model.release.set()
            if send_task is not None and (not send_task.done()):
                send_task.cancel()
                with suppress(asyncio.CancelledError):
                    await send_task
            await tasks.aclose()
            await database.database.aclose()

    asyncio.run(scenario())


pytestmark = pytest.mark.usefixtures("postgres_conversation_context")
