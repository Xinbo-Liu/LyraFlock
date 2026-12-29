"""冻结备份时只读并锁住独立最新双账本，不修改来源数据库或把恢复重放当作备份。"""

import os
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from app.infrastructure.async_io import BlockingIoRunnerPort, blocking_io_resource
from app.infrastructure.postgres import utc_microseconds
from app.infrastructure.storage.keys import load_backup_key
from app.infrastructure.storage.recovery.contracts import TombstoneLedgerData
from app.infrastructure.storage.recovery.revocation_ledger import revocation_checkpoint
from app.infrastructure.storage.recovery.tombstone_ledger import (
    deletion_ledger_digest,
    exclusive_tombstone_ledger_update,
    read_tombstone_ledger,
)


@asynccontextmanager
async def backup_governance_checkpoint(
    *,
    ledger_path: Path,
    key_file: Path,
    revocation_path: Path,
    database_id: str,
    storage_generation: str,
    runner: BlockingIoRunnerPort,
) -> AsyncIterator[Mapping[str, object]]:
    """外层已冻结全部写方；双账本锁按恢复同序持有至副本完成，缺失或认证失败不得备份。"""
    @contextmanager
    def deletion_lock() -> Iterator[TombstoneLedgerData]:
        with exclusive_tombstone_ledger_update(
            ledger_path,
            expected_owner_uid=ledger_path.parent.stat(follow_symlinks=False).st_uid if os.name == "posix" else None,
        ) as actual:
            value = read_tombstone_ledger(actual, load_backup_key(key_file), database_id=database_id,
                                          storage_generation=storage_generation)
            yield value

    async with (
        blocking_io_resource(deletion_lock(), runner) as deletions,
        revocation_checkpoint(
            revocation_path,
            key_file,
            database_id=database_id,
            storage_generation=storage_generation,
            runner=runner,
        ) as revocations,
    ):
        yield {
            "deletion_revision": utc_microseconds(deletions.updated_at),
            "deletion_digest": deletion_ledger_digest(deletions),
            "revocation_revision": revocations.facts.revision,
            "revocation_digest": revocations.facts.digest,
        }
