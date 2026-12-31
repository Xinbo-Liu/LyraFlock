"""会话与任务共同使用的 PostgreSQL 版本合同；运行时只核验，不创建或迁移结构。"""

from agent_contracts.release_identity import CONVERSATION_SCHEMA_VERSION
from app.infrastructure.agent_directory_ddl import AGENT_DDL
from app.infrastructure.app_core_ddl import ATTACHMENT_DDL
from app.infrastructure.app_core_ddl import POSTGRES_DDL as BASE_DDL
from app.infrastructure.collaboration_ddl import COLLABORATION_DDL
from app.infrastructure.domain_definitions import DEFINITION_DDL
from app.infrastructure.erasure_obligations import POSTGRES_ERASURE_DDL
from app.infrastructure.model_configuration import MODEL_CONFIGURATION_DDL
from app.infrastructure.planning_ddl import PLANNING_DDL
from app.infrastructure.plugins.policies import PLUGIN_CONFIGURATION_DDL
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.postgres.schema import ddl_fingerprint
from app.infrastructure.task_store.query_indexes import POSTGRES_QUERY_DDL

POSTGRES_DDL = (
    BASE_DDL
    + ATTACHMENT_DDL
    + POSTGRES_QUERY_DDL
    + POSTGRES_ERASURE_DDL
    + MODEL_CONFIGURATION_DDL
    + PLUGIN_CONFIGURATION_DDL
    + AGENT_DDL
    + COLLABORATION_DDL
    + PLANNING_DDL
    + DEFINITION_DDL
    + (
        (
            "INSERT INTO app_core.storage_metadata(metadata_key,metadata_value) VALUES "
            "('isolation_mode','authorization_space'),('tombstone_ledger_initialized','0'"
            ")"
        ),
    )
)
POSTGRES_SCHEMA_VERSION = CONVERSATION_SCHEMA_VERSION
POSTGRES_SCHEMA_FINGERPRINT = ddl_fingerprint(POSTGRES_DDL)


class ConversationSchemaError(RuntimeError):
    """数据库身份、持久记录或会话隔离不满足当前运行合同。"""


async def validate_current_schema(
    database: PostgresDatabase, *, expected_storage_generation: str | None = None
) -> None:
    """核对统一安装身份与显式存储代次，拒绝运行时自动修补。"""
    await database.validate_schema(
        domain="app_core", version=POSTGRES_SCHEMA_VERSION, fingerprint=POSTGRES_SCHEMA_FINGERPRINT
    )
    if expected_storage_generation is not None and database.profile.storage_generation != expected_storage_generation:
        raise ConversationSchemaError("会话 PostgreSQL 存储代次不匹配")
