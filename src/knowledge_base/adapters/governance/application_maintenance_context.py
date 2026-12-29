"""把安装、实际服务身份和存储绑定密封进原任务上下文，并分别执行维护与独立宿主观察。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Protocol

from agent_contracts.deployment.container_application import (
    ContainerApplicationRuntimeBindingV4,
    WorkbenchContainerBindingV1,
    parse_container_application_binding_v1,
)
from agent_contracts.deployment.native_application import (
    NativeApplicationProcessesV1,
    NativeApplicationProcessV1,
    NativeApplicationRuntimeBindingV1,
    application_context_field_names_v1,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.retained_streams import MAX_OBSERVATION_HEADER_BYTES
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.governance.application_binding import BoundApplicationRuntimeV1
from knowledge_base.adapters.governance.application_lifecycle import (
    ApplicationContainerIdentityV1,
    ApplicationContainersV1,
    ApplicationProcessesV1,
    inspect_bound_application_v1,
)
from knowledge_base.adapters.governance.application_log_inventory import read_application_log_inventory_v1
from knowledge_base.adapters.governance.native_application_control import native_request_v1, require_native_identity_v1
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.governance.governed_deletion import GovernedApplicationDeletionBindingV1
from runtime_control.docker import PosixBoundedDockerExecutorV1


class WorkbenchDataOwnerV1(Protocol):
    """工作台数据所有者仅消费原义务；宿主路径、数据库角色和操作范围由安装绑定决定。"""

    def uploads(self, binding: BoundApplicationRuntimeV1, task: OneShotTaskInputV1, paths: DeploymentPathsV1,
                *, observe: bool) -> Mapping[str, object]: ...

    def core(self, binding: BoundApplicationRuntimeV1, task: OneShotTaskInputV1,
             observation: Mapping[str, object], raw_logs: BinaryIO | None,
             producer: Mapping[str, object] | None) -> Mapping[str, object]: ...


def read_application_context_v1(value: Mapping[str, object]) -> Mapping[str, object]:
    """从完整恢复上下文提取同一安装对应的三个字段；缺失不会变成空绑定。"""
    return {name: value[name] for name in application_context_field_names_v1(value)}


@dataclass(frozen=True, slots=True)
class ApplicationStorageBindingV1:
    """原维护上下文固定的存储代次、卷、运维锁及可选上传目录身份。"""

    generation_ref: str
    instance_ref: str
    volume_device: str
    volume_inode: str
    operation_lock_device: str
    operation_lock_inode: str
    upload_device: str | None = None
    upload_inode: str | None = None

    @classmethod
    def from_object(cls, value: object, *, uploads: bool) -> ApplicationStorageBindingV1:
        """按安装形态读取固定字段，拒绝缺失身份或隐式类型转换。"""
        expected = {field.name for field in fields(cls)}
        if not uploads:
            expected -= {"upload_device", "upload_inode"}
        if not isinstance(value, Mapping) or set(value) != expected:
            raise ValueError("application_maintenance_storage_binding_invalid")
        strings: dict[str, str] = {}
        for name, member in value.items():
            if not isinstance(member, str):
                raise ValueError("application_maintenance_storage_binding_invalid")
            strings[name] = member
        return cls(
            strings["generation_ref"], strings["instance_ref"], strings["volume_device"], strings["volume_inode"],
            strings["operation_lock_device"], strings["operation_lock_inode"],
            strings.get("upload_device"), strings.get("upload_inode"),
        )

    def to_object(self) -> dict[str, object]:
        """保留存储身份的字符串表示；工作台另登记实际上传目录的设备号和 inode。"""
        return {name: value for name, value in asdict(self).items() if value is not None}


@dataclass(frozen=True, slots=True)
class ApplicationMaintenanceContextV1:
    """同一原安装的不可变存储与进程身份；实际存活状态仍由宿主独立回读。"""

    installation: ContainerApplicationRuntimeBindingV4 | WorkbenchContainerBindingV1 | NativeApplicationRuntimeBindingV1
    storage: ApplicationStorageBindingV1
    processes: ApplicationProcessesV1

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> ApplicationMaintenanceContextV1:
        """一次解析原上下文的三组身份，并核对进程配置与原安装声明。"""
        if set(value) != application_context_field_names_v1(value):
            raise ValueError("application_context_fields_invalid")
        runtime = value["application_runtime_binding"]
        if not isinstance(runtime, Mapping):
            raise ValueError("application_context_runtime_invalid")
        native = runtime.get("runtime_kind") == "systemd"
        installation = (NativeApplicationRuntimeBindingV1.from_object(runtime) if native
                        else parse_container_application_binding_v1(runtime))
        storage = ApplicationStorageBindingV1.from_object(value["application_storage_binding"], uploads=not isinstance(
            installation, ContainerApplicationRuntimeBindingV4,
        ))
        digest = "sha256:" + hashlib.sha256(installation.canonical_bytes()).hexdigest()
        if isinstance(installation, NativeApplicationRuntimeBindingV1):
            rows = value["application_service_binding"]
            if not isinstance(rows, Mapping) or set(rows) != {"backend", "gateway"}:
                raise ValueError("application_context_services_invalid")
            services: dict[str, NativeApplicationProcessV1] = {}
            for name in ("backend", "gateway"):
                row = rows[name]
                if not isinstance(row, Mapping) or "status" in row or "process_id" in row:
                    raise ValueError("application_context_service_invalid")
                services[name] = NativeApplicationProcessV1.from_object({**row, "status": "exited", "process_id": 0})
                registered = next(item for item in installation.services if item.service_code == name)
                if (services[name].service_unit != registered.unit_name
                        or services[name].invocation_id in {"", "0" * 32}
                        or services[name].configuration_digest != installation.service_configuration_digest(name)):
                    raise ValueError("application_context_service_identity_changed")
            processes: ApplicationProcessesV1 = NativeApplicationProcessesV1(
                digest, services["backend"], services["gateway"],
            )
        else:
            rows = value["application_container_binding"]
            if not isinstance(rows, Mapping) or set(rows) != {"backend", "gateway"}:
                raise ValueError("application_context_containers_invalid")
            containers: dict[str, ApplicationContainerIdentityV1] = {}
            expected = {field.name for field in fields(ApplicationContainerIdentityV1)} - {"status", "process_id"}
            for name in ("backend", "gateway"):
                row = rows[name]
                if (not isinstance(row, Mapping) or set(row) != expected
                        or any(not isinstance(member, str) for member in row.values()) or row["service_code"] != name
                        or row["log_driver"] != "local"
                        or re.fullmatch(r"[0-9a-f]{64}", str(row["container_id"])) is None
                        or any(re.fullmatch(r"sha256:[0-9a-f]{64}", str(row[key])) is None
                               for key in ("image_id", "configuration_digest"))):
                    raise ValueError("application_context_container_invalid")
                containers[name] = ApplicationContainerIdentityV1(
                    name, str(row["container_id"]), str(row["image_id"]), str(row["configuration_digest"]),
                    "exited", 0, "local",
                )
            if (containers["backend"].container_id != installation.backend_container_id
                    or containers["backend"].image_id != installation.backend_image_id
                    or containers["gateway"].container_id != installation.gateway_container_id
                    or containers["backend"].configuration_digest != installation.backend_configuration_digest
                    or containers["gateway"].configuration_digest != installation.gateway_configuration_digest):
                raise ValueError("application_context_original_binding_changed")
            processes = ApplicationContainersV1(digest, containers["backend"], containers["gateway"])
        return cls(installation, storage, processes)

    def process_record(self, name: str) -> dict[str, object]:
        """返回原进程的密封配置字段，不把恢复时未知的状态和 PID 当作事实。"""
        process = {"backend": self.processes.backend, "gateway": self.processes.gateway}[name]
        return {key: value for key, value in asdict(process).items() if key not in {"status", "process_id"}}

    def to_object(self) -> dict[str, object]:
        """保持原 producer-context 三个字段及其规范字节不变。"""
        member = ("application_service_binding" if isinstance(self.processes, NativeApplicationProcessesV1)
                  else "application_container_binding")
        return {
            "application_runtime_binding": self.installation.to_object(),
            "application_storage_binding": self.storage.to_object(),
            member: {name: self.process_record(name) for name in ("backend", "gateway")},
        }


def application_producer_context_v1(
    binding: BoundApplicationRuntimeV1, containers: ApplicationProcessesV1,
) -> Mapping[str, object]:
    """从仍持有的原安装、存储描述符和实际进程配置形成原任务的恢复字段。"""
    if containers.installation_digest != binding.installation_digest:
        raise ValueError("application_context_installation_changed")
    if not isinstance(binding.installation, ContainerApplicationRuntimeBindingV4) and (
        binding.upload_device is None or binding.upload_inode is None
    ):
        raise ValueError("application_maintenance_upload_binding_missing")
    storage = ApplicationStorageBindingV1(
        binding.generation.generation_ref, binding.generation.instance_ref,
        str(binding.volume_device), str(binding.volume_inode), str(binding.lock_device), str(binding.lock_inode),
        str(binding.upload_device) if binding.upload_device is not None else None,
        str(binding.upload_inode) if binding.upload_inode is not None else None,
    )
    return ApplicationMaintenanceContextV1(binding.installation, storage, containers).to_object()


def require_application_producer_context_v1(
    value: Mapping[str, object], *, binding: BoundApplicationRuntimeV1,
) -> ApplicationProcessesV1:
    """逐字节核对原安装及存储后交付原进程配置，实际状态须继续独立回读。"""
    context = ApplicationMaintenanceContextV1.from_object(value)
    expected = application_producer_context_v1(binding, context.processes)
    if canonical_json_bytes_v1(expected) != canonical_json_bytes_v1(value):
        raise ValueError("application_context_original_binding_changed")
    return context.processes


def observe_application_external_inventory_v1(
    task_input: OneShotTaskInputV1, *, binding: BoundApplicationRuntimeV1,
    original_context: Mapping[str, object], deployment_paths: DeploymentPathsV1,
    docker: PosixBoundedDockerExecutorV1, observed_at: datetime,
    producer_result: Mapping[str, object] | None = None, retained_file: BinaryIO | None = None,
    workbench_owner: WorkbenchDataOwnerV1 | None = None,
) -> Mapping[str, object]:
    """先核原两个运行实例，完整读取 retained logs，再重新 inspect，形成实际本次宿主观察。

    参数:
        task_input（OneShotTaskInputV1）表示实际已领取且密封的原应用删除义务。
        binding（BoundApplicationRuntimeV1）表示仍持同安装、代次和卷的稳定文件描述符。
        original_context（Mapping[str, object]）表示原 producer-context 已密封的三个应用字段。
        deployment_paths（DeploymentPathsV1）表示同 run 的受信路径能力。
        docker（PosixBoundedDockerExecutorV1）表示既有本机有界执行器。
        observed_at（datetime）表示本次宿主实际观察开始时间，用于严格新鲜度核验。

    返回:
        Mapping[str, object]: 原任务、原卷、运行身份与完整日志原流；内容尚未由应用独立核验。
    """
    governed = GovernedApplicationDeletionBindingV1.from_task_input(task_input)
    if (observed_at.utcoffset() != timedelta(0)
            or Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip() != task_input.host_boot_id):
        raise ValueError("application_external_time_invalid")
    expected = require_application_producer_context_v1(original_context, binding=binding)
    before = inspect_bound_application_v1(binding, deployment_paths=deployment_paths, docker=docker)
    if isinstance(expected, NativeApplicationProcessesV1):
        if not isinstance(before, NativeApplicationProcessesV1):
            raise ValueError("application_runtime_kind_changed")
        require_native_identity_v1(expected, before, status="running")
        result_native = native_request_v1(binding, "inventory", payload={
            "task_input": json.loads(task_input.canonical_bytes),
            "original_processes": original_context["application_service_binding"],
        })
        if set(result_native) != {"observation"} or not isinstance(result_native["observation"], Mapping):
            raise ValueError("application_native_inventory_invalid")
        core = native_request_v1(
            binding, "purge-core" if producer_result is None else "observe-core", payload={
                "task_input": json.loads(task_input.canonical_bytes),
                "original_processes": original_context["application_service_binding"],
                "external_observation": result_native["observation"],
                "producer_result": producer_result,
            }, seconds=300,
        )
        if (set(core) != {"observation", "core"} or not isinstance(core["core"], Mapping)
                or not isinstance(core["observation"], Mapping)):
            raise ValueError("application_postgres_maintenance_result_invalid")
        after_native = inspect_bound_application_v1(binding, deployment_paths=deployment_paths, docker=docker)
        if not isinstance(after_native, NativeApplicationProcessesV1):
            raise ValueError("application_runtime_kind_changed")
        require_native_identity_v1(before, after_native, status="running")
        return core
    if not isinstance(before, ApplicationContainersV1):
        raise ValueError("application_runtime_kind_changed")
    _require_running(expected, before)
    if retained_file is None:
        raise ValueError("application_retained_log_destination_missing")
    workbench = isinstance(binding.installation, WorkbenchContainerBindingV1)
    staging = None
    if workbench:
        if workbench_owner is None:
            raise ValueError("workbench_maintenance_owner_unavailable")
        staging = workbench_owner.uploads(binding, task_input, deployment_paths, observe=producer_result is not None)
    inventories: dict[str, object] = {}
    lengths: dict[str, dict[str, int]] = {}
    for container in (before.backend, before.gateway):
        logs, lengths[container.service_code] = read_application_log_inventory_v1(
            container, docker=docker, destination=retained_file,
        )
        inventories[container.service_code] = {
            "service_code": container.service_code, "container_id": container.container_id,
            "image_id": container.image_id, "configuration_digest": container.configuration_digest,
            "log_content_digest": logs.content_digest, "log_byte_count": logs.byte_count,
            "log_record_count": logs.record_count, "state": "running", "process_id": container.process_id,
            "log_validation": "complete_raw_logs_only",
        }
    after = inspect_bound_application_v1(binding, deployment_paths=deployment_paths, docker=docker)
    if not isinstance(after, ApplicationContainersV1):
        raise ValueError("application_runtime_kind_changed")
    _require_running(before, after)
    if Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip() != task_input.host_boot_id:
        raise ValueError("application_external_host_boot_changed")
    observation = {
        "outbox_ref": task_input.outbox_ref, "task_input_digest": task_input.input_digest,
        "obligation_ref": governed.obligation_ref, "installation_digest": binding.installation_digest,
        "host_boot_id": task_input.host_boot_id,
        "storage_generation": binding.generation.generation_ref, "storage_instance": binding.generation.instance_ref,
        "volume_device": str(binding.volume_device), "volume_inode": str(binding.volume_inode),
        **inventories, "observed_at": observed_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        **({"staging": staging} if staging is not None else {}),
    }
    framed: dict[str, object] = {"observation": observation, "retained_lengths": lengths}
    result = framed
    payload = {"task_input": json.loads(task_input.canonical_bytes), "external_observation": framed,
               "producer_result": producer_result}
    if retained_file.tell() <= MAX_OBSERVATION_HEADER_BYTES:
        retained_file.seek(0)
        raw = {
            service: {channel: retained_file.read(sizes[channel]).decode("utf-8") for channel in ("stderr", "stdout")}
            for service, sizes in lengths.items()
        }
        compact = {"observation": observation, "retained_logs": raw}
        envelope = {"installation_digest": binding.installation_digest, "seconds": 300,
                    "payload": {**payload, "external_observation": compact}}
        if len(canonical_json_bytes_v1(envelope)) <= MAX_OBSERVATION_HEADER_BYTES:
            result = compact
    payload["external_observation"] = result
    retained_file.seek(0)
    stream = retained_file if result is framed else None
    if workbench and workbench_owner is not None:
        core = {"core": workbench_owner.core(binding, task_input, result, stream, producer_result)}
    else:
        core = native_request_v1(
            binding, "purge-core" if producer_result is None else "observe-core", payload=payload,
            seconds=300, retained_file=stream,
        )
    if set(core) != {"core"} or not isinstance(core["core"], Mapping):
        raise ValueError("application_postgres_maintenance_result_invalid")
    final = inspect_bound_application_v1(binding, deployment_paths=deployment_paths, docker=docker)
    if not isinstance(final, ApplicationContainersV1):
        raise ValueError("application_runtime_kind_changed")
    _require_running(after, final)
    document = {**result, "core": core["core"]}
    if result is not framed and len(canonical_json_bytes_v1(document)) > MAX_OBSERVATION_HEADER_BYTES:
        return {**framed, "core": core["core"]}
    return document


def _require_running(expected: ApplicationContainersV1, observed: ApplicationContainersV1) -> None:
    """生命周期回读不可用、原配置换绑或未运行时均保留原上下文。"""
    from dataclasses import replace

    if observed.backend.status != "running" or observed.gateway.status != "running":
        raise ValueError("application_external_container_state_changed")
    def normalized(value: ApplicationContainersV1) -> ApplicationContainersV1:
        """绑定记录省略 PID；运行期间的 PID 另在前后实际观察间逐项比较。"""
        return replace(value, backend=replace(value.backend, status="exited", process_id=0),
                       gateway=replace(value.gateway, status="exited", process_id=0))
    if normalized(observed) != normalized(expected) or (
        expected.backend.status == "running" and observed != expected
    ):
        raise ValueError("application_external_container_state_changed")
