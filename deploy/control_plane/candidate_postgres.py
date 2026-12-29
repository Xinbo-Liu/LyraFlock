"""候选独占 PostgreSQL 的清理清单与恢复；在删除控制登记之前闭合外部资源。"""

from __future__ import annotations

import hashlib
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agent_contracts.deployment.container import APPLICATION_POSTGRES_DATA_DIRECTORY
from deploy.application_postgres import (
    _private_document,
    application_postgres_binding_path,
    load_application_postgres_binding,
)
from deploy.application_postgres_installation import (
    installation_configuration_path,
    load_installation_configuration,
    planned_application_postgres_binding,
)
from deploy.control_plane.contracts import CommandRunner, DeploymentPlanContext
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.local_io import (
    output_identifiers,
    path_entry_exists,
    safe_remove_tree,
    sha256_bytes,
    single_inspect_document,
)
from deploy.host_file_security import read_stable_bytes, validate_root_exclusive_directory_chain
from deploy.json_contract import canonical_json_bytes
from deploy.protected_instances import check_protected_instances
from host_filesystem.durability import fsync_directory
from host_filesystem.path_safety import has_redirect_path_component
from scripts.common.systemd_properties import systemd_property_value

_PROJECT = "com.docker.compose.project"
_SERVICE = "com.docker.compose.service"
_NETWORK = "com.docker.compose.network"
_SCHEMA = "lyraflockCandidatePostgresCleanup/v1"


def _path(value: object) -> Path:
    """只接受无重定向的绝对登记路径；不存在的尾部也不能穿过链接。"""
    if not isinstance(value, str):
        raise ValueError("candidate_postgres_path_invalid")
    path = Path(value)
    if not path.is_absolute() or has_redirect_path_component(path):
        raise ValueError("candidate_postgres_path_invalid")
    return path


def _identity(path: Path, *, directory: bool = False) -> dict[str, Any]:
    """冻结文件 inode 与原文摘要，目录只冻结 inode，允许数据库正常写入后退出。"""
    validate_root_exclusive_directory_chain(path.parent, set())
    metadata = path.lstat()
    if directory:
        if not stat.S_ISDIR(metadata.st_mode):
            raise ValueError("candidate_postgres_directory_invalid")
    elif not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise ValueError("candidate_postgres_file_invalid")
    result: dict[str, Any] = {"path": str(path), "device": metadata.st_dev, "inode": metadata.st_ino}
    if not directory:
        result["sha256"] = hashlib.sha256(read_stable_bytes(path, maximum_bytes=16 * 1024 * 1024)).hexdigest()
    return result


def _ids(runner: CommandRunner, project: str, kind: str) -> tuple[str, ...]:
    """只查询精确 Compose 项目，不按名称前缀枚举删除目标。"""
    return output_identifiers(
        runner.run(
            (
                "docker",
                kind,
                "ls",
                *(("--all",) if kind == "container" else ()),
                "--no-trunc",
                "--filter",
                f"label={_PROJECT}={project}",
                "--format",
                "{{.ID}}",
            )
        ).stdout
    )


def _docker_snapshot(runner: CommandRunner, project: str) -> dict[str, list[dict[str, Any]]]:
    """冻结容器完整身份、挂载与网络成员；凭据环境变量不进入 journal。"""
    result: dict[str, list[dict[str, Any]]] = {"containers": [], "networks": []}
    for identifier in _ids(runner, project, "container"):
        value = single_inspect_document(runner.run(("docker", "container", "inspect", identifier)).stdout)
        config, host = value.get("Config"), value.get("HostConfig")
        if (
            not isinstance(config, Mapping)
            or not isinstance(host, Mapping)
            or not isinstance(value.get("Mounts"), list)
        ):
            raise ValueError("candidate_postgres_container_shape_invalid")
        result["containers"].append(
            {
                "id": value["Id"],
                "name": value["Name"],
                "image": value["Image"],
                "image_reference": config["Image"],
                "labels": config["Labels"],
                "mounts": value["Mounts"],
                "ports": host["PortBindings"],
            }
        )
        if value["Id"] != identifier:
            raise ValueError("candidate_postgres_container_changed")
    for identifier in _ids(runner, project, "network"):
        value = single_inspect_document(runner.run(("docker", "network", "inspect", identifier)).stdout)
        members = value.get("Containers")
        if not isinstance(members, Mapping):
            raise ValueError("candidate_postgres_network_shape_invalid")
        result["networks"].append(
            {
                "id": value["Id"],
                "name": value["Name"],
                "driver": value["Driver"],
                "labels": value["Labels"],
                "ipam": value["IPAM"],
                "members": sorted(members),
            }
        )
        if value["Id"] != identifier:
            raise ValueError("candidate_postgres_network_changed")
    return result


def _protection(scope: Mapping[str, Any]) -> None:
    """每次写入前复核原保护清单，不能把其他实例资源纳入候选退役。"""
    check_protected_instances(
        _path(scope["protected_instances_file"]),
        expected_digest=scope["protected_instances_sha256"],
        roots=[scope["pgdata"]["path"], *(entry["path"] for entry in scope["files"])],
        ports=(scope["postgres_port"],),
    )


def _require_no_other_mounts(scope: Mapping[str, Any], runner: CommandRunner) -> None:
    """外部目录或文件被其他容器引用时零删除，不将共享挂载当作本实例私有数据。"""
    owned = {entry["id"] for entry in scope["containers"]}
    identifiers = output_identifiers(
        runner.run(("docker", "container", "ls", "--all", "--no-trunc", "--format", "{{.ID}}")).stdout
    )
    targets = [_path(scope["pgdata"]["path"]), *(_path(entry["path"]) for entry in scope["files"])]
    for identifier in identifiers:
        if identifier in owned:
            continue
        value = single_inspect_document(runner.run(("docker", "container", "inspect", identifier)).stdout)
        mounts = value.get("Mounts")
        if not isinstance(mounts, list) or any(not isinstance(mount, Mapping) for mount in mounts):
            raise ValueError("candidate_postgres_consumer_shape_invalid")
        for mount in mounts:
            if mount.get("Type") != "bind":
                continue
            # 其他实例可合法通过 /var/run 等链接挂载；这里只比较真实目标，不授权删除该路径。
            source = Path(mount["Source"]).resolve()
            if any(source.is_relative_to(target) or target.is_relative_to(source) for target in targets):
                raise ValueError("candidate_postgres_resource_shared")


def prepare_postgres_cleanup(context: DeploymentPlanContext, runner: CommandRunner) -> dict[str, Any] | None:
    """从候选安装请求与独立登记生成清单；调用方必须先持久化，才能开始删除。"""
    request_path = installation_configuration_path(context.candidate_instance_root)
    if not path_entry_exists(request_path):
        if path_entry_exists(application_postgres_binding_path(context.candidate_instance_root)):
            raise ValueError("candidate_postgres_installation_request_missing")
        return None
    request, request_digest = load_installation_configuration(request_path)
    binding_path = application_postgres_binding_path(context.candidate_instance_root)
    initialized = path_entry_exists(binding_path)
    binding = (
        load_application_postgres_binding(binding_path)
        if initialized
        else planned_application_postgres_binding(request["application"], context.candidate_instance_root)
    )
    candidate = context.plan["candidate"]
    if (binding.instance_id, binding.storage_generation) != (candidate["instance_ref"], candidate["generation_ref"]):
        raise ValueError("candidate_postgres_identity_mismatch")
    if (
        request["application"]["instance_id"] != binding.instance_id
        or request["application"]["storage_generation"] != binding.storage_generation
    ):
        raise ValueError("candidate_postgres_request_mismatch")
    project = request["postgres_project_name"]
    if not isinstance(project, str) or binding.instance_id not in project or project == candidate["project_name"]:
        raise ValueError("candidate_postgres_project_invalid")
    pgdata = _identity(binding.pgdata, directory=True)
    if (pgdata["device"], pgdata["inode"]) != (binding.pgdata_device, binding.pgdata_inode):
        raise ValueError("candidate_postgres_pgdata_changed")
    if binding.pgdata.is_relative_to(context.candidate_root) or context.candidate_root.is_relative_to(binding.pgdata):
        raise ValueError("candidate_postgres_pgdata_overlap")
    if initialized:
        resources, _ = _private_document(_path(request["resources_manifest"]))
        capacity = resources.get("capacity_sampling")
    else:
        capacity = {key: {"path": path} for key, path in request["capacity"].items()}
        # 安装尚未写入时可以回收原空目录；部分安装没有完整登记，必须保留供对账。
        if any(binding.pgdata.iterdir()):
            raise ValueError("candidate_postgres_partial_installation_unregistered")
    if not isinstance(capacity, dict) or set(capacity) != {"binding_file", "helper_file", "service_file", "timer_file"}:
        raise ValueError("candidate_postgres_capacity_unregistered")
    units: list[str] = []
    for key, entry in capacity.items():
        path = _path(entry["path"])
        if request["capacity"][key] != str(path) or initialized and _identity(path)["sha256"] != entry["sha256"]:
            raise ValueError("candidate_postgres_capacity_changed")
        if key in {"service_file", "timer_file"}:
            if path.parent != Path("/etc/systemd/system") or binding.instance_id not in path.stem:
                raise ValueError("candidate_postgres_capacity_unit_invalid")
            units.append(str(path))
    if {Path(unit).suffix for unit in units} != {".service", ".timer"} or len({Path(unit).stem for unit in units}) != 1:
        raise ValueError("candidate_postgres_capacity_unit_invalid")
    paths = {
        binding.path,
        binding.generation_binding,
        binding.cluster_password_file,
        *binding.profiles.values(),
        _path(request["resources_manifest"]),
        _path(request["operation_lock"]),
        *(_path(value) for value in request["governance"].values()),
        *(_path(entry["path"]) for entry in capacity.values()),
    }
    paths.update(
        path
        for path in (
            binding.backup_binding,
            binding.application_maintenance_binding,
            binding.application_maintenance_helper,
        )
        if path is not None
    )
    if not initialized and any(path_entry_exists(path) for path in paths - {_path(request["operation_lock"])}):
        raise ValueError("candidate_postgres_partial_installation_unregistered")
    external = sorted(path for path in paths if not path.is_relative_to(context.candidate_root))
    files = [_identity(path) for path in external if path_entry_exists(path)]
    # 未创建的登记文件仍以缺席身份冻结，后续新出现即拒绝清理。
    absent_files = [str(path) for path in external if not path_entry_exists(path)]
    docker = _docker_snapshot(runner, project)
    if not initialized and any(docker.values()):
        raise ValueError("candidate_postgres_partial_installation_unregistered")
    if len(docker["containers"]) > 1 or len(docker["networks"]) > 1:
        raise ValueError("candidate_postgres_project_has_extra_objects")
    for container in docker["containers"]:
        if (
            container["name"] != "/" + binding.container_name
            or container["image_reference"] != binding.postgres_image
            or container["labels"].get(_PROJECT) != project
            or container["labels"].get(_SERVICE) != "application-postgres"
            or container["ports"]
            != {"5432/tcp": [{"HostIp": binding.postgres_bind_address, "HostPort": str(binding.postgres_port)}]}
            or not any(
                mount.get("Source") == str(binding.pgdata)
                and mount.get("Destination") == APPLICATION_POSTGRES_DATA_DIRECTORY
                for mount in container["mounts"]
            )
        ):
            raise ValueError("candidate_postgres_container_unregistered")
        for mount in container["mounts"]:
            source = _path(mount["Source"])
            if (
                mount.get("Type") != "bind"
                or source != binding.pgdata
                and not source.is_relative_to(context.candidate_root)
            ):
                raise ValueError("candidate_postgres_mount_unregistered")
    for network in docker["networks"]:
        if (
            network["labels"].get(_PROJECT) != project
            or network["labels"].get(_NETWORK) != "default"
            or network["driver"] != "bridge"
            or not set(network["members"]).issubset({item["id"] for item in docker["containers"]})
        ):
            raise ValueError("candidate_postgres_network_unregistered")
    scope = {
        "schema": _SCHEMA,
        "plan_id": context.plan["plan_id"],
        "instance_id": binding.instance_id,
        "generation": binding.storage_generation,
        "request_sha256": request_digest,
        "binding_sha256": binding.digest,
        "installation_initialized": initialized,
        "project": project,
        "pgdata": pgdata,
        "files": files,
        "absent_files": absent_files,
        "units": sorted(units),
        "protected_instances_file": request["protected_instances_file"],
        "protected_instances_sha256": request["protected_instances_sha256"],
        "postgres_port": binding.postgres_port,
        **docker,
    }
    scope["identity_sha256"] = sha256_bytes(canonical_json_bytes(scope))
    validate_postgres_cleanup(context, scope, runner)
    return scope


def validate_postgres_cleanup(context: DeploymentPlanContext, scope: Mapping[str, Any], runner: CommandRunner) -> None:
    """恢复只接受原清单的剩余子集；身份漂移、共享挂载及新增对象均阻断后续删除。"""
    value = dict(scope)
    digest = value.pop("identity_sha256", None)
    if (
        value.get("schema") != _SCHEMA
        or digest != sha256_bytes(canonical_json_bytes(value))
        or value.get("plan_id") != context.plan["plan_id"]
        or value.get("instance_id") != context.plan["candidate"]["instance_ref"]
        or value.get("generation") != context.plan["candidate"]["generation_ref"]
    ):
        raise ValueError("candidate_postgres_cleanup_intent_invalid")
    _protection(scope)
    current = _docker_snapshot(runner, scope["project"])
    for kind in ("containers", "networks"):
        original = {item["id"]: item for item in scope[kind]}
        for item in current[kind]:
            expected = original.get(item["id"])
            if kind == "containers" and expected is not None:
                # Docker inspect 的挂载数组顺序可变；比较原挂载事实，不将枚举顺序当作身份变化。
                item = {**item, "mounts": sorted(item["mounts"], key=canonical_json_bytes)}
                expected = {**expected, "mounts": sorted(expected["mounts"], key=canonical_json_bytes)}
            if kind == "networks" and expected is not None:
                if not set(item["members"]).issubset(set(expected["members"])):
                    raise ValueError("candidate_postgres_network_members_changed")
                expected = {**expected, "members": item["members"]}
            if item != expected:
                raise ValueError("candidate_postgres_docker_identity_changed")
    for entry in scope["files"]:
        path = _path(entry["path"])
        if path_entry_exists(path) and _identity(path) != entry:
            raise ValueError("candidate_postgres_file_identity_changed")
    for name in scope["absent_files"]:
        if path_entry_exists(_path(name)):
            raise ValueError("candidate_postgres_new_file_present")
    pgdata = _path(scope["pgdata"]["path"])
    if path_entry_exists(pgdata) and _identity(pgdata, directory=True) != scope["pgdata"]:
        raise ValueError("candidate_postgres_pgdata_identity_changed")
    for unit in scope["units"]:
        path = _path(unit)
        result = runner.run(
            ("systemctl", "show", path.name, "--property=FragmentPath,DropInPaths,ActiveState", "--no-pager")
        )
        properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if properties.get("DropInPaths") or properties.get("FragmentPath") not in ("", str(path)):
            raise ValueError("candidate_postgres_unit_identity_changed")
    _require_no_other_mounts(scope, runner)


def retire_postgres(context: DeploymentPlanContext, scope: Mapping[str, Any] | None, runner: CommandRunner) -> None:
    """停止采样、精确删除 PG 容器和网络，再移除其登记文件与 PGDATA；不删除父目录。"""
    if scope is None:
        return
    try:
        validate_postgres_cleanup(context, scope, runner)
        units = [_path(name) for name in scope["units"]]
        for unit in sorted(units, key=lambda path: path.suffix != ".timer"):
            if path_entry_exists(unit):
                runner.run(("systemctl", "disable", "--now", unit.name))
            output = runner.run(("systemctl", "show", unit.name, "--property=ActiveState")).stdout
            state = systemd_property_value(output, "ActiveState")
            if state not in {"inactive", "failed"}:
                raise ValueError("candidate_postgres_unit_not_stopped")
        containers = _ids(runner, scope["project"], "container")
        if not set(containers).issubset(item["id"] for item in scope["containers"]):
            raise ValueError("candidate_postgres_docker_identity_changed")
        if containers:
            runner.run(("docker", "container", "rm", "--force", *containers))
        if _ids(runner, scope["project"], "container"):
            raise ValueError("candidate_postgres_container_not_removed")
        networks = _ids(runner, scope["project"], "network")
        if not set(networks).issubset(item["id"] for item in scope["networks"]):
            raise ValueError("candidate_postgres_docker_identity_changed")
        if networks:
            runner.run(("docker", "network", "rm", *networks))
        if _ids(runner, scope["project"], "network"):
            raise ValueError("candidate_postgres_network_not_removed")
        validate_postgres_cleanup(context, scope, runner)
        for entry in scope["files"]:
            path = _path(entry["path"])
            if path_entry_exists(path):
                if _identity(path) != entry:
                    raise ValueError("candidate_postgres_file_identity_changed")
                path.unlink()
                fsync_directory(path.parent)
        runner.run(("systemctl", "daemon-reload"))
        pgdata = _path(scope["pgdata"]["path"])
        if path_entry_exists(pgdata):
            if _identity(pgdata, directory=True) != scope["pgdata"]:
                raise ValueError("candidate_postgres_pgdata_identity_changed")
            safe_remove_tree(pgdata, pgdata.parent)
            fsync_directory(pgdata.parent)
        if not postgres_cleanup_absent(context, scope, runner):
            raise ValueError("candidate_postgres_cleanup_incomplete")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "CANDIDATE_POSTGRES_CLEANUP_FAILED",
            "candidate PostgreSQL",
            "候选数据库清理身份不闭合或仍有残留",
            "保留原清理 intent，核对精确资源后恢复",
        ) from exc


def postgres_cleanup_absent(
    context: DeploymentPlanContext, scope: Mapping[str, Any] | None, runner: CommandRunner
) -> bool:
    """缺席证明同时覆盖独立 PG 项目、单位文件和外部数据，不能只看候选根。"""
    if scope is None:
        return True
    validate_postgres_cleanup(context, scope, runner)
    for unit in scope["units"]:
        output = runner.run(("systemctl", "show", _path(unit).name, "--property=ActiveState")).stdout
        state = systemd_property_value(output, "ActiveState")
        if state not in {"inactive", "failed"}:
            return False
    return not (
        _ids(runner, scope["project"], "container")
        or _ids(runner, scope["project"], "network")
        or path_entry_exists(_path(scope["pgdata"]["path"]))
        or any(path_entry_exists(_path(entry["path"])) for entry in scope["files"])
    )
