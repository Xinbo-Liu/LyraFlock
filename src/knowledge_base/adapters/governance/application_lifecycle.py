"""只读核对本次安装的 backend/gateway 完整配置与实际运行身份。"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from agent_contracts.deployment.container_application import (
    ContainerApplicationRuntimeBindingV4,
    WorkbenchContainerBindingV1,
    application_container_configuration_digest_v1,
)
from agent_contracts.deployment.native_application import (
    NativeApplicationProcessesV1,
    NativeApplicationRuntimeBindingV1,
)
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_APPLICATION_ROOT,
    ISOLATED_KNOWLEDGE_RUN_LABEL,
    LOCAL_BACKUP_PATH,
    LOCAL_STATE_PATH,
    OPERATION_LOCK_RUNTIME_TARGET,
)
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.governance.application_binding import BoundApplicationRuntimeV1
from knowledge_base.adapters.governance.native_application_control import (
    inspect_native_application_v1,
)
from runtime_control.docker import PosixBoundedDockerExecutorV1

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_FULL_ID = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class ApplicationContainerIdentityV1:
    """本次真实 inspect 的稳定配置摘要与当前生命周期；本对象不授予停启能力。"""

    service_code: str
    container_id: str
    image_id: str
    configuration_digest: str
    status: str
    process_id: int
    log_driver: str


@dataclass(frozen=True, slots=True)
class ApplicationContainersV1:
    """同时核对两个原完整 ID，不以同名 Compose service 代替安装身份。"""

    installation_digest: str
    backend: ApplicationContainerIdentityV1
    gateway: ApplicationContainerIdentityV1


ApplicationProcessesV1 = ApplicationContainersV1 | NativeApplicationProcessesV1


def inspect_bound_application_v1(
    binding: BoundApplicationRuntimeV1,
    *,
    deployment_paths: DeploymentPathsV1,
    docker: PosixBoundedDockerExecutorV1,
    remaining_seconds: Callable[[], int] = lambda: 30,
) -> ApplicationProcessesV1:
    """按安装形态核对应用与入口服务，分别返回容器身份或 systemd 单元及实际进程状态。

    参数:
        binding（BoundApplicationRuntimeV1）表示调用方仍持原安装、状态、卷和锁描述符的上下文。
        deployment_paths（DeploymentPathsV1）表示相同受信 run 的固定路径能力。
        docker（PosixBoundedDockerExecutorV1）表示容器形态使用的本机执行边界；原生形态调用已安装的固定助手。
        remaining_seconds（Callable[[], int]）表示本次生命周期剩余预算，普通只读观察每条最多 30 秒。

    返回:
        ApplicationProcessesV1: 两个已安装服务的稳定配置与生命周期，不执行生命周期变更。
    """
    deployment_paths.require_unchanged()
    installation = binding.installation
    if deployment_paths.run_ref != installation.deployment_run_ref:
        raise ValueError("application_container_run_mismatch")
    if isinstance(installation, NativeApplicationRuntimeBindingV1):
        return inspect_native_application_v1(binding, seconds=remaining_seconds())
    observations: dict[str, ApplicationContainerIdentityV1] = {}
    for service, container_id in (
        ("backend", installation.backend_container_id), ("gateway", installation.gateway_container_id),
    ):
        if _FULL_ID.fullmatch(container_id) is None:
            raise ValueError("application_container_id_invalid")
        compose_service = (installation.backend_service if service == "backend" else installation.gateway_service
                           ) if isinstance(installation, WorkbenchContainerBindingV1) else service
        listed = docker.run((
            os.fspath(docker.docker_binary_v1), "ps", "--all", "--no-trunc",
            "--filter", f"label=com.docker.compose.project={installation.compose_project}",
            "--filter", f"label=com.docker.compose.service={compose_service}", "--format", "{{.ID}}",
        ), remaining_seconds(), False)
        if listed.returncode != 0 or listed.stderr or listed.stdout.splitlines() != [container_id]:
            raise ValueError("application_container_consumer_set_mismatch")
        result = docker.run(
            (os.fspath(docker.docker_binary_v1), "inspect", container_id), remaining_seconds(), False,
        )
        if result.returncode != 0 or result.stderr:
            raise ValueError("application_container_inspection_unavailable")
        try:
            rows = json.loads(result.stdout)
        except (ValueError, TypeError):
            raise ValueError("application_container_inspection_invalid") from None
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise ValueError("application_container_inspection_invalid")
        observations[service] = verify_application_container_inspection(
            rows[0], installation, volume_path=binding.volume_path, operation_lock=binding.operation_lock_path,
            service=service, container_id=container_id,
        )
    deployment_paths.require_unchanged()
    return ApplicationContainersV1(binding.installation_digest, observations["backend"], observations["gateway"])


def verify_application_container_inspection(
    row: Mapping[str, object], installation: ContainerApplicationRuntimeBindingV4 | WorkbenchContainerBindingV1, *,
    volume_path: Path, operation_lock: Path,
    service: str, container_id: str,
) -> ApplicationContainerIdentityV1:
    """将实际容器绑定原发布配置及可写边界，只读资产和启动命令受同一配置摘要约束。"""
    config, host, state = (_mapping(row, name) for name in ("Config", "HostConfig", "State"))
    labels = _mapping(config, "Labels")
    compose_service = service
    if isinstance(installation, WorkbenchContainerBindingV1):
        compose_service = installation.backend_service if service == "backend" else installation.gateway_service
        if (labels.get("com.lyraflock.instance") != installation.storage_instance
                or labels.get(ISOLATED_KNOWLEDGE_RUN_LABEL) != installation.deployment_run_ref
                or labels.get("com.lyraflock.image.role") != ("workbench" if service == "backend" else "gateway")):
            raise ValueError("workbench_container_owner_mismatch")
    image_id = row.get("Image")
    if (
        row.get("Id") != container_id or not isinstance(image_id, str) or _DIGEST.fullmatch(image_id) is None
        or labels.get("com.docker.compose.project") != installation.compose_project
        or labels.get("com.docker.compose.service") != compose_service or config.get("User") != "10001:10001"
        or host.get("ReadonlyRootfs") is not True or host.get("Privileged") is not False
        or host.get("CapAdd") not in (None, []) or host.get("CapDrop") != ["ALL"]
        or host.get("SecurityOpt") not in (["no-new-privileges:true"], ["no-new-privileges"])
        or not isinstance(host.get("NetworkMode"), str)
        or str(host["NetworkMode"]) in {"host", "container"}
        or str(host["NetworkMode"]).startswith("container:")
    ):
        raise ValueError("application_container_profile_mismatch")
    if service == "backend" and (
        image_id != installation.backend_image_id
        or config.get("Image") != installation.backend_image_reference
        or config.get("WorkingDir") != str(CONTAINER_APPLICATION_ROOT)
    ):
        raise ValueError("application_backend_image_mismatch")
    _require_mounts(row, installation, volume_path=volume_path, operation_lock=operation_lock, service=service)
    if service == "backend" and host.get("PortBindings") not in ({}, None):
        raise ValueError("application_backend_port_forbidden")
    log = _mapping(host, "LogConfig")
    if log.get("Type") != "local" or not isinstance(log.get("Config"), Mapping):
        raise ValueError("application_log_driver_unregistered")
    # 轮转参数由原发布配置摘要约束；完整保留日志仍须独立读取，不能用大小配置代替清退证明。
    status, process_id = state.get("Status"), state.get("Pid")
    if (
        status not in {"running", "exited"} or type(process_id) is not int
        or (status == "running" and (state.get("Running") is not True or process_id <= 0))
        or (status == "exited" and (state.get("Running") is not False or process_id != 0))
        or state.get("Paused") is not False or state.get("Restarting") is not False
        or state.get("Dead") is not False
    ):
        raise ValueError("application_container_state_unverified")
    digest = application_container_configuration_digest_v1(row)
    expected_digest = (installation.backend_configuration_digest if service == "backend"
                       else installation.gateway_configuration_digest)
    if digest != expected_digest:
        raise ValueError("application_lifecycle_identity_changed")
    return ApplicationContainerIdentityV1(
        service, container_id, image_id,
        digest, str(status), process_id, "local",
    )


def _require_mounts(
    row: Mapping[str, object], installation: ContainerApplicationRuntimeBindingV4 | WorkbenchContainerBindingV1, *,
    volume_path: Path, operation_lock: Path,
    service: str,
) -> None:
    """可写卷和原锁来自安装根；完整只读挂载及启动命令由原配置摘要核对。"""
    mounts = row.get("Mounts")
    if not isinstance(mounts, list):
        raise ValueError("application_container_mounts_invalid")
    expected_writes = {}
    if service == "backend":
        if isinstance(installation, WorkbenchContainerBindingV1):
            expected_writes[str(CONTAINER_APPLICATION_ROOT / LOCAL_STATE_PATH)] = volume_path.parent
        else:
            expected_writes[str(CONTAINER_APPLICATION_ROOT / LOCAL_STATE_PATH)] = volume_path
            expected_writes[str(CONTAINER_APPLICATION_ROOT / LOCAL_BACKUP_PATH)] = (
                Path(installation.application_root) / LOCAL_BACKUP_PATH
            )
    observed_writes: dict[str, Path] = {}
    targets: set[str] = set()
    lock_seen = False
    for mount in mounts:
        if not isinstance(mount, Mapping):
            raise ValueError("application_container_mounts_invalid")
        kind, target, writable = mount.get("Type"), mount.get("Destination"), mount.get("RW")
        if not isinstance(target, str) or target in targets or type(writable) is not bool:
            raise ValueError("application_container_mounts_invalid")
        targets.add(target)
        if kind == "tmpfs":
            # tmpfs 由原发布配置摘要核验；此处只分类持久可写挂载与运行锁。
            continue
        source = mount.get("Source")
        if kind != "bind" or not isinstance(source, str):
            raise ValueError("application_container_mounts_invalid")
        source_path = Path(source)
        if ".." in source_path.parts or not PurePosixPath(source).is_absolute():
            raise ValueError("application_container_cross_run_mount")
        if writable:
            observed_writes[target] = source_path
        if target == str(OPERATION_LOCK_RUNTIME_TARGET):
            if service != "backend" or writable or source_path != operation_lock:
                raise ValueError("application_container_lock_mismatch")
            lock_seen = True
    if observed_writes != expected_writes or (service == "backend" and not lock_seen):
        raise ValueError("application_container_write_scope_mismatch")


def _mapping(value: Mapping[str, object], name: str) -> Mapping[str, object]:
    """拒绝缺失或非对象 inspect 字段，不用空字典补默认配置。"""
    member = value.get(name)
    if not isinstance(member, Mapping):
        raise ValueError("application_container_inspection_invalid")
    return member
