"""会话回收事务依赖的外部删除记录端口；具体账本与密钥由组合根注入。"""

from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Protocol


class ConversationDeletionCheckpoint(Protocol):
    """在同一外部锁内记录永久删除，或撤销已提交恢复对应的删除记录。"""

    async def record_delete(self, owner: str, conversation_id: str, deleted_at: datetime) -> None:
        """软删除提交前保存原删除事实，较早备份不能越过周期同步窗口复活会话。"""
        ...

    async def record_purge(self, owner: str, conversation_id: str, deleted_at: datetime) -> None:
        """数据库物理删除前持久记录永久删除；失败时调用方回滚事务。"""
        ...

    async def record_restore(self, owner: str, conversation_id: str) -> None:
        """数据库恢复提交后撤销墓碑；失败可通过重复恢复完成，不重复业务审计。"""
        ...


class ConversationDeletionJournal(Protocol):
    """只在回收写操作期间打开账本，并与维护同步共享跨进程锁。"""

    def checkpoint(self, now: datetime) -> AbstractAsyncContextManager[ConversationDeletionCheckpoint]:
        """以 now 记录账本更新时间；调用方在持锁期间完成数据库事务及恢复墓碑撤销。"""
        ...
