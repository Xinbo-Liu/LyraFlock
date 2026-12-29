"""OCR 回收复用实例加密删除账本；数据库恢复不能回滚最新删除或恢复事实。"""

import asyncio
from bisect import bisect_left
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path

from app.infrastructure.async_io import BlockingIoRunnerPort, blocking_io_resource
from app.infrastructure.storage.errors import StorageBackupIntegrityError
from app.infrastructure.storage.keys import load_backup_key
from app.infrastructure.storage.recovery.contracts import OcrDeletionRecord, TombstoneLedgerData
from app.infrastructure.storage.recovery.ocr_records import ocr_record_key
from app.infrastructure.storage.recovery.tombstone_ledger import (
    exclusive_tombstone_ledger_update,
    read_tombstone_ledger,
    write_tombstone_ledger,
)
from business_workbench.ocr.contracts import OcrError


class OcrDeletionJournal:
    """与会话共用认证文件、密钥和跨进程锁，OCR 记录使用自己的账号与批次身份。"""

    def __init__(self, path: Path, key_file: Path, runner: BlockingIoRunnerPort, *,
                 database_id: str, storage_generation: str,
                 expected_owner_uid: int | None = None) -> None:
        self.path, self.key_file, self.runner = path, key_file, runner
        self.database_id, self.storage_generation = database_id, storage_generation
        self.expected_owner_uid = expected_owner_uid
        self._data: TombstoneLedgerData | None = None
        self._active: OcrDeletionCheckpoint | None = None
        self._healthy = True
        self._lock = asyncio.Lock()
        self._indexed_data: TombstoneLedgerData | None = None
        self._index: dict[tuple[str, str, str], OcrDeletionRecord] = {}

    @property
    def data(self) -> TombstoneLedgerData:
        """发布不确定时停止正文读取，不能把旧内存快照当作已证明的删除状态。"""
        if not self._healthy:
            raise OcrError("ocr_governance_unavailable", 503)
        data = self._active.data if self._active is not None else self._data
        if data is None:
            raise OcrError("ocr_governance_unavailable", 503)
        return data

    def hidden(self, batch_ref: str, account_ref: str, partition_ref: str) -> bool:
        """写前记录已经落盘时立即隐藏对象，即使后续 SQL 提交结果未知。"""
        record = self.lookup(batch_ref, account_ref, partition_ref)
        return record is not None and record.restored_at is None

    def lookup(self, batch_ref: str, account_ref: str, partition_ref: str) -> OcrDeletionRecord | None:
        """只在认证快照变化时建立索引，历史读取不会逐次扫描整本记录。"""
        data = self.data
        if data is not self._indexed_data:
            self._index = {ocr_record_key(item): item for item in data.ocr_records}
            self._indexed_data = data
        return self._index.get((partition_ref, account_ref, batch_ref))

    async def astart(self) -> None:
        """首装负责创建账本；运行时缺失不能被当成空历史重新初始化。"""
        async with self.checkpoint() as checkpoint:
            self._data = checkpoint.data

    @asynccontextmanager
    async def checkpoint(self) -> AsyncIterator["OcrDeletionCheckpoint"]:
        """文件锁覆盖 SQL 事务和恢复确认；读取最新快照后始终保留会话记录。"""
        @contextmanager
        def open_files() -> Iterator[OcrDeletionCheckpoint]:
            with exclusive_tombstone_ledger_update(self.path, expected_owner_uid=self.expected_owner_uid) as path:
                key = load_backup_key(self.key_file)
                data = read_tombstone_ledger(path, key, database_id=self.database_id,
                                             storage_generation=self.storage_generation)
                yield OcrDeletionCheckpoint(path, key, data, self)

        async with self._lock:
            if not self._healthy:
                raise OcrError("ocr_governance_unavailable", 503)
            try:
                async with blocking_io_resource(open_files(), self.runner) as checkpoint:
                    self._active = checkpoint
                    original = checkpoint.data
                    try:
                        yield checkpoint
                    except BaseException:
                        # 外部事实已发布而 SQL 结果未知时停止受理，重启取得租约后统一重放。
                        if checkpoint.data is not original:
                            self._healthy = False
                        raise
                    finally:
                        self._data = checkpoint.data
                        self._active = None
            except StorageBackupIntegrityError:
                self._healthy = False
                raise


class OcrDeletionCheckpoint:
    """一次持锁变更的最新快照；任何文件发布异常都使所属运行实例拒绝继续读取。"""

    def __init__(self, path: Path, key: bytes, data: TombstoneLedgerData, journal: OcrDeletionJournal) -> None:
        self.path, self.key, self.data, self.journal = path, key, data, journal

    async def record(self, changed: tuple[OcrDeletionRecord, ...], now: datetime) -> None:
        """软删除或永久删除先记录；恢复记录只在数据库恢复已知提交后登记。"""
        entries = list(self.data.ocr_records)
        for entry in changed:
            key = ocr_record_key(entry)
            index = bisect_left(entries, key, key=ocr_record_key)
            if index < len(entries) and ocr_record_key(entries[index]) == key:
                if entries[index].purged and entry != entries[index]:
                    raise StorageBackupIntegrityError("OCR 永久删除事实不能撤销")
                entries[index] = entry
            else:
                entries.insert(index, entry)
        records = tuple(entries)
        if records == self.data.ocr_records:
            return
        if now < self.data.updated_at:
            raise StorageBackupIntegrityError("OCR 治理时钟早于已有账本")
        updated = replace(self.data, updated_at=now, ocr_records=records)
        try:
            await self.journal.runner.run(partial(write_tombstone_ledger, self.path, self.key, updated,
                replace_existing=True, expected_owner_uid=self.journal.expected_owner_uid))
        except BaseException:
            self.journal._healthy = False
            raise
        self.data = updated
