"""执行原生工作台的上传、回答清理和独立回读，复用宿主已核实的安装与任务绑定。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.deployment.native_application import (
    NativeApplicationProcessV1,
    NativeApplicationRuntimeBindingV1,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.composition.workbench.installation import WorkbenchInstallation
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.storage.postgres_erasure import ErasureFilesystem, PostgresPhysicalErasure
from deploy.workbench_host.application_database import open_maintenance_database, require_maintenance_files
from deploy.workbench_host.native_logs import read_native_log_inventory_v1
from deploy.workbench_host.native_services import inspect_services_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.governance.application_binding import (
    BoundApplicationRuntimeV1,
)
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1, parse_one_shot_task_input_v1
from knowledge_base.domain.governance.governed_deletion import (
    ApplicationMaintenanceWindowV1,
    GovernedApplicationDeletionBindingV1,
)
from lyraflock_server.upload_erasure import maintain_workbench_uploads


def application_task_v1(
    payload: object,
) -> tuple[
    OneShotTaskInputV1,
    ApplicationKnowledgeDeletionBindingV1,
]:
    """维护只能消费密封原任务与原截止，业务输入不能声明路径或提供清理结果。"""
    if not isinstance(payload, Mapping) or "task_input" not in payload:
        raise ValueError("workbench_maintenance_task_missing")
    task = parse_one_shot_task_input_v1(canonical_json_bytes_v1(payload["task_input"]))
    window = ApplicationMaintenanceWindowV1.from_task_input(task)
    window.remaining_seconds_at(
        datetime.now(UTC),
        time.clock_gettime_ns(time.CLOCK_BOOTTIME),
        Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
    )
    governed = GovernedApplicationDeletionBindingV1.from_task_input(task)
    return task, ApplicationKnowledgeDeletionBindingV1(**asdict(governed))


async def inventory_v1(
    binding: BoundApplicationRuntimeV1,
    installation: WorkbenchInstallation,
    paths: DeploymentPathsV1,
    *,
    payload: object,
    purge: bool,
    budget: Callable[[], float],
) -> dict[str, object]:
    """生产者删除原导入包及上传副本；独立观察者重读两处存储和原运行实例。"""
    native = binding.installation
    if not isinstance(native, NativeApplicationRuntimeBindingV1) or not isinstance(payload, Mapping):
        raise ValueError("workbench_maintenance_payload_invalid")
    if set(payload) != {"task_input", "original_processes"}:
        raise ValueError("workbench_maintenance_payload_invalid")
    original = payload["original_processes"]
    if not isinstance(original, Mapping) or set(original) != {"backend", "gateway"}:
        raise ValueError("workbench_maintenance_original_services_invalid")
    task, governed = application_task_v1(payload)
    before = inspect_services_v1(binding, installation=installation, budget=budget)
    for name, row in before.items():
        if not isinstance(row, Mapping) or row["status"] != "running":
            raise ValueError("workbench_maintenance_requires_running_services")
        expected = original[name]
        if not isinstance(expected, Mapping) or set(expected) != {
            "service_code",
            "service_unit",
            "invocation_id",
            "configuration_digest",
        }:
            raise ValueError("workbench_maintenance_original_services_invalid")
        for key in ("service_code", "service_unit", "invocation_id", "configuration_digest"):
            if expected[key] != row[key]:
                raise ValueError("workbench_maintenance_original_services_changed")
        identity = NativeApplicationProcessV1.from_object({**expected, "status": "exited", "process_id": 0})
        if not identity.invocation_id or identity.invocation_id == "0" * 32:
            raise ValueError("workbench_maintenance_original_invocation_missing")
    resources = installation.application_instance_resources
    require_maintenance_files(installation)
    async with open_maintenance_database(installation, "wb_upload") as database:
        staging = await maintain_workbench_uploads(
            governed, paths, database, upload_root=Path(native.upload_root),
            inbox_root=installation.knowledge_inbox_root,
            maintenance_lock=resources.upload_cleanup_lock, operation_lock=Path(native.operation_lock_path),
            owner=(native.services[0].uid, native.services[0].gid),
            pgdata=ErasureFilesystem(resources.postgres_data_root, resources.postgres_data_device,
                                     resources.postgres_data_inode),
            purge=purge, budget=budget,
        )
    if purge:
        return {"staging": asdict(staging)}
    services: dict[str, object] = {}
    for service in native.services:
        logs = read_native_log_inventory_v1(service, installation=installation, budget=budget)
        expected = original[service.service_code]
        assert isinstance(expected, Mapping)
        process = before[service.service_code]
        assert isinstance(process, Mapping)
        services[service.service_code] = {
            **expected,
            "log_content_digest": logs.content_digest,
            "log_byte_count": logs.byte_count,
            "log_record_count": logs.record_count,
            "state": "running",
            "process_id": process["process_id"],
            "log_validation": "complete_registered_metadata_only",
        }
    if inspect_services_v1(binding, installation=installation, budget=budget) != before:
        raise ValueError("workbench_maintenance_service_state_changed")
    now = datetime.now(UTC)
    application_task_v1(payload)
    return {
        "observation": {
            "outbox_ref": task.outbox_ref,
            "task_input_digest": task.input_digest,
            "obligation_ref": governed.obligation_ref,
            "installation_digest": binding.installation_digest,
            "host_boot_id": task.host_boot_id,
            "storage_generation": native.storage_generation,
            "storage_instance": native.storage_instance,
            "volume_device": str(binding.volume_device),
            "volume_inode": str(binding.volume_inode),
            **services,
            "staging": asdict(staging),
            "observed_at": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        }
    }


async def core_inventory_v1(
    binding: BoundApplicationRuntimeV1,
    installation: WorkbenchInstallation,
    paths: DeploymentPathsV1,
    *,
    payload: object,
    observe: bool,
    budget: Callable[[], float],
) -> dict[str, object]:
    """固定原义务触发宿主 PG 清理；重新观察外部副本，业务输入不能指定 SQL、路径或凭据。"""
    from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
    from app.application.conversation.knowledge_external_inventory import ApplicationExternalDeletionObservationV1
    from app.infrastructure.storage.knowledge_deletion import (
        ApplicationMaintenanceStorageV1,
        PostgresApplicationKnowledgeMaintenance,
    )

    if not isinstance(payload, Mapping) or set(payload) != {
        "task_input",
        "original_processes",
        "external_observation",
        "producer_result",
    }:
        raise ValueError("workbench_core_maintenance_payload_invalid")
    if not isinstance(payload["external_observation"], Mapping):
        raise ValueError("workbench_core_maintenance_observation_missing")
    producer = payload["producer_result"]
    if observe:
        if not isinstance(producer, Mapping):
            raise ValueError("workbench_core_maintenance_producer_missing")
        prior = ApplicationPostgresDeletionResultV1.from_object(producer)
    else:
        if producer is not None:
            raise ValueError("workbench_core_maintenance_producer_forbidden")
        prior = None
    task, governed = application_task_v1(payload)
    expected = ApplicationExternalDeletionObservationV1.from_object(payload["external_observation"])
    inventory = await inventory_v1(
        binding,
        installation,
        paths,
        payload={"task_input": payload["task_input"], "original_processes": payload["original_processes"]},
        purge=False,
        budget=budget,
    )
    observation = inventory.get("observation")
    if not isinstance(observation, Mapping):
        raise ValueError("workbench_core_maintenance_observation_missing")
    current = ApplicationExternalDeletionObservationV1.from_object(observation)
    if current.stable_inventory() != expected.stable_inventory():
        raise ValueError("workbench_core_maintenance_external_changed")
    native = binding.installation
    if not isinstance(native, NativeApplicationRuntimeBindingV1):
        raise ValueError("workbench_native_installation_required")
    resources = installation.application_instance_resources
    # 核对 root 治理目录及密钥文件，并确认其密钥材料与应用删除账本使用的密钥一致。
    require_maintenance_files(installation)
    backend = next(service for service in native.services if service.service_code == "backend")
    async with (
        BoundedBlockingIoRunner(
            max_workers=1, max_pending_operations=0, thread_name_prefix="workbench-pg-maintenance"
        ) as runner,
        asyncio.timeout(budget()),
        open_maintenance_database(installation, "app_core") as database,
    ):
        physical = PostgresPhysicalErasure(
            database,
            ErasureFilesystem(
                resources.postgres_data_root,
                resources.postgres_data_device,
                resources.postgres_data_inode,
            ),
            runner,
        )
        maintenance = PostgresApplicationKnowledgeMaintenance(
            database,
            external_observation=current,
            storage=ApplicationMaintenanceStorageV1(
                Path(native.operation_lock_path), Path(native.state_root), 0, backend.gid, native.state_file_names
            ),
            physical=physical,
            revocation_ledger=resources.revocation_ledger,
            key_file=resources.governance_key_file,
            runner=runner,
        )
        due_at = ApplicationMaintenanceWindowV1.from_task_input(task).expires_at
        result = (
            await maintenance.execute(governed, due_at=due_at)
            if prior is None
            else await maintenance.observe(governed, due_at=due_at, result=prior)
        )
        application_task_v1(payload)
        budget()
        return {"observation": observation, "core": result.to_object()}
