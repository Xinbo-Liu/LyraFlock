"""由单机安装作业持独占锁发布工作台数据库；完成后只核验，绝不重建管理员或重写数据。"""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path

from agent_contracts.deployment.application_data import ApplicationDataLayout
from agent_contracts.deployment.postgres_roles import application_runtime_domains
from agent_contracts.deployment.storage.generation import StoragePhase
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.model_configuration import read_active_model
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction
from app.infrastructure.storage.keys import load_backup_key
from app.infrastructure.storage.recovery.revocation_ledger import read_revocation_facts
from app.infrastructure.storage.recovery.tombstone_ledger import instance_tombstone_ledger_path, read_tombstone_ledger
from business_workbench.accounts import AccountStore
from host_filesystem.durability import fsync_directory
from lyraflock_server.runtime_storage import require_database_binding
from lyraflock_server.standalone_config import installation_port
from scripts.operations.application_schema import application_schema_bundle
from scripts.operations.runtime.application_postgres_roles import ApplicationPostgresRolePlan
from scripts.operations.storage_generation.schema import collect_generation_binding
from scripts.operations.storage_generation.service import GovernancePaths, StorageGenerationService
from scripts.operations.workbench_compose.cluster import cluster
from scripts.operations.workbench_compose.volumes import (
    CONTROL,
    SECRETS,
    WEB_UID,
    installed_receipt,
    publish,
    read_secret,
)

_RECEIPT = CONTROL / "database.json"
_GENERATION = CONTROL / "generation"


def _directory(path: Path, uid: int, *, create: bool) -> None:
    """只为新实例创建缺失的一级目录。已有目录的属主、权限或类型不符时拒绝修复。"""
    if create and not path.exists():
        path.mkdir(mode=0o700)
        os.chown(path, uid, uid, follow_symlinks=False)
        fsync_directory(path.parent)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (uid, uid, 0o700)):
        raise ValueError("standalone_storage_directory_invalid")


def _storage_paths(layout: ApplicationDataLayout, *, initializing: bool) -> GovernancePaths:
    """应用卷保存删除账本，控制卷独立保管撤权账本。两者必须使用同一实例的密钥。"""
    paths = GovernancePaths(
        deletion_ledger=instance_tombstone_ledger_path(layout.root),
        revocation_ledger=CONTROL / "governance" / "revocations.aesgcm",
        key_file=CONTROL / "storage_backup_key",
    )
    if not secrets.compare_digest(load_backup_key(paths.key_file),
                                  load_backup_key(SECRETS / "storage_backup_key", expected_owner_uid=WEB_UID)):
        raise ValueError("standalone_governance_key_mismatch")
    create = initializing and not _GENERATION.exists()
    for directory in (layout.durable_state_root, layout.upload_root, paths.deletion_ledger.parent):
        _directory(directory, WEB_UID, create=create)
        if create and any(directory.iterdir()):
            raise ValueError("standalone_application_data_not_empty")
    _directory(paths.revocation_ledger.parent, 0, create=create)
    _directory(_GENERATION, 0, create=create)
    return paths


async def _storage(
    layout: ApplicationDataLayout, plan: ApplicationPostgresRolePlan, *, initializing: bool, initial_address: str,
) -> None:
    """空库按原准备意图续作；已发布时回读当前结构、谱系和双账本，不再次执行发布副作用。"""
    paths = _storage_paths(layout, initializing=initializing)
    profile = plan.profiles["migration"]
    database = PostgresDatabase(profile)
    async with BoundedBlockingIoRunner(max_workers=1) as runner:
        service = StorageGenerationService(
            database=database, control_root=_GENERATION, governance=paths,
            deployment_kind="workbench", runner=runner, upload_root=layout.upload_root, roles=plan.roles,
        )
        state = await service.read_state()
        try:
            if initializing and state.phase in (StoragePhase.EMPTY, StoragePhase.PREPARING):
                if state.phase is StoragePhase.EMPTY and state.revision != 0:
                    raise ValueError("standalone_generation_not_new")
                state = await service.prepare_empty_generation(
                    expected_revision=state.revision, registered_hostaddr=initial_address,
                )
            await database.astart()
            if initializing and state.phase in (StoragePhase.PREPARED, StoragePhase.PUBLISHING):
                state = await service.promote_prepared(expected_revision=state.revision)
            if state.phase is not StoragePhase.ACTIVE or state.active != await collect_generation_binding(
                database, deployment_kind="workbench", bundles=service.bundles, source="empty",
                source_digest=None, state="ready",
            ):
                raise ValueError("standalone_generation_mismatch")
        finally:
            await database.aclose()
    key = load_backup_key(paths.key_file)
    read_tombstone_ledger(paths.deletion_ledger, key, database_id=profile.database_id,
                          storage_generation=profile.storage_generation)
    read_revocation_facts(paths.revocation_ledger, key, database_id=profile.database_id,
                          storage_generation=profile.storage_generation)


async def _administrator(database: PostgresDatabase, password: str | None) -> None:
    """只在第一次提交时创建账号；无回执重试需核对同一管理员口令和原事务的创建审计。"""
    accounts = AccountStore(database)
    if password is not None:
        if not await accounts.is_initialized():
            await accounts.initialize("admin", password, organization_context_ref="default", department_ref="general")
        elif not await accounts.matches_initial_credentials(
            "admin", password, organization_context_ref="default", department_ref="general",
        ):
            raise ValueError("standalone_initial_admin_mismatch")
        async with database.transaction(read_only=True) as tx:
            evidence = await tx.fetch_one(
                "SELECT 1 FROM account a JOIN account_audit e USING(account_ref) "
                "WHERE a.username='admin' AND e.action='account_created' AND e.actor_ref IS NULL "
                "AND e.revision=1 AND (SELECT count(*) FROM account)=1"
            )
            if evidence is None:
                raise ValueError("standalone_initial_admin_unproven")
    await accounts.require_initialized_admin()


async def _pending_work(tx: PostgresTransaction) -> bool:
    """协作组从受理到首次派发、以及相邻步骤间可能尚无活动任务。按调度器的下一次唤醒判断。"""
    return await tx.fetch_one(
        "SELECT 1 AS found FROM app_core.agent_tasks WHERE state IN ('queued','running','waiting_input') "
        "UNION ALL SELECT 1 FROM app_core.workspace_collaborations WHERE next_tick IS NOT NULL LIMIT 1"
    ) is not None


async def inspect_usage(config: OciWorkbenchConfiguration) -> tuple[bool, bool]:
    """调用方持有应用锁并加载卷组配置。核对安装身份和逻辑库，返回模型是否已登记、有无在途任务或协作。"""
    installed = installed_receipt(config, installation_port())
    intent, plan = await cluster(config, initializing=False)
    if installed.system_identifier != intent.system_id:
        raise ValueError("standalone_cluster_mismatch")
    async with PostgresDatabase(plan.profiles["app_core"]) as db:
        require_database_binding(db, config, "app_core", read_only=False)
        async with db.transaction(read_only=True) as tx:
            registered = await read_active_model(tx) is not None
            return registered, await _pending_work(tx)


async def install(config: OciWorkbenchConfiguration, password: str | None) -> str:
    """返回核验过的 PG 物理标识。无口令只接受已有回执，不连接超级用户，不创建任何资源。"""
    initializing = password is not None and not _RECEIPT.exists()
    if initializing and (not password or not 15 <= len(password) <= 256 or any(c in password for c in "\n\r\0")):
        raise ValueError("standalone_admin_password_invalid")
    intent, plan = await cluster(config, initializing=initializing)
    proof = intent.proof("database")
    if not initializing and read_secret(_RECEIPT) != proof:
        raise ValueError("standalone_database_receipt_mismatch")
    await _storage(ApplicationDataLayout.from_root(config.data_root), plan,
                   initializing=initializing, initial_address=intent.initial_address)
    for domain in application_runtime_domains("workbench"):
        async with PostgresDatabase(plan.profiles[domain]) as db:
            bundle = application_schema_bundle(domain)
            await db.validate_schema(domain=domain, version=bundle.version, fingerprint=bundle.fingerprint)
    async with PostgresDatabase(plan.profiles["wb_identity"]) as db:
        await _administrator(db, password if initializing else None)
    if initializing:
        publish(_RECEIPT, proof)
        if read_secret(_RECEIPT) != proof:
            raise ValueError("standalone_database_receipt_mismatch")
    return intent.system_id
