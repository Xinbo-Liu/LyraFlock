"""为固定删除入口装配应用证据核验，沿原义务比对宿主观察和分阶段清理结果。"""

import io
import os
import stat
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.deployment.container_application import WorkbenchContainerBindingV1
from agent_contracts.deployment.native_application import NativeApplicationRuntimeBindingV1
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_APPLICATION_ROOT,
    LOCAL_STATE_PATH,
    OPERATION_LOCK_RUNTIME_TARGET,
    RUNTIME_UID,
)
from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from agent_contracts.observability.retained_streams import read_observation_header
from knowledge_base.adapters.governance.application_maintenance_context import (
    ApplicationMaintenanceContextV1,
    read_application_context_v1,
)
from knowledge_base.domain.governance.governed_deletion import (
    ApplicationMaintenanceWindowV1,
    GovernedApplicationDeletionBindingV1,
)
from knowledge_base.ports.application_maintenance import ApplicationMaintenanceInputV1
from knowledge_base.workers import deletion_once


def run_application_knowledge_deletion_v1(
    request: ApplicationMaintenanceInputV1,
) -> ApplicationPostgresDeletionResultV1:
    """核验原密封上下文、独立日志观察及分阶段清理结果，交付同一义务的完整证明。"""
    # 应用状态与日志能力只在应用目标执行时装配；其他删除目标不加载会话存储。
    from app.application.conversation.knowledge_external_inventory import (
        ApplicationExternalDeletionObservationV1,
        ApplicationRuntimeContainerInventoryV1,
        ApplicationRuntimeServiceInventoryV1,
    )
    from app.application.conversation.knowledge_log_inventory import verify_application_external_log_observation_v1

    task_input = request.task
    context = ApplicationMaintenanceContextV1.from_object(read_application_context_v1(
        decode_canonical_json_object_v1(request.producer_context, field_name="application producer context"),
    ))
    raw = request.external_observation
    stream = io.BytesIO(raw) if isinstance(raw, bytes) else raw
    external_observation, framed = read_observation_header(stream)
    governed = GovernedApplicationDeletionBindingV1.from_task_input(task_input)
    window = ApplicationMaintenanceWindowV1.from_task_input(task_input)
    due_at = window.expires_at

    def require_maintenance_window() -> None:
        """生产者及新 observer 都沿原领取双时钟截止，不能按新进程重开维护窗口。"""
        now, boot = datetime.now(UTC), time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        window.remaining_seconds_at(
            now, boot, Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
        )

    require_maintenance_window()
    installation, storage = context.installation, context.storage
    if isinstance(installation, NativeApplicationRuntimeBindingV1):
        observation = external_observation.get("observation")
        if framed or set(external_observation) != {"observation", "core"} or not isinstance(observation, Mapping):
            raise KnowledgeContractError("application_native_observation_invalid")
        # 原生日志格式属于工作台安装程序；宿主 producer/observer 分别执行该程序后密封结果。
        # 本进程仍核对完整安装、原任务、原启动和上传目录身份，不把外部成功布尔当作证明。
        external = ApplicationExternalDeletionObservationV1.from_object(observation)
        if (external.staging is None or (external.staging.root_device, external.staging.root_inode)
                != (storage.upload_device, storage.upload_inode)):
            raise KnowledgeContractError("application_native_staging_changed")
    elif isinstance(installation, WorkbenchContainerBindingV1):
        from app.composition.workbench.retained_logs import verify_workbench_container_observation
        external = verify_workbench_container_observation(
            {key: value for key, value in external_observation.items() if key != "core"},
            stream if framed else None, installation, storage.upload_device, storage.upload_inode,
        )
    else:
        external = verify_application_external_log_observation_v1(
            {key: value for key, value in external_observation.items() if key != "core"}, stream if framed else None,
        )
    for name, observed in (("backend", external.backend), ("gateway", external.gateway)):
        if isinstance(installation, NativeApplicationRuntimeBindingV1):
            if not isinstance(observed, ApplicationRuntimeServiceInventoryV1):
                raise KnowledgeContractError("application_maintenance_original_service_changed")
            expected_process = {"service_code": name, "service_unit": observed.service_unit,
                                  "invocation_id": observed.invocation_id,
                                  "configuration_digest": observed.configuration_digest}
        else:
            if not isinstance(observed, ApplicationRuntimeContainerInventoryV1):
                raise KnowledgeContractError("application_maintenance_original_container_changed")
            expected_process = {
                "service_code": name, "container_id": observed.container_id, "image_id": observed.image_id,
                "configuration_digest": observed.configuration_digest, "log_driver": "local",
            }
        if canonical_json_bytes_v1(context.process_record(name)) != canonical_json_bytes_v1(expected_process):
            raise KnowledgeContractError("application_maintenance_original_process_changed")
    if ((storage.generation_ref, storage.instance_ref, storage.volume_device, storage.volume_inode)
            != (external.storage_generation, external.storage_instance, external.volume_device, external.volume_inode)):
        raise KnowledgeContractError("application_maintenance_storage_binding_invalid")
    lock = Path(OPERATION_LOCK_RUNTIME_TARGET).stat(follow_symlinks=False)
    if (not stat.S_ISREG(lock.st_mode) or lock.st_nlink != 1
            or (str(lock.st_dev), str(lock.st_ino))
            != (storage.operation_lock_device, storage.operation_lock_inode)):
        raise KnowledgeContractError("application_maintenance_operation_lock_changed")
    if (external.outbox_ref != task_input.outbox_ref or external.task_input_digest != task_input.input_digest
            or external.obligation_ref != governed.obligation_ref or external.host_boot_id != task_input.host_boot_id
            or external.installation_digest != context.processes.installation_digest):
        raise KnowledgeContractError("application_maintenance_task_binding_invalid")
    # 安装绑定的状态目录是宿主挂载来源；一次性工作器只通过固定容器目标访问原卷。
    runtime_uid = (installation.services[0].uid
                   if isinstance(installation, NativeApplicationRuntimeBindingV1) else RUNTIME_UID)
    root = Path(CONTAINER_APPLICATION_ROOT / LOCAL_STATE_PATH)
    actual = root.stat(follow_symlinks=False)
    if (not stat.S_ISDIR(actual.st_mode) or os.geteuid() != runtime_uid
            or (str(actual.st_dev), str(actual.st_ino)) != (external.volume_device, external.volume_inode)):
        raise KnowledgeContractError("application_maintenance_volume_binding_invalid")
    # 宿主在原任务窗口内分别执行与观察；工作器核验密封证明，不持 PostgreSQL 凭据或数据目录。
    core = external_observation.get("core")
    if not isinstance(core, Mapping):
        raise KnowledgeContractError("application_postgres_host_result_missing")
    result = ApplicationPostgresDeletionResultV1.from_object(core)
    result.verify_for(governed, due_at)
    if request.producer_result is not None:
        producer = ApplicationPostgresDeletionResultV1.from_object(decode_canonical_json_object_v1(
            request.producer_result, field_name="application producer result",
        ))
        producer.verify_for(governed, due_at)
        names = (
            "application_database_identity_digest", "cleanup_revision", "logical_record_inventory_digest",
            "relation_rewrite_inventory_digest", "physical_inventory_digest", "wal_retired_through",
            "external_record_inventory_digest",
        )
        if (any(getattr(result, name) != getattr(producer, name) for name in names)
                or result.completed_at < producer.completed_at
                or result.new_backup_safe_after < producer.new_backup_safe_after):
            raise KnowledgeContractError("application_deletion_observer_identity_mismatch")
    require_maintenance_window()
    return result


def main() -> int:
    """为固定删除入口注入唯一应用维护实现，任务分派和结果发布仍由原工作器负责。

    返回:
        int: 原工作器的成功或失败退出码，不修改其任务及结果身份。
    """
    return deletion_once.main(application_maintenance=run_application_knowledge_deletion_v1)


if __name__ == "__main__":
    raise SystemExit(main())
