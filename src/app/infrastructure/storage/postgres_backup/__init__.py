"""PostgreSQL全量备份、物理验证与独立候选恢复的唯一公共入口。"""

from app.infrastructure.storage.postgres_backup.contracts import (
    BackupDestination,
    BackupFreezeReceipt,
    BoundBackupPath,
    PostgresBackupArtifact,
    PostgresBackupError,
    PostgresBackupSpec,
    PostgresRestoreReceipt,
    PostgresRestoreSpec,
)
from app.infrastructure.storage.postgres_backup.governance import backup_governance_checkpoint
from app.infrastructure.storage.postgres_backup.service import (
    bind_restored_database,
    create_postgres_full_backup,
    inspect_postgres_full_backup,
    publish_restored_postgres_candidate,
    restore_postgres_full_backup,
    verify_postgres_full_backup,
)
from app.infrastructure.storage.postgres_backup.tools import ContainerPostgresBackupTools

__all__ = [
    "BackupDestination",
    "BackupFreezeReceipt",
    "BoundBackupPath",
    "PostgresBackupArtifact",
    "PostgresBackupError",
    "PostgresBackupSpec",
    "PostgresRestoreReceipt",
    "PostgresRestoreSpec",
    "ContainerPostgresBackupTools",
    "create_postgres_full_backup",
    "inspect_postgres_full_backup",
    "verify_postgres_full_backup",
    "restore_postgres_full_backup",
    "publish_restored_postgres_candidate",
    "bind_restored_database",
    "backup_governance_checkpoint",
]
