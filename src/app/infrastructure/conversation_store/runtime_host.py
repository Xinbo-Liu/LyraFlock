"""会话各职责模块共享的 PostgreSQL 数据库、治理策略与删除账本。"""

from contextlib import AbstractAsyncContextManager

from app.infrastructure.conversation_store.deletion_journal import ConversationDeletionJournal
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction
from app.infrastructure.postgres.capacity import PostgresCapacityMonitor
from app.infrastructure.storage.governance import StorageGovernancePolicy


class ConversationStoreRuntimeHost:
    """声明资源与完整事务工作单元；数据库生命周期由组合根拥有。"""

    _capacity_monitor: PostgresCapacityMonitor
    _database: PostgresDatabase
    _storage_generation: str
    _governance_policy: StorageGovernancePolicy
    _deletion_journal: ConversationDeletionJournal | None

    def _connect(self, *, read_only: bool = False) -> AbstractAsyncContextManager[PostgresTransaction]:
        """创建受管异步事务，不缓存连接或进程内数据库锁。"""
        return self._database.transaction(read_only=read_only)
