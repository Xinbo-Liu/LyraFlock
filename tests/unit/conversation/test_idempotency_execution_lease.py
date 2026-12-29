"""消息幂等执行租约在内存与 Postgres Store 全部写路径上的共同边界测试。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import pytest

import app.application.conversation.idempotency as idempotency_module
import app.application.conversation.memory_store as memory_store_module
import app.infrastructure.conversation_store.idempotency as postgres_idempotency_module
import app.infrastructure.conversation_store.maintenance_sql as postgres_maintenance_sql_module
import app.infrastructure.conversation_store.unit_of_work as postgres_unit_of_work_module
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind
from app.application.conversation.contracts import (
    AsyncConversationStorePort,
    MessageFinalizationMetadata,
    MessageProjectionRecovery,
    StoredConversation,
    StoredMessage,
)
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.memory_store import InMemoryConversationStore
from app.application.conversation.message_finalization import PreparedMessageFinalization
from app.application.conversation.session_facts import ConversationSessionFact
from app.application.tasks.models import ExecutionRound, TaskOwner, TaskRun
from app.domain.message_knowledge import MessageKnowledgeMode
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.conversation_store.validation import validate_durable_records
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.conversation import (
    ConversationMessageCreate,
    ConversationMessageData,
    ConversationMessageDisplay,
    DisplayCard,
    MessageFinishReason,
    MessageRole,
)
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.response import ErrorCode
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.business_audit_test_support import WorkbenchConversationOwner
from tests.unit.conversation.conversation_api_test_support import (
    _add_test_conversation,
    _async_test_store,
    _postgres_store,
)
from tests.unit.conversation.conversation_api_test_support import (
    postgres_conversation_context as postgres_conversation_context,
)

_OWNER = WorkbenchConversationOwner("principal_idempotency_execution_lease")
_CONVERSATION_ID = "conversation_idempotency_execution_lease"
_OPERATION = "message_send"
_KEY_REF = "idempotency_execution_lease"
_REQUEST_HASH = "request_hash_execution_lease"
_EXECUTION_REF = "execution_idempotency_lease"
_START = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
_TTL_SECONDS = 10


def test_message_retry_identity_includes_file_use_and_selected_sources() -> None:
    """相同文字选择不同资料不能重放旧回答；仅文件排列不同可复用原请求。"""
    request = ConversationMessageCreate(message_text="概括资料", idempotency_key_ref="same_request")
    space = "01900000-0000-7000-8000-000000000001"
    refs = ("01900000-0000-7000-8000-000000000002", "01900000-0000-7000-8000-000000000003")
    automatic = ConversationMessageKnowledge(mode=MessageKnowledgeMode.AUTO, space_ref=space, source_refs=list(refs))
    reordered = ConversationMessageKnowledge(
        mode=MessageKnowledgeMode.AUTO, space_ref=space, source_refs=list(reversed(refs))
    )
    digest = idempotency_module.message_idempotency_request_hash
    assert digest(request.model_copy(update={"knowledge": automatic})) == digest(
        request.model_copy(update={"knowledge": reordered})
    )
    choices = (
        None,
        automatic,
        ConversationMessageKnowledge(mode=MessageKnowledgeMode.DISABLED),
        ConversationMessageKnowledge(mode=MessageKnowledgeMode.REQUIRED, space_ref=space, source_refs=list(refs)),
        ConversationMessageKnowledge(mode=MessageKnowledgeMode.AUTO, space_ref=space, source_refs=list(refs[:1])),
    )
    assert len({digest(request.model_copy(update={"knowledge": choice})) for choice in choices}) == len(choices)


type _ConversationStore = AsyncConversationStorePort


@dataclass
class _ControlledClock:
    """为两种 Store 提供可推进且可计数的单一 UTC 时钟。

    字段:
        current（datetime）表示下一次裁决读取到的 UTC 时刻。
        calls（int）表示当前测试阶段已读取时钟的次数。
    """

    current: datetime
    calls: int = 0

    def __call__(self) -> datetime:
        """返回当前测试时刻并记录一次读取。

        返回:
            datetime: 当前测试阶段显式设置的时区明确 UTC 时刻。
        """
        self.calls += 1
        return self.current


async def _store(backend: str) -> _ConversationStore:
    """创建指定后端并写入同一空会话。

    参数:
        backend（str）表示 ``memory`` 或 ``postgres`` 测试后端。

    返回:
        _ConversationStore: 已包含共同 owner 会话的测试 Store。
    """
    if backend == "memory":
        store: _ConversationStore = _async_test_store(InMemoryConversationStore())
    else:
        assert backend == "postgres"
        store = _postgres_store()
        await store.database.astart()
        await store.astart()
    await _add_test_conversation(
        store,
        StoredConversation(
            conversation_id=_CONVERSATION_ID,
            authorization_space_ref=_OWNER,
            context_snapshot_ref="context_idempotency_execution_lease",
            context_snapshot_hash="context_hash_idempotency_execution_lease",
            audit_ref="audit_idempotency_execution_lease",
            created_at=_START,
            updated_at=_START,
        ),
    )
    return store


def _install_clock(monkeypatch: pytest.MonkeyPatch) -> _ControlledClock:
    """把共同可控时钟安装到两种 Store 的全部租约写路径。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示当前测试的属性替换器。

    返回:
        _ControlledClock: 可由场景推进并复核读取次数的时钟。
    """
    clock = _ControlledClock(_START)
    monkeypatch.setattr(idempotency_module, "now_utc", clock)
    monkeypatch.setattr(memory_store_module, "now_utc", clock)
    monkeypatch.setattr(postgres_idempotency_module, "now_utc", clock)
    monkeypatch.setattr(postgres_maintenance_sql_module, "now_utc", clock)
    monkeypatch.setattr(postgres_unit_of_work_module, "now_utc", clock)
    return clock


async def _reserve(
    store: _ConversationStore, execution_ref: str = _EXECUTION_REF, *, in_progress_ttl_seconds: int = _TTL_SECONDS
) -> None:
    """在当前时钟位置预占共同幂等执行租约。

    参数:
        store（_ConversationStore）表示当前场景使用的 Store。
        execution_ref（str）表示本次预占或接管使用的执行引用。
        in_progress_ttl_seconds（int）表示本次租约的有效秒数。
    """
    reservation = await store.reserve_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        retention_seconds=3600,
        execution_ref=execution_ref,
        in_progress_ttl_seconds=in_progress_ttl_seconds,
    )
    assert reservation.status in {"reserved", "takeover"}


def _message(message_id: str, role: MessageRole) -> StoredMessage:
    """构造执行租约场景使用的最小 durable 消息。

    参数:
        message_id（str）表示消息引用。
        role（MessageRole）表示用户或助手角色。

    返回:
        StoredMessage: 固定时间和完成原因的消息。
    """
    return StoredMessage(
        message_id=message_id,
        role=role,
        created_at=_START,
        finish_reason=MessageFinishReason.COMPLETED,
        content_hash=f"hash_{message_id}",
        content_text=f"text_{message_id}",
    )


async def _reopen_if_postgres(backend: str, store: _ConversationStore) -> _ConversationStore:
    """重建 PostgreSQL 仓储并显式审计 durable 记录，内存后端保留同一实例。"""
    if backend == "memory":
        return store
    assert backend == "postgres"
    reopened = _postgres_store()
    await reopened.astart()
    async with reopened.database.transaction(read_only=True) as connection:
        await validate_durable_records(connection)
    return reopened


async def _bind_projection_user(store: _ConversationStore) -> None:
    """通过正式事务建立原用户消息及其任务轮，Postgres 投影不能引用不存在的任务。"""
    await _reserve(store)
    await store.append_user_message_and_bind_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        message=_message("message_user_projection", MessageRole.USER),
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
    )
    if isinstance(store, PostgresConversationStore):
        tasks = PostgresTaskStore(store.database, clock=lambda: _START)
        owner = TaskOwner(source="workbench", namespace=str(_OWNER), principal_id=_OWNER.identity_partition_ref)
        run = await tasks.admit(
            TaskRun(
                task_ref="task_projection",
                owner=owner,
                request_key="projection_request",
                input_digest="a" * 64,
                goal="投影恢复测试",
                created_at=_START,
                updated_at=_START,
                round=ExecutionRound(
                    time_calibration=TimeCalibrationSnapshot(),
                    number=1, started_at=_START, deadline_at=_START + timedelta(seconds=600)),
                metadata={"conversation_id": _CONVERSATION_ID, "user_message_id": "message_user_projection"},
            )
        )
        run = await tasks.control(
            owner, run.task_ref, expected_revision=run.revision, action="wait", now=_START, reason="deadline_exhausted"
        )
        await tasks.control(
            owner,
            run.task_ref,
            expected_revision=run.revision,
            action="continue",
            now=_START,
            new_round=ExecutionRound(
                time_calibration=TimeCalibrationSnapshot(),
                number=2, started_at=_START, deadline_at=_START + timedelta(seconds=600)),
        )


async def _projection_plan(store: _ConversationStore, *, suffix: str = "original") -> PreparedMessageFinalization:
    """构造一个固定任务轮的合法冻结计划；不替代产品的准备或最终事务。"""
    context = await store.get_conversation_context(
        authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID, history_limit=0
    )
    assert context is not None
    display = ConversationMessageDisplay(
        cards=[
            DisplayCard(
                card_ref="card_projection_round",
                title="任务",
                text="查看本轮任务。",
                task_ref="task_projection",
                task_round_number=2,
            )
        ]
    )
    message = StoredMessage(
        f"message_assistant_{suffix}",
        MessageRole.ASSISTANT,
        _START,
        MessageFinishReason.COMPLETED,
        content_text=f"第二轮回答 {suffix}",
        display=display,
    )
    response = ConversationMessageData(
        conversation_id=_CONVERSATION_ID,
        message_id=message.message_id,
        answer=message.content_text,
        finish_reason=message.finish_reason,
        display=display,
    )
    return PreparedMessageFinalization(
        MessageFinalizationMetadata(
            _OWNER,
            _CONVERSATION_ID,
            _KEY_REF,
            _REQUEST_HASH,
            _EXECUTION_REF,
            "message_user_projection",
            context.conversation.next_sequence,
            message.message_id,
            "",
        ),
        message,
        response,
        (),
    ).seal()


async def _fail_projection_request(store: _ConversationStore) -> None:
    """通过正式失败入口保留受理身份和已经登记的原外呼。"""
    await store.fail_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
    )


async def _read_projection_recovery(store: _ConversationStore) -> MessageProjectionRecovery | None:
    """按原 owner、会话及幂等键读取恢复资格，不通过正文猜测消息。"""
    return await store.read_message_projection_recovery(
        authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID, idempotency_key_ref=_KEY_REF
    )


async def _commit_projection_plan(
    store: _ConversationStore, plan: PreparedMessageFinalization, *, recovery: bool
) -> None:
    """复用正式原子提交入口，明确区分冻结恢复和普通执行权限。"""
    await store.append_assistant_message_and_complete_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        message=plan.message,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        user_message_id=plan.metadata.user_message_id,
        response=plan.response,
        execution_ref=_EXECUTION_REF,
        prepared_finalization_json=plan.canonical_json(),
        recover_prepared=recovery,
    )


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
@pytest.mark.parametrize(
    "state", ("unbound", "active", "deadline", "failed", "unknown", "prepared", "completed", "abandoned")
)
async def test_projection_recovery_requires_failed_or_expired_undispatched_acceptance(
    monkeypatch: pytest.MonkeyPatch, backend: str, state: str
) -> None:
    """资格读取只接受失去执行权的原受理，不接管活动、外呼未知或已有最终计划的请求。"""
    clock = _install_clock(monkeypatch)
    store = await _store(backend)
    if state == "unbound":
        await _reserve(store)
        await _fail_projection_request(store)
    else:
        await _bind_projection_user(store)
    if state == "deadline":
        clock.current += timedelta(seconds=_TTL_SECONDS)
    elif state == "failed":
        await _fail_projection_request(store)
    elif state == "unknown":
        await store.register_message_dispatch(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            execution_ref=_EXECUTION_REF,
            dispatch=ExternalCallDispatch(ExternalCallKind.MODEL, "invocation_original", "a" * 64),
        )
        await _fail_projection_request(store)
        clock.current += timedelta(seconds=_TTL_SECONDS)
    elif state in {"prepared", "completed", "abandoned"}:
        plan = await _projection_plan(store)
        await store.prepare_message_finalization(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            execution_ref=_EXECUTION_REF,
            prepared_json=plan.canonical_json(),
        )
        if state == "completed":
            await _commit_projection_plan(store, plan, recovery=False)
        elif state == "abandoned":
            await store.abandon_pending_message_finalization(plan.metadata)
        else:
            await _fail_projection_request(store)
    store = await _reopen_if_postgres(backend, store)
    before = await store.read_message_submission(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
    )
    recovery = await _read_projection_recovery(store)
    assert (recovery is not None) is (state in {"deadline", "failed"})
    if state == "unknown":
        assert before is not None and before.status == "unknown"
    if recovery is not None:
        assert recovery.user_message_id == "message_user_projection"
        assert recovery.request_hash == _REQUEST_HASH and recovery.execution_ref == _EXECUTION_REF
    assert (
        await store.read_message_submission(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
        )
        == before
    )
    assert (
        await store.read_message_projection_recovery(
            authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID, idempotency_key_ref="another_request"
        )
        is None
    )


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
async def test_projection_recovery_competing_prepares_preserve_one_durable_plan(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """两个读者取得同一资格后竞争冻结，失败者不能覆盖赢家，重启仍读到赢家原字节。"""
    _install_clock(monkeypatch)
    store = await _store(backend)
    await _bind_projection_user(store)
    await _fail_projection_request(store)
    competitor = await _reopen_if_postgres(backend, store)
    recovery = await _read_projection_recovery(store)
    assert recovery is not None and await _read_projection_recovery(competitor) == recovery
    plans = (await _projection_plan(store, suffix="first"), await _projection_plan(store, suffix="second"))
    gate = asyncio.Barrier(2)

    async def prepare(candidate_store: _ConversationStore, plan: PreparedMessageFinalization) -> bool:
        """同时进入两个独立 Postgres 连接，内存后端使用同一产品锁。"""
        await asyncio.wait_for(gate.wait(), timeout=5)
        return await candidate_store.prepare_message_projection_finalization(recovery, plan.canonical_json())

    results = await asyncio.wait_for(
        asyncio.gather(*(prepare(candidate, plan) for candidate, plan in zip((store, competitor), plans, strict=True))),
        timeout=5,
    )
    assert sorted(results) == [False, True]
    winner = plans[results.index(True)]
    reopened = await _reopen_if_postgres(backend, store)
    metadata = await reopened.get_pending_message_finalization(
        authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID
    )
    assert metadata == winner.metadata
    assert await reopened.read_pending_message_finalization(metadata) == winner.canonical_json()
    assert await _read_projection_recovery(reopened) is None
    await _commit_projection_plan(reopened, winner, recovery=True)
    await _commit_projection_plan(reopened, winner, recovery=True)
    messages = await reopened.list_messages_page(
        authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID, limit=10, before_message_id=None
    )
    assert [item.message_id for item in messages.items] == ["message_user_projection", winner.message.message_id]


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
@pytest.mark.parametrize("state", ("failed", "expired"))
async def test_projection_recovery_does_not_grant_old_execution_write_authority(
    monkeypatch: pytest.MonkeyPatch, backend: str, state: str
) -> None:
    """冻结恢复计划不续租、不登记外呼，也不让旧执行走普通准备或最终提交入口。"""
    clock = _install_clock(monkeypatch)
    store = await _store(backend)
    await _bind_projection_user(store)
    if state == "expired":
        clock.current += timedelta(seconds=_TTL_SECONDS)
    else:
        await _fail_projection_request(store)
    recovery = await _read_projection_recovery(store)
    assert recovery is not None
    plan = await _projection_plan(store)
    assert await store.prepare_message_projection_finalization(recovery, plan.canonical_json())
    assert not await store.heartbeat_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    with pytest.raises(ConversationServiceError) as dispatch:
        await store.register_message_dispatch(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            execution_ref=_EXECUTION_REF,
            dispatch=ExternalCallDispatch(ExternalCallKind.MODEL, "invocation_forbidden", "b" * 64),
        )
    assert dispatch.value.code is ErrorCode.REQUEST_LEASE_LOST
    with pytest.raises(ConversationServiceError) as prepare:
        await store.prepare_message_finalization(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            execution_ref=_EXECUTION_REF,
            prepared_json=plan.canonical_json(),
        )
    assert prepare.value.code is ErrorCode.REQUEST_LEASE_LOST
    with pytest.raises(ConversationServiceError) as commit:
        await _commit_projection_plan(store, plan, recovery=False)
    assert commit.value.code is ErrorCode.REQUEST_LEASE_LOST
    assert await store.read_pending_message_finalization(plan.metadata) == plan.canonical_json()
    await _commit_projection_plan(store, plan, recovery=True)
    submission = await store.read_message_submission(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
    )
    assert submission is not None and submission.accepted_at == _START and (submission.status == "completed")


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
async def test_projection_recovery_cannot_prepare_after_execution_takeover(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """资格读取后新 execution 接管，即使新租约也到期，旧身份仍不能冻结结果。"""
    clock = _install_clock(monkeypatch)
    store = await _store(backend)
    await _bind_projection_user(store)
    await _fail_projection_request(store)
    recovery = await _read_projection_recovery(store)
    assert recovery is not None
    plan = await _projection_plan(store)
    await _reserve(store, "execution_new_owner")
    assert not await store.prepare_message_projection_finalization(recovery, plan.canonical_json())
    clock.current += timedelta(seconds=_TTL_SECONDS)
    assert not await store.prepare_message_projection_finalization(recovery, plan.canonical_json())
    current = await _read_projection_recovery(store)
    assert current is not None and current.execution_ref == "execution_new_owner"
    assert (
        await store.get_pending_message_finalization(authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID)
        is None
    )


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
async def test_projection_recovery_rejects_newer_conversation_message(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """资格读取后出现新消息时，读与冻结均明确冲突，不能把旧回复附到新消息之后。"""
    _install_clock(monkeypatch)
    store = await _store(backend)
    await _bind_projection_user(store)
    await _fail_projection_request(store)
    recovery = await _read_projection_recovery(store)
    assert recovery is not None
    plan = await _projection_plan(store)
    await store.append_user_message_and_bind_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        message=_message("message_newer_user", MessageRole.USER),
        operation=None,
        idempotency_key_ref=None,
        request_hash=None,
        execution_ref="execution_other_message",
    )
    with pytest.raises(ConversationServiceError) as read:
        await _read_projection_recovery(store)
    assert read.value.code is ErrorCode.TASK_CONFLICT
    with pytest.raises(ConversationServiceError) as prepare:
        await store.prepare_message_projection_finalization(recovery, plan.canonical_json())
    assert prepare.value.code is ErrorCode.TASK_CONFLICT
    assert (
        await store.get_pending_message_finalization(authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID)
        is None
    )


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
async def test_projection_recovery_rejects_changed_identity_or_unrelated_payload(
    monkeypatch: pytest.MonkeyPatch, backend: str, subtests: pytest.Subtests
) -> None:
    """摘要正确也不能将恢复资格用于另一请求、无固定任务轮的正文或新的会话事实。"""
    _install_clock(monkeypatch)
    store = await _store(backend)
    await _bind_projection_user(store)
    await _fail_projection_request(store)
    recovery = await _read_projection_recovery(store)
    assert recovery is not None
    original = await _projection_plan(store)
    metadata = original.metadata
    plans = {
        "request_hash": replace(original, metadata=replace(metadata, request_hash="changed_identity")),
        "execution_ref": replace(original, metadata=replace(metadata, execution_ref="changed_identity")),
        "user_message_id": replace(original, metadata=replace(metadata, user_message_id="changed_identity")),
        "expected_next_sequence": replace(
            original, metadata=replace(metadata, expected_next_sequence=metadata.expected_next_sequence + 1),
        ),
        "session_facts": replace(original, session_fact_updates=(
            ConversationSessionFact("new_fact", "unit", {"value": "forbidden"}, "source_hash", _START),
        )),
    }
    card = original.message.display.cards[0]
    for fault, cards in (
        ("unbound_card", [card.model_copy(update={"task_ref": None, "task_round_number": None})]),
        ("no_cards", []), ("multiple_cards", [card, card]),
    ):
        display = ConversationMessageDisplay(cards=cards)
        plans[fault] = replace(
            original, message=replace(original.message, display=display),
            response=original.response.model_copy(update={"display": display}),
        )
    for fault, plan in plans.items():
        with subtests.test(fault=fault):
            with pytest.raises(KnowledgeContractError, match="message_projection_recovery_binding_invalid"):
                await store.prepare_message_projection_finalization(recovery, plan.seal().canonical_json())
            assert await _read_projection_recovery(store) == recovery
            assert await store.get_pending_message_finalization(
                authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID,
            ) is None


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
@pytest.mark.parametrize(
    ("deadline_offset", "expected_success"),
    (
        pytest.param(timedelta(microseconds=-1), True, id="valid"),
        pytest.param(timedelta(0), False, id="deadline"),
        pytest.param(timedelta(microseconds=1), False, id="expired"),
    ),
)
async def test_user_message_binding_requires_unexpired_execution(
    monkeypatch: pytest.MonkeyPatch, backend: str, deadline_offset: timedelta, expected_success: bool
) -> None:
    """用户消息绑定只允许截止点之前的 execution，失败时不得留下消息。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示共同可控时钟的属性替换器。
        backend（str）表示当前内存或 Postgres 后端。
        deadline_offset（timedelta）表示裁决时刻相对租约截止点的偏移。
        expected_success（bool）表示当前偏移是否仍有绑定资格。
    """
    clock = _install_clock(monkeypatch)
    store = await _store(backend)
    await _reserve(store)
    clock.current = _START + timedelta(seconds=_TTL_SECONDS) + deadline_offset
    clock.calls = 0

    async def bind() -> None:
        await store.append_user_message_and_bind_idempotency(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            message=_message("message_user", MessageRole.USER),
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            execution_ref=_EXECUTION_REF,
        )

    if expected_success:
        await bind()
    else:
        with pytest.raises(ConversationServiceError) as captured:
            await bind()
        assert captured.value.code is ErrorCode.REQUEST_LEASE_LOST
    assert clock.calls == 1
    page = await store.list_messages_page(
        authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID, limit=10, before_message_id=None
    )
    assert [message.message_id for message in page.items] == (["message_user"] if expected_success else [])


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
@pytest.mark.parametrize(
    ("deadline_offset", "expected_success"),
    (
        pytest.param(timedelta(microseconds=-1), True, id="valid"),
        pytest.param(timedelta(0), False, id="deadline"),
        pytest.param(timedelta(microseconds=1), False, id="expired"),
    ),
)
async def test_heartbeat_cannot_revive_expired_execution(
    monkeypatch: pytest.MonkeyPatch, backend: str, deadline_offset: timedelta, expected_success: bool
) -> None:
    """heartbeat 仅续期尚有效的 execution，截止点及之后必须允许新 execution 接管。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示共同可控时钟的属性替换器。
        backend（str）表示当前内存或 Postgres 后端。
        deadline_offset（timedelta）表示心跳时刻相对租约截止点的偏移。
        expected_success（bool）表示当前偏移是否仍可续期。
    """
    clock = _install_clock(monkeypatch)
    store = await _store(backend)
    await _reserve(store)
    clock.current = _START + timedelta(seconds=_TTL_SECONDS) + deadline_offset
    clock.calls = 0
    renewed = await store.heartbeat_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    assert renewed is expected_success
    assert clock.calls == 1
    if not expected_success:
        takeover = await store.reserve_message_idempotency(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            retention_seconds=3600,
            execution_ref="execution_takeover",
            in_progress_ttl_seconds=_TTL_SECONDS,
        )
        assert takeover.status == "takeover"


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
@pytest.mark.parametrize(
    ("deadline_offset", "expected_success"),
    (
        pytest.param(timedelta(microseconds=-1), True, id="valid"),
        pytest.param(timedelta(0), False, id="deadline"),
        pytest.param(timedelta(microseconds=1), False, id="expired"),
    ),
)
async def test_final_commit_requires_unexpired_execution_and_rolls_back_side_effects(
    monkeypatch: pytest.MonkeyPatch, backend: str, deadline_offset: timedelta, expected_success: bool
) -> None:
    """最终 CAS 在截止点严格失效，拒绝时助手消息、会话提交版本和事实必须整体回滚。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示共同可控时钟的属性替换器。
        backend（str）表示当前内存或 Postgres 后端。
        deadline_offset（timedelta）表示最终裁决时刻相对租约截止点的偏移。
        expected_success（bool）表示当前偏移是否仍有最终提交资格。
    """
    clock = _install_clock(monkeypatch)
    store = await _store(backend)
    await _reserve(store)
    await store.append_user_message_and_bind_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        message=_message("message_user", MessageRole.USER),
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
    )
    response = ConversationMessageData(
        conversation_id=_CONVERSATION_ID,
        message_id="message_assistant",
        answer="完成",
        finish_reason=MessageFinishReason.COMPLETED,
    )
    fact = ConversationSessionFact(
        fact_key="fact_execution_lease",
        fact_kind="unit",
        fact_payload={"value": "completed"},
        source_text_hash="source_hash_execution_lease",
        updated_at=_START,
    )
    clock.current = _START + timedelta(seconds=_TTL_SECONDS) + deadline_offset
    clock.calls = 0

    async def commit() -> None:
        await store.append_assistant_message_and_complete_idempotency(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            message=_message("message_assistant", MessageRole.ASSISTANT),
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            user_message_id="message_user",
            response=response,
            session_fact_updates=(fact,),
            execution_ref=_EXECUTION_REF,
        )

    if expected_success:
        await commit()
    else:
        with pytest.raises(ConversationServiceError) as captured:
            await commit()
        assert captured.value.code is ErrorCode.REQUEST_LEASE_LOST
    assert clock.calls == 1
    messages = await store.list_messages_page(
        authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID, limit=10, before_message_id=None
    )
    context = await store.get_conversation_context(
        authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID, history_limit=10
    )
    assert context is not None
    expected_messages = ["message_user", "message_assistant"] if expected_success else ["message_user"]
    assert [message.message_id for message in messages.items] == expected_messages
    assert set(context.conversation.session_facts) == ({"fact_execution_lease"} if expected_success else set())
    reservation = await store.reserve_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        retention_seconds=3600,
        execution_ref="execution_after_final",
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    assert reservation.status == ("replay" if expected_success else "takeover")


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
async def test_active_idempotency_lifecycle_keeps_logical_time_monotonic_across_clock_rollback(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """绑定高水位后的回拨心跳须续出完整 TTL，最终提交不得倒退 durable 时间。"""
    clock = _install_clock(monkeypatch)
    store = await _store(backend)
    await _reserve(store)
    bind_time = _START + timedelta(seconds=5)
    clock.current = bind_time
    await store.append_user_message_and_bind_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        message=_message("message_user_rollback", MessageRole.USER),
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
    )
    rolled_back_at = _START - timedelta(days=1)
    clock.current = rolled_back_at
    assert await store.heartbeat_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    store = await _reopen_if_postgres(backend, store)
    renewed_deadline = bind_time + timedelta(seconds=_TTL_SECONDS)
    clock.current = renewed_deadline - timedelta(microseconds=1)
    active = await store.reserve_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        retention_seconds=3600,
        execution_ref="execution_rollback_probe",
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    assert active.status == "in_progress"
    clock.current = renewed_deadline
    takeover = await store.reserve_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        retention_seconds=3600,
        execution_ref="execution_rollback_takeover",
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    assert takeover.status == "takeover"
    response = ConversationMessageData(
        conversation_id=_CONVERSATION_ID,
        message_id="message_assistant_rollback",
        answer="回拨后完成",
        finish_reason=MessageFinishReason.COMPLETED,
    )
    clock.current = rolled_back_at
    await store.append_assistant_message_and_complete_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        message=_message("message_assistant_rollback", MessageRole.ASSISTANT),
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        user_message_id="message_user_rollback",
        response=response,
        execution_ref="execution_rollback_takeover",
    )
    store = await _reopen_if_postgres(backend, store)
    clock.current = renewed_deadline + timedelta(seconds=3600) - timedelta(microseconds=1)
    replay = await store.get_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        retention_seconds=3600,
    )
    assert replay is not None
    assert replay.status == "replay"
    assert replay.response == response


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
async def test_failed_takeover_and_repeated_failure_keep_monotonic_expiry_and_terminal_time(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """回拨后的失败重试不得缩短截止点，重复失败不得刷新终态保留时间。"""
    clock = _install_clock(monkeypatch)
    store = await _store(backend)
    long_ttl_seconds = _TTL_SECONDS * 3
    await _reserve(store, "execution_failed_initial", in_progress_ttl_seconds=long_ttl_seconds)
    rolled_back_at = _START - timedelta(days=1)
    clock.current = rolled_back_at
    await store.fail_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref="execution_failed_initial",
    )
    takeover = await store.reserve_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        retention_seconds=3600,
        execution_ref="execution_failed_takeover",
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    assert takeover.status == "takeover"
    assert not await store.heartbeat_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref="execution_failed_initial",
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    await store.fail_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref="execution_failed_initial",
    )
    clock.current = _START + timedelta(seconds=_TTL_SECONDS, microseconds=1)
    active = await store.reserve_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        retention_seconds=3600,
        execution_ref="execution_failed_probe",
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    assert active.status == "in_progress"
    clock.current = rolled_back_at
    await store.fail_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref="execution_failed_takeover",
    )
    clock.current = _START + timedelta(seconds=5)
    await store.fail_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref="execution_failed_takeover",
    )
    clock.current = _START + timedelta(seconds=3601)
    after_retention = await store.reserve_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        retention_seconds=3600,
        execution_ref="execution_after_failed_retention",
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    assert after_retention.status == "reserved"


@pytest.mark.usefixtures("postgres_conversation_context")
async def test_postgres_maintenance_failure_time_becomes_takeover_logical_high_water(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """维护收口的到期 execution 必须成为回拨重试的时间高水位。"""
    clock = _install_clock(monkeypatch)
    store = await _store("postgres")
    assert isinstance(store, PostgresConversationStore)
    await _reserve(store, "execution_maintenance_initial")
    maintenance_time = _START + timedelta(seconds=_TTL_SECONDS)
    report = await store.run_storage_maintenance(current_time=maintenance_time)
    assert report.failed_stale_idempotency_records == 1
    clock.current = _START
    takeover = await store.reserve_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        retention_seconds=3600,
        execution_ref="execution_maintenance_takeover",
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    assert takeover.status == "takeover"
    clock.current = maintenance_time + timedelta(seconds=_TTL_SECONDS - 1)
    active = await store.reserve_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        retention_seconds=3600,
        execution_ref="execution_maintenance_probe",
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    assert active.status == "in_progress"


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
async def test_dispatched_unknown_request_survives_failure_expiry_and_restart(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """登记外呼后没有最终计划时，不因失败、租约或保留期到期重新取得派发身份。"""
    clock = _install_clock(monkeypatch)
    store = await _store(backend)
    await _reserve(store)
    await store.append_user_message_and_bind_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        message=_message("message_user", MessageRole.USER),
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
    )
    await store.register_message_dispatch(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
        dispatch=ExternalCallDispatch(ExternalCallKind.MODEL, "minv_original", "a" * 64),
    )
    await store.fail_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
    )
    clock.current += timedelta(days=8)
    if isinstance(store, PostgresConversationStore):
        await store.run_storage_maintenance(current_time=clock.current)
    store = await _reopen_if_postgres(backend, store)
    reservation = await store.reserve_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        retention_seconds=3600,
        execution_ref="execution_restarted",
        in_progress_ttl_seconds=_TTL_SECONDS,
    )
    assert reservation.status == "in_progress" and reservation.accepted_at == _START
    with pytest.raises(ConversationServiceError):
        await store.register_message_dispatch(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            execution_ref="execution_restarted",
            dispatch=ExternalCallDispatch(ExternalCallKind.MODEL, "minv_forbidden", "b" * 64),
        )


@pytest.mark.parametrize("backend", ("memory", pytest.param("postgres", marks=pytest.mark.requires_postgres)))
@pytest.mark.parametrize("abandon", (False, True))
async def test_prepared_result_preserves_finite_preview_and_has_exact_recovery(
    monkeypatch: pytest.MonkeyPatch, backend: str, abandon: bool
) -> None:
    """冻结合法数值预览后，过期只可采用原结果或取消发布，不能重做外呼；普通取消不触发KB专有规则。"""
    clock = _install_clock(monkeypatch)
    store = await _store(backend)
    await _reserve(store)
    await store.append_user_message_and_bind_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        message=_message("message_user", MessageRole.USER),
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
    )
    display = ConversationMessageDisplay(
        cards=[
            DisplayCard(
                card_ref="card_numeric",
                title="识别结果",
                text="原服务值",
                rows=[{"收益率": 2.5, "原整数": (1 << 53) + 1}],
            )
        ]
    )
    message = StoredMessage(
        "message_assistant",
        MessageRole.ASSISTANT,
        _START,
        MessageFinishReason.COMPLETED,
        content_text="已完成",
        display=display,
    )
    response = ConversationMessageData(
        conversation_id=_CONVERSATION_ID,
        message_id=message.message_id,
        answer=message.content_text,
        finish_reason=message.finish_reason,
        display=display,
    )
    context = await store.get_conversation_context(
        authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID, history_limit=0
    )
    assert context is not None
    prepared = PreparedMessageFinalization(
        MessageFinalizationMetadata(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            execution_ref=_EXECUTION_REF,
            user_message_id="message_user",
            expected_next_sequence=context.conversation.next_sequence,
            expected_assistant_message_id=message.message_id,
            plan_digest="",
        ),
        message,
        response,
        (),
    ).seal()
    raw = prepared.canonical_json()
    await store.prepare_message_finalization(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
        request_hash=_REQUEST_HASH,
        execution_ref=_EXECUTION_REF,
        prepared_json=raw,
    )
    clock.current += timedelta(days=8) if abandon else timedelta(minutes=1)
    store = await _reopen_if_postgres(backend, store)
    metadata = await store.get_pending_message_finalization(
        authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID
    )
    assert metadata == prepared.metadata
    if abandon:
        await store.abandon_pending_message_finalization(metadata)
        reservation = await store.reserve_message_idempotency(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            retention_seconds=7 * 86400,
            execution_ref="execution_after_cancel",
            in_progress_ttl_seconds=_TTL_SECONDS,
        )
        assert reservation.status == "aborted" and reservation.accepted_at == _START
    else:
        assert await store.read_pending_message_finalization(metadata) == raw
        await store.append_assistant_message_and_complete_idempotency(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            message=message,
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            user_message_id="message_user",
            response=response,
            execution_ref=_EXECUTION_REF,
            prepared_finalization_json=raw,
            recover_prepared=True,
        )
    submission = await store.read_message_submission(
        authorization_space_ref=_OWNER,
        conversation_id=_CONVERSATION_ID,
        operation=_OPERATION,
        idempotency_key_ref=_KEY_REF,
    )
    assert submission is not None and submission.status == ("aborted" if abandon else "completed")
    assert (
        await store.get_pending_message_finalization(authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID)
        is None
    )
    assert await store.read_pending_message_finalization(metadata) is None
    if not abandon:
        await store.append_assistant_message_and_complete_idempotency(
            authorization_space_ref=_OWNER,
            conversation_id=_CONVERSATION_ID,
            message=message,
            operation=_OPERATION,
            idempotency_key_ref=_KEY_REF,
            request_hash=_REQUEST_HASH,
            user_message_id="message_user",
            response=response,
            execution_ref=_EXECUTION_REF,
            prepared_finalization_json=raw,
            recover_prepared=True,
        )
        final = await store.get_conversation_context(
            authorization_space_ref=_OWNER, conversation_id=_CONVERSATION_ID, history_limit=10
        )
        assert (
            final is not None
            and sum(item.message_id == message.message_id for item in final.conversation.messages) == 1
        )


@pytest.fixture(autouse=True)
def _postgres_context_for_selected_backend(request: pytest.FixtureRequest) -> None:
    """只有 PostgreSQL 参数实例重建当前 worker 的测试数据库；内存实例保持进程内执行。"""
    callspec = getattr(request.node, "callspec", None)
    if callspec is not None and callspec.params.get("backend") == "postgres":
        request.getfixturevalue("postgres_conversation_context")


pytestmark = [pytest.mark.anyio, pytest.mark.integration]
