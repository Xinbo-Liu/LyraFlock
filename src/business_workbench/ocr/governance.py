"""在外部账本锁和调用方事务内重放 OCR 最新治理事实；不读取原图和结果正文。"""

import hashlib

from agent_contracts.foundation.strict_json import canonical_json_bytes
from app.infrastructure.postgres import PostgresTransaction, utc_microseconds
from app.infrastructure.storage.errors import StorageBackupIntegrityError
from app.infrastructure.storage.recovery.contracts import OcrDeletionRecord, TombstoneLedgerData
from app.infrastructure.storage.recovery.ocr_records import ocr_record_document


def record_digest(record: OcrDeletionRecord) -> str:
    """精确绑定已应用的治理事实；不靠时间戳猜测重试是否属于恢复之前。"""
    return "sha256:" + hashlib.sha256(canonical_json_bytes(ocr_record_document(record))).hexdigest()


async def replay_ocr_records(connection: PostgresTransaction, data: TombstoneLedgerData) -> int:
    """调用者持有最新外部账本锁；未完成重放不得开放工作台或启动消费者。"""
    await connection.lock("wb_ocr", "ledger")
    records = {record.batch_ref: record for record in data.ocr_records}
    batches = {}
    for batch in await connection.fetch_all(
        "SELECT b.batch_ref,b.account_ref,b.partition_ref,b.created_at,b.deleted_at,b.cancelled,b.governance_digest, "
        "b.deleted_at IS NOT NULL AND EXISTS (SELECT 1 FROM wb_ocr.image i JOIN wb_ocr.attempt a USING(image_ref) "
        "WHERE i.batch_ref=b.batch_ref AND a.state IN ('queued','running')) AS active_attempt "
        "FROM wb_ocr.batch b WHERE b.deleted_at IS NOT NULL OR b.batch_ref=ANY(%s::text[])", (list(records),),
    ):
        batches[batch["batch_ref"]] = batch
        if batch["deleted_at"] is None:
            continue
        fact = records.get(batch["batch_ref"])
        if fact is None or batch["deleted_at"] > utc_microseconds(fact.restored_at or fact.deleted_at):
            raise StorageBackupIntegrityError("OCR 外部账本落后于数据库删除事实")
    matched = 0
    changed = 0
    for record in data.ocr_records:
        row = batches.get(record.batch_ref)
        if row is None:
            continue
        if ((row["account_ref"], row["partition_ref"]) != (record.account_ref, record.partition_ref)
                or row["created_at"] > utc_microseconds(record.deleted_at)):
            raise StorageBackupIntegrityError("OCR 删除对象归属或创建时间不符")
        matched += 1
        digest = record_digest(record)
        deleted = None if record.restored_at is not None else utc_microseconds(record.deleted_at)
        # 恢复标记和摘要一致时，后续显式重试可继续。永久删除以批次行实际消失为准。
        if (not record.purged and row["governance_digest"] == digest and row["deleted_at"] == deleted
                and (record.restored_at is not None or (row["cancelled"] and not row["active_attempt"]))):
            continue
        if record.purged:
            changed += await connection.execute("DELETE FROM wb_ocr.batch WHERE batch_ref=%s", (record.batch_ref,))
            del batches[record.batch_ref]
        else:
            cutoff = utc_microseconds(record.restored_at or data.updated_at)
            changed += await connection.execute("UPDATE wb_ocr.attempt "
                "SET state='cancelled',failure_code='ocr_governance_replayed',"
                "finished_at=%s,reserved_bytes=0 WHERE image_ref IN "
                "(SELECT image_ref FROM wb_ocr.image WHERE batch_ref=%s) "
                "AND state IN ('queued','running')",
                (cutoff, record.batch_ref))
            changed += await connection.execute("UPDATE wb_ocr.batch SET deleted_at=%s,"
                "cancelled=TRUE,governance_digest=%s WHERE batch_ref=%s", (deleted, digest, record.batch_ref))
            batches[record.batch_ref] = {**row, "deleted_at": deleted, "cancelled": True,
                                         "governance_digest": digest, "active_attempt": False}
    if changed:
        # 只在治理重放改变了取消或删除状态后，从载荷元数据一次重建额度，不扫描 BYTEA。
        await connection.execute("DELETE FROM wb_ocr.quota")
        await connection.execute("INSERT INTO wb_ocr.quota(account_ref,used_bytes) "
            "SELECT account_ref,SUM(bytes) FROM ("
            "SELECT b.account_ref,SUM(i.source_bytes+i.result_reserve) AS bytes FROM wb_ocr.batch b "
            "JOIN wb_ocr.image i ON i.batch_ref=b.batch_ref GROUP BY b.account_ref UNION ALL "
            "SELECT b.account_ref,SUM(a.result_bytes+a.reserved_bytes) AS bytes FROM wb_ocr.batch b "
            "JOIN wb_ocr.image i ON i.batch_ref=b.batch_ref JOIN wb_ocr.attempt a ON a.image_ref=i.image_ref "
            "GROUP BY b.account_ref) usage GROUP BY account_ref")
        await connection.execute("INSERT INTO wb_ocr.quota SELECT '',COALESCE(SUM(used_bytes),0) FROM wb_ocr.quota")
    return matched
