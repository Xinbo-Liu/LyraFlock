"""会话、消息、幂等、审计与任务共享的原生异步 PostgreSQL 仓储。"""

from pathlib import Path

from agent_contracts.foundation.references import is_managed_storage_reference
from app.infrastructure.app_schema import ConversationSchemaError, validate_current_schema
from app.infrastructure.conversation_store.agreement_index import ConversationAgreementIndexMixin
from app.infrastructure.conversation_store.business_audit import ConversationBusinessAuditMixin
from app.infrastructure.conversation_store.conversation_facts import ConversationFactsMixin
from app.infrastructure.conversation_store.deletion_journal import ConversationDeletionJournal
from app.infrastructure.conversation_store.idempotency import ConversationIdempotencyMixin
from app.infrastructure.conversation_store.maintenance import ConversationMaintenanceMixin
from app.infrastructure.conversation_store.readers import ConversationReaderMixin
from app.infrastructure.conversation_store.recycle import ConversationRecycleMixin
from app.infrastructure.conversation_store.unit_of_work import ConversationUnitOfWorkMixin
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.postgres.capacity import PostgresCapacityMonitor
from app.infrastructure.storage.governance import StorageGovernancePolicy


class PostgresConversationStore(
    ConversationAgreementIndexMixin,
    ConversationReaderMixin,
    ConversationRecycleMixin,
    ConversationUnitOfWorkMixin,
    ConversationBusinessAuditMixin,
    ConversationIdempotencyMixin,
    ConversationFactsMixin,
    ConversationMaintenanceMixin,
):
    """绑定数据库与领域策略；构造无 I/O，启动核验结构、代次和业务元数据。"""

    def __init__(
        self,
        database: PostgresDatabase,
        *,
        storage_generation: str,
        governance_policy: StorageGovernancePolicy | None = None,
        deletion_journal: ConversationDeletionJournal | None = None,
        local_postgres_volume: Path | None = None,
    ) -> None:
        """接受已装配的数据库和可选的本机受管数据卷，不自行创建连接池。"""
        if not is_managed_storage_reference(storage_generation):
            raise ValueError("会话 PostgreSQL storage_generation 不是安全控制面引用")
        self._database = database
        self._storage_generation = storage_generation
        self._governance_policy = governance_policy or StorageGovernancePolicy()
        self._capacity_monitor = PostgresCapacityMonitor(self._governance_policy, local_volume=local_postgres_volume)
        self._deletion_journal = deletion_journal

    async def astart(self) -> None:
        """验证后端身份和授权空间隔离元数据；不关闭外部共享的连接池。"""
        await validate_current_schema(self._database, expected_storage_generation=self._storage_generation)
        async with self._connect() as connection:
            rows = await connection.fetch_all("SELECT metadata_key,metadata_value FROM storage_metadata")
            metadata = {row["metadata_key"]: row["metadata_value"] for row in rows}
            if metadata.get("isolation_mode") != "authorization_space" or metadata.get(
                "tombstone_ledger_initialized"
            ) not in {"0", "1"}:
                raise ConversationSchemaError("会话 PostgreSQL 业务元数据不完整")

    async def aclose(self) -> None:
        """仓储不拥有共享数据库生命周期，无独立资源需要关闭。"""

    @property
    def database(self) -> PostgresDatabase:
        """只向组合根暴露共享数据库，以装配原子任务工作单元。"""
        return self._database
