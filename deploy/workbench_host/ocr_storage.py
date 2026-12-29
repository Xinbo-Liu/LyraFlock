"""OCR 宿主存储盘点与停机物理退休；复用实例锁、加密账本和 PostgreSQL 清退实现。"""

import time
from pathlib import Path

from agent_contracts.knowledge.primitives import require_uuidv7_v1
from app.composition.workbench.installation import WorkbenchInstallation
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.infrastructure.async_io import BoundedBlockingIoRunner, blocking_io_resource
from app.infrastructure.storage.postgres_erasure import ErasureFilesystem, PostgresPhysicalErasure
from app.infrastructure.storage.recovery import instance_tombstone_ledger_path
from business_workbench.ocr.journal import OcrDeletionJournal
from business_workbench.ocr.schema import SCHEMA_FINGERPRINT, STORAGE_VERSION
from deploy.workbench_host.application_database import open_maintenance_database, require_maintenance_files
from lyraflock_server.native.runtime_lease import operation_lock_path


async def inspect_ocr_storage(installation: WorkbenchInstallation, *, retire: bool,
                              operation_ref: str | None = None) -> dict[str, object]:
    """只打印聚合事实；物理退休必须独占停写，不能在运行进程背后执行关系重写。"""
    if retire:
        require_uuidv7_v1(operation_ref, field_name="operation_ref")
    elif operation_ref is not None:
        raise ValueError("ocr_storage_operation_only_for_retirement")
    resources = installation.application_instance_resources
    require_maintenance_files(installation)
    async with BoundedBlockingIoRunner(max_workers=1, thread_name_prefix="ocr-storage-maintenance") as runner:
        lock = hold_bound_operation_lock(operation_lock_path(installation.installation_path),
            mode=OperationLockMode.EXCLUSIVE_MAINTENANCE if retire else OperationLockMode.SHARED_RUNTIME,
            owner_uid=0, owner_gid=resources.backend_gid, expected_effective_uid=0)
        async with blocking_io_resource(lock, runner), open_maintenance_database(installation, "wb_ocr") as database:
            await database.validate_schema(domain="wb_ocr", version=STORAGE_VERSION, fingerprint=SCHEMA_FINGERPRINT)
            journal = OcrDeletionJournal(instance_tombstone_ledger_path(Path(installation.data_root)),
                resources.governance_key_file, runner, database_id=database.profile.database_id,
                storage_generation=database.profile.storage_generation, expected_owner_uid=resources.backend_uid)
            async with journal.checkpoint() as checkpoint:
                purged = tuple(record.batch_ref for record in checkpoint.data.ocr_records if record.purged)
                async with database.transaction(read_only=True) as connection:
                    counts = await connection.fetch_one("SELECT COUNT(*) AS batches,"
                        "COUNT(*) FILTER(WHERE deleted_at IS NOT NULL) AS recycled FROM batch")
                    quota = await connection.fetch_one("SELECT used_bytes FROM quota WHERE account_ref=''")
                    # 分块读取引用，账本较大时也不构造无界 SQL 参数；不读取任何图片或识别结果。
                    for offset in range(0, len(purged), 500):
                        remains = await connection.fetch_one("SELECT 1 FROM batch WHERE batch_ref=ANY(%s) LIMIT 1",
                                                             (list(purged[offset:offset + 500]),))
                        if remains is not None:
                            raise ValueError("ocr_storage_logical_cleanup_incomplete")
                    latest = await connection.fetch_one("SELECT operation_ref,cleanup_revision,completed_at_us "
                        "FROM app_ops.physical_erasure_runs WHERE domain='wb_ocr' "
                        "ORDER BY completed_at_us DESC NULLS LAST LIMIT 1")
                result: dict[str, object] = {"domain": "wb_ocr", "logical_purged_batches": len(purged),
                    "saved_batches": counts["batches"] if counts else 0,
                    "recycled_batches": counts["recycled"] if counts else 0,
                    "accounted_bytes": quota["used_bytes"] if quota else 0,
                    "online_physical_retirement": dict(latest) if latest is not None else None,
                    "backup_retirement": "separate_backup_retention_required"}
                if retire:
                    if not purged:
                        raise ValueError("ocr_storage_no_permanent_deletions")
                    assert operation_ref is not None
                    physical = PostgresPhysicalErasure(database, ErasureFilesystem(resources.postgres_data_root,
                        resources.postgres_data_device, resources.postgres_data_inode), runner)
                    result["online_physical_retirement"] = await physical.execute(
                        operation_ref, len(purged), deadline=time.monotonic() + 120)
                return result
