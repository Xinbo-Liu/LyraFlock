"""生产控制面的显式 PostgreSQL 资源绑定；只读登记，不猜测或访问活动数据库。"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from agent_contracts.deployment.container import APPLICATION_POSTGRES_DATA_DIRECTORY, APPLICATION_POSTGRES_IMAGE
from agent_contracts.deployment.container_application import ContainerApplicationRuntimeBindingV4
from agent_contracts.deployment.postgres_roles import ApplicationDeploymentKind, application_role_contracts
from agent_contracts.deployment.runtime_layout import LOCAL_CONTROL_PATH, RUNTIME_GID, RUNTIME_UID
from agent_contracts.deployment.storage.generation import StorageGenerationCommand
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.plugins.management import PLUGIN_TRANSITION_COMMANDS
from deploy.host_file_security import read_stable_bytes, validate_root_exclusive_directory_chain
from scripts.common.python_layout import repository_python_module_command

APPLICATION_POSTGRES_BINDING_NAME = "application-postgres.json"
_REF = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _private_document(path: Path) -> tuple[dict[str, object], str]:
    """只读 root 私密单链接普通文件，保留摘要用于调用前复核。"""
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("postgres_application_binding_path_invalid")
    validate_root_exclusive_directory_chain(path.parent, set())
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError("postgres_application_binding_not_private")
    raw = read_stable_bytes(path, maximum_bytes=1024 * 1024)
    value = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("postgres_application_binding_invalid")
    return value, hashlib.sha256(raw).hexdigest()


def _text(value: object) -> str:
    """不把配置中的数字或空值强转为身份文本。"""
    if not isinstance(value, str):
        raise ValueError("postgres_application_text_invalid")
    return value


def _integer(value: object) -> int:
    """资源身份必须为真实整数，布尔和文本都不能代替。"""
    if type(value) is not int:
        raise ValueError("postgres_application_integer_invalid")
    return value


def _absolute_path(value: object, *, executable: bool = False) -> Path:
    if not isinstance(value, str):
        raise ValueError("postgres_application_path_invalid")
    path = Path(value)
    if not path.is_absolute() or (path.parent.resolve() != path.parent if executable else path.resolve() != path):
        raise ValueError("postgres_application_path_invalid")
    return path


def _validate_host_resource(name: str, value: object) -> None:
    """执行前验证登记的源码根或解释器仍由 root 独占；资源身份查询不必运行首装源码。"""
    resource = _absolute_path(value, executable=name == "python_executable")
    validate_root_exclusive_directory_chain(resource if name == "code_root" else resource.parent, set())
    metadata = resource.stat() if name == "python_executable" else resource.lstat()
    if metadata.st_uid != 0 or metadata.st_mode & 0o022:
        raise ValueError("postgres_application_host_resource_unprotected")


def _require_production_maintenance_contract(code_root: Path) -> None:
    """从实际登记的完整源码根核维护消费者版本，保持工作台原生绑定独立。"""
    candidate = code_root / "docs/knowledge_base/contract/candidate-lock.json"
    _validate_host_resource("candidate", str(candidate))
    ContainerApplicationRuntimeBindingV4.require_candidate_contract(
        loads_strict_json(read_stable_bytes(candidate, maximum_bytes=1_048_576).decode("utf-8")),
    )


@dataclass(frozen=True, slots=True)
class ApplicationPostgresBinding:
    """运行应用、迁移、维护和备份各自的资源；凭据正文不进入控制面。"""

    path: Path
    digest: str
    instance_id: str
    database_id: str
    storage_generation: str
    python_executable: Path
    code_root: Path
    generation_binding: Path
    backup_binding: Path | None
    profiles: Mapping[str, Path]
    pgdata: Path
    pgdata_device: int
    pgdata_inode: int
    state_root: Path
    postgres_image: str
    postgres_port: int
    postgres_bind_address: str
    container_name: str
    cluster_password_file: Path
    application_maintenance_binding: Path | None
    application_maintenance_helper: Path | None
    application_maintenance_binding_sha256: str | None
    application_maintenance_helper_sha256: str | None
    deployment_kind: ApplicationDeploymentKind = "production"
    runtime_uid: int = RUNTIME_UID
    runtime_gid: int = RUNTIME_GID
    upload_root: Path | None = None


def load_application_postgres_binding(
    path: Path, *, expected_deployment_kind: ApplicationDeploymentKind = "production",
    require_host_execution: bool = True,
) -> ApplicationPostgresBinding:
    """配置和独立资源登记必须同时匹配；没有任何默认实例或数据库回落。"""
    if (type(require_host_execution) is not bool
            or (not require_host_execution and expected_deployment_kind != "workbench")):
        raise ValueError("postgres_application_host_validation_invalid")
    value, digest = _private_document(path)
    expected = {
        "format",
        "instance_id",
        "database_id",
        "storage_generation",
        "resources_manifest",
        "python_executable",
        "code_root",
        "generation_binding",
        "backup_binding",
        "profiles",
        "pgdata",
        "pgdata_device",
        "pgdata_inode",
        "state_root",
        "postgres_image",
        "postgres_port",
        "postgres_bind_address",
        "container_name",
        "cluster_password_file",
        "application_maintenance_binding",
        "application_maintenance_helper",
        "application_maintenance_binding_sha256",
        "application_maintenance_helper_sha256",
        "deployment_kind", "runtime_uid", "runtime_gid", "upload_root",
    }
    if set(value) != expected or value["format"] != "lyraflockApplicationPostgres/v2":
        raise ValueError("postgres_application_binding_shape_invalid")
    if value["deployment_kind"] != expected_deployment_kind:
        raise ValueError("postgres_application_deployment_kind_mismatch")
    identities = application_role_contracts(expected_deployment_kind)
    for name in ("runtime_uid", "runtime_gid"):
        if _integer(value[name]) < 1:
            raise ValueError("postgres_application_runtime_identity_invalid")
    if expected_deployment_kind == "production" and (
        value["runtime_uid"], value["runtime_gid"]
    ) != (RUNTIME_UID, RUNTIME_GID):
        raise ValueError("postgres_application_runtime_identity_invalid")
    if _absolute_path(value["upload_root"]) != _absolute_path(value["state_root"]) / "uploads":
        raise ValueError("postgres_workbench_upload_root_invalid")
    for name in ("instance_id", "database_id", "storage_generation"):
        member = value[name]
        if not isinstance(member, str) or _REF.fullmatch(member) is None:
            raise ValueError("postgres_application_identity_invalid")
    resources, _ = _private_document(_absolute_path(value["resources_manifest"]))
    if resources.get("instance_id") != value["instance_id"] or resources.get("application_postgres_binding") != {
        "path": str(path),
        "sha256": digest,
    }:
        raise ValueError("postgres_application_registration_mismatch")
    backup_registration = resources.get("backup_binding")
    backup_registered = (
        backup_registration is None if value["backup_binding"] is None else
        isinstance(backup_registration, dict) and backup_registration.get("path") == value["backup_binding"]
    )
    if "backup_binding" not in resources or not backup_registered:
        raise ValueError("postgres_application_backup_registration_mismatch")
    hba = resources.get("postgres_hba")
    hba_path = path.parent / "application-postgres-hba.conf"
    if not isinstance(hba, dict) or set(hba) != {"path", "sha256"} or hba.get("path") != str(hba_path):
        raise ValueError("postgres_application_hba_unregistered")
    _absolute_path(str(hba_path))
    validate_root_exclusive_directory_chain(hba_path.parent, set())
    metadata = hba_path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_uid != 0
        or metadata.st_mode & 0o022
        or hashlib.sha256(read_stable_bytes(hba_path, maximum_bytes=65536)).hexdigest() != hba["sha256"]
    ):
        raise ValueError("postgres_application_hba_drift")
    profiles = value["profiles"]
    if not isinstance(profiles, dict) or set(profiles) != set(identities):
        raise ValueError("postgres_application_profile_set_invalid")
    paths = {name: _absolute_path(member) for name, member in profiles.items()}
    if len(set(paths.values())) != len(paths):
        raise ValueError("postgres_application_profile_reused")
    if expected_deployment_kind == "workbench" and any(not item.is_relative_to(path.parent.parent)
                                                       for item in paths.values()):
        raise ValueError("postgres_workbench_profile_root_invalid")
    _validate_profile_files(paths, value, expected_deployment_kind)
    for name in ("pgdata_device", "pgdata_inode", "postgres_port"):
        member = value[name]
        if type(member) is not int or member < 1:
            raise ValueError("postgres_application_resource_invalid")
    if _integer(value["postgres_port"]) > 65535 or value["postgres_image"] != APPLICATION_POSTGRES_IMAGE:
        raise ValueError("postgres_application_runtime_invalid")
    address = ipaddress.IPv4Address(_text(value["postgres_bind_address"]))
    if not address.is_private or address.is_unspecified or address.is_multicast:
        raise ValueError("postgres_application_network_binding_invalid")
    container_name = value["container_name"]
    if (
        not isinstance(container_name, str)
        or _REF.fullmatch(container_name) is None
        or _text(value["instance_id"]) not in container_name
    ):
        raise ValueError("postgres_application_container_binding_invalid")
    for name in ("application_maintenance_binding_sha256", "application_maintenance_helper_sha256"):
        member = value[name]
        if expected_deployment_kind == "workbench" and member is None:
            continue
        if not isinstance(member, str) or _DIGEST.fullmatch(member) is None:
            raise ValueError("postgres_application_maintenance_digest_invalid")
    if expected_deployment_kind == "workbench" and any(value[name] is not None for name in (
        "application_maintenance_binding", "application_maintenance_helper",
        "application_maintenance_binding_sha256", "application_maintenance_helper_sha256",
    )):
        raise ValueError("postgres_workbench_production_maintenance_forbidden")
    for name in ("code_root", "python_executable", "application_maintenance_helper"):
        if value[name] is None:
            continue
        if require_host_execution or name == "application_maintenance_helper":
            _validate_host_resource(name, value[name])
    for name in ("application_maintenance_binding", "application_maintenance_helper"):
        if value[name] is None:
            continue
        resource = _absolute_path(value[name])
        if (
            hashlib.sha256(read_stable_bytes(resource, maximum_bytes=1024 * 1024)).hexdigest()
            != value[name + "_sha256"]
        ):
            raise ValueError("postgres_application_maintenance_digest_drift")
    if expected_deployment_kind == "production":
        _require_production_maintenance_contract(_absolute_path(value["code_root"]))
    return ApplicationPostgresBinding(
        path=path,
        digest=digest,
        profiles=paths,
        instance_id=_text(value["instance_id"]),
        database_id=_text(value["database_id"]),
        storage_generation=_text(value["storage_generation"]),
        python_executable=_absolute_path(value["python_executable"], executable=True),
        code_root=_absolute_path(value["code_root"]),
        generation_binding=_absolute_path(value["generation_binding"]),
        backup_binding=None if value["backup_binding"] is None else _absolute_path(value["backup_binding"]),
        pgdata=_absolute_path(value["pgdata"]),
        state_root=_absolute_path(value["state_root"]),
        pgdata_device=_integer(value["pgdata_device"]),
        pgdata_inode=_integer(value["pgdata_inode"]),
        postgres_image=APPLICATION_POSTGRES_IMAGE,
        postgres_port=_integer(value["postgres_port"]),
        postgres_bind_address=str(address),
        container_name=container_name,
        cluster_password_file=_absolute_path(value["cluster_password_file"]),
        application_maintenance_binding=None if value["application_maintenance_binding"] is None else
            _absolute_path(value["application_maintenance_binding"]),
        application_maintenance_helper=None if value["application_maintenance_helper"] is None else
            _absolute_path(value["application_maintenance_helper"]),
        application_maintenance_binding_sha256=None if value["application_maintenance_binding_sha256"] is None else
            _text(value["application_maintenance_binding_sha256"]),
        application_maintenance_helper_sha256=None if value["application_maintenance_helper_sha256"] is None else
            _text(value["application_maintenance_helper_sha256"]),
        deployment_kind=expected_deployment_kind, runtime_uid=_integer(value["runtime_uid"]),
        runtime_gid=_integer(value["runtime_gid"]),
        upload_root=_absolute_path(value["upload_root"]),
    )


def application_backup_policy(binding: ApplicationPostgresBinding, *, generation: str) -> dict[str, str]:
    """核对存储代次后返回已登记的备份状态及应用绑定摘要，供发布证据引用。"""
    if binding.storage_generation != generation:
        raise ValueError("postgres_backup_generation_mismatch")
    return {
        "status": "disabled" if binding.backup_binding is None else "enabled",
        "application_binding_digest": binding.digest,
    }


def _validate_profile_files(paths: Mapping[str, Path], binding: Mapping[str, object],
                            deployment_kind: ApplicationDeploymentKind) -> None:
    """核对角色文件的私密性和数据库身份，不代替运行发布的精确文件权限合同。

    宿主管理材料允许仅所有者读取或读写；生成器发布给容器的运行 Secret 另由中央部署绑定核验，
    因此这里既不要求运行凭据可写，也不放宽正式挂载前的精确 owner/mode 检查。
    """
    identities = application_role_contracts(deployment_kind)
    roles: set[str] = set()
    databases: set[str] = set()
    for key, path in paths.items():
        metadata = path.lstat()
        expected_owner = (binding["runtime_uid"], binding["runtime_gid"]) if identities[key][1] == "runtime" else (0, 0)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or (metadata.st_uid, metadata.st_gid) != expected_owner
            or stat.S_IMODE(metadata.st_mode) not in {0o400, 0o600}
        ):
            raise ValueError("postgres_application_profile_file_invalid")
        profile = loads_strict_json(read_stable_bytes(path, maximum_bytes=65536).decode("utf-8"))
        if (
            not isinstance(profile, dict)
            or profile.get("format") != "lyraflock-application-postgres-v1"
            or (profile.get("domain"), profile.get("purpose")) != identities[key]
            or any(profile.get(name) != binding[name] for name in ("instance_id", "database_id", "storage_generation"))
            or not isinstance(profile.get("user"), str)
            or not isinstance(profile.get("dbname"), str)
        ):
            raise ValueError("postgres_application_profile_identity_mismatch")
        roles.add(profile["user"])
        databases.add(profile["dbname"])
        if (profile.get("port"), profile.get("hostaddr")) != (
            binding["postgres_port"], binding["postgres_bind_address"],
        ):
            raise ValueError("postgres_application_profile_endpoint_mismatch")
    if len(roles) != len(paths) or len(databases) != 1:
        raise ValueError("postgres_application_profile_role_reuse")


def application_postgres_binding_path(instance_root: Path) -> Path:
    """实例控制目录中的唯一登记入口；不从运行 Secret 或活动指针反向猜测实例。"""
    return instance_root / LOCAL_CONTROL_PATH / APPLICATION_POSTGRES_BINDING_NAME


def managed_initialization_command(
    instance_root: Path, *, expected_instance: str, expected_generation: str
) -> tuple[str, ...]:
    """首次安装只消费固定实例的显式私密请求，宿主入口不依赖运行应用导入。"""
    configuration = instance_root / LOCAL_CONTROL_PATH / "application-postgres-install.json"
    value, digest = _private_document(configuration)
    application = value.get("application")
    if (
        value.get("format") != "lyraflockApplicationPostgresInstall/v2"
        or value.get("instance_root") != str(instance_root)
        or not isinstance(application, dict)
        or application.get("deployment_kind") != "production"
        or (application.get("instance_id"), application.get("storage_generation"))
        != (expected_instance, expected_generation)
    ):
        raise ValueError("postgres_install_frozen_identity_mismatch")
    python = _absolute_path(application.get("python_executable"), executable=True)
    code = _absolute_path(application.get("code_root"))
    for path in (python, code):
        validate_root_exclusive_directory_chain(path if path.is_dir() else path.parent, set())
        metadata = path.stat()
        if metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise ValueError("postgres_install_host_code_unprotected")
    _require_production_maintenance_contract(code)
    return repository_python_module_command(
        python,
        code,
        "scripts.operations.runtime.application_postgres_install",
        "--configuration",
        str(configuration),
        "--expected-digest",
        digest,
    )


def managed_capacity_start_commands(binding: ApplicationPostgresBinding) -> tuple[tuple[str, ...], ...]:
    """校验采样资产后构造命令：先启动同实例采样服务，再启用定时器。"""
    application, _ = _private_document(binding.path)
    registry, _ = _private_document(_absolute_path(application.get("resources_manifest")))
    assets = registry.get("capacity_sampling")
    if not isinstance(assets, dict) or set(assets) != {"binding_file", "helper_file", "service_file", "timer_file"}:
        raise ValueError("postgres_capacity_assets_unregistered")
    paths: dict[str, Path] = {}
    for key, entry in assets.items():
        if not isinstance(entry, dict) or set(entry) != {"path", "sha256"}:
            raise ValueError("postgres_capacity_asset_invalid")
        path = _absolute_path(entry["path"])
        validate_root_exclusive_directory_chain(path.parent, set())
        metadata = path.stat()
        if (
            metadata.st_uid != 0
            or metadata.st_mode & 0o022
            or hashlib.sha256(read_stable_bytes(path, maximum_bytes=1024 * 1024)).hexdigest() != entry["sha256"]
        ):
            raise ValueError("postgres_capacity_asset_drift")
        paths[key] = path
    if (
        paths["service_file"].parent != Path("/etc/systemd/system")
        or paths["timer_file"].parent != Path("/etc/systemd/system")
        or paths["service_file"].stem != paths["timer_file"].stem
        or binding.instance_id not in paths["timer_file"].stem
    ):
        raise ValueError("postgres_capacity_unit_identity_mismatch")
    return (
        ("systemctl", "daemon-reload"),
        ("systemctl", "start", paths["service_file"].name),
        ("systemctl", "enable", "--now", paths["timer_file"].name),
    )


def _validate_generation_binding(binding: ApplicationPostgresBinding) -> None:
    """核对原安装登记、维护解释器和数据库身份；插件代码另由当前安装记录绑定。"""
    _validate_host_resource("code_root", str(binding.code_root))
    _validate_host_resource("python_executable", str(binding.python_executable))
    value, digest = _private_document(binding.generation_binding)
    registry, _ = _private_document(_absolute_path(value.get("resources_manifest")))
    if (
        value.get("format") != "lyraflockPostgresGeneration/v2"
        or value.get("instance_id") != binding.instance_id
        or value.get("deployment_kind") != binding.deployment_kind
        or value.get("upload_root") != (None if binding.upload_root is None else str(binding.upload_root))
        or registry.get("storage_generation_binding") != {"path": str(binding.generation_binding), "sha256": digest}
        or _absolute_path(value.get("profile_file")) != binding.profiles["migration"]
    ):
        raise ValueError("postgres_application_generation_registration_mismatch")


def managed_generation_command(
    binding: ApplicationPostgresBinding,
    command: StorageGenerationCommand,
    arguments: Sequence[str] = (),
) -> tuple[str, ...]:
    """核对代次配置登记；只允许修订、来源摘要及首装插件部署路径参数。"""
    _validate_generation_binding(binding)
    allowed = {"--expected-revision", "--source-digest"}
    if command is StorageGenerationCommand.PREPARE_EMPTY:
        allowed.add("--plugin-deployment-file")
    if len(arguments) % 2 or any(flag not in allowed for flag in arguments[::2]):
        raise ValueError("postgres_application_generation_arguments_invalid")
    if len(set(arguments[::2])) != len(arguments[::2]):
        raise ValueError("postgres_application_generation_arguments_duplicate")
    return repository_python_module_command(
        binding.python_executable,
        binding.code_root,
        "scripts.operations.storage_generation",
        "--binding",
        str(binding.generation_binding),
        command.value,
        *arguments,

    )


def managed_plugin_transition_command(
    binding: ApplicationPostgresBinding, action: str, *, runtime_root: Path, deployment_file: Path,
    source_root: Path,
    arguments: Sequence[str] = (), preview: bool = False,
) -> tuple[str, ...]:
    """插件代码绑定当前安装版本，数据库和维护权限仍取原登记；不接受另行指定连接。"""
    _validate_generation_binding(binding)
    _validate_host_resource("code_root", str(source_root))
    allowed = {"--plugin-id", "--operation-id", "--expected-revision", "--expected-deployment-sha256",
               "--target-deployment-file"}
    if (action not in PLUGIN_TRANSITION_COMMANDS or type(preview) is not bool
            or len(arguments) % 2 or any(flag not in allowed for flag in arguments[::2])
            or len(set(arguments[::2])) != len(arguments[::2])):
        raise ValueError("plugin_transition_arguments_invalid")
    return repository_python_module_command(
        binding.python_executable, source_root, "scripts.operations.plugin_transition",
        "--binding", str(binding.generation_binding), "--runtime-root", str(runtime_root),
        "--deployment-file", str(deployment_file), action,
        *(f"{flag}={value}" for flag, value in zip(arguments[::2], arguments[1::2], strict=True)),
        *(("--preview",) if preview else ()),
    )


def application_postgres_compose(binding: ApplicationPostgresBinding, *, project_name: str) -> dict[str, object]:
    """独立 PG Compose 项目只向登记私网地址发布端口；应用容器永远不挂载 PGDATA 或管理员 Secret。"""
    if _REF.fullmatch(project_name) is None:
        raise ValueError("postgres_application_project_invalid")
    if binding.postgres_image != APPLICATION_POSTGRES_IMAGE:
        raise ValueError("postgres_application_image_not_pinned")
    info = binding.pgdata.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or (info.st_dev, info.st_ino) != (binding.pgdata_device, binding.pgdata_inode)
    ):
        raise ValueError("postgres_application_pgdata_identity_changed")
    return {
        "name": project_name,
        "services": {
            "application-postgres": {
                "image": binding.postgres_image,
                "container_name": binding.container_name,
                "restart": "unless-stopped",
                "shm_size": "256m",
                "environment": {
                    "POSTGRES_PASSWORD_FILE": "/run/secrets/postgres_cluster_password",
                    "PGDATA": APPLICATION_POSTGRES_DATA_DIRECTORY,
                    "POSTGRES_USER": "app_cluster_admin",
                    "POSTGRES_DB": "postgres",
                    "POSTGRES_INITDB_ARGS": "--data-checksums --auth-host=scram-sha-256",
                },
                "command": [
                    "postgres",
                    "-c",
                    "max_connections=64",
                    "-c",
                    "shared_buffers=512MB",
                    "-c",
                    "wal_recycle=off",
                    "-c",
                    "wal_init_zero=on",
                    "-c",
                    "log_statement=none",
                    "-c",
                    "log_min_error_statement=panic",
                    "-c",
                    "log_parameter_max_length_on_error=0",
                ],
                "secrets": ["postgres_cluster_password"],
                "volumes": [
                    {
                        "type": "bind",
                        "source": str(binding.pgdata),
                        "target": APPLICATION_POSTGRES_DATA_DIRECTORY,
                        "bind": {"create_host_path": False},
                    }
                ],
                "ports": [
                    {
                        "target": 5432,
                        "published": str(binding.postgres_port),
                        "host_ip": binding.postgres_bind_address,
                        "protocol": "tcp",
                    }
                ],
                "security_opt": ["no-new-privileges:true"],
                "cpus": 2,
                "mem_limit": "4g",
                "pids_limit": 256,
                "healthcheck": {
                    "test": ["CMD-SHELL", "pg_isready -U app_cluster_admin -d postgres"],
                    "interval": "5s",
                    "timeout": "3s",
                    "retries": 12,
                },
                "labels": {
                    "lyraflock.application.instance": binding.instance_id,
                    "lyraflock.application.database": binding.database_id,
                },
            }
        },
        "secrets": {"postgres_cluster_password": {"file": str(binding.cluster_password_file)}},
    }
