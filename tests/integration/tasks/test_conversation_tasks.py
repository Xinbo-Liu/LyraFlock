"""真实 PostgreSQL 会话受理连到统一任务核心，核答案单 owner 与多轮实际结果回读。"""

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import repeat
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import JsonValue

from agent_contracts.runtime.execution_budget import ExecutionBudget, bind_execution_budget
from agent_contracts.runtime.native_model import MessageRole, ModelRequest, ModelTurn
from agent_contracts.tasks.models import TaskAnswer, TaskAskUser, TaskFinish, TaskQuestionOption
from agent_contracts.tasks.outputs import markdown_output
from agent_runtime.errors import ModelNotDispatched
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.finalization import AssistantResponseFinalizer
from app.application.conversation.flow_state import MessageFlowContext
from app.application.conversation.service import ConversationService
from app.application.conversation.task_context import ConversationTaskContextBuilder
from app.application.tasks.authorization import TaskExecutionAuthorization, task_owner
from app.application.tasks.models import ExecutionRound, TaskRun, TaskState
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.conversation_store.attachments import PostgresAttachmentStore
from app.infrastructure.conversation_store.knowledge_maintenance import _redact_message_projections
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_locks import lock_knowledge_projection
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.attachments import AttachmentCreate
from app.schemas.common import now_utc
from app.schemas.conversation import (
    AnswerTaskInteraction,
    ConversationMessageCreate,
    ConversationMessageData,
    MessageFinishReason,
    TaskQuestionAnswerInput,
)
from app.schemas.response import ErrorCode
from app.schemas.tasks import TaskContinue, TaskCreate
from app.schemas.time_calibration import TimeCalibrationSnapshot
from app.schemas.window import ConversationCreateRequest
from tests.identity_access_test_support import build_test_trusted_context
from tests.integration.tasks.row_support import require_row
from tests.unit.conversation.conversation_api_test_support import _ConversationTaskAuthorization
from tests.unit.tasks.support import AnswerTurns, ScriptModel, task_answer_turns, task_ask_user_turn

pytestmark = pytest.mark.anyio


async def test_file_only_reply_appears_in_chat_and_resumes_the_original_question(factory: PostgresDatabase) -> None:
    """原问题卡可以只交文件；相同请求返回同一轮，历史显示文件和所回答的问题。"""
    database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    await database.astart()
    store = PostgresTaskStore(factory, message_writer=database.commit_task_message)
    authority = _ConversationTaskAuthorization(store, now_utc)
    model = ScriptModel(task_ask_user_turn(TaskAskUser(question="请补交报表附注原件。")),
                        task_ask_user_turn(TaskAskUser(question="还要核对哪一年度？")))
    tasks = TaskService(store, TaskRunner(store, model, TaskToolBindings(()), TaskExecutionAuthorization(authority)),
                        authority, round_admission=authority)
    service = ConversationService(database, UuidReferenceFactory(), task_service=tasks, task_authorization=authority)
    context = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
    owner = task_owner(context)
    try:
        conversation = await service.create_conversation(ConversationCreateRequest(), trusted_context=context)
        cid = conversation.conversation_id

        async def send(request: ConversationMessageCreate) -> ConversationMessageData:
            return await service.send_message(cid, request, context.trace_id, trusted_context=context,
                                              execution_ref="execution_" + str(request.idempotency_key_ref))

        first = await send(ConversationMessageCreate(message_text="核对资料口径", idempotency_key_ref="initial"))
        task_ref = first.display.cards[0].task_ref
        assert task_ref is not None
        waiting = await tasks.wait(owner, task_ref, timeout_seconds=3)
        assert waiting.question_step_ref is not None
        files = PostgresAttachmentStore(factory)
        content = b"annual report annex"
        upload = await files.register(owner, cid, AttachmentCreate(
            request_key="annex", filename="annex.pdf", media_type="application/pdf", size_bytes=len(content)))

        async def chunks() -> AsyncIterator[bytes]:
            yield content

        await files.put(owner, upload, sha256(content).hexdigest(), chunks())
        request = ConversationMessageCreate(idempotency_key_ref="file_reply", attachment_refs=[upload.attachment_ref],
            interaction=AnswerTaskInteraction(task_ref=task_ref, round_number=waiting.round.number,
                question_step_ref=waiting.question_step_ref, expected_revision=waiting.revision,
                answer=TaskQuestionAnswerInput()))
        response = await send(request)
        assert await send(request) == response
        assert (response.display.cards[0].task_ref, response.display.cards[0].task_round_number) == (task_ref, 2)
        page = await database.list_messages_page(authorization_space_ref=owner.namespace, conversation_id=cid,
                                                 limit=50, before_message_id=None)
        reply, = [message for message in page.items if message.reply_to_question is not None]
        assert reply.reply_to_question is not None
        assert reply.reply_to_question.question_step_ref == waiting.question_step_ref
        assert reply.content_text == "已补充原件，请继续原任务。"
        assert [file.attachment_ref for file in reply.display.attachments] == [upload.attachment_ref]
    finally:
        await tasks.aclose()
        await database.aclose()


async def test_recovered_message_cannot_refreeze_content_after_concurrent_revocation(factory: PostgresDatabase) -> None:
    """恢复已授权答案与冻结计划之间发生撤权时，真实会话库拒绝重新保存旧正文。"""

    async def scenario() -> None:
        database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        await database.astart()
        backend = PostgresTaskStore(database.database, message_writer=database.commit_task_message)
        task_store = backend
        authority = _ConversationTaskAuthorization(task_store, now_utc)
        model = ScriptModel(task_answer_turns(TaskFinish(answer="PRIVATE_LATE_PROJECTION")))
        tasks = TaskService(
            task_store, TaskRunner(task_store, model, TaskToolBindings(()), TaskExecutionAuthorization(authority)),
            authority, round_admission=authority,
        )
        service = ConversationService(
            database, UuidReferenceFactory(), task_service=tasks, task_authorization=authority
        )
        context = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
        await tasks.astart()
        try:
            created = await service.create_conversation(ConversationCreateRequest(), trusted_context=context)
            with (
                patch.object(AssistantResponseFinalizer, "commit", AsyncMock(side_effect=OSError("lost"))),
                pytest.raises(OSError, match="lost"),
            ):
                await service.send_message(
                    created.conversation_id,
                    ConversationMessageCreate(message_text="test", idempotency_key_ref="projection_race"),
                    context.trace_id,
                    trusted_context=context,
                    execution_ref="projection_race",
                )
            # 消息受理不等待模型；先让真实任务完成，才验证答案恢复与撤权的竞争边界。
            accepted = await tasks.list(task_owner(context), conversation_id=created.conversation_id)
            assert len(accepted) == 1
            completed = await tasks.wait(task_owner(context), accepted[0].task_ref, timeout_seconds=3)
            assert completed.state is TaskState.COMPLETED
            assert len(model.requests) == 1
            prepare = database.prepare_message_projection_finalization

            async def revoke_then_prepare(*args: Any, **kwargs: Any) -> bool:
                async with database.database.transaction() as connection:
                    task_ref = (require_row(await connection.fetch_one("SELECT task_ref FROM agent_tasks")))["task_ref"]
                current = await backend.inspect(task_owner(context), task_ref)
                await backend.control(
                    current.owner,
                    task_ref,
                    expected_revision=current.revision,
                    action="revoke",
                    now=current.updated_at + timedelta(seconds=1),
                    reason="authorization_revoked",
                )
                async with database.database.transaction() as connection:
                    await lock_knowledge_projection(connection)
                    await _redact_message_projections(connection, [task_ref])
                return await prepare(*args, **kwargs)

            with (
                patch.object(database, "prepare_message_projection_finalization", revoke_then_prepare),
                pytest.raises(ConversationServiceError),
            ):
                await service.read_message_submission(
                    created.conversation_id, "projection_race", trusted_context=context
                )
            async with database.database.transaction() as connection:
                assert (
                    require_row(await connection.fetch_one("SELECT count(*) FROM messages WHERE role='assistant'"))
                )["count"] == 0
                assert (
                    require_row(
                        await connection.fetch_one(
                            "SELECT count(*) FROM message_idempotency_records "
                            "WHERE prepared_finalization_json IS NOT NULL"
                        )
                    )
                )["count"] == 0
            assert len(model.requests) == 1
        finally:
            await tasks.aclose()

    await scenario()


@pytest.mark.parametrize("preparation_seconds", [28, 40])
async def test_message_admission_never_spends_request_budget_waiting_for_model(
    factory: PostgresDatabase, preparation_seconds: int
) -> None:
    """受控时钟模拟历史准备耗时；已有任务仍受理一次，剩余额度不足时直接交接。"""

    async def scenario() -> None:
        database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        await database.astart()
        task_store = PostgresTaskStore(database.database, message_writer=database.commit_task_message)
        authorization = _ConversationTaskAuthorization(task_store, now_utc)
        tasks = TaskService(
            task_store,
            TaskRunner(
                task_store,
                ScriptModel(task_answer_turns(TaskFinish(answer="额度内完成。"))),
                TaskToolBindings(()),
                TaskExecutionAuthorization(authorization),
            ),
            authorization, round_admission=authorization,
        )
        conversation = ConversationService(
            database, UuidReferenceFactory(), task_service=tasks, task_authorization=authorization
        )
        trusted = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
        elapsed = 0
        original_build = ConversationTaskContextBuilder.build

        async def prepare(builder: ConversationTaskContextBuilder, context: MessageFlowContext) -> dict[str, JsonValue]:
            nonlocal elapsed
            metadata = await original_build(builder, context)
            elapsed = preparation_seconds
            return metadata

        try:
            created = await conversation.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
            with (
                patch.object(ConversationTaskContextBuilder, "build", prepare),
                patch("agent_contracts.runtime.execution_budget.monotonic", side_effect=lambda: 100 + elapsed),
                patch.object(tasks, "wait", wraps=tasks.wait) as waiting,
                bind_execution_budget(ExecutionBudget(145)),
            ):
                response = await conversation.send_message(
                    created.conversation_id,
                    ConversationMessageCreate(message_text="检查原请求额度。", idempotency_key_ref="budget_request"),
                    trusted.trace_id,
                    trusted_context=trusted,
                    execution_ref="budget_execution",
                )
                task_ref = response.display.cards[0].task_ref
                assert task_ref is not None
                waiting.assert_not_called()
            completed = await tasks.wait(task_owner(trusted), task_ref, timeout_seconds=3)
            assert completed.state is TaskState.COMPLETED
            assert len(await tasks.list(task_owner(trusted), conversation_id=created.conversation_id)) == 1
        finally:
            await tasks.aclose()

    await scenario()


async def test_conversation_result_has_one_owner_and_history_reads_actual_answer(
    conversation_database: PostgresConversationStore, subtests: pytest.Subtests,
) -> None:
    """各种问法均交给模型任务。公开投影保留受理回复，后续轮次读取本会话的真实答案。"""
    questions = (
        "普通问题请直接回答。", "你能做什么", "现在能做什么", "你能做啥", "能帮我干啥", "能处理什么", "能处理哪些",
        "你可以处理哪些内容", "你能解决什么问题", "现在你能解决哪些问题", "能帮我解决哪些问题", "你能干什么",
        "请问现在你能做什么呢", "可执行哪些功能", "识别工具有哪些", "模块有哪些", "请说明识别工具怎么用",
        "识别工具有哪些风险", "模块有哪些规则", "功能有哪些风险", "这些功能有哪些问题", "能做什么风险分析",
        "材料识别风险是什么", "我不是问你能做什么，帮我识别活动意向", "别说你能做什么，直接识别设备24型号01",
        "你能做什么，并帮我查询240205.QX", "查询 240205.QX",
    )
    answers = tuple(f"已答复「{question}」。" for question in questions)

    def reply(request: ModelRequest) -> AnswerTurns:
        return task_answer_turns(TaskFinish(answer=f"已答复「{request.messages[-1].content_text}」。"))

    store = PostgresTaskStore(conversation_database.database, message_writer=conversation_database.commit_task_message)
    model = ScriptModel(*repeat(reply, len(questions) + 1))
    authorization = _ConversationTaskAuthorization(store, now_utc)
    tasks = TaskService(
        store, TaskRunner(store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization)),
        authorization, round_admission=authorization,
    )
    conversation = ConversationService(
        conversation_database, UuidReferenceFactory(), task_service=tasks, task_authorization=authorization,
    )
    trusted = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
    owner = task_owner(trusted)
    conversation_ids: list[str] = []
    await tasks.astart()
    try:
        for index, (question, answer) in enumerate(zip(questions, answers, strict=True)):
            created = await conversation.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
            conversation_ids.append(created.conversation_id)
            with subtests.test(question=question):
                response = await conversation.send_message(
                    created.conversation_id,
                    ConversationMessageCreate(message_text=question, idempotency_key_ref="request_first"),
                    trusted.trace_id, trusted_context=trusted, execution_ref=f"execution_first_{index}",
                )
                task_ref = response.display.cards[0].task_ref
                assert task_ref is not None
                run = await tasks.wait(owner, task_ref, timeout_seconds=3)
                assert run.result is not None and run.result.text == answer
                assert run.round.model_calls == 1
                user_message = model.requests[-1].messages[-1]
                assert user_message.role is MessageRole.USER and user_message.content_text == question
                assert response.finish_reason is MessageFinishReason.TASK_HANDOFF
                assert response.answer is not None and answer not in response.model_dump_json()
                async with conversation_database.database.transaction() as connection:
                    messages = await connection.fetch_all(
                        "SELECT content_text FROM messages WHERE role='assistant' AND conversation_id=%s",
                        (created.conversation_id,),
                    )
                    records = await connection.fetch_all(
                        "SELECT response_json FROM message_idempotency_records WHERE conversation_id=%s",
                        (created.conversation_id,),
                    )
                assert [row["content_text"] for row in messages] == [response.answer]
                assert len(records) == 1 and response.answer in records[0]["response_json"]
                assert "history" not in (await store.inspect(owner, task_ref)).metadata

        followup = await conversation.send_message(
            conversation_ids[0],
            ConversationMessageCreate(message_text="结合上一轮说明。", idempotency_key_ref="request_second"),
            trusted.trace_id, trusted_context=trusted, execution_ref="execution_second",
        )
        task_ref = followup.display.cards[0].task_ref
        assert task_ref is not None
        completed = await tasks.wait(owner, task_ref, timeout_seconds=3)
        assert completed.state is TaskState.COMPLETED
        history = {
            message.content_text for message in model.requests[-1].messages if message.role is MessageRole.ASSISTANT
        }
        assert set(answers).intersection(history) == {answers[0]}
    finally:
        await tasks.aclose()


@pytest.mark.parametrize("followup_entry", ("message", "task"))
async def test_followup_inherits_completed_continuation_without_replacing_original_message(
    factory: PostgresDatabase, followup_entry: str
) -> None:
    """原消息绑定暂停轮；明确继续的新轮结果仍经授权进入后续两个受理入口。"""

    async def scenario() -> None:
        database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        await database.astart()
        store = database
        task_store = PostgresTaskStore(database.database, message_writer=database.commit_task_message)

        def not_dispatched(request: ModelRequest) -> ModelTurn:
            """只注入已证实零派发失败，后续轮次仍走完整原生执行和真实 PostgreSQL。"""
            raise ModelNotDispatched("model_not_dispatched")

        continued_answer = "继续执行后已确认的唯一结论。"
        intervening_answers = [f"继续前已完成的其他结论 {index}。" for index in range(TASK_POLICY.history_messages)]
        model = ScriptModel(
            not_dispatched,
            task_answer_turns(TaskFinish(answer=continued_answer)),
            task_answer_turns(TaskFinish(answer="已结合继续后的结论。")),
        )
        authority = _ConversationTaskAuthorization(task_store, now_utc)
        tasks = TaskService(
            task_store, TaskRunner(task_store, model, TaskToolBindings(()), TaskExecutionAuthorization(authority)),
            authority, round_admission=authority,
        )
        conversation = ConversationService(
            store, UuidReferenceFactory(), task_service=tasks, task_authorization=authority
        )
        trusted = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
        owner = task_owner(trusted)
        try:
            created = await conversation.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
            first = await conversation.send_message(
                created.conversation_id,
                ConversationMessageCreate(message_text="核对本次目标。", idempotency_key_ref="continued_first"),
                trusted.trace_id,
                trusted_context=trusted,
                execution_ref="continued_initial",
            )
            bound_task = first.display.cards[0].task_ref
            assert bound_task is not None
            await tasks.wait(task_owner(trusted), bound_task, timeout_seconds=3)
            task_ref = first.display.cards[0].task_ref
            assert task_ref is not None and first.display.cards[0].task_round_number == 1
            waiting = await tasks.wait(owner, task_ref, timeout_seconds=3)
            assert waiting.state is TaskState.WAITING_INPUT and waiting.question is None
            for index, answer in enumerate(intervening_answers):
                now = datetime.now(UTC)
                historical = await task_store.admit(
                    TaskRun(
                        task_ref=f"task_intervening_{index}",
                        owner=owner,
                        request_key=f"continued_intervening_{index}",
                        input_digest=str(index),
                        goal=f"另一个独立问题 {index}。",
                        created_at=now,
                        updated_at=now,
                        round=ExecutionRound(
                            time_calibration=TimeCalibrationSnapshot(),
                            number=1, started_at=now, deadline_at=now + timedelta(seconds=600)),
                        metadata={**waiting.metadata, "user_message_id": f"user_intervening_{index}"},
                    )
                )
                historical = await task_store.claim(
                    owner,
                    historical.task_ref,
                    expected_revision=historical.revision,
                    claim_ref=f"claim_intervening_{index}",
                    now=now,
                    lease_expires_at=now + timedelta(seconds=30),
                )
                await task_store.save(
                    historical.model_copy(
                        update={
                            "state": TaskState.COMPLETED,
                            "result": TaskAnswer(outputs=(markdown_output(answer),)),
                            "claim_ref": None,
                            "lease_expires_at": None,
                        }
                    ),
                    expected_revision=historical.revision,
                    claim_ref=historical.claim_ref,
                )
            await conversation.tasks.continue_task(
                trusted, task_ref, TaskContinue(expected_revision=waiting.revision,
                    round_number=waiting.round.number, idempotency_key_ref="continued_retry")
            )
            completed = await tasks.wait(owner, task_ref, timeout_seconds=3)
            assert completed.round.number == 2 and completed.result is not None
            assert completed.result.text == continued_answer
            if followup_entry == "message":
                admitted_message = await conversation.send_message(
                    created.conversation_id,
                    ConversationMessageCreate(
                        message_text="结合继续后的结论说明。", idempotency_key_ref="continued_followup"
                    ),
                    trusted.trace_id,
                    trusted_context=trusted,
                    execution_ref="continued_followup",
                )
                bound_task = admitted_message.display.cards[0].task_ref
                assert bound_task is not None
                await tasks.wait(task_owner(trusted), bound_task, timeout_seconds=3)
            else:
                submitted = await conversation.tasks.create(
                    trusted,
                    TaskCreate(
                        conversation_id=created.conversation_id,
                        request_key="continued_followup",
                        goal="结合继续后的结论说明。",
                    ),
                )
                await tasks.wait(owner, submitted.task_ref, timeout_seconds=3)
            assert len(model.requests) == 3
            answers = [
                message.content_text
                for message in model.requests[-1].messages
                if message.role is MessageRole.ASSISTANT and message.content_text
            ]
            assert answers == [*intervening_answers[-(TASK_POLICY.history_messages // 2) :], continued_answer]
            original_round = await tasks.history_entry(
                owner, task_ref, round_number=1, scope=None, space_ref=None, source_refs=()
            )
            assert original_round is not None and original_round.state_only
            assert '"state": "waiting_input"' in original_round.text
            assert '"reason": "model_not_dispatched"' in original_round.text
            assert continued_answer not in original_round.text
            async with database.database.transaction() as connection:
                original_message = await connection.fetch_one(
                    "SELECT content_text FROM messages WHERE message_id=%s", (first.message_id,)
                )
                assert original_message is not None and original_message["content_text"] == first.answer
        finally:
            await tasks.aclose()

    await scenario()


@pytest.mark.parametrize("break_at", ["new_task", "answer_task"])
@pytest.mark.parametrize("recover_via", ["send", "submission"])
async def test_admitted_interaction_recovers_original_task_round_and_message(
    factory: PostgresDatabase, break_at: str, recover_via: str
) -> None:
    """受理后消息终结失败，原请求重放或只读查询都采用原受理轮，不重复运行。"""

    async def scenario() -> None:
        database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        await database.astart()
        store = database
        task_store = PostgresTaskStore(database.database, message_writer=database.commit_task_message)
        model = ScriptModel(
            task_ask_user_turn(TaskAskUser(question="选择第一个还是第二个资料版本？", options=(
                TaskQuestionOption(option_id="first", label="第一个"),
                TaskQuestionOption(option_id="second", label="第二个"),
            ))),
            task_ask_user_turn(TaskAskUser(question="第二个版本采用含税口径，是否确认？")),
            task_answer_turns(TaskFinish(answer="已按第二个版本的含税口径完成。")),
        )
        authority = _ConversationTaskAuthorization(task_store, now_utc)
        tasks = TaskService(
            task_store, TaskRunner(task_store, model, TaskToolBindings(()), TaskExecutionAuthorization(authority)),
            authority, round_admission=authority,
        )
        service = ConversationService(store, UuidReferenceFactory(), task_service=tasks, task_authorization=authority)
        context = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
        owner = task_owner(context)
        try:
            created = await service.create_conversation(ConversationCreateRequest(), trusted_context=context)
            first = ConversationMessageCreate(message_text="核对资料口径", idempotency_key_ref="request_first")

            async def send(request: ConversationMessageCreate, *, crash: bool = False) -> ConversationMessageData:
                """注入唯一提交器故障；任务受理、执行、数据库与恢复均用产品实现。"""
                if crash:
                    failed_commit = AsyncMock(side_effect=OSError("commit_lost"))
                    with (
                        patch.object(AssistantResponseFinalizer, "commit", failed_commit),
                        pytest.raises(OSError, match="commit_lost"),
                    ):
                        await service.send_message(
                            created.conversation_id,
                            request,
                            context.trace_id,
                            trusted_context=context,
                            execution_ref="exec_interrupted",
                        )
                    async with database.database.transaction() as connection:
                        assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_tasks")))[
                            "count"
                        ] == 1
                    if recover_via == "submission":
                        assert request.idempotency_key_ref is not None
                        submission = await service.read_message_submission(
                            created.conversation_id, request.idempotency_key_ref, trusted_context=context
                        )
                        assert submission is not None and submission.status == "completed"
                        response = await service.try_replay_completed_message(
                            created.conversation_id, request, trusted_context=context
                        )
                        assert response is not None and response.message_id == submission.assistant_message_id
                        return response
                return await service.send_message(
                    created.conversation_id,
                    request,
                    context.trace_id,
                    trusted_context=context,
                    execution_ref="exec_recovered",
                )

            first_response = await send(first, crash=break_at == "new_task")
            task_ref = first_response.display.cards[0].task_ref
            assert task_ref is not None
            waiting = await tasks.wait(owner, task_ref, timeout_seconds=3)
            assert waiting.question_step_ref is not None
            first_input = ConversationMessageCreate(
                idempotency_key_ref="request_second",
                interaction=AnswerTaskInteraction(
                    answer=TaskQuestionAnswerInput(selected_option_id="second", text="供审核"),
                    task_ref=task_ref,
                    round_number=1,
                    question_step_ref=waiting.question_step_ref,
                    expected_revision=waiting.revision,
                ),
            )
            response = await send(first_input, crash=break_at == "answer_task")
            assert response.display.cards[0].task_round_number == 2
            assert await send(first_input) == response
            second_waiting = await tasks.wait(owner, task_ref, timeout_seconds=3)
            assert second_waiting.round.number == 2 and second_waiting.question_step_ref is not None
            with pytest.raises(ConversationServiceError) as conflict:
                await send(first_input.model_copy(update={"idempotency_key_ref": "request_competing"}))
            assert conflict.value.code is ErrorCode.TASK_CONFLICT
            final = await send(
                ConversationMessageCreate(
                    idempotency_key_ref="request_third",
                    interaction=AnswerTaskInteraction(
                        answer=TaskQuestionAnswerInput(text="是"),
                        task_ref=task_ref,
                        expected_revision=second_waiting.revision,
                        round_number=2,
                        question_step_ref=second_waiting.question_step_ref,
                    ),
                )
            )
            assert final.display.cards[0].task_round_number == 3
            await tasks.wait(owner, task_ref, timeout_seconds=3)
            assert len(model.requests) == 4
            task_context = [
                (message.role, message.content_text)
                for message in model.requests[-1].messages
                if message.role in {MessageRole.USER, MessageRole.ASSISTANT} and message.content_text
            ]
            assert task_context == [
                (MessageRole.USER, "核对资料口径"),
            ]
            answers = [json.loads(message.content_text) for message in model.requests[-1].messages
                       if message.role is MessageRole.TOOL and '"question_step_ref"' in message.content_text]
            assert [answer["answer"] for answer in answers] == ["第二个\n\n补充说明：供审核", "是"]
            assert answers[0]["selected_option_id"] == "second"
            old = await service.tasks.round(context, task_ref, 1)
            assert not old.is_current and old.question == "选择第一个还是第二个资料版本？"
            assert old.result.text is None
            assert old.question_answer is not None and old.question_answer.answer == "第二个\n\n补充说明：供审核"
            assert old.question_answer.selected_option_id == "second"
            assert [option.option_id for option in old.question_options] == ["first", "second"]
            assert old.question_answer.accepted_round_number == 2
            page = await store.list_messages_page(authorization_space_ref=context.authorization_space_ref,
                                                 conversation_id=created.conversation_id, limit=50,
                                                 before_message_id=None)
            replies = [message for message in page.items if message.reply_to_question is not None]
            assert len(replies) == 2
            window = await store.get_conversation_context(authorization_space_ref=context.authorization_space_ref,
                conversation_id=created.conversation_id, history_limit=6, include_task_inputs=True)
            assert window is not None
            users = [m.message_id for m in window.conversation.messages if m.role.value == "user"]
            assert len(users) == 3
            assert window.conversation.task_inputs == {mid: (task_ref, i) for i, mid in enumerate(users, 1)}
            assert replies[0].message_id == old.question_answer.user_message_id
            assert replies[0].reply_to_question is not None
            assert replies[0].reply_to_question.round_number == 1
            assert replies[0].reply_to_question.question_step_ref == old.question_step_ref
            async with database.database.transaction() as connection:
                assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_tasks")))["count"] == 1
                assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_task_rounds")))["count"] == 3
                assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM messages")))["count"] == 6
                assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM agent_task_input_receipts")))[
                    "count"
                ] == 2
                accepted_message = await connection.fetch_one(
                    "SELECT user_message_id,idempotency_key_ref,request_hash "
                    "FROM message_idempotency_records WHERE assistant_message_id=%s",
                    (response.message_id,),
                )
            assert accepted_message is not None
            user_message_id, original_key, request_hash = tuple(accepted_message.values())
            original = await tasks.message_round(
                owner, created.conversation_id, user_message_id, request_hash, original_key
            )
            assert original == (task_ref, 2)
            assert (await tasks.get(owner, task_ref)).round.number == 3
            assert (await tasks.read_round(owner, *original)).snapshot.question == "第二个版本采用含税口径，是否确认？"
            assert (
                await tasks.message_round(
                    owner, created.conversation_id, user_message_id, request_hash, "other_partition_key"
                )
                is None
            )
            assert (
                await tasks.message_round(owner, created.conversation_id, "msg_unrelated", request_hash, original_key)
                is None
            )
        finally:
            await tasks.aclose()

    await scenario()
