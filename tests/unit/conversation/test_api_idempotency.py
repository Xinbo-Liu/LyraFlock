"""消息幂等的主体隔离、重放、租约接管和失败重试测试。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.idempotency import (
    MessageIdempotencyReservation,
    message_idempotency_request_hash,
    message_scoped_idempotency_key_ref,
)
from app.application.conversation.message_actor import http_message_actor
from app.application.conversation.session_facts import ConversationSessionFact
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.schemas.conversation import (
    ConversationMessageCreate,
    ConversationMessageData,
    ConversationMessageDisplay,
    MessageFinishReason,
    MessageRole,
)
from app.schemas.window import ConversationCreateRequest
from tests.unit.conversation.conversation_api_test_support import (
    TEST_AUTHORIZATION_SPACE,
    _add_test_conversation,
    _await_message_task,
    _CapturingModelGateway,
    _create_direct_conversation,
    _direct_conversation_service,
    _FailingAssistantCommitStore,
    _get_direct_conversation,
    _postgres_store,
    _send_direct_message,
    _stored_assistant_message,
    _stored_conversation,
    _trusted_context,
)
from tests.unit.conversation.conversation_api_test_support import (
    postgres_conversation_context as postgres_conversation_context,
)

pytestmark = [pytest.mark.integration, pytest.mark.anyio, pytest.mark.usefixtures("postgres_conversation_context")]


class _LateReservationPublicationStore(PostgresConversationStore):
    """在幂等事务落库后暂停异步方法返回，复现异步结果发布窗口。"""

    def __init__(self) -> None:
        """初始化预占与补偿两个工作单元的异步同步点。"""
        database = _postgres_store().database
        super().__init__(database, storage_generation=database.profile.storage_generation)
        self.reservation_committed = asyncio.Event()
        self.allow_reservation_return = asyncio.Event()
        self.cleanup_committed = asyncio.Event()
        self.allow_cleanup_return = asyncio.Event()

    async def reserve_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        retention_seconds: int,
        execution_ref: str,
        in_progress_ttl_seconds: int = 180,
    ) -> MessageIdempotencyReservation:
        """先执行真实预占，再阻塞返回以允许取消异步等待者。

        返回:
            MessageIdempotencyReservation: 测试放行事件后返回真实 Store 裁决。
        """
        reservation = await super().reserve_message_idempotency(
            authorization_space_ref=authorization_space_ref,
            conversation_id=conversation_id,
            operation=operation,
            idempotency_key_ref=idempotency_key_ref,
            request_hash=request_hash,
            retention_seconds=retention_seconds,
            execution_ref=execution_ref,
            in_progress_ttl_seconds=in_progress_ttl_seconds,
        )
        self.reservation_committed.set()
        await asyncio.wait_for(self.allow_reservation_return.wait(), timeout=5)
        return reservation

    async def fail_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
    ) -> None:
        """先执行真实 CAS 失败转换，再阻塞返回以施加重复取消。

        返回:
            None: 测试放行事件后结束异步工作单元。
        """
        await super().fail_message_idempotency(
            authorization_space_ref=authorization_space_ref,
            conversation_id=conversation_id,
            operation=operation,
            idempotency_key_ref=idempotency_key_ref,
            request_hash=request_hash,
            execution_ref=execution_ref,
        )
        self.cleanup_committed.set()
        await asyncio.wait_for(self.allow_cleanup_return.wait(), timeout=5)


async def test_message_idempotency_retains_original_submission_after_login_replacement() -> None:
    """同 owner 换发登录凭据后共用原占位与回执，异内容仍冲突，不重复受理。"""
    await _postgres_store().database.astart()
    store = _postgres_store()
    first_context = _trusted_context()
    replacement_context = first_context.model_copy(update={
        "credential_ref": "token_replacement_unit", "auth_session_ref": "K" * 43,
    })
    public_key_ref = "idem_same_public_key"
    first_storage_key = message_scoped_idempotency_key_ref(
        http_message_actor(first_context).idempotency_scope_ref, public_key_ref
    )
    replacement_storage_key = message_scoped_idempotency_key_ref(
        http_message_actor(replacement_context).idempotency_scope_ref, public_key_ref
    )
    assert first_storage_key == replacement_storage_key
    pending = ConversationMessageCreate(message_text="正在受理的原请求", idempotency_key_ref=public_key_ref)
    await _add_test_conversation(store, _stored_conversation("conv_login_in_progress"))
    first_in_progress = await store.reserve_message_idempotency(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE,
        conversation_id="conv_login_in_progress",
        operation="message_send",
        idempotency_key_ref=first_storage_key,
        request_hash=message_idempotency_request_hash(pending),
        retention_seconds=604800,
        execution_ref="execution_token_first",
    )
    assert first_in_progress.status == "reserved"
    service = await _direct_conversation_service(_CapturingModelGateway(), store=store)
    with pytest.raises(ConversationServiceError) as in_progress:
        await _send_direct_message(
            service, "conv_login_in_progress", pending, "trc_login_in_progress", trusted_context=replacement_context
        )
    assert in_progress.value.code.value == "IDEMPOTENCY_IN_PROGRESS"
    created = await _create_direct_conversation(
        service, ConversationCreateRequest(), "trc_login_idem_create", trusted_context=first_context
    )
    request = ConversationMessageCreate(message_text="请只执行一次", idempotency_key_ref=public_key_ref)
    first_response = await _send_direct_message(
        service, created.conversation_id, request, "trc_login_idem_first", trusted_context=first_context
    )
    replacement_response = await _send_direct_message(
        service, created.conversation_id, request, "trc_login_idem_replacement", trusted_context=replacement_context
    )
    assert replacement_response == first_response
    with pytest.raises(ConversationServiceError) as conflict:
        await _send_direct_message(
            service, created.conversation_id,
            request.model_copy(update={"message_text": "不同请求内容"}),
            "trc_login_idem_conflict", trusted_context=replacement_context,
        )
    assert conflict.value.code.value == "IDEMPOTENCY_CONFLICT"
    detail = await _get_direct_conversation(service, created.conversation_id, trusted_context=replacement_context)
    assert [message.role for message in detail.messages] == [MessageRole.USER, MessageRole.ASSISTANT]


async def test_postgres_assistant_idempotency_commit_rejects_missing_execution_without_partial_writes() -> None:
    """Postgres 助手 final commit 未命中有效执行记录时必须回滚助手消息、会话提交版本和事实。"""
    await _postgres_store().database.astart()
    store = _postgres_store()
    await _add_test_conversation(store, _stored_conversation("conv_missing_idem"))
    response = ConversationMessageData(
        conversation_id="conv_missing_idem",
        message_id="msg_assistant_missing_idem",
        answer="不应落库的回答",
        finish_reason=MessageFinishReason.COMPLETED,
        display=ConversationMessageDisplay(),
    )
    with pytest.raises(ConversationServiceError) as exc_info:
        await store.append_assistant_message_and_complete_idempotency(
            authorization_space_ref=TEST_AUTHORIZATION_SPACE,
            conversation_id="conv_missing_idem",
            message=_stored_assistant_message("msg_assistant_missing_idem", "不应落库的回答"),
            operation="message_send",
            idempotency_key_ref="idem_missing_record",
            request_hash="hash_missing_record",
            user_message_id="msg_user_missing_idem",
            response=response,
            session_fact_updates=(
                ConversationSessionFact(
                    fact_key="context.task_state",
                    fact_kind="task_state",
                    fact_payload={"kind": "tool_choice", "topic": "测试"},
                    source_text_hash="inh_missing_idem",
                    updated_at=datetime(2026, 6, 24, tzinfo=UTC),
                ),
            ),
            execution_ref="execution_missing_idempotency_record",
        )
    assert exc_info.value.code.value == "REQUEST_LEASE_LOST"
    assert exc_info.value.status_code == 409
    context_after_failure = await store.get_conversation_context(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id="conv_missing_idem", history_limit=10
    )
    assert (
        await store.list_messages_page(
            authorization_space_ref=TEST_AUTHORIZATION_SPACE,
            conversation_id="conv_missing_idem",
            limit=10,
            before_message_id=None,
        )
    ).items == []
    assert context_after_failure is not None
    assert context_after_failure.conversation.session_facts == {}


async def test_admission_and_retry_return_while_original_model_is_running() -> None:
    """提交不等待模型；同键重试返回原任务和轮次，读者断开不重派执行。"""
    await _postgres_store().database.astart()

    async def scenario() -> None:
        class Model(_CapturingModelGateway):
            def __init__(self) -> None:
                super().__init__(answer_text="后台任务完成的业务回答。")
                self.started, self.release = (asyncio.Event(), asyncio.Event())

            async def generate_turn(self, request: ModelRequest) -> ModelTurn:
                self.started.set()
                await self.release.wait()
                return await super().generate_turn(request)

        model = Model()
        service = await _direct_conversation_service(model)
        created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_unit")
        request = ConversationMessageCreate(message_text="前台返回后接回任务", idempotency_key_ref="idem_retry")
        try:
            first = await asyncio.wait_for(
                _send_direct_message(service, created.conversation_id, request, "trc_admission"), timeout=2
            )
            await asyncio.wait_for(model.started.wait(), timeout=2)
            assert first.finish_reason is MessageFinishReason.TASK_HANDOFF
            retry = await _send_direct_message(service, created.conversation_id, request, "trc_retry")
            assert retry == first and (not model.requests)
            model.release.set()
            await _await_message_task(service, first)
            assert len(model.requests) == 1
            detail = await _get_direct_conversation(service, created.conversation_id)
            assert [item.text for item in detail.messages] == ["前台返回后接回任务", model.answer_text]
            assert await _send_direct_message(service, created.conversation_id, request, "trc_again") == first
        finally:
            model.release.set()
            await service.tasks.service.aclose()

    await scenario()


async def test_reservation_publication_cancellation_settles_before_propagating() -> None:
    """预占事务提交后的取消必须经受重复取消并清除 ``in_progress``。"""
    await _postgres_store().database.astart()

    async def scenario() -> tuple[ConversationMessageData, int]:
        """在真实 PostgreSQL 事务 上取消预占结果发布并验证同请求可立即重试。

        返回:
            tuple[ConversationMessageData, int]: 重试响应与实际进入模型的请求数量。
        """
        store = _LateReservationPublicationStore()
        gateway = _CapturingModelGateway()
        try:
            service = await _direct_conversation_service(gateway, store=store)
            created = await _create_direct_conversation(
                service, ConversationCreateRequest(), "trc_reservation_cancel_create"
            )
            trusted_context = _trusted_context()
            request = ConversationMessageCreate(
                message_text="预占结果发布取消后重试", idempotency_key_ref="idem_reservation_cancel"
            )
            assert request.idempotency_key_ref is not None
            storage_key_ref = message_scoped_idempotency_key_ref(
                trusted_context.authorization_space_ref, request.idempotency_key_ref
            )
            request_hash = message_idempotency_request_hash(request)
            send_task = asyncio.create_task(
                _send_direct_message(
                    service, created.conversation_id, request, "trc_reservation_cancel", trusted_context=trusted_context
                )
            )
            await asyncio.wait_for(store.reservation_committed.wait(), timeout=5)
            pending = await store.get_message_idempotency(
                authorization_space_ref=trusted_context.authorization_space_ref,
                conversation_id=created.conversation_id,
                operation="message_send",
                idempotency_key_ref=storage_key_ref,
                request_hash=request_hash,
                retention_seconds=604800,
            )
            assert pending is not None and pending.status == "in_progress"
            send_task.cancel("first-reservation-cancellation")
            store.allow_reservation_return.set()
            await asyncio.wait_for(store.cleanup_committed.wait(), timeout=5)
            for repeat_index in range(2):
                send_task.cancel(f"repeated-reservation-cancellation-{repeat_index}")
                await asyncio.sleep(0)
                assert not send_task.done()
            store.allow_cleanup_return.set()
            with pytest.raises(asyncio.CancelledError) as captured:
                await send_task
            assert captured.value.args == ("first-reservation-cancellation",)
            assert (
                await store.get_message_idempotency(
                    authorization_space_ref=trusted_context.authorization_space_ref,
                    conversation_id=created.conversation_id,
                    operation="message_send",
                    idempotency_key_ref=storage_key_ref,
                    request_hash=request_hash,
                    retention_seconds=604800,
                )
                is None
            )
            retry_response = await _send_direct_message(
                service,
                created.conversation_id,
                request,
                "trc_reservation_cancel_retry",
                trusted_context=trusted_context,
            )
            reference = retry_response.display.cards[0].task_ref
            assert reference is not None
            await _await_message_task(service, retry_response, context=trusted_context)
            result = await service.tasks.result(trusted_context, reference)
            assert result.text == "模型替身回答" and result.state == "completed"
            return (retry_response, len(gateway.requests))
        finally:
            store.allow_reservation_return.set()
            store.allow_cleanup_return.set()
            await service.tasks.service.aclose()

    retry_result, model_request_count = await scenario()
    assert retry_result.finish_reason is MessageFinishReason.TASK_HANDOFF
    assert model_request_count == 1


async def test_message_idempotency_retries_final_commit_failure_without_duplicate_assistant() -> None:
    """受理消息提交失败后仍采用原任务，同键恢复只写一次助手关联。"""
    await _postgres_store().database.astart()

    async def scenario() -> None:
        store = _FailingAssistantCommitStore()
        model = _CapturingModelGateway(answer_text="final commit 后重试回答")
        service = await _direct_conversation_service(model, store=store)
        created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_unit")
        request = ConversationMessageCreate(message_text="受理事务重试", idempotency_key_ref="idem_final_commit_retry")
        with pytest.raises(RuntimeError, match="assistant final commit failed"):
            await _send_direct_message(service, created.conversation_id, request, "trc_commit_failed")
        status = await service.read_message_submission(
            created.conversation_id, "idem_final_commit_retry", trusted_context=_trusted_context()
        )
        assert status is not None and status.status == "completed"
        retry = await _send_direct_message(service, created.conversation_id, request, "trc_commit_retry")
        assert retry.finish_reason is MessageFinishReason.TASK_HANDOFF
        await _await_message_task(service, retry)
        detail = await _get_direct_conversation(service, created.conversation_id)
        assert [message.text for message in detail.messages] == ["受理事务重试", model.answer_text]
        assert len(model.requests) == 1

    await scenario()


async def test_idempotency_cleanup_failure_does_not_replace_primary_commit_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """final commit 主失败必须穿透，后续失败态转换故障不得覆盖或挂接敏感异常。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示把幂等失败态转换替换为可控的二次存储故障。
    """
    await _postgres_store().database.astart()

    async def scenario() -> None:
        """执行一次提交失败并验证调用方仍收到原始主失败。"""
        store = _FailingAssistantCommitStore()
        service = await _direct_conversation_service(_CapturingModelGateway(), store=store)
        created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_cleanup_primary")

        def fail_cleanup(**_kwargs: object) -> None:
            """模拟主失败之后的幂等失败态持久化再次故障。"""
            raise OSError("sensitive idempotency database location")

        monkeypatch.setattr(store, "fail_message_idempotency", fail_cleanup)
        request = ConversationMessageCreate(
            message_text="普通模型路径提交与清理双失败", idempotency_key_ref="idem_cleanup_primary"
        )
        with pytest.raises(RuntimeError, match="assistant final commit failed") as captured:
            await _send_direct_message(service, created.conversation_id, request, "trc_cleanup_primary")
        assert captured.value.__context__ is None
        assert "sensitive idempotency database location" not in str(captured.value)

    await scenario()
