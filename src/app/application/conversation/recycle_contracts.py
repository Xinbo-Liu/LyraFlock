"""聊天回收的当前时间裁决及完整事务端口。"""

from datetime import datetime, timedelta
from typing import Literal, Protocol

from app.application.business_audit import BusinessAuditRecord
from app.application.conversation.errors import conversation_not_found_error
from app.schemas.conversation_recycle import ConversationTrashPage

CONVERSATION_RECYCLE_RETENTION = timedelta(days=7)


class ConversationRecycleConflict(Exception):
    """正常聊天或尚未结算的派发不能永久删除；公开原因不含存储详情。"""

    def __init__(self, reason: Literal["conversation_not_recycled", "conversation_settlement_pending"]) -> None:
        self.reason = reason
        super().__init__(reason)


def require_recoverable(deleted_at: datetime | None, now: datetime) -> None:
    """恢复以服务端绝对时刻裁决；刚好满七天即不可恢复，正常记录允许幂等恢复。"""
    if deleted_at is not None and deleted_at + CONVERSATION_RECYCLE_RETENTION <= now:
        raise conversation_not_found_error()


class ConversationRecycleBackend(Protocol):
    """同步实现必须在同一事务重新核对 owner、删除状态和期限。"""

    def list_conversation_trash(self, *, authorization_space_ref: str, now: datetime,
                                limit: int, before_conversation_id: str | None) -> ConversationTrashPage:
        """只返回当前账户尚未到期的元数据，不读取答案。"""

    def restore_conversation(self, *, authorization_space_ref: str, conversation_id: str,
                             now: datetime, audit: BusinessAuditRecord) -> None:
        """原子恢复记录及审计；不改变任何任务终态。"""

    def purge_conversation(self, *, authorization_space_ref: str, conversation_id: str,
                           audit: BusinessAuditRecord) -> None:
        """原子检查派发结算、清除回收记录及关联状态、保存永久删除审计。"""


class AsyncConversationRecyclePort(Protocol):
    """应用只调用完整异步事务，不拆分状态检查与实际变更。"""

    async def list_conversation_trash(self, *, authorization_space_ref: str, now: datetime,
                                      limit: int, before_conversation_id: str | None) -> ConversationTrashPage:
        """读取有界回收目录。"""

    async def restore_conversation(self, *, authorization_space_ref: str, conversation_id: str,
                                   now: datetime, audit: BusinessAuditRecord) -> None:
        """恢复仍在保留期内的记录。"""

    async def purge_conversation(self, *, authorization_space_ref: str, conversation_id: str,
                                 audit: BusinessAuditRecord) -> None:
        """永久删除一条已回收记录。"""
