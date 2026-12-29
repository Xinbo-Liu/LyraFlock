"""工作台聊天回收用例：绑定当前身份、单次时钟及审计，存储负责事务内复核。"""

from collections.abc import Callable

from app.application.business_audit import (
    BusinessAuditEventType,
    BusinessAuditRecord,
    BusinessAuditResult,
    build_business_audit_record,
    conversation_audit_operation_id,
)
from app.application.conversation.recycle_contracts import AsyncConversationRecyclePort
from app.schemas.common import now_utc
from app.schemas.context import TrustedContext
from app.schemas.conversation_recycle import ConversationRecycleResult, ConversationTrashPage


class ConversationRecycleService:
    """回收记录的独立生命周期；恢复后的正文仍走原会话读取和当前资料核权。"""

    def __init__(self, store: AsyncConversationRecyclePort, new_ref: Callable[[str], str],
                 audit_retention_seconds: int) -> None:
        self._store, self._new_ref, self._retention = store, new_ref, audit_retention_seconds

    async def list(self, context: TrustedContext, limit: int = 30,
                   before_conversation_id: str | None = None) -> ConversationTrashPage:
        """只读取当前账户标题和回收时间，避免读取不再获准的历史答案。"""
        if not 1 <= limit <= 100:
            raise ValueError("回收目录窗口必须介于 1 和 100")
        return await self._store.list_conversation_trash(authorization_space_ref=context.authorization_space_ref,
            now=now_utc(), limit=limit, before_conversation_id=before_conversation_id)

    def _audit(self, context: TrustedContext, conversation_id: str,
               event: BusinessAuditEventType) -> BusinessAuditRecord:
        return build_business_audit_record(
            audit_ref=self._new_ref("aud"),
            event_type=event,
            result=BusinessAuditResult.SUCCEEDED,
            operation_id=conversation_audit_operation_id(context.identity_source, event),
            object_ref=conversation_id,
            context=context,
            retention_seconds=self._retention,
            created_at=now_utc(),
        )

    async def restore(self, context: TrustedContext, conversation_id: str) -> ConversationRecycleResult:
        """幂等恢复会话记录；重复请求不写第二条审计。"""
        audit = self._audit(context, conversation_id, BusinessAuditEventType.CONVERSATION_RESTORED)
        await self._store.restore_conversation(authorization_space_ref=context.authorization_space_ref,
            conversation_id=conversation_id, now=audit.created_at, audit=audit)
        return ConversationRecycleResult(conversation_id=conversation_id, state="restored")

    async def purge(self, context: TrustedContext, conversation_id: str) -> ConversationRecycleResult:
        """永久删除仅针对回收记录，未结算派发由事务拒绝。"""
        audit = self._audit(context, conversation_id, BusinessAuditEventType.CONVERSATION_PURGED)
        await self._store.purge_conversation(authorization_space_ref=context.authorization_space_ref,
            conversation_id=conversation_id, audit=audit)
        return ConversationRecycleResult(conversation_id=conversation_id, state="purged")
