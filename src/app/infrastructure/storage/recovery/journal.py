"""协调回收写事务与外部删除账本，复用维护的锁、认证和原子发布能力。"""

from bisect import bisect_left
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path

from app.infrastructure.async_io import BlockingIoRunnerPort, blocking_io_resource
from app.infrastructure.conversation_store.deletion_journal import ConversationDeletionCheckpoint
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.storage.errors import StorageBackupConfigurationError, StorageBackupIntegrityError
from app.infrastructure.storage.keys import load_backup_key
from app.infrastructure.storage.recovery.contracts import DeletionTombstone, TombstoneLedgerData
from app.infrastructure.storage.recovery.tombstone_ledger import (
    exclusive_tombstone_ledger_update,
    read_tombstone_ledger,
    tombstone_key,
    validated_tombstone,
    write_tombstone_ledger,
)
from app.infrastructure.storage.recovery.validation import normalize_utc


class ConversationTombstoneJournal:
    """固定绑定同一实例的数据库、账本与密钥；构造时不做 I/O。"""

    def __init__(
        self, database: PostgresDatabase, ledger: Path, key_file: Path, runner: BlockingIoRunnerPort,
    ) -> None:
        self._database = database
        self._ledger = ledger
        self._key_file = key_file
        self._runner = runner

    @asynccontextmanager
    async def checkpoint(self, now: datetime) -> AsyncIterator[ConversationDeletionCheckpoint]:
        """先认证账本并保持独占锁，供调用方完成 SQL 提交及恢复墓碑撤销。

        now 是本次账本更新的 UTC 时间。首装负责初始化账本；缺失、未登记、已有写者、遗留锁或
        认证失败均直接报错。账本文件与 SQL 分别提交，不构成跨存储原子事务。
        """
        @contextmanager
        def open_files() -> Iterator[_Checkpoint]:
            with exclusive_tombstone_ledger_update(self._ledger) as ledger:
                key = load_backup_key(self._key_file)
                data = read_tombstone_ledger(ledger, key, database_id=self._database.profile.database_id,
                                             storage_generation=self._database.profile.storage_generation)
                checkpoint = _Checkpoint(ledger, key, data, normalize_utc(now))
                yield checkpoint

        async with blocking_io_resource(open_files(), self._runner) as checkpoint:
            async with self._database.transaction(read_only=True) as connection:
                marker = await connection.fetch_one(
                    "SELECT metadata_value FROM app_core.storage_metadata "
                    "WHERE metadata_key='tombstone_ledger_initialized'"
                )
                if marker is None or marker['metadata_value'] != '1':
                    raise StorageBackupIntegrityError("删除账本初始化标记不符")
            yield _AsyncCheckpoint(checkpoint, self._runner)


class _AsyncCheckpoint:
    """每次外部事实持久化作为完整文件工作单元执行，不把数据库事务移入线程。"""

    def __init__(self, checkpoint: '_Checkpoint', runner: BlockingIoRunnerPort) -> None:
        self._checkpoint, self._runner = checkpoint, runner

    async def record_delete(self, owner: str, conversation_id: str, deleted_at: datetime) -> None:
        """在 SQL 提交之前记录软删除，恢复不能越过当前事实。"""
        await self._runner.run(partial(self._checkpoint.record_delete, owner, conversation_id, deleted_at))

    async def record_purge(self, owner: str, conversation_id: str, deleted_at: datetime) -> None:
        """永久删除决定先落外部账本，提交结果未知时也不撤销。"""
        await self._runner.run(partial(self._checkpoint.record_purge, owner, conversation_id, deleted_at))

    async def record_restore(self, owner: str, conversation_id: str) -> None:
        """只有 SQL 恢复提交已知成功才清除墓碑。"""
        await self._runner.run(partial(self._checkpoint.record_restore, owner, conversation_id))


class _Checkpoint:
    """持锁期间的认证快照；每次发布成功后才推进内存状态。"""

    def __init__(self, ledger: Path, key: bytes, data: TombstoneLedgerData, now: datetime) -> None:
        self._ledger, self._key, self._data, self._now = ledger, key, data, now

    def record_delete(self, owner: str, conversation_id: str, deleted_at: datetime) -> None:
        """持久记录可恢复的软删除事实。"""
        item = validated_tombstone(conversation_id, owner, deleted_at)
        self._update(tombstone_key(item), item)

    def record_purge(self, owner: str, conversation_id: str, deleted_at: datetime) -> None:
        """按授权空间和会话登记永久删除决定；随后 SQL 失败也保留该决定，防止备份恢复其内容。"""
        item = validated_tombstone(conversation_id, owner, deleted_at, purged=True)
        self._update(tombstone_key(item), item)

    def record_restore(self, owner: str, conversation_id: str) -> None:
        """只能由已提交恢复的调用方撤销记录；重复调用不重写文件。"""
        self._update((owner, conversation_id), None)

    def _update(self, key: tuple[str, str], item: DeletionTombstone | None) -> None:
        """按排序键更新单条事实。删除保留最早时间和永久状态，恢复移除该条记录。"""
        entries = self._data.tombstones
        index = bisect_left(entries, key, key=tombstone_key)
        current = entries[index] if index < len(entries) and tombstone_key(entries[index]) == key else None
        if current is not None and item is not None:
            item = replace(item, deleted_at=min(item.deleted_at, current.deleted_at),
                           purged=item.purged or current.purged)
        if item == current:
            return
        if self._now < self._data.updated_at:
            raise StorageBackupConfigurationError("删除墓碑账本更新时钟不得早于既有更新时间")
        end = index if current is None else index + 1
        replacement = () if item is None else (item,)
        data = replace(self._data, updated_at=self._now, tombstones=entries[:index] + replacement + entries[end:])
        write_tombstone_ledger(self._ledger, self._key, data, replace_existing=True)
        self._data = data
