"""真实会话事务验证前台替换、晚到执行和固定新轮回执。"""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256

import pytest

from agent_contracts.tasks.models import TaskAnswer, TaskAskUser, TaskQuestionOption
from agent_contracts.tasks.outputs import OutputAddress, markdown_output
from app.application.conversation.contracts import StoredMessage
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.task_projection import TaskMessageProjectionAccess
from app.application.tasks.errors import TaskAuthorizationDenied, TaskConflict, TaskContinuationNotAdmitted
from app.application.tasks.foreground import control_decision
from app.application.tasks.models import (
    QUESTION_OUTCOME,
    TaskInputReceipt,
    TaskMessageCommit,
    TaskOwner,
    TaskQuestionOutcome,
    TaskRun,
    TaskState,
    TaskStep,
)
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.user import task_round, task_summary
from app.infrastructure.conversation_store.attachments import PostgresAttachmentStore
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction, utc_microseconds
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from app.schemas.attachments import AttachmentCreate
from app.schemas.conversation import ConversationMessageDisplay, DisplayCard, MessageFinishReason, MessageRole
from app.schemas.response import ErrorCode
from tests.integration.tasks.support import _NOW, _OWNER, _dispatch, _run
from tests.unit.tasks.support import Authorization, ScriptModel, task_ask_user_turn

pytestmark = pytest.mark.anyio


async def _conversation(database: PostgresDatabase, reference: str) -> PostgresConversationStore:
    store = PostgresConversationStore(database, storage_generation=database.profile.storage_generation)
    async with database.transaction() as connection:
        await connection.execute(
            "INSERT INTO conversations(authorization_space_ref,conversation_id,context_snapshot_ref,"
            "context_snapshot_hash,audit_ref,created_at,updated_at,deleted_at,next_sequence) "
            "VALUES (%s,%s,'context_test','hash_test',%s,%s,%s,NULL,0)",
            (_OWNER.namespace, reference, "audit_" + reference, utc_microseconds(_NOW), utc_microseconds(_NOW)),
        )
    return store


def _input(reference: str, conversation: str = "conversation_foreground") -> tuple[TaskRun, TaskMessageCommit]:
    message_id = "message_" + reference
    run = _run(ref=reference, key=f"{conversation}:{message_id}").model_copy(update={
        "metadata": {"conversation_id": conversation, "user_message_id": message_id}, "source_scope": (),
    })
    return run, TaskMessageCommit(conversation_id=conversation, message_id=message_id, text=run.goal,
        created_at=_NOW, execution_ref="execution_" + reference)


async def test_new_goal_closes_only_the_committed_foreground_and_rejects_late_writes(
    factory: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation = await _conversation(factory, "conversation_foreground")
    store = PostgresTaskStore(factory, clock=lambda: _NOW, message_writer=conversation.commit_task_message)
    first, message = _input("task_first")
    first = await store.admit(first, message=message, expected_control_version="empty")
    observed = (await store.foreground(_OWNER, message.conversation_id)).version
    first = await store.claim(_OWNER, first.task_ref, expected_revision=first.revision,
                              claim_ref="claim_first", now=_NOW, lease_expires_at=_NOW + timedelta(seconds=60))
    first, step = await _dispatch(store, first)
    assert (await store.foreground(_OWNER, message.conversation_id)).version == observed
    background = await store.admit(_run(ref="task_background", key="independent").model_copy(
        update={"metadata": {"conversation_id": message.conversation_id}}))
    second, next_message = _input("task_second")
    writer = conversation.commit_task_message

    async def failed_write(connection: PostgresTransaction, owner: object, message: TaskMessageCommit) -> None:
        await writer(connection, _OWNER, message)
        raise RuntimeError("rollback_after_message")

    with pytest.raises(TaskConflict, match="task_foreground_changed"):
        await store.admit(second, message=next_message, expected_control_version=observed)
    assert await store.get(_OWNER, first.task_ref) == first
    with monkeypatch.context() as patch:
        patch.setattr(store, "_message_writer", failed_write)
        with pytest.raises(RuntimeError, match="rollback_after_message"):
            await store.admit(second, message=next_message, expected_control_version=observed,
                              selected_task_ref=first.task_ref)
    assert await store.get(_OWNER, first.task_ref) == first
    async with factory.transaction(read_only=True) as connection:
        assert await connection.fetch_one("SELECT 1 FROM messages WHERE message_id=%s",
                                          (next_message.message_id,)) is None
    admitted = await store.admit(second, message=next_message, expected_control_version=observed,
                                 selected_task_ref=first.task_ref)
    ended = await store.get(_OWNER, first.task_ref)
    assert ended.state is TaskState.CANCELLED and ended.reason == "task_superseded" and ended.claim_ref is None
    decision = control_decision(ended)
    assert decision is not None and decision.successor_task_ref == second.task_ref
    assert admitted.metadata["previous_task_ref"] == first.task_ref
    assert (await store.steps(_OWNER, first.task_ref))[0].state == "unknown"
    assert (await store.get(_OWNER, background.task_ref)).state is TaskState.QUEUED
    with pytest.raises(TaskConflict, match="task_revision_conflict"):
        await store.save(first, expected_revision=first.revision, claim_ref=first.claim_ref, step=step)
    with pytest.raises(TaskConflict):
        await store.write_answer_stream(_OWNER, first.task_ref, round_number=1, claim_ref="claim_first",
                                         draft_ref="draft_late", action="begin", text="迟到的草稿")
    replay = await store.admit(second, message=next_message, expected_control_version=observed,
                               selected_task_ref=first.task_ref)
    assert replay.task_ref == admitted.task_ref
    third, third_message = _input("task_third")
    with pytest.raises(TaskConflict, match="task_foreground_changed"):
        await store.admit(third, message=third_message, expected_control_version=observed)
    foreground = await store.foreground(_OWNER, message.conversation_id)
    assert foreground.current is not None and foreground.current.task_ref == second.task_ref


async def test_amendment_claims_only_own_files_and_fences_late_worker(factory: PostgresDatabase) -> None:
    """新材料、用户消息、原轮收束与回执一起提交，其他会话的文件不能部分生效。"""
    conversation = await _conversation(factory, "conversation_foreground")
    await _conversation(factory, "other_conversation")
    store = PostgresTaskStore(factory, clock=lambda: _NOW, message_writer=conversation.commit_task_message)
    files = PostgresAttachmentStore(factory)
    run, original = _input("task_amended")
    run = await store.admit(run, message=original, expected_control_version="empty")
    run = await store.claim(_OWNER, run.task_ref, expected_revision=run.revision, claim_ref="claim_old",
                            now=_NOW, lease_expires_at=_NOW + timedelta(seconds=60))
    run, step = await _dispatch(store, run)
    content = b"annual annex"
    digest = sha256(content).hexdigest()

    async def upload(conversation_id: str) -> str:
        registration = await files.register(_OWNER, conversation_id, AttachmentCreate(
            request_key="register", filename="annex.pdf", media_type="application/pdf", size_bytes=len(content)))

        async def chunks() -> AsyncIterator[bytes]:
            yield content

        return (await files.put(_OWNER, registration, digest, chunks())).attachment_ref

    own = await upload(original.conversation_id)
    foreign = await upload("other_conversation")
    moment = run.updated_at + timedelta(seconds=1)
    answer = "按补交的附表复核"
    message = TaskMessageCommit(conversation_id=original.conversation_id, message_id="additional_message",
                                text=answer, created_at=moment, execution_ref="additional_execution")
    next_round = run.round.model_copy(update={"number": 2, "started_at": moment, "tool_calls": 0})

    async def amend(refs: tuple[str, ...], key: str) -> TaskInputReceipt:
        return await store.answer_input(_OWNER, run.task_ref, expected_revision=None, round_number=1,
            question_step_ref=None, request_key=key, input_digest="b" * 64, answer=answer, message=message,
            new_round=next_round, now=moment, attachment_refs=refs)

    with pytest.raises(TaskConflict, match="attachment_unavailable"):
        await amend((own, foreign), "bad_input")
    assert await store.get(_OWNER, run.task_ref) == run
    async with factory.transaction(read_only=True) as tx:
        assert await tx.fetch_one("SELECT 1 FROM messages WHERE message_id=%s", (message.message_id,)) is None
        assert await tx.fetch_one("SELECT 1 FROM conversation_attachments WHERE attachment_ref=%s AND state='ready'",
                                  (own,))
    receipt = await amend((own,), "good_input")
    assert await amend((own,), "good_input") == receipt
    current = await store.get(_OWNER, run.task_ref)
    assert current.task_ref == receipt.task_ref == run.task_ref and current.goal == run.goal
    assert current.round.number == receipt.accepted_round_number == 2
    assert "attachment_refs" not in current.metadata
    assert current.metadata["offered_attachment_refs"] == [own]
    assert current.metadata["attachment_digests"] == {own: digest}
    assert current.metadata["attachment_catalog"] == [
        {"attachment_ref": own, "filename": "annex.pdf", "available": True}]
    assert current.user_inputs[-1].answer == answer and receipt.question_step_ref is None
    with pytest.raises(TaskConflict, match="task_revision_conflict"):
        await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=step)
    assert (await store.steps(_OWNER, run.task_ref))[0].state == "unknown"
    async with factory.transaction(read_only=True) as tx:
        assert await tx.fetch_one("SELECT 1 FROM conversation_attachments WHERE attachment_ref=%s AND state='attached'",
                                  (own,))
        await validate_task_records(tx)


async def test_historical_order_is_proven_by_messages_and_missing_links_need_a_selection(
    factory: PostgresDatabase,
) -> None:
    conversation = await _conversation(factory, "conversation_foreground")
    moment = _NOW
    store = PostgresTaskStore(factory, clock=lambda: moment, message_writer=conversation.commit_task_message)
    waiting = {}
    # 多个存量待答根任务以真实用户消息序号定先后，相同创建时间不提供证据。
    for reference in ("task_old", "task_latest"):
        run, message = _input(reference)
        run = await store.admit(run)
        async with factory.transaction() as connection:
            await conversation.commit_task_message(connection, _OWNER, message)
        run = await store.claim(_OWNER, reference, expected_revision=run.revision, claim_ref="claim_" + reference,
                                now=_NOW, lease_expires_at=_NOW + timedelta(seconds=60))
        question = TaskQuestionOutcome(question="请确认所选方案。", options=(
            TaskQuestionOption(option_id="first", label="方案甲"),
        ), report=TaskAnswer(outputs=(markdown_output("已核对的阶段报告。"),)))
        step = TaskStep(task_ref=reference, round_number=1, sequence=1, step_ref="question_" + reference,
            kind="validation", state="completed", created_at=_NOW, updated_at=_NOW,
            input_json="{}", result_json=QUESTION_OUTCOME.dump_json(question).decode())
        run = await store.save(run, expected_revision=run.revision, claim_ref=run.claim_ref, step=step)
        waiting[reference] = await store.save(run.model_copy(update={
            "state": TaskState.WAITING_INPUT, "question": question.question, "question_options": question.options,
            "question_step_ref": step.step_ref, "result": question.report, "reason": "user_input",
            "claim_ref": None, "lease_expires_at": None,
        }), expected_revision=run.revision, claim_ref=run.claim_ref)
    background = await store.admit(_run(ref="task_background", key="independent").model_copy(update={
        "metadata": {"conversation_id": "conversation_foreground"},
    }))
    background = await store.control(_OWNER, background.task_ref, expected_revision=background.revision,
                                     action="wait", now=_NOW, reason="repeated_invalid_output")
    moment = _NOW + timedelta(seconds=30)
    current = await store.foreground(_OWNER, "conversation_foreground")
    latest = waiting["task_latest"]
    assert current.current is not None and current.current.task_ref == latest.task_ref
    ended = await store.get(_OWNER, "task_old")
    assert ended.state is TaskState.CANCELLED and ended.updated_at == moment
    assert ended.round == waiting["task_old"].round and ended.reason == "task_superseded"
    decision = control_decision(ended)
    assert decision is not None and decision.at == moment
    assert (ended.question, ended.question_options, ended.question_step_ref, ended.result) == (
        waiting["task_old"].question, waiting["task_old"].question_options,
        waiting["task_old"].question_step_ref, waiting["task_old"].result)
    authorization = Authorization()
    service = TaskService(store, TaskRunner(store, ScriptModel(), TaskToolBindings(()), authorization), authorization)
    read = await service.read_round(_OWNER, ended.task_ref, 1)
    published = task_round(read.current, read.snapshot)
    assert published.state == "cancelled" and published.question == ended.question
    assert published.result.text == "已核对的阶段报告。"
    moment += timedelta(seconds=1)
    assert await store.foreground(_OWNER, "conversation_foreground") == current
    assert await store.get(_OWNER, ended.task_ref) == ended
    assert await store.get(_OWNER, latest.task_ref) == latest
    assert await store.get(_OWNER, background.task_ref) == background
    missing, _ = _input("task_unlinked")
    await store.admit(missing)
    unresolved = await store.foreground(_OWNER, "conversation_foreground")
    assert unresolved.current is None
    assert {run.task_ref for run in unresolved.unresolved} == {"task_latest", "task_unlinked"}
    assert await store.get(_OWNER, latest.task_ref) == latest
    selected, message = _input("task_selected")
    selected = selected.model_copy(update={"created_at": moment, "updated_at": moment,
        "round": selected.round.model_copy(update={"started_at": moment,
                                                    "deadline_at": moment + timedelta(seconds=600)})})
    message = message.model_copy(update={"created_at": moment})
    with pytest.raises(TaskConflict, match="task_foreground_unresolved"):
        await store.admit(selected, message=message, expected_control_version=unresolved.version)
    await store.admit(selected, message=message, expected_control_version=unresolved.version,
                      selected_task_ref=missing.task_ref)
    assert (await store.get(_OWNER, "task_old")).reason == "task_superseded"
    assert (await store.get(_OWNER, "task_unlinked")).reason == "task_superseded"
    assert (await store.get(_OWNER, latest.task_ref)).reason == "task_superseded"
    resolved = await store.foreground(_OWNER, "conversation_foreground")
    assert not resolved.unresolved and resolved.current is not None and resolved.current.task_ref == selected.task_ref
    async with factory.transaction(read_only=True) as connection:
        await validate_task_records(connection)
    await service.aclose()


async def test_recovery_ends_only_the_proven_old_foreground_and_keeps_original_history(
    factory: PostgresDatabase,
) -> None:
    conversation = await _conversation(factory, "conversation_foreground")
    await _conversation(factory, "conversation_other")
    moment = _NOW
    store = PostgresTaskStore(factory, clock=lambda: moment, message_writer=conversation.commit_task_message)
    old, message = _input("task_old")
    old = old.model_copy(update={"metadata": {**old.metadata, "history": "原轮已授权的历史正文"}})
    old = await store.admit(old, message=message, expected_control_version="empty")
    old = await store.claim(_OWNER, old.task_ref, expected_revision=old.revision, claim_ref="claim_old",
                            now=_NOW, lease_expires_at=_NOW + timedelta(seconds=60))
    old, step = await _dispatch(store, old)
    # 已存在的多个开放任务只由消息序号提供先后证据，不以相同创建时间推断。
    latest, message = _input("task_latest")
    latest = await store.admit(latest)
    async with factory.transaction() as connection:
        await conversation.commit_task_message(connection, _OWNER, message)
    latest = await store.control(_OWNER, latest.task_ref, expected_revision=latest.revision,
                                 action="cancel", now=_NOW)
    background = await store.admit(_run(ref="task_background", key="independent").model_copy(update={
        "metadata": {"conversation_id": "conversation_foreground"},
    }))
    other, message = _input("task_other", "conversation_other")
    other = await store.admit(other, message=message, expected_control_version="empty")
    model, authorization = ScriptModel(), Authorization()
    authorization.allowed = False
    moment = _NOW + timedelta(seconds=90)
    runner = TaskRunner(store, model, TaskToolBindings(()), authorization, clock=lambda: moment)
    recovered = await runner.run(old)
    ended = await store.get(_OWNER, old.task_ref)
    assert recovered.state is TaskState.CANCELLED and recovered.reason == "task_superseded"
    assert ended.round == old.round and ended.updated_at == moment
    assert ended.metadata["history"] == old.metadata["history"]
    assert ended.metadata["control_decision"] == {
        "kind": "task_superseded", "at": moment.isoformat(), "round_number": old.round.number,
        "previous_reason": old.reason, "successor_task_ref": latest.task_ref,
    }
    assert (await store.steps(_OWNER, old.task_ref)) == (step.interrupted(moment),)
    assert not model.requests and not authorization.calls and recovered.result is None
    assert "history" not in recovered.metadata
    with pytest.raises(TaskConflict, match="task_claim_conflict"):
        await store.claim(_OWNER, old.task_ref, expected_revision=old.revision, claim_ref="late_claim",
                          now=moment, lease_expires_at=moment + timedelta(seconds=30))
    await runner.run(old)
    await store.recover(_OWNER, old.task_ref, now=moment + timedelta(days=1))
    assert await store.get(_OWNER, old.task_ref) == ended
    assert await store.get(_OWNER, latest.task_ref) == latest
    assert (await store.foreground(_OWNER, "conversation_foreground")).current is None
    for independent in (background, other):
        unchanged = await store.recover(_OWNER, independent.task_ref, now=moment)
        assert unchanged.state is TaskState.QUEUED and unchanged.revision == independent.revision
        claimed = await store.claim(_OWNER, independent.task_ref, expected_revision=unchanged.revision,
                                    claim_ref="claim_" + independent.task_ref, now=moment,
                                    lease_expires_at=moment + timedelta(seconds=30))
        assert claimed.state is TaskState.RUNNING
    async with factory.transaction(read_only=True) as connection:
        await validate_task_records(connection)


async def test_recovery_pauses_ambiguous_foreground_and_claim_rechecks_after_recovery(
    factory: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation = await _conversation(factory, "conversation_foreground")
    moment = _NOW + timedelta(seconds=10)
    store = PostgresTaskStore(factory, clock=lambda: moment, message_writer=conversation.commit_task_message)
    first, message = _input("task_first")
    first = await store.admit(first, message=message, expected_control_version="empty")
    missing, _ = _input("task_unlinked")
    model, authorization = ScriptModel(), Authorization()
    runner = TaskRunner(store, model, TaskToolBindings(()), authorization, clock=lambda: moment)
    claim = store.claim

    async def changed_before_claim(owner: TaskOwner, task_ref: str, *, expected_revision: int,
                                   claim_ref: str, now: datetime, lease_expires_at: datetime) -> TaskRun:
        await store.admit(missing)
        return await claim(owner, task_ref, expected_revision=expected_revision, claim_ref=claim_ref,
                           now=now, lease_expires_at=lease_expires_at)

    with monkeypatch.context() as patch:
        patch.setattr(store, "claim", changed_before_claim)
        with pytest.raises(TaskConflict, match="task_foreground_changed"):
            await runner.run(first)
    assert (await store.get(_OWNER, first.task_ref)).revision == first.revision
    assert not model.requests
    observed = await store.foreground(_OWNER, "conversation_foreground")
    paused = []
    for scheduled in (first, missing):
        paused.append(await runner.run(scheduled))
        assert paused[-1].state is TaskState.WAITING_INPUT
        assert task_summary(paused[-1]).reason_code == "task_foreground_unresolved"
    assert not model.requests
    assert (await store.foreground(_OWNER, "conversation_foreground")).version == observed.version
    service = TaskService(store, runner, authorization, clock=lambda: moment)
    projected = await TaskMessageProjectionAccess(service).control(_OWNER, "conversation_foreground")
    assert projected.current_task is None and len(projected.unresolved_tasks) == 2
    assert all(target.reason_code == "task_foreground_unresolved" and target.actions == ["stop"]
               for target in projected.unresolved_tasks)
    restarted = TaskRunner(store, model, TaskToolBindings(()), authorization, clock=lambda: moment)
    for original in paused:
        assert await restarted.run(original) == original
        assert await store.recover(_OWNER, original.task_ref, now=moment + timedelta(days=1)) == original
        with pytest.raises(TaskConflict, match="task_claim_conflict"):
            await store.claim(_OWNER, original.task_ref, expected_revision=original.revision,
                              claim_ref="not_selected", now=moment,
                              lease_expires_at=moment + timedelta(seconds=30))
        assert await store.inspect(_OWNER, original.task_ref) == original
    selected, message = _input("task_selected")
    selected = await store.admit(selected, message=message, expected_control_version=observed.version,
                                  selected_task_ref=missing.task_ref)
    for original in paused:
        ended = await store.get(_OWNER, original.task_ref)
        assert ended.reason == "task_superseded"
        decision = control_decision(ended)
        assert decision is not None and decision.previous_reason == "task_foreground_unresolved"
    model.turns.append(task_ask_user_turn(TaskAskUser(question="请确认所选目标的范围。")))
    result = await restarted.run(selected)
    assert result.state is TaskState.WAITING_INPUT and result.reason == "user_input"
    assert result.question == "请确认所选目标的范围。" and len(model.requests) == 1
    async with factory.transaction(read_only=True) as connection:
        await validate_task_records(connection)
    await service.aclose()


@pytest.mark.parametrize("action", ("cancel", "supersede"))
async def test_ending_a_question_keeps_its_report_and_options_as_authorized_history(
    factory: PostgresDatabase, action: str,
) -> None:
    conversation = await _conversation(factory, "conversation_foreground")
    store = PostgresTaskStore(factory, clock=lambda: _NOW, message_writer=conversation.commit_task_message)
    run, message = _input("task_question")
    run = await store.admit(run, message=message, expected_control_version="empty")
    version = (await store.foreground(_OWNER, message.conversation_id)).version
    run = await store.claim(_OWNER, run.task_ref, expected_revision=run.revision,
                            claim_ref="claim_question", now=_NOW, lease_expires_at=_NOW + timedelta(seconds=60))
    question = TaskQuestionOutcome(question="请确认采用哪个方案？", options=(
        TaskQuestionOption(option_id="first", label="方案甲", description="按已提供的范围执行"),
        TaskQuestionOption(option_id="second", label="方案乙"),
    ), report=TaskAnswer(outputs=(markdown_output("已核对现有材料，尚待确认方案。"),)))
    assert question.report is not None
    moment = _NOW + timedelta(seconds=1)
    step = TaskStep(task_ref=run.task_ref, round_number=1, sequence=1, step_ref="step_question",
        kind="validation", state="completed", created_at=moment, updated_at=moment,
        input_json="{}", result_json=QUESTION_OUTCOME.dump_json(question).decode())
    decided = await store.save(run.model_copy(update={"updated_at": moment}),
        expected_revision=run.revision, claim_ref=run.claim_ref, step=step)
    waiting = await store.save(decided.model_copy(update={
        "state": TaskState.WAITING_INPUT, "question": question.question, "question_options": question.options,
        "question_step_ref": step.step_ref, "result": question.report, "reason": "user_input",
        "claim_ref": None, "lease_expires_at": None, "updated_at": moment,
    }), expected_revision=decided.revision, claim_ref=decided.claim_ref)
    if action == "cancel":
        await store.control(_OWNER, run.task_ref, expected_revision=waiting.revision, action="cancel", now=moment)
    else:
        following, next_message = _input("task_next_question")
        await store.admit(following, message=next_message, expected_control_version=version,
                          selected_task_ref=waiting.task_ref)
    ended = await store.get(_OWNER, run.task_ref)
    assert ended.state is TaskState.CANCELLED and ended.claim_ref is None
    assert (ended.question, ended.question_options, ended.question_step_ref, ended.result) == (
        question.question, question.options, step.step_ref, question.report)
    decision = control_decision(ended)
    assert decision is not None and decision.previous_reason == "user_input"
    authorization = Authorization()
    runner = TaskRunner(store, ScriptModel(), TaskToolBindings(()), authorization, clock=lambda: moment)
    service = TaskService(store, runner, authorization, clock=lambda: moment)
    projection = TaskMessageProjectionAccess(service)
    original = StoredMessage(message_id="reply_question", role=MessageRole.ASSISTANT, created_at=moment,
        finish_reason=MessageFinishReason.TASK_HANDOFF, display=ConversationMessageDisplay(cards=[
            DisplayCard(card_ref="question_card", title="原问题", text="查看原问题及报告。",
                        task_ref=run.task_ref, task_round_number=1)]))
    try:
        read = await service.read_round(_OWNER, run.task_ref, 1)
        public = task_round(read.current, read.snapshot)
        assert public.state == "cancelled" and public.question == question.question
        assert tuple(public.question_options) == question.options and public.result.text == question.report.text
        address = OutputAddress(task_ref=run.task_ref, round_number=1, output_ref=question.report.outputs[0].output_ref)
        _, origin, output = await service.read_output(_OWNER, address)
        assert origin.state is TaskState.CANCELLED and output == question.report.outputs[0]
        with pytest.raises(TaskConflict, match="task_question_changed"):
            await service.answer_input(_OWNER, run.task_ref, expected_revision=ended.revision, answer="方案甲",
                request_key="late_answer", round_number=1, question_step_ref=step.step_ref)
        history = await service.history_entry(_OWNER, run.task_ref, scope=None, space_ref=None,
                                              source_refs=(), round_number=1)
        assert history is not None and not history.state_only
        assert all(text in history.text for text in (question.question, question.report.text, "方案乙", "不再等待补答"))
        visible = await projection.read_message(_OWNER, message.conversation_id, original)
        assert visible.finish_reason is MessageFinishReason.CANCELLED
        assert visible.content_text is not None
        assert all(text in visible.content_text for text in (question.question, question.report.text, "未回答"))
        authorization.allowed = False
        with pytest.raises(TaskAuthorizationDenied):
            await service.read_output(_OWNER, address)
        with pytest.raises(TaskAuthorizationDenied):
            await service.history_entry(_OWNER, run.task_ref, scope=None, space_ref=None,
                                        source_refs=(), round_number=1)
        with pytest.raises(ConversationServiceError) as denied:
            await projection.read_message(_OWNER, message.conversation_id, original)
        assert denied.value.code is ErrorCode.PERMISSION_DENIED
        async with factory.transaction(read_only=True) as connection:
            await validate_task_records(connection)
        revoked = await store.control(_OWNER, run.task_ref, expected_revision=ended.revision,
                                      action="revoke", now=moment)
        assert revoked.result is None and revoked.question is None and not revoked.question_options
        async with factory.transaction(read_only=True) as connection:
            await validate_task_records(connection)
    finally:
        await service.aclose()


async def test_two_windows_with_the_same_control_version_admit_only_one_new_goal(factory: PostgresDatabase) -> None:
    conversation = await _conversation(factory, "conversation_foreground")
    store = PostgresTaskStore(factory, clock=lambda: _NOW, message_writer=conversation.commit_task_message)
    first, message = _input("task_first")
    first = await store.admit(first, message=message, expected_control_version="empty")
    version = (await store.foreground(_OWNER, message.conversation_id)).version
    candidates = [_input("task_window_a"), _input("task_window_b")]
    barrier = asyncio.Barrier(2)

    async def submit(run: TaskRun, message: TaskMessageCommit) -> TaskRun:
        independent = PostgresTaskStore(factory, clock=lambda: _NOW, message_writer=conversation.commit_task_message)
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return await independent.admit(run, message=message, expected_control_version=version,
                                       selected_task_ref=first.task_ref)

    results = await asyncio.gather(*(submit(run, message) for run, message in candidates), return_exceptions=True)
    accepted = [result for result in results if isinstance(result, TaskRun)]
    conflicts = [result for result in results if isinstance(result, TaskConflict)]
    assert len(accepted) == len(conflicts) == 1 and str(conflicts[0]) == "task_foreground_changed"
    winner = accepted[0]
    ended = await store.get(_OWNER, first.task_ref)
    decision = control_decision(ended)
    assert decision is not None and decision.successor_task_ref == winner.task_ref
    assert ended.metadata["control_revision"] == 1
    foreground = await store.foreground(_OWNER, message.conversation_id)
    assert foreground.current is not None and foreground.current.task_ref == winner.task_ref
    async with factory.transaction(read_only=True) as connection:
        row = await connection.fetch_one("SELECT count(*) AS total FROM messages WHERE conversation_id=%s",
                                          (message.conversation_id,))
        assert row is not None and row["total"] == 2
        row = await connection.fetch_one("SELECT count(*) AS total FROM agent_tasks WHERE state='queued'")
        assert row is not None and row["total"] == 1
        await validate_task_records(connection)


async def test_a_completed_previous_goal_keeps_its_result_when_the_next_goal_is_admitted(
    factory: PostgresDatabase,
) -> None:
    conversation = await _conversation(factory, "conversation_foreground")
    store = PostgresTaskStore(factory, clock=lambda: _NOW, message_writer=conversation.commit_task_message)
    run, message = _input("task_completed")
    run = await store.admit(run, message=message, expected_control_version="empty")
    version = (await store.foreground(_OWNER, message.conversation_id)).version
    run = await store.claim(_OWNER, run.task_ref, expected_revision=run.revision,
                            claim_ref="claim_completed", now=_NOW, lease_expires_at=_NOW + timedelta(seconds=60))
    completed = await store.save(run.model_copy(update={
        "state": TaskState.COMPLETED, "claim_ref": None, "lease_expires_at": None,
        "result": TaskAnswer(outputs=(markdown_output("原问题已完成，保留本次真实结果。"),)),
    }), expected_revision=run.revision, claim_ref=run.claim_ref)
    async with factory.transaction(read_only=True) as connection:
        original = await connection.fetch_one("SELECT outcome_json FROM agent_task_rounds WHERE task_ref=%s",
                                               (run.task_ref,))
    following, next_message = _input("task_following")
    admitted = await store.admit(following, message=next_message, expected_control_version=version)
    assert admitted.metadata["previous_task_ref"] == run.task_ref
    assert await store.get(_OWNER, run.task_ref) == completed
    async with factory.transaction(read_only=True) as connection:
        assert await connection.fetch_one("SELECT outcome_json FROM agent_task_rounds WHERE task_ref=%s",
                                            (run.task_ref,)) == original
        await validate_task_records(connection)


async def test_explicit_retry_replays_the_same_round_after_response_loss_and_later_progress(
    factory: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation = await _conversation(factory, "conversation_foreground")
    store = PostgresTaskStore(factory, clock=lambda: _NOW, message_writer=conversation.commit_task_message)
    run, message = _input("task_retry")
    run = await store.admit(run, message=message, expected_control_version="empty")
    paused = await store.control(_OWNER, run.task_ref, expected_revision=run.revision, action="wait", now=_NOW,
                                  reason="repeated_invalid_output")
    authorization = Authorization()
    runner = TaskRunner(store, ScriptModel(), TaskToolBindings(()), authorization, clock=lambda: _NOW)
    service = TaskService(store, runner, authorization, clock=lambda: _NOW)
    monkeypatch.setattr(service, "_schedule", lambda _: None)
    with pytest.raises(TaskContinuationNotAdmitted):
        await service.continue_task(_OWNER, run.task_ref, expected_revision=run.revision,
                                    round_number=paused.round.number, request_key="retry_stale")
    assert await store.input_receipt(_OWNER, run.task_ref, "retry_stale") is None
    assert (await store.get(_OWNER, run.task_ref)).revision == paused.revision
    retry = partial(service.continue_task, _OWNER, run.task_ref, round_number=paused.round.number,
                    request_key="retry_one")
    one, replay = await asyncio.gather(
        retry(expected_revision=paused.revision), retry(expected_revision=paused.revision),
    )
    assert one == replay and one.accepted_round_number == 2
    queued = await store.get(_OWNER, run.task_ref)
    later = await store.control(_OWNER, run.task_ref, expected_revision=queued.revision, action="wait", now=_NOW,
                                reason="internal_provider_failure_payload")
    assert await retry(expected_revision=paused.revision) == one
    with pytest.raises(TaskConflict, match="task_request_conflict"):
        await retry(expected_revision=later.revision)
    assert (await store.get(_OWNER, run.task_ref)).round.number == 2
    ended = await store.control(_OWNER, run.task_ref, expected_revision=later.revision, action="cancel", now=_NOW)
    public = task_summary(ended)
    assert public.control_decision is not None
    assert public.control_decision.previous_reason_code == "runtime_blocked"
    assert "internal_provider_failure_payload" not in public.model_dump_json()
    async with factory.transaction(read_only=True) as connection:
        await validate_task_records(connection)
    await service.aclose()
