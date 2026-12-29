"""已受理任务在回执准备失败后，通过原提交查询恢复消息而不重新执行。"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from unittest.mock import AsyncMock

import pytest

from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.contracts import MessageProjectionRecovery
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.idempotency import MessageSubmission
from app.application.conversation.service import ConversationService
from app.application.tasks.authorization import task_owner
from app.application.tasks.models import TaskRun, TaskState
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.conversation import ConversationMessageCreate, MessageFinishReason
from app.schemas.response import ErrorCode
from tests.integration.tasks.message_projection_support import FACT, World, message_projection_world
from tests.integration.tasks.row_support import require_row

pytestmark = pytest.mark.anyio


@pytest.fixture
async def world(factory: PostgresDatabase) -> AsyncIterator[World]:
    """复用真实会话、任务受理和当前授权，不另造恢复执行链。"""
    async with message_projection_world(factory) as result:
        yield result


@dataclass
class PausedSubmission:
    """原后台任务及释放信号；测试不借恢复入口调度新任务。"""

    run: TaskRun
    worker: asyncio.Task[TaskRun]
    release: asyncio.Event


async def _failed_receipt_after_task_admission(world: World, monkeypatch: pytest.MonkeyPatch) -> PausedSubmission:
    """任务受理已提交，在准备助手回执前模拟一次存储故障，保留原后台执行。"""
    started, release = (asyncio.Event(), asyncio.Event())
    generate = world.model.generate_turn

    async def paused_model(request: ModelRequest) -> ModelTurn:
        if not started.is_set():
            started.set()
            await release.wait()
        return await generate(request)

    async def failed_receipt(**kwargs: object) -> None:
        await asyncio.wait_for(started.wait(), timeout=3)
        raise RuntimeError("controlled_receipt_failure")

    monkeypatch.setattr(world.model, "generate_turn", paused_model)
    with monkeypatch.context() as patch:
        patch.setattr(world.store, "prepare_message_finalization", failed_receipt)
        with pytest.raises(RuntimeError, match="controlled_receipt_failure"):
            await world.service.send_message(
                world.conversation_id,
                ConversationMessageCreate(message_text="请说明原始预算。", idempotency_key_ref="request_projection"),
                world.trusted.trace_id,
                trusted_context=world.trusted,
                execution_ref="execution_receipt_failure",
            )
    (run,) = await world.tasks.list(task_owner(world.trusted), conversation_id=world.conversation_id)
    worker = world.tasks._workers[run.task_ref, run.round.number]
    assert run.state is TaskState.RUNNING and (not worker.done())
    async with world.database.database.transaction() as connection:
        row = await connection.fetch_one(
            "SELECT status,assistant_message_id,dispatches_json,prepared_finalization_json "
            "FROM message_idempotency_records WHERE conversation_id=%s",
            (world.conversation_id,),
        )
        assert row is not None
        assert tuple(row.values()) == ("failed", None, None, None)
    return PausedSubmission(run, worker, release)


async def _read_original_submission(world: World) -> MessageSubmission | None:
    """恢复仅调用同一原键的查询入口。"""
    return await world.service.read_message_submission(
        world.conversation_id, "request_projection", trusted_context=world.trusted
    )


async def test_failed_receipt_recovers_real_answer_after_service_recreation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实受理后的回执失败不丢答案；重建会话服务后 GET 恢复不再次发送或运行模型。"""
    pending = await _failed_receipt_after_task_admission(world, monkeypatch)
    pending.release.set()
    completed = await asyncio.wait_for(pending.worker, timeout=3)
    assert completed.state is TaskState.COMPLETED
    assert completed.round.deadline_at == pending.run.round.deadline_at
    world.service = ConversationService(
        world.store, UuidReferenceFactory(), task_service=world.tasks, task_authorization=world.authorization
    )
    monkeypatch.setattr(world.service, "send_message", AsyncMock(side_effect=AssertionError("恢复不得重新 POST")))
    monkeypatch.setattr(world.tasks, "submit", AsyncMock(side_effect=AssertionError("恢复不得重新受理")))
    monkeypatch.setattr(world.tasks, "_schedule", lambda _run: pytest.fail("恢复不得重新调度任务"))
    submission = await _read_original_submission(world)
    assert submission is not None and submission.status == "completed"
    assert await _read_original_submission(world) == submission
    detail = await world.service.get_conversation(world.conversation_id, trusted_context=world.trusted)
    assert len(detail.messages) == 2
    answer = detail.messages[-1]
    assert answer.message_id == submission.assistant_message_id
    assert answer.text == FACT + "[^1]" and answer.finish_reason is MessageFinishReason.COMPLETED
    assert answer.display.cards[0].task_ref == pending.run.task_ref
    assert answer.display.cards[0].task_round_number == 1
    assert world.model.calls == 3


async def test_running_task_recovery_returns_handoff_and_later_reads_same_round(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """运行中的原任务恢复合法交接，已冻结消息不被后续轮询覆盖为另一份响应。"""
    pending = await _failed_receipt_after_task_admission(world, monkeypatch)
    submission = await _read_original_submission(world)
    assert submission is not None and submission.status == "completed"
    detail = await world.service.get_conversation(world.conversation_id, trusted_context=world.trusted)
    message = detail.messages[-1]
    assert message.finish_reason is MessageFinishReason.TASK_HANDOFF
    assert message.display.cards[0].task_ref == pending.run.task_ref
    assert message.display.cards[0].task_round_number == 1
    assert not pending.worker.done() and world.model.calls == 0
    pending.release.set()
    await asyncio.wait_for(pending.worker, timeout=3)
    assert await _read_original_submission(world) == submission
    original_round = await world.service.tasks.round(world.trusted, pending.run.task_ref, 1)
    assert original_round.result.text == FACT + "[^1]" and world.model.calls == 3


async def test_concurrent_read_only_recoveries_adopt_one_message_and_event_plan(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两个 GET 同时生成候选，只能采用一个已冻结的助手身份及事件集。"""
    pending = await _failed_receipt_after_task_admission(world, monkeypatch)
    pending.release.set()
    await asyncio.wait_for(pending.worker, timeout=3)
    both_ready = asyncio.Event()
    prepare = world.store.prepare_message_projection_finalization
    arrivals = 0

    async def prepare_together(recovery: MessageProjectionRecovery, prepared_json: str) -> bool:
        """只同步两个准备窗口，不替换产品 CAS 或最终提交。"""
        nonlocal arrivals
        arrivals += 1
        if arrivals == 2:
            both_ready.set()
        await asyncio.wait_for(both_ready.wait(), timeout=3)
        return await prepare(recovery, prepared_json)

    monkeypatch.setattr(world.store, "prepare_message_projection_finalization", prepare_together)
    first, second = await asyncio.gather(_read_original_submission(world), _read_original_submission(world))
    assert first == second and first is not None and (first.status == "completed")
    async with world.database.database.transaction() as connection:
        assert (require_row(await connection.fetch_one("SELECT COUNT(*) FROM messages")))["count"] == 2
    assert world.model.calls == 3


@pytest.mark.parametrize("boundary", ["permission", "cancelled", "newer_message", "different_session", "deleted"])
async def test_submission_projection_recovery_respects_current_boundary(
    world: World, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    """原键恢复遵守权限、取消、新消息和删除边界；同一账户换发凭据仍恢复原提交。"""
    pending = await _failed_receipt_after_task_admission(world, monkeypatch)
    if boundary == "cancelled":
        cancelled = await world.tasks.cancel(
            pending.run.owner, pending.run.task_ref, expected_revision=pending.run.revision
        )
        assert cancelled.state is TaskState.CANCELLED
        submission = await _read_original_submission(world)
        assert submission is not None and submission.status == "completed"
        detail = await world.service.get_conversation(world.conversation_id, trusted_context=world.trusted)
        assert detail.messages[-1].finish_reason is MessageFinishReason.CANCELLED
        assert (await world.tasks.get(pending.run.owner, pending.run.task_ref)).state is TaskState.CANCELLED
        assert world.model.calls == 0
        return
    if boundary == "permission":
        world.authorization.allowed = False
        expected = ErrorCode.PERMISSION_DENIED
    elif boundary == "deleted":
        await world.service.delete_conversation(world.conversation_id, trusted_context=world.trusted)
        expected = ErrorCode.CONVERSATION_NOT_FOUND
    elif boundary == "different_session":
        other = world.trusted.model_copy(
            update={"credential_ref": "different_session", "auth_session_ref": "different_session"}
        )
        submission = await world.service.read_message_submission(
            world.conversation_id, "request_projection", trusted_context=other
        )
        assert submission is not None and submission.status == "completed"
        assert await _read_original_submission(world) == submission
        assert not pending.worker.done() and world.model.calls == 0
        pending.release.set()
        await asyncio.wait_for(pending.worker, timeout=3)
        assert world.model.calls == 3
        return
    else:
        pending.release.set()
        await asyncio.wait_for(pending.worker, timeout=3)
        await world.service.send_message(
            world.conversation_id,
            ConversationMessageCreate(message_text="请说明原始预算。", idempotency_key_ref="newer"),
            world.trusted.trace_id,
            trusted_context=world.trusted,
            execution_ref="execution_newer",
        )
        expected = ErrorCode.TASK_CONFLICT
    with pytest.raises(ConversationServiceError) as failure:
        await _read_original_submission(world)
    assert failure.value.code is expected
    async with world.database.database.transaction() as connection:
        assert (
            require_row(
                await connection.fetch_one(
                    "SELECT COUNT(*) FROM message_idempotency_records WHERE prepared_finalization_json IS NOT NULL"
                )
            )
        )["count"] == 0
        count = (require_row(await connection.fetch_one("SELECT COUNT(*) FROM messages WHERE role='assistant'")))[
            "count"
        ]
        assert count == (1 if boundary == "newer_message" else 0)
    pending.release.set()
