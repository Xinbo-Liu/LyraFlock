"""Postgres 补答的 CAS、消息与后续执行轮必须作为一个持久事务。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from pydantic import TypeAdapter

from agent_contracts.runtime.native_model import MessageRole
from agent_contracts.tasks.models import TaskAskUser, TaskFinish, TaskQuestionOption
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.auth.task_identity_models import TaskWorkbenchIdentityReference, TaskWorkbenchUploadGrant
from app.application.tasks.errors import TaskConflict, TaskNotFound
from app.application.tasks.models import (
    ExecutionRound,
    TaskInputReceipt,
    TaskMessageCommit,
    TaskOwner,
    TaskRun,
    TaskState,
)
from app.application.tasks.ports import TaskReadGuard
from app.application.tasks.runner import TaskRunner
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresTransaction, utc_microseconds
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.unit.tasks.support import ScriptModel, task_answer_turns, task_ask_user_turn

_NOW = datetime(2026, 10, 8, tzinfo=UTC)
_OWNER = TaskOwner(source="workbench", namespace="namespace_input_transactions", principal_id="user_input_test")
# 只复用固定合同的编译结果，每次仍校验并解码当前独立载荷。
_ASK_USER = TypeAdapter(TaskAskUser)


pytestmark = pytest.mark.anyio


class _AllowAuthorization:
    """只为真实 TaskRunner 提供无外部依赖的确定性授权边界。"""

    async def authorize(self, _run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
        return None


async def _seed_conversation(conversation_database: PostgresConversationStore, conversation_id: str) -> None:
    """在完整产品 schema 中插入最小活动会话行，供真实消息 writer 做 owner 检查。"""
    async with conversation_database.database.transaction() as connection:
        (
            await connection.execute(
                "INSERT INTO conversations (authorization_space_ref,conversation_id,context_snapshot_ref,"
                "context_snapshot_hash,audit_ref,created_at,updated_at,deleted_at,next_sequence) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,NULL,0)",
                (
                    _OWNER.namespace,
                    conversation_id,
                    "context_input_test",
                    "hash_input_test",
                    "audit_input_test",
                    utc_microseconds(_NOW),
                    utc_microseconds(_NOW),
                ),
            )
        )


def _round(number: int, started_at: datetime) -> ExecutionRound:
    return ExecutionRound(
        time_calibration=TimeCalibrationSnapshot(),
        number=number, started_at=started_at, deadline_at=started_at + timedelta(seconds=600))


def _run(conversation_id: str, task_ref: str) -> TaskRun:
    return TaskRun(
        task_ref=task_ref,
        owner=_OWNER,
        request_key=f"request_{task_ref}",
        input_digest="a" * 64,
        goal="基于已选资料继续完成任务",
        created_at=_NOW,
        updated_at=_NOW,
        round=_round(1, _NOW),
        metadata={"conversation_id": conversation_id},
    )


async def _waiting_question(
    conversation_database: PostgresConversationStore,
    conversation_id: str,
    task_ref: str = "task_input_test",
    *, options: tuple[TaskQuestionOption, ...] = (),
) -> tuple[PostgresTaskStore, TaskRun]:
    """通过实际 runner 生成等待态和已完成 AskUser 日志。"""
    store = PostgresTaskStore(conversation_database.database, clock=lambda: _NOW)
    queued = await store.admit(_run(conversation_id, task_ref))
    model = ScriptModel(task_ask_user_turn(TaskAskUser(question="请确认采用哪种口径？", options=options)))

    runner = TaskRunner(store, model, TaskToolBindings(()), _AllowAuthorization(), clock=lambda: _NOW)
    waiting = await runner.run(queued)
    assert waiting.state is TaskState.WAITING_INPUT
    assert waiting.reason == "user_input" and waiting.question_step_ref is not None
    return store, waiting


async def test_upload_wait_survives_restart_and_starts_execution_budget_once(
    conversation_database: PostgresConversationStore,
) -> None:
    """待资料任务重启后仍无租约，只有一次原修订派发能启动完整执行预算。"""
    conversation = "conversation_upload_wait"
    await _seed_conversation(conversation_database, conversation)
    proposed = _run(conversation, "task_wait_for_uploads")
    grant = TaskWorkbenchUploadGrant(
        delegation_ref="delegation_upload", task_ref=proposed.task_ref, round_number=1,
        authorization_space_ref=_OWNER.namespace, principal_id=_OWNER.principal_id,
        admitted_at=_NOW, deadline_at=proposed.round.deadline_at, kind="waiting_for_uploads",
        selection_digest="sha256:" + "a" * 64, identity_reference=TaskWorkbenchIdentityReference(
            partition=_OWNER.namespace, organization_ref="org", department_ref="team", position_ref=None,
            scope_refs=[], tool_refs=[], catalog_version="v1", catalog_hash="h" * 43),
    )
    initial_store = PostgresTaskStore(conversation_database.database, clock=lambda: _NOW)
    waiting = await initial_store.admit(proposed.model_copy(update={
        "round": proposed.round.model_copy(update={"execution_identity": grant}), "reason": "waiting_for_uploads",
    }))
    store = PostgresTaskStore(conversation_database.database, clock=lambda: _NOW)
    with pytest.raises(TaskConflict, match="upload_question_not_dispatched"):
        await store.claim(_OWNER, waiting.task_ref, expected_revision=waiting.revision, claim_ref="early",
                          now=_NOW, lease_expires_at=_NOW + timedelta(seconds=15))
    now = grant.deadline_at + timedelta(hours=2)
    recovered = await store.recover(_OWNER, waiting.task_ref, now=now)
    assert recovered.revision == waiting.revision and recovered.reason == "waiting_for_uploads"
    assert recovered.claim_ref is None
    manual = await store.advance_upload_question(_OWNER, waiting.task_ref, expected_revision=waiting.revision,
                                                now=now, outcome="waiting_for_manual_publication")
    assert manual.reason == "waiting_for_manual_publication" and manual.round == waiting.round
    started = await store.advance_upload_question(_OWNER, waiting.task_ref, expected_revision=manual.revision,
                                                 now=now, outcome="ready")
    assert started.round.started_at == now and started.round.deadline_at == now + timedelta(seconds=600)
    assert isinstance(started.round.execution_identity, TaskWorkbenchUploadGrant)
    assert started.round.execution_identity.kind == "active_uploads"
    assert started.round.execution_identity.selection_digest == grant.selection_digest
    with pytest.raises(TaskConflict):
        await store.advance_upload_question(_OWNER, waiting.task_ref, expected_revision=manual.revision,
                                            now=now, outcome="ready")
    claimed = await store.claim(_OWNER, started.task_ref, expected_revision=started.revision, claim_ref="once",
                                now=now, lease_expires_at=now + timedelta(seconds=15))
    assert claimed.state is TaskState.RUNNING


def _message(conversation_id: str, message_id: str, text: str, created_at: datetime) -> TaskMessageCommit:
    return TaskMessageCommit(
        conversation_id=conversation_id,
        message_id=message_id,
        text=text,
        created_at=created_at,
        execution_ref=f"execution_{message_id}",
    )


async def _answer(
    store: PostgresTaskStore,
    waiting: TaskRun,
    *,
    answer: str,
    now: datetime,
    request_key: str = "input_request_test",
    message: TaskMessageCommit | None = None,
    selected_option_id: str | None = None,
) -> TaskInputReceipt:
    assert waiting.question_step_ref is not None
    return await store.answer_input(
        _OWNER,
        waiting.task_ref,
        request_key=request_key,
        input_digest=sha256(answer.encode("utf-8")).hexdigest(),
        expected_revision=waiting.revision,
        round_number=waiting.round.number,
        question_step_ref=waiting.question_step_ref,
        answer=answer,
        now=now,
        new_round=_round(waiting.round.number + 1, now),
        message=message,
        selected_option_id=selected_option_id,
    )


async def test_reply_message_receipt_and_next_round_commit_together_and_replay_before_cas(
    conversation_database: PostgresConversationStore,
) -> None:
    """真实消息写入、补答和新轮同事务提交；原请求重放不再走 CAS 或追加消息。"""
    conversation_id = "conversation_input_replay"
    await _seed_conversation(conversation_database, conversation_id)
    option = TaskQuestionOption(option_id="tax_included", label=" 采用含税口径 ", description="用于本次比较。")
    _, waiting = await _waiting_question(conversation_database, conversation_id, options=(option,))
    now = _NOW + timedelta(seconds=10)
    text = option.label + "\n\n补充说明：以本期材料为准。"
    message = _message(conversation_id, "message_input_replay", text, now)
    store = PostgresTaskStore(
        conversation_database.database, clock=lambda: _NOW, message_writer=conversation_database.commit_task_message,
    )

    with pytest.raises(TaskConflict, match="task_answer_option_invalid"):
        await _answer(store, waiting, answer=text, selected_option_id="another_question", now=now, message=message)
    with pytest.raises(TaskConflict, match="task_message_binding_invalid"):
        await _answer(store, waiting, answer=text.strip(), selected_option_id=option.option_id,
                      now=now, message=message)
    assert await store.get(_OWNER, waiting.task_ref) == waiting
    assert await store.input_receipt(_OWNER, waiting.task_ref, "input_request_test") is None
    receipt = await _answer(store, waiting, answer=text, now=now, message=message,
                           selected_option_id=option.option_id)
    assert receipt.accepted_round_number == 2
    assert receipt.accepted_revision == waiting.revision + 1
    assert receipt.question_step_ref == waiting.question_step_ref
    assert receipt.user_message_id == message.message_id

    replay = await store.answer_input(
        _OWNER,
        waiting.task_ref,
        request_key="input_request_test",
        input_digest=sha256(text.encode("utf-8")).hexdigest(),
        expected_revision=waiting.revision - 1,
        round_number=9,
        question_step_ref="stale_question_step",
        answer=text,
        selected_option_id=option.option_id,
        now=now + timedelta(seconds=1),
        new_round=_round(10, now + timedelta(seconds=1)),
        message=message,
    )
    assert replay == receipt
    assert (await store.input_receipt(_OWNER, waiting.task_ref, "input_request_test")) == receipt
    async with conversation_database.database.transaction() as connection:
        row = await connection.fetch_one(
            "SELECT COUNT(*) AS count FROM messages WHERE message_id=%s", (message.message_id,)
        )
        assert row is not None and row["count"] == 1

    changed_text = "改用不含税口径"
    with pytest.raises(TaskConflict, match="task_request_conflict"):
        (
            await store.answer_input(
                _OWNER,
                waiting.task_ref,
                request_key="input_request_test",
                input_digest=sha256(changed_text.encode("utf-8")).hexdigest(),
                expected_revision=waiting.revision,
                round_number=waiting.round.number,
                question_step_ref=waiting.question_step_ref or "",
                answer=changed_text,
                now=now,
                new_round=_round(2, now),
            )
        )
    assert (await store.input_receipt(_OWNER, waiting.task_ref, "input_request_test")) == receipt

    inspected, bindings = await store.inspect_sources(_OWNER, waiting.task_ref)
    first_round = await store.round_snapshot_authorized(TaskReadGuard.capture(inspected, bindings), 1)
    assert first_round.question == waiting.question and first_round.question_step_ref == waiting.question_step_ref
    assert first_round.question_options == (option,)
    assert (await store.get(_OWNER, waiting.task_ref)).user_inputs[0].selected_option_id == option.option_id
    assert inspected.question_options == ()
    assert (await store.inspect(_OWNER, waiting.task_ref)).question_options == ()
    assert first_round.revision == waiting.revision

    followup_store = PostgresTaskStore(conversation_database.database, clock=lambda: now + timedelta(seconds=2))
    finish_model = ScriptModel(task_answer_turns(TaskFinish(answer="已按补充口径完成。")))

    runner = TaskRunner(
        followup_store,
        finish_model,
        TaskToolBindings(()),
        _AllowAuthorization(),
        clock=lambda: now + timedelta(seconds=2),
    )
    completed = await runner.run(inspected)
    assert completed.state is TaskState.COMPLETED
    request = finish_model.requests[0]
    assert len(finish_model.requests) == 2
    assert waiting.question == "请确认采用哪种口径？"
    task_context = [message for message in request.messages if message.role is not MessageRole.SYSTEM]
    goal, question, reply = task_context
    assert (goal.role, goal.content_text) == (MessageRole.USER, waiting.goal)
    assert question.role is MessageRole.ASSISTANT
    call, = question.tool_calls
    assert call.tool_ref == "task.ask_user" and call.call_ref == waiting.question_step_ref
    assert json.loads(call.arguments_json)["question"] == waiting.question
    assert reply.role is MessageRole.TOOL and reply.tool_call_ref == call.call_ref
    assert json.loads(reply.content_text) == {
        "question_step_ref": waiting.question_step_ref,
        "round_number": waiting.round.number,
        "selected_option_id": option.option_id,
        "answer": text,
    }
    completed_inspected, completed_bindings = await store.inspect_sources(_OWNER, waiting.task_ref)
    completed_guard = TaskReadGuard.capture(completed_inspected, completed_bindings)
    assert (await store.round_snapshot_authorized(completed_guard, 1)) == first_round
    second_round = await store.round_snapshot_authorized(completed_guard, 2)
    assert second_round.result is not None and second_round.result.text == "已按补充口径完成。"


async def test_reply_writer_failure_rolls_back_message_receipt_and_next_round(
    conversation_database: PostgresConversationStore,
) -> None:
    """消息 writer 已产生 Postgres 写入后抛错时，任务 CAS、回执和会话消息全部回滚。"""
    conversation_id = "conversation_input_rollback"
    await _seed_conversation(conversation_database, conversation_id)
    _, waiting = await _waiting_question(conversation_database, conversation_id, "task_input_rollback")
    now = _NOW + timedelta(seconds=10)
    message = _message(conversation_id, "message_input_rollback", "仅事务内暂存的补答", now)

    async def write_then_fail(connection: PostgresTransaction, owner: TaskOwner, submission: TaskMessageCommit) -> None:
        await conversation_database.commit_task_message(connection, owner, submission)
        raise RuntimeError("injected_message_writer_failure")

    store = PostgresTaskStore(conversation_database.database, clock=lambda: _NOW, message_writer=write_then_fail)
    with pytest.raises(RuntimeError, match="injected_message_writer_failure"):
        (await _answer(store, waiting, answer=message.text, now=now, message=message))

    assert (await store.get(_OWNER, waiting.task_ref)) == waiting
    assert (await store.input_receipt(_OWNER, waiting.task_ref, "input_request_test")) is None
    async with conversation_database.database.transaction() as connection:
        row = await connection.fetch_one("SELECT current_round FROM agent_tasks WHERE task_ref=%s", (waiting.task_ref,))
        assert row is not None and row["current_round"] == 1
        for table, field, reference, expected in (
            ("agent_task_rounds", "task_ref", waiting.task_ref, 1),
            ("agent_task_input_receipts", "task_ref", waiting.task_ref, 0),
            ("messages", "message_id", message.message_id, 0),
        ):
            row = await connection.fetch_one(f"SELECT COUNT(*) AS count FROM {table} WHERE {field}=%s", (reference,))
            assert row is not None and row["count"] == expected


async def test_answer_rejects_other_question_round_and_non_question_budget_pause(
    conversation_database: PostgresConversationStore,
) -> None:
    """CAS 绑定确切问题 step 与轮次；预算暂停的等待态不能伪装成可补答问题。"""
    conversation_id = "conversation_input_identity"
    await _seed_conversation(conversation_database, conversation_id)
    store, waiting = await _waiting_question(conversation_database, conversation_id, "task_input_identity")
    assert waiting.question_step_ref is not None
    now = _NOW + timedelta(seconds=10)

    with pytest.raises(TaskConflict, match="task_question_changed"):
        (
            await store.answer_input(
                _OWNER,
                waiting.task_ref,
                request_key="wrong_step",
                input_digest="b" * 64,
                expected_revision=waiting.revision,
                round_number=1,
                question_step_ref="another_question_step",
                answer="错误问题的回答",
                now=now,
                new_round=_round(2, now),
            )
        )
    with pytest.raises(TaskConflict, match="task_question_changed"):
        (
            await store.answer_input(
                _OWNER,
                waiting.task_ref,
                request_key="wrong_round",
                input_digest="c" * 64,
                expected_revision=waiting.revision,
                round_number=2,
                question_step_ref=waiting.question_step_ref,
                answer="错误轮次的回答",
                now=now,
                new_round=_round(3, now),
            )
        )
    assert (await store.get(_OWNER, waiting.task_ref)) == waiting

    expired = await store.admit(_run(conversation_id, "task_input_budget_pause"))
    paused = await store.recover(_OWNER, expired.task_ref, now=expired.round.deadline_at)
    assert paused.state is TaskState.WAITING_INPUT and paused.reason == "deadline_exhausted"
    with pytest.raises(TaskConflict, match="task_question_changed"):
        (
            await store.answer_input(
                _OWNER,
                paused.task_ref,
                request_key="budget_pause_reply",
                input_digest="d" * 64,
                expected_revision=paused.revision,
                round_number=1,
                question_step_ref="no_question_step",
                answer="不能补答的输入",
                now=now,
                new_round=_round(2, now),
            )
        )
    assert (await store.get(_OWNER, paused.task_ref)) == paused
    assert (await store.input_receipt(_OWNER, paused.task_ref, "budget_pause_reply")) is None


async def test_answer_requires_original_owner_and_active_origin_conversation(
    conversation_database: PostgresConversationStore,
) -> None:
    """补答不跨越三元 owner，也不能在原会话软删除后提交。"""
    conversation_id = "conversation_input_owner"
    await _seed_conversation(conversation_database, conversation_id)
    store, waiting = await _waiting_question(conversation_database, conversation_id, "task_input_owner")
    assert waiting.question_step_ref is not None
    now = _NOW + timedelta(seconds=10)
    other_owner = _OWNER.model_copy(update={"principal_id": "another_user"})
    with pytest.raises(TaskNotFound):
        (
            await store.answer_input(
                other_owner,
                waiting.task_ref,
                request_key="wrong_owner",
                input_digest="e" * 64,
                expected_revision=waiting.revision,
                round_number=1,
                question_step_ref=waiting.question_step_ref,
                answer="跨 owner 补答",
                now=now,
                new_round=_round(2, now),
            )
        )

    async with conversation_database.database.transaction() as connection:
        (
            await connection.execute(
                "UPDATE conversations SET deleted_at=%s WHERE authorization_space_ref=%s AND conversation_id=%s",
                (utc_microseconds(now + timedelta(seconds=1)), _OWNER.namespace, conversation_id),
            )
        )
    with pytest.raises(TaskConflict, match="task_origin_conversation_unavailable"):
        (
            await store.answer_input(
                _OWNER,
                waiting.task_ref,
                request_key="deleted_conversation",
                input_digest="f" * 64,
                expected_revision=waiting.revision,
                round_number=1,
                question_step_ref=waiting.question_step_ref,
                answer="已删除会话的补答",
                now=now,
                new_round=_round(2, now),
            )
        )
    assert (await store.get(_OWNER, waiting.task_ref)) == waiting


async def test_revoke_erases_reply_and_question_from_task_durable_body_locations(
    conversation_database: PostgresConversationStore,
) -> None:
    """撤权清除 TaskRun、步骤及历史轮快照中的新增补答和问题正文。"""
    conversation_id = "conversation_input_revoke"
    await _seed_conversation(conversation_database, conversation_id)
    store, waiting = await _waiting_question(conversation_database, conversation_id, "task_input_revoke")
    answer = "仅供原授权任务使用的补答正文"
    receipt = await _answer(store, waiting, answer=answer, now=_NOW + timedelta(seconds=10))

    revoked = await store.control(
        _OWNER,
        waiting.task_ref,
        expected_revision=receipt.accepted_revision,
        action="revoke",
        now=_NOW + timedelta(seconds=11),
    )
    assert revoked.state is TaskState.REVOKED and revoked.user_inputs == ()

    async with conversation_database.database.transaction() as connection:
        bodies: list[str] = []
        for table, column in (
            ("agent_tasks", "payload_json"),
            ("agent_task_rounds", "outcome_json"),
            ("agent_task_steps", "step_json"),
            ("agent_task_input_receipts", "receipt_json"),
        ):
            bodies.extend(
                str(row["body"])
                for row in await connection.fetch_all(
                    f"SELECT {column} AS body FROM {table} WHERE task_ref=%s", (waiting.task_ref,)
                )
            )
        durable = "\n".join(bodies)
    assert answer not in durable
    assert waiting.question is not None
    assert waiting.question not in durable
