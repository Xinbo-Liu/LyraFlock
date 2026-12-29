"""共享应用运行绑定与容器观测构造器。"""

from dataclasses import replace
from pathlib import Path

from agent_contracts.deployment.container_application import (
    ContainerApplicationRuntimeBindingV4,
    application_container_configuration_digest_v1,
)
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.governance.application_binding import BoundApplicationRuntimeV1
from tests.unit.host_runtime.knowledge_base.governance._application_runtime_binding_test_support import (
    _installation,
    _state_bytes,
)


def _binding(paths: DeploymentPathsV1) -> BoundApplicationRuntimeV1:
    """沿原安装记录/存储解析器形成测试输入，真实目录身份已由相邻 Linux FD 节点覆盖。"""
    assert paths.run_root is not None
    root = paths.run_root.parent.parent / "independent-application"
    record = _installation(root.as_posix())
    binding = BoundApplicationRuntimeV1(
        record, record.require_storage_state(_state_bytes()),
        Path(record.state_root),
        root / ".local_control/operation.lock", 1, 2, 1, 3,
    )
    backend, gateway = _rows(binding, paths)
    return replace(binding, installation=replace(record,
        backend_configuration_digest=application_container_configuration_digest_v1(backend),
        gateway_configuration_digest=application_container_configuration_digest_v1(gateway)))


def _rows(binding: BoundApplicationRuntimeV1, paths: DeploymentPathsV1) -> tuple[dict[str, object], dict[str, object]]:
    """给执行器端口提供明确 inspect 形状，每个字节仍进入生产配置校验。"""
    assert isinstance(binding.installation, ContainerApplicationRuntimeBindingV4)
    output: list[dict[str, object]] = []
    for service, full_id in (("backend", binding.installation.backend_container_id),
                             ("gateway", binding.installation.gateway_container_id)):
        mounts = [{"Type": "tmpfs", "Destination": "/tmp", "RW": True}]
        if service == "backend":
            for source, target, writable in (
                (binding.volume_path, "/app/.local_state", True),
                (Path(binding.installation.application_root) / ".local_backups", "/app/.local_backups", True),
                (binding.operation_lock_path, "/run/lyraflock-ai-operation.lock", False),
            ):
                mounts.append({"Type": "bind", "Source": source.as_posix(), "Destination": target, "RW": writable})
        output.append({
            "Id": full_id, "Created": "2026-09-08T01:00:00Z", "Image": binding.installation.backend_image_id,
            "Config": {
                "Image": binding.installation.backend_image_reference, "User": "10001:10001", "WorkingDir": "/app",
                "Entrypoint": None,
                "Cmd": ["python", "start.py", "--enable-business-entry", "--require-operation-lock"],
                "Labels": {"com.docker.compose.project": binding.installation.compose_project,
                           "com.docker.compose.service": service},
            },
            "HostConfig": {
                "ReadonlyRootfs": True, "Privileged": False, "CapAdd": None, "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"], "NetworkMode": "isolated-network",
                "PortBindings": {} if service == "backend" else {"8080/tcp": [{
                    "HostIp": "", "HostPort": "24402",
                }]},
                "LogConfig": {"Type": "local", "Config": {"max-size": "20m", "max-file": "5"}},
            },
            "State": {"Status": "running", "Pid": 123, "Running": True, "Paused": False,
                      "Restarting": False, "Dead": False},
            "Mounts": mounts,
        })
    return output[0], output[1]
