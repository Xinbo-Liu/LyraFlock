"""真实 PostgreSQL 的会话首次建索引、逻辑顺序、重放及会话删除边界。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta

import pytest

from app.application.conversation.agreements import AGREEMENT_INDEX_KIND, INDEX_BATCH, term_prefixes
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.finalization import content_hash
from app.application.conversation.session_facts import ConversationSessionFact
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresTransaction
from app.schemas.common import now_utc
from tests.business_audit_test_support import build_test_creation_audit, build_test_deletion_audit
from tests.unit.conversation.conversation_api_test_support import _stored_conversation, _stored_user_message


@pytest.mark.anyio
async def test_concurrent_agreement_index_rebuild_without_cursor_crosses_pages(
    conversation_database: PostgresConversationStore,
) -> None:
    """进度缺失时从本会话重建索引。更正和撤销按提交序生效，即使其消息时间戳更早。"""
    original = _stored_conversation("conversation_missing_cursor")
    mixed_text = "记住，Ａlpha设备巡检规范用于本次维护。记住了吗？"
    mixed = _stored_user_message("mixed", mixed_text)
    original.messages.append(mixed)
    orphan = term_prefixes(mixed_text, set())[0] + f"{0:016x}"
    original.session_facts[orphan] = ConversationSessionFact(
        orphan, AGREEMENT_INDEX_KIND, {"message_id": mixed.message_id},
        content_hash(mixed_text), mixed.created_at,
    )
    first = _stored_user_message("first", "本次测算的观测期间定为三个季度。")
    correction = replace(_stored_user_message("second", "更正，本次测算的观测期间改为十二个月。"),
                         created_at=first.created_at - timedelta(minutes=1))
    cancel = replace(_stored_user_message("third", "撤销本次测算的观测期间约定，待重新确认。"),
                     created_at=first.created_at - timedelta(minutes=2))
    original.messages.append(first)
    original.messages.append(_stored_user_message("id", "本次演练的项目核对码 LM-57329，收到吗？"))
    original.messages.append(_stored_user_message("question", "本次演练的项目核对码是 LM-12345 吗？"))
    original.messages.append(_stored_user_message("ask", "还记得设备巡检规范的约定吗？"))
    original.messages.append(_stored_user_message("quote", "“请记住设备巡检规范。”这是什么意思？"))
    # 游标版本失效时，首条消息也须从原文重建索引。
    old = "agreement.v4.cursor"
    original.session_facts[old] = ConversationSessionFact(
        old, AGREEMENT_INDEX_KIND, {"message_id": mixed.message_id, "sequence": "1"},
        content_hash(mixed_text), mixed.created_at,
    )
    original.messages.extend(_stored_user_message(f"neutral_{i}", "会议纪要待归档。") for i in range(INDEX_BATCH))
    original.messages.extend((correction, cancel))
    await conversation_database.add_conversation(original, build_test_creation_audit(original))
    scope = dict(authorization_space_ref=original.authorization_space_ref, conversation_id=original.conversation_id)
    query = "本次测算的观测期间有什么变化？"
    one, two = await asyncio.gather(*(conversation_database.recall_user_agreements(**scope, query=query)
                                      for _ in range(2)))
    assert [source.message_id for source in one] == ["first", "second", "third"]
    assert [source.text for source in one] == [first.content_text, correction.content_text, cancel.content_text]
    assert two == one
    recalled = await conversation_database.recall_user_agreements(**scope, query="请回顾设备巡检规范。")
    assert [(source.message_id, source.text) for source in recalled] == [(mixed.message_id, mixed_text)]
    codes = await conversation_database.recall_user_agreements(**scope, query="本次演练的项目核对码是什么？")
    assert [(source.message_id, source.text) for source in codes] == [("id", "本次演练的项目核对码 LM-57329，收到吗？")]
    reopened = PostgresConversationStore(conversation_database.database,
                                         storage_generation=conversation_database.database.profile.storage_generation)
    assert await reopened.recall_user_agreements(**scope, query=query) == one
    snapshot = await reopened.get_conversation_context(
        authorization_space_ref=scope["authorization_space_ref"], conversation_id=original.conversation_id,
        history_limit=0,
    )
    assert snapshot is not None and snapshot.conversation.session_facts == {}
    with pytest.raises(ConversationServiceError):
        await reopened.recall_user_agreements(authorization_space_ref="different_owner",
                                              conversation_id=original.conversation_id, query=query)
    await reopened.mark_conversation_deleted(**scope, deleted_at=now_utc(),
        deletion_audit=build_test_deletion_audit(**scope, trace_id="trace_delete_agreement"))
    with pytest.raises(ConversationServiceError):
        await reopened.recall_user_agreements(**scope, query=query)


@pytest.mark.anyio
async def test_later_index_updates_do_not_displace_earlier_read(
    conversation_database: PostgresConversationStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧读固定上界后暂停，另一仓储把同词后续更正填满每词候选，再恢复旧读。"""
    original = _stored_conversation("conversation_as_of_agreements")
    original.messages.append(_stored_user_message("first", "观测期间定为三个月。"))
    await conversation_database.add_conversation(original, build_test_creation_audit(original))
    scope = dict(authorization_space_ref=original.authorization_space_ref, conversation_id=original.conversation_id)
    query = "观测期间是多少？"
    earlier = PostgresConversationStore(conversation_database.database,
                                        storage_generation=conversation_database.database.profile.storage_generation)
    fixed, resume = asyncio.Event(), asyncio.Event()
    connect = earlier._connect

    @asynccontextmanager
    async def pause_at_snapshot(*, read_only: bool = False) -> AsyncIterator[PostgresTransaction]:
        async with connect(read_only=read_only) as connection:
            yield connection
        if read_only and not fixed.is_set():
            fixed.set()
            await resume.wait()

    monkeypatch.setattr(earlier, "_connect", pause_at_snapshot)
    async with asyncio.TaskGroup() as pending:
        old = pending.create_task(earlier.recall_user_agreements(**scope, query=query))
        await fixed.wait()
        for i in range(9):
            await conversation_database.append_user_message_and_bind_idempotency(**scope,
                message=_stored_user_message(f"later_{i}", f"观测期间改为{i + 4}个月。"), operation=None,
                idempotency_key_ref=None, request_hash=None, execution_ref=f"execution_{i}")
        latest = await conversation_database.recall_user_agreements(**scope, query=query)
        resume.set()
    assert latest[-1].message_id == "later_8"
    assert [item.message_id for item in old.result()] == ["first"]
