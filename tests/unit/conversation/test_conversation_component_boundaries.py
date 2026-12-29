"""会话用例、内存存储与 PostgreSQL 职责组件的边界测试。"""

import ast
import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Never, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.application.conversation import commands as conversation_commands_module
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.contracts import (
    AsyncConversationFinalizationUnitOfWorkPort,
    AsyncConversationStorePort,
    MessageFinalizationMetadata,
    StoredConversation,
    StoredMessage,
)
from app.application.conversation.durable_json import (
    JSON_KIND_IDEMPOTENCY_RESPONSE,
    JSON_KIND_MESSAGE_DISPLAY,
    dump_versioned_json,
)
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.finalization import (
    PUBLIC_ANSWER_BLOCKED_TEXT,
    AssistantResponseFinalizer,
    AssistantResponsePlan,
    DurableMessageCommitReceipt,
    content_hash,
)
from app.application.conversation.limits import ConversationServiceLimits
from app.application.conversation.memory_store import InMemoryConversationStore
from app.application.conversation.message_finalization import PreparedMessageFinalization
from app.application.conversation.queries import last_message_preview
from app.application.conversation.service import ConversationService
from app.application.tasks.authorization import task_owner
from app.infrastructure.app_schema import (
    ConversationSchemaError,
    validate_current_schema,
)
from app.infrastructure.conversation_store.json_codec import load_json_array, load_json_object
from app.infrastructure.conversation_store.knowledge_maintenance import (
    _redact_message_projections,
    _verify_message_projections,
)
from app.infrastructure.conversation_store.request_governance import PostgresRequestGovernanceStore
from app.infrastructure.conversation_store.row_mapping import (
    _row_to_message,
    load_message_display,
    load_message_response,
)
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, PostgresError, PostgresTransaction, utc_microseconds
from app.infrastructure.postgres import connection as postgres_connection
from app.infrastructure.postgres.catalog import catalog_fingerprint
from app.schemas.conversation import (
    ConversationMessageCreate,
    ConversationMessageData,
    ConversationMessageDisplay,
    DisplayAction,
    DisplayCard,
    MessageFinishReason,
    MessageRole,
)
from app.schemas.limits import CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT, CONVERSATION_LIST_MAX_LIMIT
from app.schemas.response import ErrorCode
from app.schemas.window import ConversationCreateRequest
from tests.business_audit_test_support import add_test_conversation
from tests.postgres_store_fixtures import factory as factory
from tests.settings_test_support import build_test_settings
from tests.unit.conversation.conversation_api_test_support import (
    OTHER_TEST_AUTHORIZATION_SPACE,
    TEST_AUTHORIZATION_SPACE,
    _add_test_conversation,
    _async_test_store,
    _CapturingModelGateway,
    _create_direct_conversation,
    _delete_direct_conversation,
    _direct_conversation_service,
    _get_direct_conversation,
    _list_direct_conversations,
    _postgres_store,
    _send_direct_message,
    _stored_assistant_message,
    _stored_conversation,
    _stored_user_message,
    _trusted_context,
)

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("cancelled", (False, True), ids=("error", "cancelled"))
async def test_finalizer_closes_unowned_commit_when_task_creation_fails(
    monkeypatch: pytest.MonkeyPatch, cancelled: bool,
) -> None:
    """提交尚未调度时关闭原协程，保留原异常且不产生提交事实或收据。"""
    store = MagicMock(spec=AsyncConversationFinalizationUnitOfWorkPort)
    finalizer = AssistantResponseFinalizer(store, UuidReferenceFactory.new_ref)
    receipt = DurableMessageCommitReceipt()
    operations: list[Coroutine[Any, Any, None]] = []
    failure = asyncio.CancelledError("scheduler cancelled") if cancelled else RuntimeError("scheduler failed")

    def reject_task(operation: Coroutine[Any, Any, None]) -> Never:
        operations.append(operation)
        raise failure

    try:
        with monkeypatch.context() as fault:
            fault.setattr(asyncio, "create_task", reject_task)
            with pytest.raises(type(failure)) as captured:
                await finalizer.commit(
                    authorization_space_ref=TEST_AUTHORIZATION_SPACE,
                    conversation_id="conv_scheduling_failure",
                    trace_id="trc_scheduling_failure",
                    plan=AssistantResponsePlan(answer_text="完成"),
                    execution_ref="execution_scheduling_failure",
                    commit_receipt=receipt,
                )
        assert captured.value is failure
        store.prepare_message_finalization.assert_not_awaited()
        store.append_assistant_message_and_complete_idempotency.assert_not_awaited()
        assert receipt.response is None
        assert len(operations) == 1
        assert inspect.getcoroutinestate(operations[0]) == inspect.CORO_CLOSED
    finally:
        for operation in operations:
            operation.close()


@pytest.mark.parametrize("invalid_execution_ref", ("", "execution ref", "x" * 257))
async def test_conversation_service_rejects_missing_or_unsafe_execution_ref_before_writing(
    invalid_execution_ref: str,
) -> None:
    """非法执行引用在查询或写入前拒绝，不要求预先建立会话或数据库连接。"""
    service = ConversationService(cast(AsyncConversationStorePort, object()), UuidReferenceFactory())
    with pytest.raises(ValueError, match="execution_ref"):
        await service.send_message(
            "conv_execution_ref", ConversationMessageCreate(message_text="不得写入"), "trc_invalid_execution_message",
            trusted_context=_trusted_context(), execution_ref=invalid_execution_ref,
        )


async def test_conversation_store_rejects_empty_execution_ref_before_any_state_change() -> None:
    """内存与 PostgreSQL 写边界必须在查询、预占或消息写入前拒绝空执行引用。"""
    # 无方法对象使任何数据库访问立即失败，不能以查询后的拒绝冒充入口校验。
    postgres = PostgresConversationStore(cast(PostgresDatabase, object()), storage_generation="generation_synthetic")
    stores: tuple[AsyncConversationStorePort, ...] = (_async_test_store(InMemoryConversationStore()), postgres)
    for index, store in enumerate(stores):
        conversation_id = f"conv_execution_ref_{index}"
        with pytest.raises(ValueError, match="execution_ref"):
            await store.append_user_message_and_bind_idempotency(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE,
                conversation_id=conversation_id,
                message=_stored_user_message(f"msg_user_execution_{index}", "不得写入"),
                operation=None,
                idempotency_key_ref=None,
                request_hash=None,
                execution_ref="",
            )
        with pytest.raises(ValueError, match="execution_ref"):
            await store.reserve_message_idempotency(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE,
                conversation_id=conversation_id,
                operation="message_send",
                idempotency_key_ref=f"idem_execution_{index}",
                request_hash=f"hash_execution_{index}",
                retention_seconds=60,
                execution_ref="",
            )
        with pytest.raises(ValueError, match="execution_ref"):
            await store.append_assistant_message_and_complete_idempotency(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE,
                conversation_id=conversation_id,
                message=_stored_assistant_message(f"msg_assistant_execution_{index}", "不得写入"),
                operation=None,
                idempotency_key_ref=None,
                request_hash=None,
                user_message_id=None,
                response=None,
                execution_ref="",
            )
        with pytest.raises(ValueError, match="execution_ref"):
            await store.fail_message_idempotency(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE,
                conversation_id=conversation_id,
                operation="message_send",
                idempotency_key_ref=f"idem_execution_{index}",
                request_hash=f"hash_execution_{index}",
                execution_ref="",
            )
        with pytest.raises(ValueError, match="execution_ref"):
            await store.heartbeat_message_idempotency(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE,
                conversation_id=conversation_id,
                operation="message_send",
                idempotency_key_ref=f"idem_execution_{index}",
                request_hash=f"hash_execution_{index}",
                execution_ref="",
                in_progress_ttl_seconds=180,
            )


@pytest.mark.parametrize(
    "backend", ("memory", pytest.param("postgres", marks=(pytest.mark.integration, pytest.mark.requires_postgres)))
)
def test_conversation_store_pages_history_and_messages(
    backend: str, request: pytest.FixtureRequest,
) -> None:
    """历史游标按更新时间、创建时间和引用跨越并列项，消息游标保留同一会话的顺序。"""
    database = (
        cast(PostgresDatabase, request.getfixturevalue("postgres_core_database"))
        if backend == "postgres" else None
    )

    async def scenario() -> None:
        async with database if database is not None else nullcontext():
            store: AsyncConversationStorePort = (
                _postgres_store(database) if database is not None else _async_test_store(InMemoryConversationStore())
            )
            base_time = datetime(2026, 6, 24, tzinfo=UTC)
            created_later = base_time + timedelta(minutes=1)
            updated_later = base_time + timedelta(minutes=2)
            messages = [
                StoredMessage(
                    message_id=f"msg_2_{message_index}",
                    role=MessageRole.USER if message_index % 2 == 0 else MessageRole.ASSISTANT,
                    created_at=created_later + timedelta(seconds=message_index),
                    finish_reason=MessageFinishReason.COMPLETED,
                    content_text=f"会话 2 消息 {message_index}",
                    display=ConversationMessageDisplay(
                        cards=[
                            DisplayCard(
                                card_ref=f"card_{message_index}",
                                title="任务",
                                text="查看任务",
                                task_ref="task_paged",
                                task_round_number=message_index,
                            )
                        ]
                        if message_index % 2
                        else []
                    ),
                )
                for message_index in range(5)
            ]
            for ref, created_at, updated_at in (
                ("conv_a", base_time, updated_later),
                ("conv_z", base_time, base_time),
                ("conv_2", created_later, updated_later),
                ("conv_c", base_time, updated_later),
            ):
                await _add_test_conversation(
                    store,
                    StoredConversation(
                        conversation_id=ref, authorization_space_ref=TEST_AUTHORIZATION_SPACE,
                        context_snapshot_ref=f"ctx_{ref}", context_snapshot_hash=f"ctxh_{ref}",
                        audit_ref=f"audit_{ref}", created_at=created_at, updated_at=updated_at,
                        messages=messages if ref == "conv_2" else [],
                    ),
                )
            first_history_page = await store.list_conversations_page(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE, limit=2, before_conversation_id=None
            )
            assert [item.conversation_id for item in first_history_page.items] == ["conv_2", "conv_c"]
            assert first_history_page.items[0].title == "会话 2 消息 0"
            assert first_history_page.has_more is True
            assert first_history_page.next_before_conversation_id == "conv_c"
            second_history_page = await store.list_conversations_page(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE,
                limit=2,
                before_conversation_id=first_history_page.next_before_conversation_id,
            )
            assert [item.conversation_id for item in second_history_page.items] == ["conv_a", "conv_z"]
            assert second_history_page.has_more is False
            assert second_history_page.next_before_conversation_id is None
            complete = await store.list_conversations_page(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE, limit=100, before_conversation_id=None,
            )
            assert complete.items == [*first_history_page.items, *second_history_page.items]
            first_message_page = await store.list_messages_page(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id="conv_2", limit=2,
                before_message_id=None,
            )
            assert [message.message_id for message in first_message_page.items] == ["msg_2_3", "msg_2_4"]
            assert first_message_page.has_more is True
            assert first_message_page.next_before_message_id == "msg_2_3"
            second_message_page = await store.list_messages_page(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE,
                conversation_id="conv_2",
                limit=2,
                before_message_id=first_message_page.next_before_message_id,
            )
            assert [message.message_id for message in second_message_page.items] == ["msg_2_1", "msg_2_2"]
            assert second_message_page.has_more is True
            assert second_message_page.next_before_message_id == "msg_2_1"
            final_message_page = await store.list_messages_page(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE,
                conversation_id="conv_2",
                limit=2,
                before_message_id=second_message_page.next_before_message_id,
            )
            assert [message.message_id for message in final_message_page.items] == ["msg_2_0"]
            assert final_message_page.has_more is False
            assert final_message_page.next_before_message_id is None
            assert (
                await store.latest_task_message(
                    authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id="conv_2", task_ref="task_paged"
                )
                == "msg_2_3"
            )
            feedback = await store.message_feedback(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id="conv_2", message_id="msg_2_1"
            )
            assert feedback.task_ref == "task_paged" and feedback.original_round_number == 1
            assert feedback.trace_id is None and "会话 2 消息" not in feedback.model_dump_json()
            plain = await store.message_feedback(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id="conv_2", message_id="msg_2_0"
            )
            assert (plain.message_id, plain.task_ref, plain.original_round_number) == ("msg_2_0", None, None)
            with pytest.raises(ConversationServiceError):
                await store.latest_task_message(
                    authorization_space_ref="other_owner", conversation_id="conv_2", task_ref="task_paged"
                )
            with pytest.raises(ConversationServiceError):
                await store.message_feedback(
                    authorization_space_ref="other_owner", conversation_id="conv_2", message_id="msg_2_1"
                )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("list_limit", "message_limit", "reason"),
    ((0, -1, "too_small"), (1.5, 1.5, "not_integer"), (True, True, "not_integer")),
)
async def test_conversation_store_rejects_invalid_pagination_windows(
    list_limit: Any, message_limit: Any, reason: str,
) -> None:
    """两个存储在读取状态或取得数据库连接前返回相同的窗口字段错误。"""
    # 无方法对象让意外数据库访问直接失败；不准备与窗口校验无关的结构和会话。
    postgres = PostgresConversationStore(cast(PostgresDatabase, object()), storage_generation="generation_synthetic")
    stores: tuple[AsyncConversationStorePort, ...] = (_async_test_store(InMemoryConversationStore()), postgres)
    for store in stores:
        with pytest.raises(ConversationServiceError) as list_error:
            await store.list_conversations_page(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE, limit=list_limit, before_conversation_id=None,
            )
        assert list_error.value.status_code == 400
        assert list_error.value.details == {"limit": reason}
        with pytest.raises(ConversationServiceError) as message_error:
            await store.list_messages_page(
                authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id="conv_absent",
                limit=message_limit, before_message_id=None,
            )
        assert message_error.value.status_code == 400
        assert message_error.value.details == {"message_limit": reason}


@pytest.mark.parametrize(
    "limit,message_limit,expected",
    (
        (0, 0, ("too_small", "too_small")),
        (CONVERSATION_LIST_MAX_LIMIT + 1, CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT + 1,
         (f"max_{CONVERSATION_LIST_MAX_LIMIT}", f"max_{CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT}")),
    ),
    ids=("non-positive", "oversized"),
)
async def test_conversation_service_rejects_invalid_pagination_windows(
    limit: int, message_limit: int, expected: tuple[str, str],
) -> None:
    """服务公开入口在任何存储访问前拒绝非正或超大窗口。"""
    service = ConversationService(cast(AsyncConversationStorePort, object()), UuidReferenceFactory())
    context = _trusted_context()
    with pytest.raises(ConversationServiceError) as list_error:
        await service.list_conversations(limit, trusted_context=context)
    assert list_error.value.status_code == 400
    assert list_error.value.details == {"limit": expected[0]}
    with pytest.raises(ConversationServiceError) as detail_error:
        await service.get_conversation("conv_absent", message_limit, trusted_context=context)
    assert detail_error.value.status_code == 400
    assert detail_error.value.details == {"message_limit": expected[1]}


@pytest.mark.parametrize(
    "overrides",
    (
        {"conversation_list_max_limit": 101},
        {"conversation_detail_max_message_limit": 201},
        {"message_idempotency_in_progress_ttl_seconds": 30.5},
    ),
)
def test_service_limits_reject_invalid_window_and_ttl(overrides: dict[str, Any]) -> None:
    """直接装配的窗口与幂等时长须满足各自的整数范围。"""
    with pytest.raises(ValueError, match=next(iter(overrides))):
        ConversationServiceLimits(**overrides)


def test_conversation_responsibility_components_never_import_service_facade() -> None:
    """会话职责组件不得反向导入调用它们的服务入口。"""

    repository_root = Path(__file__).resolve().parents[3]
    application_root = repository_root / "src" / "app" / "application" / "conversation"
    component_paths = tuple(
        path for path in application_root.glob("*.py") if path.name not in {"__init__.py", "service.py"}
    )
    assert component_paths
    for module_path in component_paths:
        module = ast.parse(module_path.read_text(encoding="utf-8"))
        imported_modules = {
            alias.name for node in ast.walk(module) if isinstance(node, ast.Import) for alias in node.names
        }
        for node in ast.walk(module):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                imported_modules.add(node.module)
        assert "app.application.conversation.service" not in imported_modules, module_path.name


def test_versioned_json_codec_requires_current_envelope_and_rejects_wrong_kind() -> None:
    """JSON codec 拒绝裸对象和字段类型串用。"""

    with pytest.raises(ConversationSchemaError, match="当前 version/kind/payload envelope"):
        load_json_object('{"unknown": "value"}')
    payload = dump_versioned_json("message_display", {"kind": "empty"})
    assert load_json_object(payload, expected_kind="message_display") == {"kind": "empty"}
    with pytest.raises(ConversationSchemaError):
        load_json_object(payload, expected_kind="sse_event_data")


@pytest.mark.parametrize(
    "payload, expected_message",
    (
        ("{", "无法解析"),
        ('{"version": 1, "kind": "message_display", "payload": {}, "extra": true}', "当前 version"),
        ('{"version": true, "kind": "message_display", "payload": {}}', "版本或 kind 非法"),
        ('{"version": 1.0, "kind": "message_display", "payload": {}}', "版本或 kind 非法"),
        ('{"version": 1e0, "kind": "message_display", "payload": {}}', "版本或 kind 非法"),
        ('{"version": "1", "kind": "message_display", "payload": {}}', "版本或 kind 非法"),
        ('{"version": null, "kind": "message_display", "payload": {}}', "版本或 kind 非法"),
        ('{"version": 2, "kind": "message_display", "payload": {}}', "版本或 kind 非法"),
        ('{"version": 1, "kind": 7, "payload": {}}', "版本或 kind 非法"),
        ('{"version": 1, "kind": "wrong", "payload": {}}', "kind 不匹配"),
    ),
)
def test_versioned_json_codec_rejects_each_invalid_envelope(
    payload: str,
    expected_message: str,
) -> None:
    """持久化 JSON 读取必须为各类 version、kind 或 payload 格式损坏返回结构错误。"""

    with pytest.raises(ConversationSchemaError, match=expected_message):
        load_json_object(payload, expected_kind="message_display")


def test_versioned_json_codec_enforces_object_and_array_root_types() -> None:
    """object 与 array 字段不得互换根类型。"""

    object_payload = dump_versioned_json("object_kind", {"ok": True})
    array_payload = dump_versioned_json("array_kind", ["ok"])

    assert load_json_array(array_payload, expected_kind="array_kind") == ["ok"]
    with pytest.raises(ConversationSchemaError, match="不是 array"):
        load_json_array(object_payload, expected_kind="object_kind")
    with pytest.raises(ConversationSchemaError, match="不是 object"):
        load_json_object(array_payload, expected_kind="array_kind")


def test_durable_message_readers_preserve_writer_output_and_new_object_defaults() -> None:
    """完整写入的空展示及嵌套卡片可按任意对象键顺序读取，新建对象仍拥有默认值。"""
    message = _stored_assistant_message("message_durable", "已受理。")
    for display in (
        ConversationMessageDisplay(),
        ConversationMessageDisplay(cards=[DisplayCard(card_ref="card_durable", title="任务", text="已受理。")]),
    ):
        message = replace(message, display=display)
        row = {
            "message_id": message.message_id, "role": message.role.value,
            "created_at": utc_microseconds(message.created_at), "finish_reason": message.finish_reason.value,
            "citation_count": message.citation_count, "task_count": message.task_count,
            "content_hash": message.content_hash, "content_text": message.content_text, "trace_id": message.trace_id,
            "display_json": dump_versioned_json(JSON_KIND_MESSAGE_DISPLAY, display.model_dump(mode="json")),
        }
        assert _row_to_message(row) == message
        response = ConversationMessageData(conversation_id="conversation_durable", message_id=message.message_id,
                                           finish_reason=message.finish_reason, display=display)
        document = json.loads(dump_versioned_json(JSON_KIND_IDEMPOTENCY_RESPONSE, response.model_dump(mode="json")))
        assert load_message_response(json.dumps(document, sort_keys=True)) == response
        assert response.answer is None


@pytest.mark.parametrize("missing", ("answer", "display", "empty_display", "attachments", "cards", "rows"))
def test_durable_message_readers_reject_missing_fields(missing: str) -> None:
    """顶层及嵌套字段缺失必须拒绝，不能将损坏历史投影成空卡片或空回答。"""
    response = ConversationMessageData(
        conversation_id="conversation_durable", message_id="message_durable",
        finish_reason=MessageFinishReason.COMPLETED,
        display=ConversationMessageDisplay(cards=[DisplayCard(card_ref="card_durable", title="任务", text="已受理。")]),
    )
    payload = response.model_dump(mode="json")
    if missing in {"answer", "display"}:
        del payload[missing]
    elif missing == "empty_display":
        payload["display"] = {}
    elif missing == "rows":
        del payload["display"]["cards"][0]["rows"]
    else:
        del payload["display"][missing]
    with pytest.raises(ConversationSchemaError, match="字段不完整"):
        load_message_response(dump_versioned_json(JSON_KIND_IDEMPOTENCY_RESPONSE, payload))
    if missing not in {"answer", "display"}:
        with pytest.raises(ConversationSchemaError, match="字段不完整"):
            load_message_display(dump_versioned_json(JSON_KIND_MESSAGE_DISPLAY, payload["display"]))


async def test_pending_finalization_metadata_cannot_redirect_original_ledger(subtests: pytest.Subtests) -> None:
    """恢复前只读取窄投影；错置身份和含糊 JSON 不能指向另一份合法冻结计划。"""
    connection = AsyncMock(spec=PostgresTransaction)
    database = MagicMock(spec=PostgresDatabase)
    database.transaction.return_value.__aenter__.return_value = connection
    store = PostgresConversationStore(database, storage_generation="generation_metadata")
    metadata = MessageFinalizationMetadata(
        str(TEST_AUTHORIZATION_SPACE), "conversation_original", "idem_original", "hash_original",
        "execution_original", "user_original", 1, "message_original", "sha256:" + "a" * 64,
    )
    document = asdict(metadata)
    row = {name: document[name] for name in (
        "idempotency_key_ref", "request_hash", "execution_ref", "user_message_id",
    )}
    row.update(operation="message_send", status="in_progress", plan_valid=True, metadata_json=json.dumps(document))
    scope = {"authorization_space_ref": TEST_AUTHORIZATION_SPACE, "conversation_id": "conversation_original"}
    visible = {"created_at": 1, "updated_at": 1, "deleted_at": None, "next_sequence": 1}
    connection.fetch_one.side_effect = [visible, row]
    assert await store.get_pending_message_finalization(**scope) == metadata
    cases: dict[str, dict[str, object]] = {
        field: {"metadata_json": json.dumps({**document, field: "another_identity"})}
        for field in ("authorization_space_ref", "conversation_id", "idempotency_key_ref", "request_hash",
                      "execution_ref", "user_message_id")
    }
    cases.update({
        "parent_json": {"plan_valid": False, "metadata_json": None},
        "duplicate_metadata": {"metadata_json": json.dumps(document)[:-1] + ',"conversation_id":"conversation_other"}'},
        "extra_metadata": {"metadata_json": json.dumps({**document, "unrecognized": "extra"})},
        "sequence_boolean": {"metadata_json": json.dumps({**document, "expected_next_sequence": True})},
    })
    for damage, changes in cases.items():
        with subtests.test(damage=damage):
            connection.reset_mock()
            connection.fetch_one.side_effect = [visible, {**row, **changes}]
            with pytest.raises(ConversationSchemaError, match="原 ledger"):
                await store.get_pending_message_finalization(**scope)
            assert connection.fetch_one.await_count == 2
            connection.execute.assert_not_awaited()


@pytest.mark.parametrize(
    "operation", (_redact_message_projections, _verify_message_projections), ids=("erase", "verify"),
)
async def test_knowledge_message_projection_rejects_incomplete_receipt(
    operation: Callable[[PostgresTransaction, list[str]], Awaitable[None]],
) -> None:
    """擦除及独立回读都必须拒绝缺损回执，不能把原正文替换成功视为完整历史有效。"""
    connection = AsyncMock(spec=PostgresTransaction)
    response = ConversationMessageData(conversation_id="conversation_durable", message_id="message_durable",
                                       answer="本轮资料权限或可用状态已变更，原回答不可访问。",
                                       finish_reason=MessageFinishReason.CONTENT_FILTERED).model_dump(mode="json")
    response["display"] = {}
    connection.fetch_all.side_effect = [
        _projection_task_rows(["task_durable"], "conversation_durable"), [], [{
            "status": "completed", "user_message_id": "user_durable", "response_absent": False,
            "response_valid": True, "response_display": json.dumps(response["display"]),
        }],
    ]
    with pytest.raises(ConversationSchemaError, match="字段不完整"):
        await operation(connection, ["task_durable"])
    connection.execute.assert_not_called()


def _projection_task_rows(references: list[str], conversation_id: str) -> list[dict[str, object]]:
    return [{"task_ref": reference, "owner_namespace": TEST_AUTHORIZATION_SPACE, "conversation_exists": True,
             "metadata_json": json.dumps({"conversation_id": conversation_id, "user_message_id": "user_original"})}
            for reference in references]


@pytest.mark.parametrize("damage", ("duplicate_parent", "missing_cards"))
async def test_knowledge_projection_validates_display_before_selecting_task(damage: str) -> None:
    """SQL 边界提供同会话原展示；损坏展示必须在筛选和正文读取前被拒绝。"""
    connection = AsyncMock(spec=PostgresTransaction)
    display = ConversationMessageDisplay(cards=[
        DisplayCard(card_ref="card_durable", title="资料", text="原业务内容",
                    task_ref="task_durable", task_round_number=1),
    ]).model_dump(mode="json")
    raw = dump_versioned_json(JSON_KIND_MESSAGE_DISPLAY, display)
    if damage == "duplicate_parent":
        raw = raw[:-1] + ',"payload":{"attachments":[],"cards":[]}}'
    else:
        del display["cards"]
        raw = dump_versioned_json(JSON_KIND_MESSAGE_DISPLAY, display)
    connection.fetch_all.side_effect = [
        _projection_task_rows(["task_durable"], "conversation_durable"),
        [{"message_id": "message_durable", "display_json": raw}],
    ]
    with pytest.raises(ConversationSchemaError):
        await _verify_message_projections(connection, ["task_durable"])
    assert connection.fetch_all.await_count == 2
    query, scope = connection.fetch_all.await_args.args
    assert "content_text" not in query and "task_ref" not in query
    assert scope == (TEST_AUTHORIZATION_SPACE, "conversation_durable")
    connection.execute.assert_not_called()


@pytest.mark.parametrize("projection", ("response", "prepared"))
@pytest.mark.parametrize("damage", ("duplicate_parent", "missing_cards"))
async def test_knowledge_ledger_validates_parent_before_selecting_task(projection: str, damage: str) -> None:
    """回执与冻结计划的父键异常不能藏在任务路径选择之前；失败不读取完整行。"""
    connection = AsyncMock(spec=PostgresTransaction)
    candidate = {
        "operation": "message_send", "idempotency_key_ref": "idem_durable", "user_message_id": "user_followup",
        "status": "completed" if projection == "response" else "failed",
        "response_absent": projection != "response", "prepared_absent": projection != "prepared",
        projection + "_valid": damage != "duplicate_parent",
        projection + "_display": '{"attachments":[]}',
    }
    connection.fetch_all.side_effect = [
        _projection_task_rows(["task_durable"], "conversation_durable"), [], [candidate],
    ]
    with pytest.raises(ConversationSchemaError):
        await _verify_message_projections(connection, ["task_durable"])
    assert connection.fetch_all.await_count == 3
    query, scope = connection.fetch_all.await_args.args
    assert "IS JSON OBJECT WITH UNIQUE KEYS" in query and "task_ref" not in query
    assert scope == (TEST_AUTHORIZATION_SPACE, "conversation_durable")
    connection.execute.assert_not_called()


@pytest.mark.parametrize("prepared", (False, True))
async def test_knowledge_projection_retains_pending_original_user_and_requires_scope(prepared: bool) -> None:
    """未冻结回执按原用户消息定位；缺少真实原会话或定位字段不能被解释为空副本。"""
    connection = AsyncMock(spec=PostgresTransaction)
    tasks = _projection_task_rows(["task_durable"], "conversation_durable")
    row = {
        "authorization_space_ref": TEST_AUTHORIZATION_SPACE, "conversation_id": "conversation_durable",
        "operation": "message_send", "idempotency_key_ref": "idem_original", "user_message_id": "user_original",
        "status": "in_progress", "response_json": None, "prepared_finalization_json": None,
    }
    candidate = {
        "operation": "message_send", "idempotency_key_ref": "idem_original", "user_message_id": "user_original",
        "status": "in_progress", "response_absent": True, "prepared_absent": not prepared,
    }
    if prepared:
        message, response = AssistantResponseFinalizer(AsyncMock(), lambda _: "message_pending")._response_parts(
            "conversation_durable", "trace_pending", AssistantResponsePlan("待采用回答"))
        plan = PreparedMessageFinalization(MessageFinalizationMetadata(
            TEST_AUTHORIZATION_SPACE, "conversation_durable", "idem_original", "hash_original", "execution_original",
            "user_original", 1, message.message_id, ""), message, response, ()).seal()
        row.update(prepared_finalization_json=plan.canonical_json(), request_hash="hash_original",
                   execution_ref="execution_original")
        candidate.update(prepared_valid=True, prepared_display=json.dumps(response.display.model_dump(mode="json")),
                         prepared_message_display=json.dumps(message.display.model_dump(mode="json")))
        connection.fetch_one.return_value = {"role": "user"}
    connection.fetch_all.side_effect = [tasks, [], [candidate, {
        "operation": "message_send", "idempotency_key_ref": "idem_other", "user_message_id": "user_other",
        "status": "abandoned", "response_absent": True, "prepared_absent": True,
    }], [row]]
    await _redact_message_projections(connection, ["task_durable"])
    assert connection.fetch_all.await_args.args[1] == (
        TEST_AUTHORIZATION_SPACE, "conversation_durable", ["message_send"], ["idem_original"],
    )
    assert connection.execute.await_args.args[1][:2] == (None, "failed")
    if prepared:
        connection.fetch_one.assert_awaited_once_with(
            "SELECT role FROM messages WHERE authorization_space_ref=%s AND conversation_id=%s AND message_id=%s",
            (TEST_AUTHORIZATION_SPACE, "conversation_durable", "user_original"),
        )
    for changed in (
        {"conversation_exists": False}, {"metadata_json": '{"user_message_id":"user_original"}'},
        {"metadata_json": '{"conversation_id":"conversation_durable","user_message_id":null}'},
    ):
        connection.reset_mock()
        connection.fetch_all.side_effect = [[tasks[0] | changed]]
        with pytest.raises(ConversationSchemaError, match="原任务会话"):
            await _verify_message_projections(connection, ["task_durable"])
        assert connection.fetch_all.await_count == 1
        connection.execute.assert_not_called()


@pytest.mark.parametrize("empty_cards", (False, True))
async def test_knowledge_message_erasure_removes_display_and_retains_all_task_links(empty_cards: bool) -> None:
    """正文擦除不能掩盖卡片残留，多任务定位及重复擦除保留相同的最小回执。"""
    revoked = "本轮资料权限或可用状态已变更，原回答不可访问。"
    display = ConversationMessageDisplay(
        cards=[
            DisplayCard(card_ref=f"card_erasure_{index}", title="客户资料", text="待清理的销售摘要",
                        rows=[{"客户": "待清理客户甲"}], result_ref="result_erasure", result_path=["客户"],
                        actions=[DisplayAction(action_ref="action_erasure", label="采用客户",
                                               description="采用原资料中的客户", submit_text="采用待清理客户甲")],
                        task_ref=f"task_erasure_{index}", task_round_number=index)
            for index in (1, 2)
        ] + [DisplayCard(card_ref="card_unbound", title="资料", text="待清理的业务卡片")],
    )
    message = replace(_stored_assistant_message("message_erasure", revoked), display=display,
                      finish_reason=MessageFinishReason.CONTENT_FILTERED, task_count=2,
                      content_hash=content_hash(revoked))
    row: dict[str, Any] = {
        "authorization_space_ref": TEST_AUTHORIZATION_SPACE, "conversation_id": "conversation_erasure",
        "message_id": message.message_id, "role": message.role.value,
        "created_at": utc_microseconds(message.created_at), "finish_reason": message.finish_reason.value,
        "citation_count": 0, "task_count": 2, "content_hash": message.content_hash,
        "content_text": message.content_text, "trace_id": message.trace_id,
        "display_json": dump_versioned_json(JSON_KIND_MESSAGE_DISPLAY, display.model_dump(mode="json")),
    }
    if empty_cards:
        row.update(display_json=dump_versioned_json(JSON_KIND_MESSAGE_DISPLAY,
                                                   ConversationMessageDisplay().model_dump(mode="json")),
                   content_text="待清理原回答", content_hash=content_hash("待清理原回答"))
    response = ConversationMessageData(conversation_id="conversation_erasure", message_id=message.message_id,
                                       answer=revoked, finish_reason=message.finish_reason, display=display)
    ledger: dict[str, Any] = {
        "authorization_space_ref": TEST_AUTHORIZATION_SPACE, "conversation_id": "conversation_erasure",
        "operation": "message_send", "idempotency_key_ref": "idem_erasure", "status": "completed",
        "user_message_id": "user_followup", "assistant_message_id": message.message_id,
        "response_json": dump_versioned_json(JSON_KIND_IDEMPOTENCY_RESPONSE, response.model_dump(mode="json")),
        "prepared_finalization_json": None,
    }
    original_response = ledger["response_json"]
    connection = AsyncMock(spec=PostgresTransaction)
    message_present = False

    async def read_rows(sql: str, parameters: tuple[Any, ...]) -> list[dict[str, object]]:
        if sql.startswith("SELECT task_ref,owner_namespace"):
            return _projection_task_rows(parameters[0], "conversation_erasure")
        assert parameters[:2] == (TEST_AUTHORIZATION_SPACE, "conversation_erasure")
        if sql.startswith("SELECT message_id,display_json"):
            return [{"message_id": message.message_id, "display_json": row["display_json"]}] if message_present else []
        if sql.startswith("SELECT * FROM messages "):
            assert parameters[2] == [message.message_id]
            return [row]
        if sql.startswith("SELECT operation,idempotency_key_ref"):
            return [{
                "operation": "message_send", "idempotency_key_ref": "idem_erasure", "user_message_id": "user_followup",
                "status": "completed", "response_absent": False, "response_valid": True, "prepared_absent": True,
                "response_display": json.dumps(json.loads(ledger["response_json"])["payload"]["display"]),
            }]
        assert sql.startswith("SELECT * FROM message_idempotency_records ")
        assert parameters[2:] == (["message_send"], ["idem_erasure"])
        return [ledger]

    async def write_projection(sql: str, parameters: tuple[object, ...]) -> None:
        if sql.startswith("UPDATE messages"):
            row.update(content_text=parameters[0], content_hash=parameters[1],
                       display_json=parameters[2], task_count=parameters[3],
                       finish_reason="content_filtered", citation_count=0)
        else:
            ledger.update(response_json=parameters[0], status=parameters[1], prepared_finalization_json=None)

    connection.fetch_all.side_effect = read_rows
    connection.execute.side_effect = write_projection
    with pytest.raises(ConversationSchemaError, match="缺少原助手消息"):
        await _redact_message_projections(connection, ["task_erasure_1"])
    connection.execute.assert_not_called()
    message_present = True
    row["role"] = "user"
    with pytest.raises(ConversationSchemaError, match="不属于助手消息"):
        await _redact_message_projections(connection, ["task_erasure_1"])
    connection.execute.assert_not_called()
    row["role"] = "assistant"
    with pytest.raises(ConversationSchemaError, match="消息正文|消息展示"):
        await _verify_message_projections(connection, ["task_erasure_1"])
    await _redact_message_projections(connection, ["task_erasure_1"])
    erased_display = load_message_display(row["display_json"])
    expected = ConversationMessageDisplay(cards=[
        DisplayCard(card_ref=f"card_erasure_{index}", title="任务", text=revoked,
                    task_ref=f"task_erasure_{index}", task_round_number=index)
        for index in (1, 2)
    ])
    expected_message = ConversationMessageDisplay() if empty_cards else expected
    assert erased_display == expected_message
    assert load_message_response(ledger["response_json"]).display == expected
    row.update(content_text="重新出现的原回答", content_hash=content_hash("重新出现的原回答"))
    with pytest.raises(ConversationSchemaError, match="消息正文"):
        await _verify_message_projections(connection, ["task_erasure_1"])
    row.update(content_text=revoked, content_hash=content_hash(revoked))
    erased_response = ledger["response_json"]
    ledger["response_json"] = original_response
    with pytest.raises(ConversationSchemaError, match="回执展示"):
        await _verify_message_projections(connection, ["task_erasure_1"])
    ledger["response_json"] = erased_response
    connection.reset_mock()
    await _redact_message_projections(connection, ["task_erasure_1", "task_erasure_2"])
    assert connection.fetch_all.await_count == 5
    assert connection.execute.await_count == 2
    await _verify_message_projections(connection, ["task_erasure_1", "task_erasure_2"])
    assert row["display_json"] == dump_versioned_json(
        JSON_KIND_MESSAGE_DISPLAY, expected_message.model_dump(mode="json"))
    assert ledger["response_json"] == erased_response


@pytest.mark.integration
async def test_schema_ddl_obeys_caller_owned_transaction(
    factory: PostgresDatabase, postgres_admin_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DDL 失败整体回滚；并发提交的结构变化自下一个只读核验事务起可见。"""
    await postgres_admin_database.astart()
    try:
        async with postgres_admin_database.transaction(read_only=True) as connection:
            before = await catalog_fingerprint(connection, "app_core")
        with pytest.raises(RuntimeError, match="rollback"):
            async with postgres_admin_database.transaction() as connection:
                await connection.execute("CREATE TABLE app_core.transaction_probe(value TEXT)")
                assert await catalog_fingerprint(connection, "app_core") != before
                raise RuntimeError("rollback")
        async with postgres_admin_database.transaction(read_only=True) as connection:
            assert await catalog_fingerprint(connection, "app_core") == before

        async def commit_before_inspection(reader: PostgresTransaction, domain: str) -> str:
            async with postgres_admin_database.transaction() as writer:
                await writer.execute("CREATE TABLE app_core.transaction_probe(value TEXT)")
            return await catalog_fingerprint(reader, domain)

        with monkeypatch.context() as patch:
            patch.setattr(postgres_connection, "catalog_fingerprint", commit_before_inspection)
            await validate_current_schema(factory)
        with pytest.raises(PostgresError, match="postgres_schema_catalog_drift"):
            await validate_current_schema(factory)
    finally:
        await postgres_admin_database.aclose()


@pytest.mark.integration
@pytest.mark.parametrize(
    "statement",
    (
        "CREATE TABLE app_core.extension_notes(note TEXT)",
        'ALTER TABLE app_core.conversations ALTER COLUMN title TYPE TEXT COLLATE "POSIX"',
        "CREATE INDEX extension_conversation_updated ON app_core.conversations(updated_at)",
        "CREATE TRIGGER extension_conversations AFTER INSERT ON app_core.conversations "
        "FOR EACH STATEMENT EXECUTE FUNCTION app_core.reject_knowledge_scope_change()",
        "CREATE VIEW app_core.extension_conversations AS SELECT conversation_id FROM app_core.conversations",
        "ALTER TABLE app_core.request_rate_events ALTER COLUMN event_id SET INCREMENT BY 2",
        "ALTER TABLE app_core.request_concurrency_leases SET UNLOGGED",
        "ALTER TABLE app_core.audit_reference_claims DROP COLUMN owner_kind",
        "DROP TABLE app_core.physical_erasure_obligations",
    ),
)
async def test_current_schema_rejects_catalog_object_drift(
    factory: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
    statement: str,
) -> None:
    """新增、更改或移除目录对象均被实际 catalog 检出；运行身份不得自动修复。"""
    await postgres_admin_database.astart()
    try:
        async with postgres_admin_database.transaction() as connection:
            await connection.execute(statement)
            changed = await catalog_fingerprint(connection, "app_core")
        with pytest.raises(PostgresError):
            await validate_current_schema(factory)
        async with postgres_admin_database.transaction(read_only=True) as connection:
            assert await catalog_fingerprint(connection, "app_core") == changed
    finally:
        await postgres_admin_database.aclose()


@pytest.mark.integration
async def test_catalog_preserves_whitespace_inside_sql_literals(postgres_admin_database: PostgresDatabase) -> None:
    """约束字面值中的空格属于数据语义，不能被结构归一化吞掉。"""
    await postgres_admin_database.astart()
    try:
        async with postgres_admin_database.transaction() as connection:
            await connection.execute("CREATE TABLE app_core.literal_probe(value TEXT CHECK(value = 'a  b'))")
            first = await catalog_fingerprint(connection, "app_core")
            await connection.execute("ALTER TABLE app_core.literal_probe DROP CONSTRAINT literal_probe_value_check")
            await connection.execute("ALTER TABLE app_core.literal_probe ADD CHECK(value = 'a b')")
            assert await catalog_fingerprint(connection, "app_core") != first
    finally:
        await postgres_admin_database.aclose()


@pytest.mark.integration
@pytest.mark.parametrize("key,value", (("isolation_mode", "wrong"), ("tombstone_ledger_initialized", "2")))
async def test_store_rejects_business_metadata_tampering(factory: PostgresDatabase, key: str, value: str) -> None:
    """业务隔离与外部账本状态只接受当前闭合取值，启动失败不重置元数据。"""
    store = _postgres_store(factory)
    async with factory.transaction() as connection:
        await connection.execute("UPDATE storage_metadata SET metadata_value=%s WHERE metadata_key=%s", (value, key))
    with pytest.raises(ConversationSchemaError):
        await store.astart()
    async with factory.transaction(read_only=True) as connection:
        row = await connection.fetch_one("SELECT metadata_value FROM storage_metadata WHERE metadata_key=%s", (key,))
        assert row is not None and row["metadata_value"] == value


@pytest.mark.integration
async def test_schema_rejects_different_generation_without_network_mutation(factory: PostgresDatabase) -> None:
    """仓储显式代次与受管数据库 profile 不同必须失败。"""
    with pytest.raises(ConversationSchemaError, match="代次"):
        await validate_current_schema(factory, expected_storage_generation="generation_other")
    with pytest.raises(ValueError, match="storage_generation"):
        PostgresConversationStore(factory, storage_generation=".invalid")


@pytest.mark.integration
async def test_transactions_close_and_shared_database_remains_owned_by_composition(factory: PostgresDatabase) -> None:
    """仓储关闭不释放外部池；离开事务后旧连接对象也不能继续读写。"""
    store = _postgres_store(factory)
    governance = PostgresRequestGovernanceStore(factory)
    await store.astart()
    await governance.astart()
    async with factory.transaction(read_only=True) as connection:
        assert bool(connection.in_transaction)
        assert await connection.fetch_one("SELECT 1 AS present") == {"present": 1}
    assert not bool(connection.in_transaction)
    with pytest.raises(PostgresError, match="closed"):
        await connection.fetch_one("SELECT 1")
    await store.aclose()
    async with factory.transaction(read_only=True) as other:
        assert await other.fetch_one("SELECT 1 AS present") == {"present": 1}


def test_store_constructor_does_not_open_network_and_database_property_is_read_only() -> None:
    """仅绑定共享数据库对象；构造不得提前开池、验证或执行 SQL。"""
    database = MagicMock(spec=PostgresDatabase)
    store = PostgresConversationStore(database, storage_generation="generation_constructor")
    assert store.database is database
    assert not database.mock_calls
    with pytest.raises(AttributeError):
        object.__setattr__(store, "database", database)


async def test_conversation_snapshot_hash_is_stable_across_traces() -> None:
    """同一授权上下文在不同追踪请求中的摘要一致，其他账号无法读取。"""
    store = InMemoryConversationStore()
    service = await _direct_conversation_service(_CapturingModelGateway(), store=store)
    first = await _create_direct_conversation(
        service,
        ConversationCreateRequest(),
        "trace_first",
    )
    second = await _create_direct_conversation(
        service,
        ConversationCreateRequest(),
        "trace_second",
    )
    assert first.context_snapshot_hash == second.context_snapshot_hash
    assert (
        store.get_conversation(authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id=first.conversation_id)
        is not None
    )
    assert (
        store.get_conversation(
            authorization_space_ref=OTHER_TEST_AUTHORIZATION_SPACE, conversation_id=first.conversation_id
        )
        is None
    )


async def test_conversation_service_hides_cross_owner_operations_as_not_found() -> None:
    """其他可信主体读取、写入、删除或回放会话时必须统一得到 404。"""

    async def scenario() -> list[tuple[int, str]]:
        """创建 A 主体会话并用 B 主体执行全部对象入口。

        返回:
            list[tuple[int, str]]: 每个跨 owner 操作产生的 HTTP 状态码和公开错误码。
        """
        store = InMemoryConversationStore()
        service = await _direct_conversation_service(_CapturingModelGateway(), store=store)
        owner_a_context = _trusted_context(TEST_AUTHORIZATION_SPACE)
        owner_b_context = _trusted_context(OTHER_TEST_AUTHORIZATION_SPACE)
        created = await _create_direct_conversation(
            service, ConversationCreateRequest(), "trc_owner_a", trusted_context=owner_a_context
        )
        operations: tuple[Callable[[], Awaitable[object]], ...] = (
            lambda: _get_direct_conversation(service, created.conversation_id, trusted_context=owner_b_context),
            lambda: _send_direct_message(
                service,
                created.conversation_id,
                ConversationMessageCreate(message_text="跨主体写入"),
                "trc_owner_b_send",
                trusted_context=owner_b_context,
            ),
            lambda: _delete_direct_conversation(
                service, created.conversation_id, "trc_owner_b_delete", trusted_context=owner_b_context
            ),
        )
        errors: list[tuple[int, str]] = []
        for operation in operations:
            with pytest.raises(ConversationServiceError) as exc_info:
                await operation()
            errors.append((exc_info.value.status_code, exc_info.value.code.value))
        return errors

    assert await scenario() == [(404, "CONVERSATION_NOT_FOUND")] * 3


async def test_conversation_service_lists_only_current_trusted_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """目录隔离当前 owner，正式标题与预览核权，导航只展示本人首问。"""
    store = InMemoryConversationStore()
    service = await _direct_conversation_service(_CapturingModelGateway(), store=store)
    owner_a_context = _trusted_context(TEST_AUTHORIZATION_SPACE)
    owner_b_context = _trusted_context(OTHER_TEST_AUTHORIZATION_SPACE)
    owner_a_created = await _create_direct_conversation(
        service, ConversationCreateRequest(), "trc_owner_a", trusted_context=owner_a_context
    )
    owner_b_created = await _create_direct_conversation(
        service, ConversationCreateRequest(), "trc_owner_b", trusted_context=owner_b_context
    )
    stored = store.get_conversation(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id=owner_a_created.conversation_id
    )
    assert stored is not None
    stored.title = "已保存的业务标题"
    stored.title_seed_message_id = "message_first_owner"
    stored.messages.extend((
        _stored_user_message("message_first_owner", "用户的首个问题"),
        _stored_assistant_message("message_answer_owner", "已授权的业务摘要。"),
    ))
    context = store.get_conversation_context(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE,
        conversation_id=owner_a_created.conversation_id, history_limit=1,
    )
    assert context is not None
    assert context.conversation.title == stored.title
    assert context.conversation.title_seed_message_id == stored.title_seed_message_id
    assert context.conversation.messages == stored.messages[-1:]
    assert context.conversation.session_facts is not stored.session_facts
    context.conversation.messages.clear()
    assert len(stored.messages) == 2

    owner_a_history = await _list_direct_conversations(service, trusted_context=owner_a_context)
    owner_b_history = await _list_direct_conversations(service, trusted_context=owner_b_context)
    assert [item.conversation_id for item in owner_a_history.conversations] == [owner_a_created.conversation_id]
    assert [item.conversation_id for item in owner_b_history.conversations] == [owner_b_created.conversation_id]
    summary = owner_a_history.conversations[0]
    assert summary.title == stored.title and summary.last_message_preview == "已授权的业务摘要。"
    assert summary.message_count == 2 and not owner_a_history.has_more
    assert owner_a_history.next_before_conversation_id is None
    navigation = await service.list_conversations(trusted_context=owner_a_context, include_preview=False)
    assert navigation.conversations[0].title == "用户的首个问题"
    assert navigation.conversations[0].last_message_preview == ""
    assert navigation.conversations[0].message_count == 2

    denied = AsyncMock(side_effect=ConversationServiceError(ErrorCode.PERMISSION_DENIED))
    monkeypatch.setattr(service._projection_access, "read_message", denied)
    unavailable = await service.list_conversations(trusted_context=owner_a_context)
    assert unavailable.conversations[0].title == "资料不可访问"
    assert unavailable.conversations[0].last_message_preview == ""
    assert unavailable.conversations[0].message_count == 2
    assert await service.list_conversations(trusted_context=owner_a_context, include_preview=False) == navigation
    denied.assert_awaited_once_with(task_owner(owner_a_context), owner_a_created.conversation_id, stored.messages[-1])


def test_conversation_history_preview_uses_recent_readable_text() -> None:
    """历史会话摘要应跳过纯分隔符并选择最近可读文本。"""
    long_preview_source = "摘要" * 50
    examples = (
        (["请求 240205.IB", "----------------"], "请求 240205.IB"),
        (["第一条摘要", "较新摘要", "----------------"], "较新摘要"),
        (["２４０２０５．ＩＢ"], "２４０２０５．ＩＢ"),
        (["| --- | --- |", "\x00\t", "English summary"], "English summary"),
        (["第一行\n---\n第二行"], "第一行 第二行"),
        (["-----", "| :--- | ---: |", "   "], ""),
        ([long_preview_source], long_preview_source[:80]),
    )
    for texts, expected in examples:
        messages = [
            StoredMessage(
                message_id=f"msg_{index}", role=MessageRole.USER,
                created_at=datetime(2026, 6, 24, tzinfo=UTC),
                finish_reason=MessageFinishReason.COMPLETED, content_text=text,
            )
            for index, text in enumerate(texts)
        ]
        assert last_message_preview(messages) == expected


@pytest.mark.parametrize(("role", "text", "expected"), (
    pytest.param(MessageRole.ASSISTANT, "----------------", "查询 240205.IB", id="unreadable-recent"),
    pytest.param(MessageRole.ASSISTANT, "api_key=\0synthetic-test-12345678901234567890",
                 PUBLIC_ANSWER_BLOCKED_TEXT, id="assistant-transformed-credential"),
    pytest.param(MessageRole.ASSISTANT, "X" * 31 + " " + "aiat_" + "a" * 44,
                 PUBLIC_ANSWER_BLOCKED_TEXT, id="assistant-truncated-token"),
    pytest.param(MessageRole.ASSISTANT, "api_key=\ufffdsynthetic-test-12345678901234567890",
                 "api_key=\ufffdsynthetic-test-12345678901234567890", id="literal-replacement"),
    pytest.param(MessageRole.USER, "api_key=\0synthetic-test-12345678901234567890",
                 "api_key= synthetic-test-12345678901234567890", id="user-owned-input"),
))
def test_in_memory_conversation_store_history_preview_projects_by_role(
    role: MessageRole, text: str, expected: str,
) -> None:
    """存储摘要跳过不可读文本，助手变换后仍安全，用户摘要保持自身语义。"""
    created_at = datetime(2026, 6, 24, tzinfo=UTC)
    store = InMemoryConversationStore()
    add_test_conversation(
        store,
        StoredConversation(
            conversation_id="conv_unit",
            authorization_space_ref=TEST_AUTHORIZATION_SPACE,
            context_snapshot_ref="ctx_unit",
            context_snapshot_hash="ctxh_unit",
            audit_ref="audit_unit",
            created_at=created_at,
            updated_at=created_at,
            messages=[
                StoredMessage(
                    message_id="msg_first_user",
                    role=MessageRole.USER,
                    created_at=created_at,
                    finish_reason=MessageFinishReason.COMPLETED,
                    content_text="第一条摘要",
                ),
                StoredMessage(
                    message_id="msg_user",
                    role=MessageRole.USER,
                    created_at=created_at,
                    finish_reason=MessageFinishReason.COMPLETED,
                    content_text="查询 240205.IB",
                ),
                StoredMessage(
                    message_id="msg_recent",
                    role=role,
                    created_at=created_at,
                    finish_reason=MessageFinishReason.COMPLETED,
                    content_text=text,
                ),
            ],
        ),
    )
    summaries = store.list_conversations_page(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE, limit=1, before_conversation_id=None,
    )
    assert summaries.items[0].message_count == 3
    assert summaries.items[0].last_message_preview == expected


def test_in_memory_message_idempotency_isolated_by_owner() -> None:
    """相同会话引用和幂等键在不同 owner 空间内不得互相冲突或复用。"""
    store = InMemoryConversationStore()
    add_test_conversation(store, _stored_conversation("conv_shared", authorization_space_ref=TEST_AUTHORIZATION_SPACE))
    add_test_conversation(
        store, _stored_conversation("conv_shared", authorization_space_ref=OTHER_TEST_AUTHORIZATION_SPACE)
    )
    owner_a_first = store.reserve_message_idempotency(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE,
        conversation_id="conv_shared",
        operation="message_send",
        idempotency_key_ref="idem_shared",
        request_hash="hash_owner_a",
        retention_seconds=604800,
        execution_ref="execution_owner_a_initial",
    )
    owner_b_first = store.reserve_message_idempotency(
        authorization_space_ref=OTHER_TEST_AUTHORIZATION_SPACE,
        conversation_id="conv_shared",
        operation="message_send",
        idempotency_key_ref="idem_shared",
        request_hash="hash_owner_b",
        retention_seconds=604800,
        execution_ref="execution_owner_b_initial",
    )
    owner_a_conflict = store.reserve_message_idempotency(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE,
        conversation_id="conv_shared",
        operation="message_send",
        idempotency_key_ref="idem_shared",
        request_hash="hash_owner_a_changed",
        retention_seconds=604800,
        execution_ref="execution_owner_a_conflict",
    )
    owner_b_in_progress = store.reserve_message_idempotency(
        authorization_space_ref=OTHER_TEST_AUTHORIZATION_SPACE,
        conversation_id="conv_shared",
        operation="message_send",
        idempotency_key_ref="idem_shared",
        request_hash="hash_owner_b",
        retention_seconds=604800,
        execution_ref="execution_owner_b_in_progress",
    )
    assert owner_a_first.status == "reserved"
    assert owner_b_first.status == "reserved"
    assert owner_a_conflict.status == "conflict"
    assert owner_b_in_progress.status == "in_progress"


def test_in_memory_message_idempotency_requires_complete_bind_arguments() -> None:
    """内存存储收到部分幂等绑定参数时不得追加用户消息。"""
    store = InMemoryConversationStore()
    add_test_conversation(store, _stored_conversation("conv_partial_bind"))
    with pytest.raises(ConversationServiceError) as exc_info:
        store.append_user_message_and_bind_idempotency(
            authorization_space_ref=TEST_AUTHORIZATION_SPACE,
            conversation_id="conv_partial_bind",
            message=_stored_user_message("msg_partial_bind", "部分幂等参数"),
            operation="message_send",
            idempotency_key_ref="idem_partial_bind",
            request_hash=None,
            execution_ref="execution_partial_binding",
        )
    assert exc_info.value.code is ErrorCode.INTERNAL_ERROR
    assert exc_info.value.status_code == 500
    conversation = store.get_conversation(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id="conv_partial_bind"
    )
    assert conversation is not None
    assert conversation.messages == []


def test_conversation_api_limits_reject_invalid_window_pairs() -> None:
    """会话 HTTP 窗口配置必须拒绝非正窗口和默认值超过最大值。"""
    with pytest.raises(ValueError, match="conversation_list_default_limit"):
        build_test_settings(
            conversation_list_default_limit=0,
            conversation_list_max_limit=100,
            conversation_detail_default_message_limit=100,
            conversation_detail_max_message_limit=200,
        )
    with pytest.raises(ValueError, match="conversation_list_max_limit"):
        build_test_settings(
            conversation_list_default_limit=50,
            conversation_list_max_limit=101,
            conversation_detail_default_message_limit=100,
            conversation_detail_max_message_limit=200,
        )
    with pytest.raises(ValueError, match="conversation_detail_default_message_limit"):
        build_test_settings(
            conversation_list_default_limit=50,
            conversation_list_max_limit=100,
            conversation_detail_default_message_limit=201,
            conversation_detail_max_message_limit=200,
        )


async def test_in_memory_delete_matches_monotonic_postgres_semantics(monkeypatch: pytest.MonkeyPatch) -> None:
    """内存后端在时钟回拨时须保存并返回同一个有效单调删除时间。"""
    created_at = datetime(2026, 8, 10, 9, 0, tzinfo=UTC)
    durable_updated_at = datetime(2026, 8, 10, 10, 0, tzinfo=UTC)
    rolled_back_at = datetime(2026, 8, 9, 9, 0, tzinfo=UTC)
    conversation = _stored_conversation("conv_memory_delete_clock_rollback")
    conversation.created_at = created_at
    conversation.updated_at = durable_updated_at
    store = InMemoryConversationStore()
    add_test_conversation(store, conversation)
    monkeypatch.setattr(conversation_commands_module, "now_utc", lambda: rolled_back_at)

    async def scenario() -> tuple[datetime, datetime]:
        """通过与 PostgreSQL 相同的应用命令连续删除两次。"""
        service = await _direct_conversation_service(_CapturingModelGateway(), store=store)
        first = await _delete_direct_conversation(
            service, conversation.conversation_id, "trc_memory_delete_clock_rollback"
        )
        repeated = await _delete_direct_conversation(
            service, conversation.conversation_id, "trc_memory_delete_clock_rollback_retry"
        )
        return (first.deleted_at, repeated.deleted_at)

    first_deleted_at, repeated_deleted_at = await scenario()
    assert first_deleted_at == durable_updated_at
    assert repeated_deleted_at == durable_updated_at
    assert conversation.deleted_at == durable_updated_at
    assert conversation.updated_at == durable_updated_at
