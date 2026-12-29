"""按实例登记的知识库路径和应用配置生成工作台服务。"""

from __future__ import annotations

import os
import stat
from pathlib import Path, PurePath
from typing import Any

from agent_contracts.deployment.container_application import WorkbenchContainerBindingV1
from agent_contracts.deployment.instance_spec import decode_configuration_object
from agent_contracts.deployment.knowledge_instance import shared_knowledge_host_path
from agent_contracts.deployment.runtime_layout import (
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_DOCKER_EXECUTABLE_PATH,
    ISOLATED_KNOWLEDGE_RUN_LABEL,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_CAS_ROOT_PATH,
    KNOWLEDGE_DATA_ROOT_PATH,
    KNOWLEDGE_EMBEDDING_INSTANCE_PATH,
    KNOWLEDGE_INBOX_ROOT_PATH,
    KNOWLEDGE_RUNTIME_DIRECTORY_PATHS_V1,
    KNOWLEDGE_RUNTIME_ROOT_PATH,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH,
    KNOWLEDGE_STORAGE_CAPACITY_PATH,
    KNOWLEDGE_TASK_BROKER_ROOT_PATH,
    KNOWLEDGE_TASK_INPUT_ROOT_PATH,
    OPERATION_LOCK_RUNTIME_TARGET,
    PLUGIN_CONFIGURATION_RUNTIME_FILE,
    PLUGIN_CONFIGURATION_RUNTIME_ROOT,
    RUNTIME_GID,
    RUNTIME_UID,
    WORKBENCH_OCI_CONFIG_PATH,
    WORKBENCH_OCI_EXECUTION_INSTANCE,
    WORKBENCH_OCI_EXECUTOR_REGISTRATION,
    WORKBENCH_OCI_PORT_ROOT,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from deploy.control_plane.configuration_engine import (
    active_engine,
)
from deploy.control_plane.local_io import SubprocessCommandRunner
from deploy.host_file_security import validate_root_exclusive_directory_chain
from deploy.instance_engine import (
    bind_engine,
)
from deploy.knowledge_base.install_support import ensure_directory, write_install_file
from deploy.knowledge_base.instance_directory import knowledge_run
from deploy.node_transport import inspect_docker_object
from deploy.plugin_configuration_files import require_plugin_configuration_files
from deploy.workbench_erasure import prepare_workbench_maintenance
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.embedding_instance import compile_embedding_instance_v1
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1
from runtime_control.docker import DockerBindMountV1
from scripts.operations.edge_security.runtime import host_control_environment


def _mount(source: Path, target: str | PurePath, *, writable: bool = False) -> dict[str, object]:
    if not source.is_absolute() or source.resolve(strict=True) != source:
        raise ValueError("workbench_mount_invalid")
    return {"type": "bind", "source": str(source), "target": str(target), "read_only": not writable,
            "bind": {"create_host_path": False}}


def _mount_port(volumes: list[dict[str, object]], directory: Path, role: str) -> dict[str, object]:
    """网页进程只读访问独立的端口目录，只有对应服务可以创建套接字。"""

    path = WORKBENCH_OCI_PORT_ROOT / role
    current = [entry for entry in volumes if entry["target"] == str(path)]
    expected = _mount(directory, path)
    if current and current != [expected]:
        raise ValueError("workbench_port_mount_conflict")
    if not current:
        volumes.append(expected)
    return _mount(directory, path, writable=True)


def workbench_release_services(
    instance: Path, *, instance_id: str, run_ref: str, image_id: str,
    web: dict[str, Any], plugin_configuration: Path, project_name: str, executor_client: Path,
    configuration_root: Path,
) -> dict[str, dict[str, Any]]:
    """将 Web 和实例内的诊断、导入与原件端口绑定本次发布及已登记的数据服务。"""
    require_uuidv7_v1(run_ref, field_name="run_ref")
    engine = active_engine(configuration_root)
    runner = bind_engine(SubprocessCommandRunner(control_environment=host_control_environment(
        tuple(Path(p) for p in HOST_CONTROL_SECURE_PATH_V1.split(":")))), engine.document())
    image = inspect_docker_object(runner, "image", image_id)
    if (not image or image["Id"] != image_id or (image["Os"], image["Architecture"]) != ("linux", "amd64")
            or image["Config"]["Labels"].get("com.lyraflock.image.role") != "workbench"):
        raise ValueError("workbench_image_invalid")
    client = _mount(executor_client, HOST_DOCKER_EXECUTABLE_PATH)
    validate_root_exclusive_directory_chain(executor_client.parent, set())
    info = executor_client.lstat()
    if not stat.S_ISREG(info.st_mode) or (info.st_uid, info.st_gid) != (0, 0) or info.st_mode & 0o022:
        raise ValueError("workbench_executor_client_invalid")
    # 在候选镜像内核对客户端的架构、加载器和执行权限。该检查只需客户端本身。
    bind = DockerBindMountV1(executor_client, str(HOST_DOCKER_EXECUTABLE_PATH), writable=False)
    runner.run(("docker", "run", "--rm", "--pull", "never", "--network", "none",
          "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
          "--user", f"{RUNTIME_UID}:{RUNTIME_GID}", "--mount", bind.create_option_v1,
          "--entrypoint", str(HOST_DOCKER_EXECUTABLE_PATH), image_id, "--version"))
    with knowledge_run(instance / "knowledge", instance=instance_id, run_ref=run_ref) as (run, _):
        return _workbench_services(
            instance, run, instance_id, run_ref, image_id, web, plugin_configuration, project_name, client,
            Path(engine.socket_path)
        )


def _workbench_services(
    instance: Path, run: Path, instance_id: str, run_ref: str, image_id: str, web: dict[str, Any],
    plugin_configuration: Path, project_name: str, client: dict[str, object], engine_socket: Path,
) -> dict[str, dict[str, Any]]:
    config = instance / "config"

    # 查询和资料读取必须使用同一代候选及分词器，避免按当前工作台源码版本推算知识库制品路径。
    def query_mount(target: str | PurePath) -> Path:
        [binding] = [entry for entry in web["volumes"] if entry["target"] == str(target)]
        source = Path(binding["source"])
        if not source.is_relative_to(run) or _mount(source, target) != binding:
            raise ValueError("workbench_query_mount_invalid")
        return source

    data_root = Path(shared_knowledge_host_path(run, KNOWLEDGE_DATA_ROOT_PATH))
    candidate_path = query_mount(KNOWLEDGE_CANDIDATE_LOCK_PATH)
    candidate = decode_configuration_object(read_trusted_root_regular_v1(
        candidate_path, mode=0o444, maximum_bytes=4 * 1024 * 1024,
    ).decode("utf-8"))
    embedding_mounts = []
    if any(entry["target"] == str(KNOWLEDGE_EMBEDDING_INSTANCE_PATH) for entry in web["volumes"]):
        selection = query_mount(KNOWLEDGE_EMBEDDING_INSTANCE_PATH)
        candidate = compile_embedding_instance_v1(candidate, decode_configuration_object(
            read_trusted_root_regular_v1(selection, mode=0o444, maximum_bytes=65536).decode("utf-8"),
        ))
        embedding_mounts.append(_mount(selection, KNOWLEDGE_EMBEDDING_INSTANCE_PATH))
    tokenizer_binding_from_candidate_v1(candidate)
    isolated = candidate["fixed_policies"]["deployment"]["environment_paths"]["isolated_test"]
    binding_contract = isolated["application_runtime_binding"]
    if binding_contract.get("workbench_runtime") != WorkbenchContainerBindingV1.candidate_contract():
        raise ValueError("workbench_knowledge_maintenance_contract_missing")
    model, = candidate["fixed_policies"]["deployment"]["services"]["kb-tei"]["mounts"]
    require_plugin_configuration_files(plugin_configuration)
    plugin_mount = _mount(plugin_configuration.parent, PLUGIN_CONFIGURATION_RUNTIME_ROOT)
    volumes: list[dict[str, object]] = list(web["volumes"])
    current = [m for m in volumes if m["target"] == str(PLUGIN_CONFIGURATION_RUNTIME_ROOT)]
    if current and current != [plugin_mount]:
        raise ValueError("workbench_plugin_mount_conflict")
    if not current:
        volumes.append(plugin_mount)
    environment = {
        **web["environment"], "LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE": str(PLUGIN_CONFIGURATION_RUNTIME_FILE),
    }
    labels = {ISOLATED_KNOWLEDGE_RUN_LABEL: run_ref, "com.lyraflock.instance": instance_id}

    def port_service(role: str, mounts: list[dict[str, object]], *, owner: int = 0) -> dict[str, Any]:
        directory = ensure_directory(instance / "platform-ports" / role, uid=owner, gid=RUNTIME_GID, mode=0o750)
        return {
            "image": image_id, "pull_policy": "never", "user": "0:0", "read_only": True,
            "entrypoint": ["python", "-B", "-m", f"lyraflock_server.oci.{role}"],
            "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"], "pids_limit": 64,
            "mem_limit": "512m", "cpus": 1, "restart": "unless-stopped", "labels": labels,
            "volumes": [_mount_port(volumes, directory, role), *mounts],
            "logging": {"driver": "local", "options": {"max-size": "5m", "max-file": "3"}},
        }

    inbox = ensure_directory(data_root / KNOWLEDGE_INBOX_ROOT_PATH.relative_to(KNOWLEDGE_DATA_ROOT_PATH),
                       gid=IMPORT_BUILD_WORKER_GID_V1)
    imports = port_service("imports", [
        _mount(inbox, KNOWLEDGE_INBOX_ROOT_PATH, writable=True),
        _mount(instance / "data/uploads", "/app/.local_state/uploads"),
        _mount(config / "workbench.json", WORKBENCH_OCI_CONFIG_PATH),
        _mount(config / "operation.lock", OPERATION_LOCK_RUNTIME_TARGET),
        _mount(config / ".local_control/profiles/upload_reader.json", "/run/secrets/upload_reader"),
    ])
    # 原件根目录由 root 持有，空间目录和文件归构建身份。读取者仅获得只读挂载。
    cas = ensure_directory(data_root / KNOWLEDGE_CAS_ROOT_PATH.relative_to(KNOWLEDGE_DATA_ROOT_PATH), mode=0o700)
    materials = port_service("materials", [
        _mount(cas, KNOWLEDGE_CAS_ROOT_PATH),
        _mount(candidate_path, KNOWLEDGE_CANDIDATE_LOCK_PATH),
        *embedding_mounts,
        _mount(query_mount(model["container_target"]), model["container_target"]),
    ])
    # 作业执行器使用宿主可见的规范路径，运行时按实例凭据核对根目录 inode。
    runtime = ensure_directory(run / "runtime", mode=0o700)
    runtime = ensure_directory(runtime / KNOWLEDGE_RUNTIME_ROOT_PATH.name, mode=0o700)
    for logical in KNOWLEDGE_RUNTIME_DIRECTORY_PATHS_V1:
        directory = runtime / logical.relative_to(KNOWLEDGE_RUNTIME_ROOT_PATH)
        if logical == KNOWLEDGE_TASK_BROKER_ROOT_PATH:
            # 已初始化的空 broker 根沿用同一路径，交给控制服务组连接调用级套接字。
            if directory.is_dir() and directory.lstat().st_gid == 0:
                if directory.resolve() != directory or directory.stat().st_uid or any(directory.iterdir()):
                    raise ValueError("workbench_task_broker_owner_conflict")
                os.chown(directory, 0, KNOWLEDGE_SERVICE_GID_V1)
            ensure_directory(directory, gid=KNOWLEDGE_SERVICE_GID_V1, mode=0o750)
        else:
            ensure_directory(directory, mode=0o700)
    # 查询安装已为正文根授予精确遍历 ACL，挂载时沿用原目录及权限。
    canonical = query_mount(KNOWLEDGE_CANONICAL_ROOT_PATH)
    staging = data_root / KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH.relative_to(KNOWLEDGE_DATA_ROOT_PATH)
    ensure_directory(staging.parent, mode=0o700)
    ensure_directory(staging, mode=0o700)
    records = query_mount(KNOWLEDGE_BINDING_RECORD_ROOT_PATH)
    # 只读标记与知识数据处于同一文件系统；诊断无需挂载原件、账号库或工作台凭据。
    marker = data_root / ".workbench-volume"
    write_install_file(marker, b"", mode=0o444)
    data_services = decode_configuration_object(read_trusted_root_regular_v1(
        run / "data-services.compose.json", mode=0o600, maximum_bytes=1024 * 1024,
    ).decode())
    diagnostics = port_service("diagnostics", [
        _mount(engine_socket, "/run/lyraflock-engine/docker.sock"),
        _mount(marker, "/run/lyraflock-log-volume"),
        _mount(query_mount(KNOWLEDGE_STORAGE_CAPACITY_PATH), "/run/lyraflock-log-capacity.json"),
        _mount(records / "knowledge-project-service-image-digest.json", "/run/lyraflock-log-binding.json"),
    ], owner=RUNTIME_UID)

    def web_mount(target: str) -> dict[str, object]:
        [mount] = [entry for entry in volumes if entry["target"] == target]
        if not mount["read_only"]:
            raise ValueError("workbench_execution_mount_writable")
        return mount

    registration = ensure_directory(config / "executors", mode=0o700) / (image_id.removeprefix("sha256:") + ".json")
    write_install_file(registration,
        canonical_json_bytes_v1({"instance": instance_id, "run_ref": run_ref, "image_id": image_id,
                                                  "project": project_name}), mode=0o444)
    # 暂存证据与发布目录必须处于同一挂载，内核才能原子改名。其他资料及服务卷仍以只读方式覆盖。
    task_data = [_mount(data_root, data_root, writable=True)]
    for child in sorted(data_root.iterdir()):
        if child not in {cas, canonical, staging.parent, inbox}:
            task_data.append(_mount(child, child))
    task_data.extend(_mount(child, child) for child in sorted(staging.parent.iterdir()) if child != staging)
    operations = port_service("operations", [
        *[_mount(source, target, writable=writable) for source, target, writable
          in prepare_workbench_maintenance(instance, run, (instance_id, run_ref),
                                           identity_record=records / "query-deployment-identity.json")],
        _mount(run.parent.parent, run.parent.parent),
        _mount(runtime, runtime, writable=True), *task_data,
        _mount(runtime / KNOWLEDGE_SECRET_TMPFS_ROOT_PATH.name, runtime / KNOWLEDGE_SECRET_TMPFS_ROOT_PATH.name,
               writable=True),
        _mount(ensure_directory(instance / "operation-receipts",
            mode=0o700), "/var/lib/lyraflock/operations", writable=True),
        _mount(records / "query-deployment-identity.json", WORKBENCH_OCI_EXECUTION_INSTANCE),
        _mount(registration, WORKBENCH_OCI_EXECUTOR_REGISTRATION),
        client,
        _mount(engine_socket, "/var/run/docker.sock"),
        *[web_mount(target) for target in (str(WORKBENCH_OCI_CONFIG_PATH), str(OPERATION_LOCK_RUNTIME_TARGET),
                                            "/run/secrets/wb_identity_postgres",
                                            "/run/secrets/postgres_control_service_credentials")],
    ])
    return {
        "web": {**web, "image": image_id, "volumes": volumes, "environment": environment},
        "imports": {**imports, "networks": ["application"], "cap_add": ["CHOWN", "DAC_OVERRIDE"]},
        "materials": {**materials, "network_mode": "none", "user": f"0:{RUNTIME_GID}", "cap_add": ["DAC_READ_SEARCH"]},
        "diagnostics": {
            **diagnostics,
            "init": True,
            "user": f"0:{RUNTIME_GID}",
            "network_mode": "none",
            "cap_add": ["SETUID", "SETGID"],
            "tmpfs": ["/run/lyraflock-diagnostics:rw,nodev,noexec,nosuid,mode=0755,size=128m"],
            "environment": {
                "LYRAFLOCK_LOG_INSTANCE": instance_id,
                "LYRAFLOCK_LOG_RUN": run_ref,
                "LYRAFLOCK_LOG_APP_PROJECT": project_name,
                "LYRAFLOCK_LOG_DATA_PROJECT": data_services["name"],
                "LYRAFLOCK_LOG_DATA_SERVICES": ",".join(sorted(data_services["services"])),
            },
            "healthcheck": {
                "test": ["CMD", "test", "-S", str(WORKBENCH_OCI_PORT_ROOT / "diagnostics/service.sock")],
                "interval": "10s",
                "timeout": "3s",
                "retries": 3,
                "start_period": "5s",
            },
        },
        "operations": {
            **operations,
            "init": True,
            # 只读镜像没有可写 /tmp。宿主日志在实例的任务盘暂存，文件关闭即释放。
            "environment": {"TMPDIR": str(shared_knowledge_host_path(run, KNOWLEDGE_TASK_INPUT_ROOT_PATH))},
            "network_mode": "service:web",
            "pid": "host",
            # 操作执行器按宿主控制组中的完整容器 ID 核验自身和任务进程。
            "cgroup": "host",
            # 解析器拥有套接字目录，setgid 令新套接字继承资料父进程的组。
            "group_add": [str(IMPORT_BUILD_WORKER_GID_V1)],
            "cap_add": [
                "CHOWN",
                "DAC_OVERRIDE",
                "DAC_READ_SEARCH",
                "FOWNER",
                "SETUID",
                "SETGID",
                "SYS_ADMIN",
                "SYS_PTRACE",
            ],
            "x-lyraflock-task-storage": str(run.parent.parent),
            "x-lyraflock-workbench-maintenance": 1,
        },
    }
