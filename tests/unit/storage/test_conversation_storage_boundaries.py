"""在进程内核对会话行、历史预览和附件分块的恢复校验。"""

import hashlib
from dataclasses import asdict
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest

from app.application.conversation.contracts import StoredConversation
from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.conversation_store.attachments import validate_attachment_records
from app.infrastructure.conversation_store.row_mapping import _row_to_conversation, history_preview_text
from app.infrastructure.postgres import PostgresTransaction, utc_microseconds
from app.schemas.conversation import MessageFinishReason, MessageRole

_NOW = datetime(2026, 7, 2, 12, 0, tzinfo=UTC)


@pytest.mark.anyio
@pytest.mark.parametrize("case", [
    "pending", "pending_declared", "ready", "attached", "missing_part", "extra_tail", "wrong_digest", "pending_bytes",
])
async def test_attachment_restore_checks_current_state_and_complete_bytes(case: str) -> None:
    """待传输摘要只是声明；已交付附件须逐块读到结尾，缺块、尾块及等长错内容均拒绝。"""
    content = (b"%PDF-", b"attachment", b"\n%%EOF\n")
    checksum = hashlib.sha256(b"".join(content)).hexdigest()
    pending = case.startswith("pending")
    row = {
        "attachment_ref": "attachment", "authorization_space_ref": "space", "conversation_id": "conversation",
        "owner_source": "workbench", "principal_id": "principal", "request_key": "request",
        "filename": "report.pdf", "media_type": "application/pdf", "size_bytes": sum(map(len, content)),
        "expected_sha256": None if case == "pending" else checksum,
        "sha256": None if case == "pending" else checksum,
        "state": "pending" if pending else "attached" if case == "attached" else "ready",
        "expires_at": None if case == "attached" else _NOW,
    }
    chunks = [{"part": part, "content": block} for part, block in enumerate(content)]
    if pending:
        chunks = chunks[:1] if case == "pending_bytes" else []
    elif case == "missing_part":
        del chunks[1]
    elif case == "extra_tail":
        chunks.append({"part": len(chunks), "content": b"extra"})
    elif case == "wrong_digest":
        chunks[1]["content"] = b"x" * len(content[1])
    connection = Mock(spec=PostgresTransaction)
    connection.fetch_all = AsyncMock(return_value=[row])
    connection.fetch_one = AsyncMock(side_effect=[None, *chunks, None])
    if case in {"pending", "pending_declared", "ready", "attached"}:
        await validate_attachment_records(connection)
        assert connection.fetch_one.await_count == len(chunks) + 2
    else:
        with pytest.raises(ValueError, match="attachment_"):
            await validate_attachment_records(connection)
    connection.execute.assert_not_called()


def test_history_preview_rejects_missing_required_message_metadata() -> None:
    """PostgreSQL 摘要投影必须拒绝缺失角色或结束原因的损坏消息行。"""

    with pytest.raises(ValueError, match="messages.role"):
        history_preview_text(None, MessageFinishReason.COMPLETED.value, "preview")
    with pytest.raises(ValueError, match="messages.finish_reason"):
        history_preview_text(MessageRole.USER.value, None, "preview")


def test_conversation_row_rejects_invalid_fields_and_knowledge_scope() -> None:
    """完整合法行可映射，错误字段类型与非空损坏的知识范围均带字段名报告。"""
    conversation = StoredConversation(
        conversation_id="conversation_row", authorization_space_ref="space", context_snapshot_ref="context",
        context_snapshot_hash="hash", audit_ref="audit", created_at=_NOW, updated_at=_NOW,
    )
    row = asdict(conversation)
    row["knowledge_scope_json"] = row.pop("knowledge_scope")
    row["scope_ceiling_json"] = row.pop("scope_ceiling_refs")
    row["created_at"] = utc_microseconds(conversation.created_at)
    row["updated_at"] = utc_microseconds(conversation.updated_at)
    assert _row_to_conversation(row) == conversation
    for column, invalid in (
        ("context_snapshot_ref", b"private-blob"), ("next_sequence", "invalid-int"),
        ("knowledge_scope_json", "{}"), ("knowledge_scope_json", 1),
        ("knowledge_scope_json", b"null"), ("knowledge_scope_json", "null"),
    ):
        with pytest.raises(ConversationSchemaError, match=rf"conversations\.{column}"):
            _row_to_conversation({**row, column: invalid})
