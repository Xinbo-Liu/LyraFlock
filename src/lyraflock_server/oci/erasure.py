"""在受信操作执行器中维护本实例的工作台数据库和文件，业务及证据工作器不接触维护凭据。"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Literal

from agent_contracts.deployment.application_data import APPLICATION_STATE_FILE_NAMES
from agent_contracts.deployment.container_application import WorkbenchContainerBindingV1
from agent_contracts.deployment.postgres_maintenance import WorkbenchMaintenanceResourcesV1
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_INBOX_ROOT_PATH,
    RUNTIME_UID,
    WORKBENCH_OCI_MAINTENANCE_RESOURCES,
)
from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
from app.application.conversation.knowledge_external_inventory import ApplicationRuntimeContainerInventoryV1
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.composition.workbench.retained_logs import verify_workbench_container_observation
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile
from app.infrastructure.storage.knowledge_deletion import (
    ApplicationMaintenanceStorageV1,
    PostgresApplicationKnowledgeMaintenance,
)
from app.infrastructure.storage.postgres_erasure import ErasureFilesystem, PostgresPhysicalErasure
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.governance.application_binding import BoundApplicationRuntimeV1
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.governance.governed_deletion import (
    ApplicationMaintenanceWindowV1,
    GovernedApplicationDeletionBindingV1,
)
from lyraflock_server.upload_erasure import maintain_workbench_uploads, verify_workbench_maintenance_files


def _resources(
    binding: BoundApplicationRuntimeV1,
) -> tuple[WorkbenchContainerBindingV1, WorkbenchMaintenanceResourcesV1, ErasureFilesystem]:
    installation = binding.installation
    raw = read_trusted_root_regular_v1(Path(WORKBENCH_OCI_MAINTENANCE_RESOURCES), mode=0o600, maximum_bytes=65536)
    if (
        not isinstance(installation, WorkbenchContainerBindingV1)
        or "sha256:" + hashlib.sha256(raw).hexdigest() != installation.maintenance_configuration_digest
    ):
        raise ValueError("workbench_maintenance_registration_changed")
    resources = WorkbenchMaintenanceResourcesV1.from_bytes(raw)
    resources.require_installation(installation)
    core = resources.core
    web = OciWorkbenchConfiguration.load()
    if (web.storage_instance_id, web.database_id, web.storage_generation) != (
        core.application_instance_id, core.database_id, core.storage_generation,
    ):
        raise ValueError("workbench_maintenance_web_database_mismatch")
    pgdata = ErasureFilesystem(Path(core.pgdata), core.pgdata_device, core.pgdata_inode)
    verify_workbench_maintenance_files(
        pgdata=pgdata,
        data_root=binding.volume_path.parent,
        runtime_uid=RUNTIME_UID,
        governance_key_file=Path(core.governance_key_file),
        upload_cleanup_lock=Path(resources.upload_lock),
    )
    return installation, resources, pgdata


def _database(resources: WorkbenchMaintenanceResourcesV1, domain: Literal["app_core", "wb_upload"]) -> PostgresDatabase:
    core = resources.core
    profile = load_postgres_profile(
        Path(core.core_maintenance_profile if domain == "app_core" else resources.upload_profile)
    )
    if (profile.purpose, profile.domain, profile.instance_id, profile.database_id, profile.storage_generation) != (
        "maintenance",
        domain,
        core.application_instance_id,
        core.database_id,
        core.storage_generation,
    ):
        raise ValueError("workbench_maintenance_database_identity_mismatch")
    return PostgresDatabase(profile)


def _task_scope(
    task: OneShotTaskInputV1,
) -> tuple[ApplicationKnowledgeDeletionBindingV1, ApplicationMaintenanceWindowV1, Callable[[], float]]:
    window = ApplicationMaintenanceWindowV1.from_task_input(task)

    def remaining() -> float:
        return window.remaining_seconds_at(
            datetime.now(UTC),
            time.clock_gettime_ns(time.CLOCK_BOOTTIME),
            Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
        )

    remaining()
    return (
        ApplicationKnowledgeDeletionBindingV1(**asdict(GovernedApplicationDeletionBindingV1.from_task_input(task))),
        window,
        remaining,
    )


class WorkbenchDataOwner:
    """生产者与独立观察者各自从安装记录、原任务和数据库重新取得清退事实。"""

    def uploads(
        self, binding: BoundApplicationRuntimeV1, task: OneShotTaskInputV1, paths: DeploymentPathsV1, *, observe: bool
    ) -> Mapping[str, object]:
        installation, resources, pgdata = _resources(binding)
        governed, _, remaining = _task_scope(task)

        async def maintain() -> Mapping[str, object]:
            async with asyncio.timeout(remaining()), _database(resources, "wb_upload") as database:
                result = await maintain_workbench_uploads(
                    governed,
                    paths,
                    database,
                    upload_root=Path(installation.upload_root),
                    inbox_root=paths.host_path(Path(KNOWLEDGE_INBOX_ROOT_PATH)),
                    maintenance_lock=Path(resources.upload_lock),
                    operation_lock=binding.operation_lock_path,
                    owner=binding.execution_identity,
                    pgdata=pgdata,
                    purge=not observe,
                    budget=remaining,
                )
                remaining()
                return asdict(result)

        return asyncio.run(maintain())

    def core(
        self,
        binding: BoundApplicationRuntimeV1,
        task: OneShotTaskInputV1,
        observation: Mapping[str, object],
        raw_logs: BinaryIO | None,
        producer: Mapping[str, object] | None,
    ) -> Mapping[str, object]:
        installation, resources, pgdata = _resources(binding)
        governed, window, remaining = _task_scope(task)
        external = verify_workbench_container_observation(
            observation,
            raw_logs,
            installation,
            str(binding.upload_device),
            str(binding.upload_inode),
        )
        if (
            external.outbox_ref,
            external.task_input_digest,
            external.installation_digest,
            external.storage_instance,
        ) != (task.outbox_ref, task.input_digest, binding.installation_digest, installation.storage_instance):
            raise ValueError("application_maintenance_observation_changed")
        for observed, identifier, digest in (
            (external.backend, installation.backend_container_id, installation.backend_configuration_digest),
            (external.gateway, installation.gateway_container_id, installation.gateway_configuration_digest),
        ):
            if not isinstance(observed, ApplicationRuntimeContainerInventoryV1) or (
                observed.container_id,
                observed.configuration_digest,
            ) != (identifier, digest):
                raise ValueError("application_maintenance_original_container_changed")
        prior = ApplicationPostgresDeletionResultV1.from_object(producer) if producer is not None else None
        core = resources.core

        async def maintain() -> Mapping[str, object]:
            async with (
                asyncio.timeout(remaining()),
                _database(resources, "app_core") as database,
                BoundedBlockingIoRunner(max_workers=1, max_pending_operations=0) as runner,
            ):
                maintenance = PostgresApplicationKnowledgeMaintenance(
                    database,
                    external_observation=external,
                    physical=PostgresPhysicalErasure(database, pgdata, runner),
                    storage=ApplicationMaintenanceStorageV1(
                        binding.operation_lock_path, binding.volume_path, 0, core.lock_gid, APPLICATION_STATE_FILE_NAMES
                    ),
                    revocation_ledger=Path(core.revocation_ledger),
                    key_file=Path(core.governance_key_file),
                    runner=runner,
                )
                result = (
                    await maintenance.execute(governed, due_at=window.expires_at)
                    if prior is None
                    else await maintenance.observe(governed, due_at=window.expires_at, result=prior)
                )
                remaining()
                return result.to_object()

        return asyncio.run(maintain())
