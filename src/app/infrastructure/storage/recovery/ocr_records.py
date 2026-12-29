"""加密删除账本内 OCR 记录的严格编解码；不依赖工作台或其数据库结构。"""

from datetime import datetime
from itertools import pairwise
from uuid import UUID

from app.infrastructure.storage.errors import StorageBackupConfigurationError, StorageBackupIntegrityError
from app.infrastructure.storage.recovery.contracts import OcrDeletionRecord
from app.infrastructure.storage.recovery.validation import normalize_utc, parse_utc_datetime, validate_reference


def ocr_record_key(item: OcrDeletionRecord) -> tuple[str, str, str]:
    """同一批次必须在原提交主体和分区中裁决，不以管理员身份扩大读取权限。"""
    return item.partition_ref, item.account_ref, item.batch_ref


def validated_ocr_records(entries: tuple[OcrDeletionRecord, ...], updated_at: datetime
                          ) -> tuple[OcrDeletionRecord, ...]:
    """写入和读取共享字段类型、稳定顺序与时间检查，防止认证后仍采用畸形字段。"""
    checked = []
    try:
        if type(entries) is not tuple:
            raise ValueError("ocr_tombstones_invalid")
        for entry in entries:
            if not isinstance(entry, OcrDeletionRecord) or type(entry.purged) is not bool:
                raise ValueError("ocr_tombstone_invalid")
            for name, value in (("batch_ref", entry.batch_ref), ("account_ref", entry.account_ref),
                                ("partition_ref", entry.partition_ref)):
                validate_reference(value, name, maximum_length=128)
            reference = UUID(entry.batch_ref)
            if reference.version != 7 or str(reference) != entry.batch_ref:
                raise ValueError("ocr_batch_reference_invalid")
            deleted = normalize_utc(entry.deleted_at)
            if deleted > updated_at:
                raise ValueError("ocr_deletion_time_invalid")
            restored = normalize_utc(entry.restored_at) if entry.restored_at is not None else None
            if restored is not None and (entry.purged or not deleted <= restored <= updated_at):
                raise ValueError("ocr_restoration_time_invalid")
            checked.append(OcrDeletionRecord(entry.batch_ref, entry.account_ref, entry.partition_ref,
                                              deleted, entry.purged, restored))
    except (ValueError, AttributeError, StorageBackupConfigurationError):
        raise StorageBackupIntegrityError("OCR 删除账本字段或时间非法") from None
    if any(left >= right for left, right in pairwise(map(ocr_record_key, checked))):
        raise StorageBackupIntegrityError("OCR 删除账本记录不唯一或顺序非法")
    return tuple(checked)


def ocr_record_document(item: OcrDeletionRecord) -> dict[str, object]:
    """账本和数据库摘要共用的单条 OCR 删除记录，时间保留到微秒。"""
    return {
        "batch_ref": item.batch_ref, "account_ref": item.account_ref, "partition_ref": item.partition_ref,
        "deleted_at": item.deleted_at.isoformat(timespec="microseconds"), "purged": item.purged,
        "restored_at": None if item.restored_at is None else item.restored_at.isoformat(timespec="microseconds"),
    }


def parse_ocr_records(value: object, updated_at: datetime) -> tuple[OcrDeletionRecord, ...]:
    """拒绝未知字段和非法类型，按账本结构核对时间、顺序与唯一性。"""
    if not isinstance(value, list):
        raise StorageBackupIntegrityError("OCR 删除账本记录集合非法")
    entries = []
    for row in value:
        if (not isinstance(row, dict)
                or set(row) != {"batch_ref", "account_ref", "partition_ref", "deleted_at", "purged", "restored_at"}
                or any(not isinstance(row[key], str) for key in ("batch_ref", "account_ref", "partition_ref"))
                or type(row["purged"]) is not bool):
            raise StorageBackupIntegrityError("OCR 删除账本字段集合非法")
        restored = (parse_utc_datetime(row["restored_at"], field_name="restored_at")
                    if row["restored_at"] is not None else None)
        entries.append(OcrDeletionRecord(row["batch_ref"], row["account_ref"], row["partition_ref"],
            parse_utc_datetime(row["deleted_at"], field_name="deleted_at"), row["purged"], restored))
    return validated_ocr_records(tuple(entries), updated_at)
