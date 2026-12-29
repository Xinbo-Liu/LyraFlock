"""OCR 治理记录与会话共存；真实文件认证和恢复撤销语义不依赖数据库替身。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from agent_contracts.knowledge.primitives import new_uuidv7_v1
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.storage.errors import StorageBackupConfigurationError, StorageBackupIntegrityError
from app.infrastructure.storage.recovery.contracts import (
    DeletionTombstone,
    OcrDeletionRecord,
    StorageLineage,
    TombstoneLedgerData,
)
from app.infrastructure.storage.recovery.tombstone_ledger import (
    deletion_ledger_digest,
    read_tombstone_ledger,
    write_tombstone_ledger,
)
from business_workbench.ocr.contracts import OcrError
from business_workbench.ocr.journal import OcrDeletionJournal

pytestmark = pytest.mark.usefixtures("prevalidated_windows_private_acl")
_BINDING: StorageLineage = {"database_id": "database", "storage_generation": "generation"}


def test_ocr_delete_restore_and_redelete_preserve_conversation_records(tmp_path: Path) -> None:
    """只修改 OCR 最新事实；恢复仍持久留痕，之后重新删除使用新的七天起点。"""
    now = datetime.now(UTC)
    root = tmp_path / "private"
    root.mkdir()
    key = root / "key"
    key.write_bytes(b"k" * 32)
    key.chmod(0o600)
    ledger = root / "ledger"
    conversation = DeletionTombstone("conversation", "partition_" + "a" * 30, now)
    original = TombstoneLedgerData(now, now, (conversation,), **_BINDING)
    write_tombstone_ledger(ledger, b"k" * 32, original, replace_existing=False)
    entry = OcrDeletionRecord(new_uuidv7_v1(), "account_a", "partition_a", now + timedelta(seconds=1))
    async def scenario() -> None:
        runner = BoundedBlockingIoRunner(max_workers=1)
        journal = OcrDeletionJournal(ledger, key, runner, **_BINDING)
        try:
            foreign = OcrDeletionJournal(ledger, key, runner, database_id="other_database",
                                         storage_generation=_BINDING["storage_generation"])
            with pytest.raises(StorageBackupIntegrityError, match="谱系"):
                await foreign.astart()
            with pytest.raises(OcrError, match="ocr_governance_unavailable"):
                foreign.lookup(entry.batch_ref, entry.account_ref, entry.partition_ref)
            await journal.astart()
            assert not journal.hidden(entry.batch_ref, entry.account_ref, entry.partition_ref)
            async with journal.checkpoint() as checkpoint:
                await checkpoint.record((entry,), entry.deleted_at)
                assert journal.hidden(entry.batch_ref, entry.account_ref, entry.partition_ref)
                assert not journal.hidden(entry.batch_ref, "another_account", entry.partition_ref)
            removed = read_tombstone_ledger(ledger, b"k" * 32, **_BINDING)
            assert removed.tombstones == (conversation,) and removed.ocr_records == (entry,)
            assert deletion_ledger_digest(removed) != deletion_ledger_digest(original)
            restored = replace(entry, restored_at=now + timedelta(seconds=2))
            async with journal.checkpoint() as checkpoint:
                await checkpoint.record((restored,), now + timedelta(seconds=2))
            assert not journal.hidden(entry.batch_ref, entry.account_ref, entry.partition_ref)
            assert read_tombstone_ledger(ledger, b"k" * 32, **_BINDING).ocr_records == (restored,)
            repeated = replace(entry, deleted_at=now + timedelta(seconds=3))
            async with journal.checkpoint() as checkpoint:
                await checkpoint.record((repeated,), repeated.deleted_at)
            assert journal.hidden(entry.batch_ref, entry.account_ref, entry.partition_ref)
            final = read_tombstone_ledger(ledger, b"k" * 32, **_BINDING)
            assert (final.database_id, final.storage_generation) == (original.database_id, original.storage_generation)
            assert final.ocr_records[0].deleted_at == repeated.deleted_at and final.tombstones == (conversation,)
        finally:
            await runner.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("defect", (
    "purged-restoration", "missing-deletion-time", "invalid-deletion-time", "invalid-restoration-time",
))
def test_ocr_ledger_rejects_invalid_records(tmp_path: Path, defect: str) -> None:
    """删除时间必须明确，恢复时间必须合法，永久删除事实不能被恢复记录减弱。"""
    now = datetime.now(UTC)
    record = OcrDeletionRecord(new_uuidv7_v1(), "account", "partition", now)
    record = {
        "purged-restoration": replace(record, purged=True, restored_at=now),
        "missing-deletion-time": replace(record, deleted_at=cast(datetime, None)),
        "invalid-deletion-time": replace(record, deleted_at=cast(datetime, "invalid")),
        "invalid-restoration-time": replace(record, restored_at=cast(datetime, "invalid")),
    }[defect]
    with pytest.raises(StorageBackupConfigurationError, match="OCR"):
        write_tombstone_ledger(tmp_path / "ledger", b"k" * 32,
                               TombstoneLedgerData(now, now + timedelta(days=1), (), (record,), **_BINDING),
                               replace_existing=False)
    assert not (tmp_path / "ledger").exists()
