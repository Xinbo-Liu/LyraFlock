"""应用持久层的唯一 PostgreSQL 连接入口，禁止消费者直接访问驱动连接。"""

from app.infrastructure.postgres.connection import (
    PostgresDatabase,
    PostgresRow,
    PostgresTransaction,
    open_maintenance_connection,
)
from app.infrastructure.postgres.contracts import (
    PostgresCommitOutcomeUnknown,
    PostgresError,
    PostgresIntegrityError,
    PostgresProfile,
    PostgresUnavailableError,
    datetime_from_microseconds,
    utc_microseconds,
)
from app.infrastructure.postgres.credentials import load_postgres_profile, parse_postgres_profile

__all__ = [
    "PostgresDatabase", "PostgresTransaction", "PostgresProfile", "PostgresError", "PostgresIntegrityError",
    "PostgresUnavailableError", "PostgresCommitOutcomeUnknown", "load_postgres_profile",
    "utc_microseconds", "datetime_from_microseconds", "PostgresRow", "open_maintenance_connection",
    "parse_postgres_profile",
]
