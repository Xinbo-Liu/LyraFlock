"""核对工作台安装绑定并按维护用途打开数据库。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from app.composition.workbench.installation import WorkbenchInstallation
from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile
from lyraflock_server.runtime_storage import require_database_binding

if TYPE_CHECKING:
    from deploy.application_postgres import ApplicationPostgresBinding

def require_postgres_installation_binding(installation: WorkbenchInstallation) -> ApplicationPostgresBinding:
    """返回与完整安装记录一致的已登记 PG 绑定，不借用正式应用或散落 Secret。"""
    from deploy.application_postgres import application_postgres_binding_path, load_application_postgres_binding

    resources, secrets = installation.application_instance_resources, installation.application_postgres_secrets
    binding = load_application_postgres_binding(application_postgres_binding_path(resources.config_root),
                                               expected_deployment_kind="workbench", require_host_execution=False)
    if ((binding.instance_id, binding.database_id, binding.storage_generation, binding.runtime_uid, binding.runtime_gid)
            != (installation.storage_instance_id, secrets.database_id, installation.storage_generation,
                resources.backend_uid, resources.backend_gid)
            or binding.pgdata != resources.postgres_data_root
            or (binding.pgdata_device, binding.pgdata_inode) != (
                resources.postgres_data_device, resources.postgres_data_inode)
            or binding.state_root != resources.data_root or binding.upload_root != resources.data_root / "uploads"):
        raise ValueError("workbench_postgres_installation_binding_mismatch")
    for name in type(secrets).model_fields:
        if name == "database_id":
            continue
        if binding.profiles[name] != getattr(secrets, name):
            raise ValueError("workbench_postgres_installation_profile_mismatch")
    return binding


def require_maintenance_files(installation: WorkbenchInstallation) -> None:
    """核验实际 PGDATA、root 治理目录和清理锁，并确认宿主与应用账本密钥一致。"""
    from app.infrastructure.storage.postgres_erasure import ErasureFilesystem
    from lyraflock_server.upload_erasure import verify_workbench_maintenance_files

    resources = installation.application_instance_resources
    verify_workbench_maintenance_files(
        pgdata=ErasureFilesystem(resources.postgres_data_root, resources.postgres_data_device,
                                 resources.postgres_data_inode),
        governance_key_file=resources.governance_key_file, data_root=installation.data_root,
        runtime_uid=resources.backend_uid, upload_cleanup_lock=resources.upload_cleanup_lock,
    )


@asynccontextmanager
async def open_maintenance_database(
    installation: WorkbenchInstallation,
    domain: Literal["app_core", "wb_upload", "wb_ocr"],
) -> AsyncIterator[PostgresDatabase]:
    """root 维护持有独立职责身份；受限 worker、只读 helper 和应用运行角色均不借用它。"""
    from agent_contracts.deployment.postgres_roles import application_role_contracts

    role = next(name for name, contract in application_role_contracts("workbench").items()
                if contract == (domain, "maintenance"))
    secret = getattr(installation.application_postgres_secrets, role)
    profile = await asyncio.to_thread(load_postgres_profile, secret)
    database = PostgresDatabase(profile)
    require_database_binding(database, installation, domain, read_only=False, maintenance=True)
    async with database:
        yield database


async def ensure_initial_database(
    installation: WorkbenchInstallation, *, environment: Mapping[str, str], plugins: Path | None,
) -> None:
    """持有代次独占锁时只初始化新空库；已发布实例核对原身份，中间态一律留给显式恢复。"""
    from agent_contracts.deployment.storage.generation import StoragePhase
    from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
    from app.infrastructure.model_registration import registration_for_installation
    from app.infrastructure.plugins.configuration import PluginDeploymentStore
    from scripts.operations.storage_generation.cli import generation_service, load_generation_binding

    binding = require_postgres_installation_binding(installation)
    value = load_generation_binding(binding.generation_binding)
    if (value["deployment_kind"] != "workbench" or value["instance_id"] != binding.instance_id
            or value["profile_file"] != str(binding.profiles["migration"])
            or value["upload_root"] != str(binding.upload_root)
            or value["operation_lock_gid"] != binding.runtime_gid):
        raise ValueError("workbench_generation_binding_mismatch")
    with hold_bound_operation_lock(Path(str(value["operation_lock"])), mode=OperationLockMode.EXCLUSIVE_MAINTENANCE,
                                   owner_uid=0, owner_gid=binding.runtime_gid, expected_effective_uid=0):
        async with generation_service(value) as service, AsyncExitStack() as close:
            profile = service.database.profile
            if (profile.database_id, profile.storage_generation) != (binding.database_id, binding.storage_generation):
                raise ValueError("workbench_generation_database_mismatch")
            state = await service.read_state()
            if state.phase is StoragePhase.EMPTY and state.revision == 0:
                close.push_async_exit(service.database)
                prepared = await service.prepare_empty_generation(
                    expected_revision=0, registered_models=registration_for_installation(environment),
                    plugin_deployments=() if plugins is None else PluginDeploymentStore(plugins).load(),
                )
                state = await service.promote_prepared(expected_revision=prepared.revision)
            active = state.active
            if (state.phase is not StoragePhase.ACTIVE or active is None or active.deployment_kind != "workbench"
                    or active.instance_ref != binding.instance_id or active.database_id != binding.database_id
                    or active.generation_ref != binding.storage_generation):
                raise ValueError("workbench_active_generation_required")
