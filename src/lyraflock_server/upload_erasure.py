"""两种工作台安装按同一治理义务清退上传表、暂存文件及导入副本。"""

import hmac
import stat
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from app.application.conversation.knowledge_external_inventory import ApplicationStagingInventoryV1
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.storage.errors import StorageBackupIntegrityError
from app.infrastructure.storage.postgres_erasure import ErasureFilesystem, PostgresPhysicalErasure
from business_workbench.upload_maintenance import UploadLogicalCleanupInventory
from business_workbench.uploads import maintain_uploads_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.filesystem.import_inbox import PosixImportInbox
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.preview import PostgresMaterialPreviewCatalogV1


async def maintain_workbench_uploads(
    governed: ApplicationKnowledgeDeletionBindingV1,
    paths: DeploymentPathsV1,
    database: PostgresDatabase,
    *,
    upload_root: Path,
    inbox_root: Path,
    maintenance_lock: Path,
    operation_lock: Path,
    owner: tuple[int, int],
    pgdata: ErasureFilesystem,
    purge: bool,
    budget: Callable[[], float],
) -> ApplicationStagingInventoryV1:
    """在原栅栏内清退精确范围；独立观察者只核读已持久化的逻辑与物理事实。"""
    # 操作引用标识治理受理，实际内容范围取原变更对象；来源改权不经材料目录反查。
    material_change = governed.trigger_object_kind == "operation" and governed.change_object_kind == "material"
    source_version = None
    if material_change:
        source_version = await PostgresMaterialPreviewCatalogV1(
            host_control=PostgresHostControlBindingV1(paths),
        ).source_version_for_material(space_ref=governed.space_ref, material_ref=governed.change_object_ref)
        if source_version is None:
            raise ValueError("workbench_maintenance_material_source_version_missing")
    inbox_source_ref = (
        governed.trigger_object_ref
        if governed.trigger_object_kind == "source_lineage"
        else governed.change_object_ref
        if governed.trigger_object_kind == "operation" and governed.change_object_kind == "source"
        else None
    )
    inbox_source_version_ref = (
        source_version
        if material_change
        else governed.trigger_object_ref
        if governed.trigger_object_kind == "source_version"
        else None
    )
    with hold_bound_operation_lock(
        operation_lock, mode=OperationLockMode.SHARED_RUNTIME, owner_uid=0, owner_gid=owner[1], expected_effective_uid=0
    ):

        def maintain_copies(preserved: frozenset[str]) -> None:
            """持久上传栅栏排除迟到交接；文件复制和检查不持有数据库事务。"""
            PosixImportInbox(root=inbox_root).maintain_workbench_copies(
                space_ref=governed.space_ref,
                source_ref=inbox_source_ref,
                source_version_ref=inbox_source_version_ref,
                observation_only=not purge,
                preserved_package_refs=preserved,
            )

        async with BoundedBlockingIoRunner(max_workers=1, max_pending_operations=0) as runner:
            physical = PostgresPhysicalErasure(database, pgdata, runner)
            evidence: dict[str, object] = {}

            async def finalize(logical: UploadLogicalCleanupInventory) -> None:
                """原持久栅栏内回读真实关系及 WAL；中断后仅可续接相同治理操作。"""
                deadline = time.monotonic() + budget()
                try:
                    facts = await physical.observe(
                        logical.governance_operation_ref, logical.cleanup_revision, deadline=deadline
                    )
                except StorageBackupIntegrityError:
                    if not purge:
                        raise
                    facts = await physical.execute(
                        logical.governance_operation_ref, logical.cleanup_revision, deadline=deadline
                    )
                if (facts["database_identity_digest"], facts["cleanup_revision"]) != (
                    logical.database_identity_digest,
                    logical.cleanup_revision,
                ):
                    raise ValueError("upload_physical_inventory_binding_invalid")
                evidence.update(facts)

            logical = await maintain_uploads_v1(
                upload_root,
                database,
                governed,
                owner=owner,
                maintenance_lock=maintenance_lock,
                material_source_version_ref=source_version,
                observation_only=not purge,
                maintain_copies=maintain_copies,
                after_logical=finalize,
            )
            staging = ApplicationStagingInventoryV1.from_object(
                {
                    **asdict(logical),
                    "relation_rewrite_inventory_digest": evidence["relation_inventory_digest"],
                    "physical_inventory_digest": evidence["physical_inventory_digest"],
                    "wal_retired_through": evidence["wal_retired_through"],
                }
            )

    return staging


def verify_workbench_maintenance_files(
    *, pgdata: ErasureFilesystem, governance_key_file: Path, data_root: Path,
    runtime_uid: int, upload_cleanup_lock: Path,
) -> None:
    """维护使用登记的数据目录和同一治理密钥，执行前核对目录和空锁。"""
    from agent_contracts.deployment.application_data import ApplicationDataLayout
    from app.infrastructure.storage.keys import load_backup_key
    from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1

    pgdata.verify()
    info = governance_key_file.parent.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (0, 0, 0o700):
        raise ValueError("workbench_governance_root_invalid")
    governance_key = read_trusted_root_regular_v1(governance_key_file, mode=0o600, maximum_bytes=32)
    if len(governance_key) != 32:
        raise ValueError("workbench_governance_key_invalid")
    runtime_key = load_backup_key(
        ApplicationDataLayout.from_root(data_root).backup_key_file,
        expected_owner_uid=runtime_uid,
    )
    if not hmac.compare_digest(governance_key, runtime_key):
        raise ValueError("workbench_governance_key_mismatch")
    try:
        content = read_trusted_root_regular_v1(upload_cleanup_lock, mode=0o640, maximum_bytes=1, allow_empty=True)
    except (OSError, ValueError) as error:
        raise ValueError("workbench_upload_cleanup_lock_invalid") from error
    if content:
        raise ValueError("workbench_upload_cleanup_lock_invalid")
