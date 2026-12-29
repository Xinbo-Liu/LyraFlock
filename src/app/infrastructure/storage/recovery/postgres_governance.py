"""恢复发布门禁：在最新外部治理账本锁内重放并保持门禁直到调用方完成发布。"""

import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.deployment.postgres_roles import application_role_contracts
from app.infrastructure.async_io import BlockingIoRunnerPort, blocking_io_resource
from app.infrastructure.conversation_store.knowledge_maintenance import apply_application_knowledge_revocation
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction, utc_microseconds
from app.infrastructure.storage.errors import StorageBackupIntegrityError
from app.infrastructure.storage.keys import load_backup_key
from app.infrastructure.storage.recovery.contracts import TombstoneLedgerData
from app.infrastructure.storage.recovery.revocation_ledger import revocation_checkpoint
from app.infrastructure.storage.recovery.tombstone_ledger import (
    deletion_ledger_digest,
    exclusive_tombstone_ledger_update,
    read_tombstone_ledger,
)
from app.infrastructure.storage.recovery.tombstones import replay_deletion_tombstones


@dataclass(frozen=True, slots=True)
class RecoveryGovernanceReceipt:
    """只输出摘要和高水位；不输出正文、账号或治理对象引用。"""

    deletion_digest: str
    deletion_revision: int
    revocation_digest: str
    revocation_revision: int
    replayed_deletions: int
    replayed_revocations: int


@asynccontextmanager
async def recovery_governance_checkpoint(
    database: PostgresDatabase, *, ledger_path: Path, key_file: Path,
    revocation_path: Path, runner: BlockingIoRunnerPort,
    replay_additional_deletions: Callable[[PostgresTransaction, TombstoneLedgerData], Awaitable[int]] | None = None,
    validate_checkpoint: Callable[[Mapping[str, object]], None] | None = None,
) -> AsyncIterator[RecoveryGovernanceReceipt]:
    """恢复数据库沿用database_id与generation，新实例可改变物理位置但不能更换治理谱系。

    可选校验函数在双账本锁内核对当前摘要与水位，通过后才开启重放事务。
    治理校验与重放完成后才进入调用方。调用方在账本锁内撤销恢复凭据、核对恢复文件并发布候选；
    本函数不发布候选，也不回滚调用方已经提交的发布。上下文退出才允许其他进程追加或撤销治理事实。
    """
    profile = database.profile
    roles = application_role_contracts("production")
    if (profile.domain, profile.purpose) not in (roles["migration"], roles["core_maintenance"]):
        raise StorageBackupIntegrityError("恢复重放必须使用迁移或核心维护身份")

    @contextmanager
    def deletion_lock() -> Iterator[TombstoneLedgerData]:
        # 路径来自 root 私密安装绑定；root 与应用使用同一份应用所有的删除账本。
        with exclusive_tombstone_ledger_update(
            ledger_path,
            expected_owner_uid=ledger_path.parent.stat(follow_symlinks=False).st_uid if os.name == "posix" else None,
        ) as actual:
            data = read_tombstone_ledger(actual, load_backup_key(key_file), database_id=profile.database_id,
                                         storage_generation=profile.storage_generation)
            yield data

    async with (
        blocking_io_resource(deletion_lock(), runner) as deletions,
        revocation_checkpoint(
            revocation_path, key_file, database_id=profile.database_id,
            storage_generation=profile.storage_generation, runner=runner,
        ) as revocations,
    ):
        deletion_revision = utc_microseconds(deletions.updated_at)
        deletion_digest = deletion_ledger_digest(deletions)
        revocation_revision, revocation_digest = revocations.facts.revision, revocations.facts.digest
        if deletions.ocr_records and replay_additional_deletions is None:
            raise StorageBackupIntegrityError("恢复目标未装配 OCR 删除重放职责")
        if validate_checkpoint is not None:
            validate_checkpoint({
                "deletion_revision": deletion_revision, "deletion_digest": deletion_digest,
                "revocation_revision": revocation_revision, "revocation_digest": revocation_digest,
            })
        checkpoints = (
            ("conversation_deletion", deletion_revision, deletion_digest),
            ("knowledge_revocation", revocation_revision, revocation_digest),
        )
        now = datetime.now(UTC)
        async with database.transaction() as connection:
            await connection.execute("SET LOCAL search_path=app_core,app_ops,pg_catalog")
            for kind, revision, digest in checkpoints:
                previous = await connection.fetch_one(
                    "SELECT revision,record_digest FROM app_ops.governance_receipts "
                    "WHERE kind=%s FOR UPDATE", (kind,),
                )
                if previous is not None and (
                    previous["revision"] > revision
                    or previous["revision"] == revision and previous["record_digest"] != digest
                ):
                    raise StorageBackupIntegrityError("外部治理账本落后于数据库已知高水位")
            report = await replay_deletion_tombstones(connection, deletions.tombstones)
            additional_count = (await replay_additional_deletions(connection, deletions)
                                if replay_additional_deletions is not None else 0)
            for binding in revocations.facts.entries:
                if binding.effective_at > now:
                    raise StorageBackupIntegrityError("恢复时钟早于最新治理事实")
                await apply_application_knowledge_revocation(connection, binding, observed_at=now)
            for kind, revision, digest in checkpoints:
                await connection.execute(
                    "INSERT INTO app_ops.governance_receipts(kind,revision,record_digest,observed_at_us) "
                    "VALUES(%s,%s,%s,%s) ON CONFLICT(kind) DO UPDATE SET revision=EXCLUDED.revision,"
                    "record_digest=EXCLUDED.record_digest,observed_at_us=EXCLUDED.observed_at_us",
                    (kind, revision, digest, utc_microseconds(now)),
                )
        yield RecoveryGovernanceReceipt(
            deletion_digest, deletion_revision, revocation_digest, revocation_revision,
            report.ledger_count + additional_count, len(revocations.facts.entries),
        )
