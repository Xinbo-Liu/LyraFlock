"""在角色所属节点协调实例的 Compose 项目，并核实已登记的共享服务身份。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from agent_contracts.deployment.docker_engine import DockerEngine
from agent_contracts.deployment.instance_spec import (
    INFERENCE_ROLES,
    NODE_PLAN_SCHEMA,
    ConfigurationObject,
    digest,
    identifier,
    image_digest,
    path_ref,
)
from agent_contracts.deployment.node_identity import local_node_identity, valid_node_identity
from agent_contracts.deployment.runtime_layout import (
    HOST_DOCKER_EXECUTABLE_PATH,
    ISOLATED_KNOWLEDGE_RUN_LABEL,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    MODEL_CATALOG_FILENAME,
    PLUGIN_CONFIGURATION_RUNTIME_FILE,
    PLUGIN_CONFIGURATION_RUNTIME_ROOT,
    WORKBENCH_OCI_CONFIG_PATH,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from deploy.control_plane.contracts import NODE_SERVICES_SCHEMA, CommandRunner
from deploy.instance_engine import bind_engine
from deploy.node_transport import container_ready, inspect_compose_service, inspect_docker_object
from host_filesystem.directory_lock import locked_directory
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1

if TYPE_CHECKING:
    from deploy.workbench_erasure import WorkbenchPublication

_DOCKER = HOST_DOCKER_EXECUTABLE_PATH.name
_ID = re.compile(r"[0-9a-f]{64}\Z")
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}\Z")


def _object(value: object, fields: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("node_deployment_fields_invalid")
    return value


def _provider_status(runner: CommandRunner, reference: Mapping[str, str]) -> dict[str, object]:
    name = reference["container"]
    cid = runner.run((_DOCKER, "ps", "--all", "--quiet", "--no-trunc", "--filter",
                      "name=^/" + re.escape(name) + "$")).stdout.strip()
    base = {"ownership": reference["kind"], "container": name, "id": cid or None}
    if not cid:
        return {**base, "running": False, "health": "absent", "aligned": False}
    if not _ID.fullmatch(cid):
        raise ValueError("node_provider_identity_ambiguous")
    actual = inspect_docker_object(runner, "container", cid)
    return {**base, "image": actual["Image"], "running": actual["State"]["Running"],
            "health": actual["State"].get("Health", {}).get("Status", "none"),
            "aligned": actual["Image"] == reference["image"] and container_ready(actual)}


def read_node_plan(document: object, machine: str | None = None) -> ConfigurationObject:
    """核验生成物的结构、机器、摘要及角色。推理节点只能操作本机登记的推理能力。"""
    package = _object(document, {"schema", "configuration_digest", "node_digest", "node"})
    declared = package["node"]
    fields = {"node", "machine_id", "scope", "projects", "providers", "capabilities",
              "instance", "run_ref", "runtime_files"}
    if isinstance(declared, dict) and "docker_engine" in declared:
        DockerEngine.parse(declared["docker_engine"])
        fields.add("docker_engine")
    node = _object(declared, fields)
    if (package["schema"] != NODE_PLAN_SCHEMA or digest(node) != package["node_digest"]
            or not valid_node_identity(node["machine_id"])
            or node["machine_id"] != (machine if machine is not None else local_node_identity((node["machine_id"],)))):
        raise ValueError("node_plan_identity_or_digest_invalid")
    image_digest(package["configuration_digest"], "node_plan.configuration_digest")
    identifier(node["instance"], "node.name")
    identifier(node["node"], "node.name")
    require_uuidv7_v1(node["run_ref"], field_name="run_ref")
    if node["scope"] not in ("application", "inference") or not isinstance(node["projects"], list):
        raise ValueError("node_plan_scope_invalid")
    if not isinstance(node["runtime_files"], dict) or not set(node["runtime_files"]) <= {
        str(WORKBENCH_OCI_CONFIG_PATH), str(KNOWLEDGE_CANDIDATE_LOCK_PATH), str(PLUGIN_CONFIGURATION_RUNTIME_FILE),
        str(PLUGIN_CONFIGURATION_RUNTIME_ROOT / MODEL_CATALOG_FILENAME)
    } or node["scope"] == "inference" and node["runtime_files"]:
        raise ValueError("node_runtime_manifest_invalid")
    for sha in node["runtime_files"].values():
        image_digest(sha, "node.runtime_files")
    roles: list[str] = []
    for project in node["projects"]:
        _object(project, {"file", "sha256", "services"})
        path_ref(project["file"], "node.projects.file")
        image_digest(project["sha256"], "node.projects.sha256")
        if not isinstance(project["services"], dict) or not project["services"]:
            raise ValueError("node_project_invalid")
        for service, assigned in project["services"].items():
            identifier(service, "node.name")
            if not isinstance(assigned, list) or not assigned:
                raise ValueError("node_service_roles_invalid")
            roles.extend(identifier(role, "node.name") for role in assigned)
    for role, provider in node["providers"].items():
        _object(provider, {"kind", "container", "image"})
        if (provider["kind"] not in ("external", "delegated") or not isinstance(provider["container"], str)
                or not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", provider["container"])):
            raise ValueError("node_provider_reference_invalid")
        image_digest(provider["image"], "node.providers.image")
        roles.append(identifier(role, "node.name"))
    capabilities = node["capabilities"]
    if (not isinstance(capabilities, dict) or not set(capabilities) <= set(roles) or len(set(roles)) != len(roles)
            or not set(capabilities.values()) <= INFERENCE_ROLES
            or node["scope"] == "inference" and set(capabilities) != set(roles)):
        raise ValueError("node_capability_ownership_invalid")
    return package


def read_project_template(project: Mapping[str, Any]) -> ConfigurationObject:
    """按登记摘要读取一次受管 Compose，所有调用者使用同一份已验明的字节。"""
    path = Path(project["file"])
    raw = read_trusted_root_regular_v1(path, mode=0o600, maximum_bytes=1024 * 1024)
    if "sha256:" + hashlib.sha256(raw).hexdigest() != project["sha256"]:
        raise ValueError("node_project_manifest_changed")
    spec = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(spec, dict) or set(spec.get("services", {})) != set(project["services"]):
        raise ValueError("node_project_members_changed")
    return spec


def require_service_image(definition: ConfigurationObject, owner: tuple[str, str]) -> str:
    """在配置冻结与实际操作前核对实例归属、运行引用和不可变镜像。"""
    labels = definition.get("labels")
    if not isinstance(labels, dict) or (
        labels.get("com.lyraflock.instance"), labels.get(ISOLATED_KNOWLEDGE_RUN_LABEL)
    ) != owner:
        raise ValueError("node_service_manifest_owner_invalid")
    image = definition.get("image")
    if not isinstance(image, str) or not _IMAGE.fullmatch(image.rpartition("@")[2]):
        raise ValueError("node_service_immutable_image_required")
    return image


def _project(
    runner: CommandRunner, project: Mapping[str, Any], owner: tuple[str, str], *,
    action: Literal["status", "apply", "remove"],
) -> tuple[str, dict[str, str], Path | None, ConfigurationObject]:
    spec = read_project_template(project)
    project_name = identifier(spec.get("name"), "node.name")
    images = {}
    storage = None
    for svc, definition in spec["services"].items():
        if "x-lyraflock-task-storage" in definition:
            storage = Path(definition["x-lyraflock-task-storage"])
            if svc != "operations" or not storage.is_absolute() or storage.resolve(strict=True) != storage:
                raise ValueError("node_task_storage_invalid")
        if "x-lyraflock-workbench-maintenance" in definition and (
            svc != "operations" or "x-lyraflock-task-storage" not in definition
            or type(definition["x-lyraflock-workbench-maintenance"]) is not int
            or definition["x-lyraflock-workbench-maintenance"] != 1
        ):
            raise ValueError("node_workbench_maintenance_registration_invalid")
        image = require_service_image(definition, owner)
        image_id = image
        if action == "apply" or action == "status" and not _IMAGE.fullmatch(image):
            image_id = runner.run((_DOCKER, "image", "inspect", "--format", "{{.Id}}", image)).stdout.strip()
            if not _IMAGE.fullmatch(image_id):
                raise ValueError("node_image_identity_invalid")
        images[svc] = image_id
        inspect_compose_service(runner, project_name, svc,
                                labels={"com.lyraflock.instance": owner[0], ISOLATED_KNOWLEDGE_RUN_LABEL: owner[1]})
    return project_name, images, storage, spec


def manage_node_services(
    manifest: Path, action: Literal["status", "apply", "remove"], *, runner: CommandRunner,
    expected_digest: str | None = None, recovering_model_projections: bool = False,
    recreate: Mapping[str, Sequence[str]] | None = None, wait_budget: Callable[[], int] | None = None,
) -> dict[str, object]:
    """锁定本节点部署目录。托管项目可幂等接续，启动与状态核对只读观察共享提供方。"""
    if (action not in {"status", "apply", "remove"} or recovering_model_projections and action != "status"
            or (recreate is not None or wait_budget is not None) and action != "apply"):
        raise ValueError("node_action_invalid")
    with locked_directory(manifest.parent, shared=action == "status"), ExitStack() as resources:
        raw = read_trusted_root_regular_v1(manifest, mode=0o600, maximum_bytes=128 * 1024)
        package = read_node_plan(loads_strict_json(raw.decode()))
        if expected_digest is not None and expected_digest != package["configuration_digest"]:
            raise ValueError("node_plan_not_active")
        node = package["node"]
        engine = None
        if "docker_engine" in node:
            scoped = bind_engine(runner, node["docker_engine"])
            engine, runner = scoped.engine, scoped
        elif node["projects"] or node["providers"] and action != "remove":
            raise ValueError("node_docker_engine_registration_required")
        runtime_files = node["runtime_files"]
        if recovering_model_projections:
            catalog = str(PLUGIN_CONFIGURATION_RUNTIME_ROOT / MODEL_CATALOG_FILENAME)
            if catalog not in runtime_files:
                raise ValueError("node_model_projection_not_registered")
            runtime_files = {path: sha for path, sha in runtime_files.items() if path != catalog}
        instance, run, node_name = node["instance"], node["run_ref"], node["node"]
        owner = (instance, run)
        observed: dict[str, dict[str, object]] = {}
        ready = True
        projects = [(_project(runner, item, owner, action=action), item)
                    for item in node["projects"]]
        if len({name for (name, _, _, _), _item in projects}) != len(projects):
            raise ValueError("node_compose_project_conflict")
        members = {name: tuple(item["services"]) for (name, _, _, _), item in projects}
        if recreate is not None and (set(recreate) - members.keys() or any(
            not services or len(set(services)) != len(services) or set(services) - set(members[name])
            for name, services in recreate.items()
        )):
            raise ValueError("node_recreation_selection_invalid")
        if action != "remove":
            for role, provider in node["providers"].items():
                observed[role] = _provider_status(runner, provider)
                ready &= bool(observed[role]["aligned"])
        if action == "apply" and not ready:
            raise ValueError("node_dependencies_unavailable")
        publications: dict[str, WorkbenchPublication] = {}
        for (name, _images, storage, spec), item in projects:
            if storage is not None and "x-lyraflock-workbench-maintenance" in spec["services"]["operations"]:
                from deploy.workbench_erasure import workbench_publication
                publications[name] = resources.enter_context(workbench_publication(
                    spec, storage, owner, item["services"], transition=action != "status",
                ))
        from deploy.node_transport import NodeTransport, TransportProject

        transport = NodeTransport((instance, run, node_name), [
            TransportProject(Path(item["file"]), spec, images,
                             {"com.lyraflock.instance": instance, ISOLATED_KNOWLEDGE_RUN_LABEL: run})
            for (_name, images, _storage, spec), item in projects
        ], runner, engine=engine)
        if action == "apply":
            for (name, _images, storage, _spec), _item in projects:
                if storage is not None and (recreate is None or "operations" in recreate.get(name, ())):
                    from deploy.knowledge_base.oci_task_storage import configure_task_storage
                    assert engine is not None
                    configure_task_storage(storage, owner, daemon_unit=engine.systemd_unit, remove=False)
            transport.prepare(recreate=recreate)
        elif action == "remove":
            transport.stop()
        elif transport.enabled:
            ready &= transport.check()
        for (name, images, storage, _spec), item in projects:
            command = (_DOCKER, "compose", "--project-name", name, "--file", item["file"])
            services = list(item["services"])
            if action == "apply":
                selected = services if recreate is None else list(recreate.get(name, ()))
                if selected:
                    options = []
                    if recreate is not None:
                        options.append("--no-deps")
                        if name not in transport.commands:
                            options.append("--force-recreate")
                    if wait_budget is not None:
                        options.extend(("--wait-timeout", str(wait_budget())))
                    command = transport.commands.get(name, command)
                    runner.run((*command, "up", "--no-build", "--pull", "never", "--wait", *options, *selected))
                    transport.start_project(name, services=selected)
            elif action == "remove":
                runner.run((*command, "rm", "--stop", "--force", *services))
                if storage is not None:
                    from deploy.knowledge_base.oci_task_storage import configure_task_storage
                    assert engine is not None
                    configure_task_storage(storage, owner, daemon_unit=engine.systemd_unit, remove=True)
            rows = {}
            project_ready = True
            for service in services:
                actual = inspect_compose_service(runner, name, service,
                    labels={"com.lyraflock.instance": instance, ISOLATED_KNOWLEDGE_RUN_LABEL: run})
                cid, image = (actual["Id"], actual["Image"]) if actual else (None, None)
                running = actual["State"]["Running"] if actual else False
                health = actual["State"].get("Health", {}).get("Status", "none") if actual else "absent"
                matches = (cid is None if action == "remove" else
                           actual is not None and image == images[service] and container_ready(actual))
                ready &= matches
                project_ready &= matches
                if actual is not None:
                    rows[service] = actual
                receipt = {"ownership": "instance", "project": name, "service": service, "id": cid,
                           "image": image, "running": running, "health": health, "aligned": matches}
                if matches and cid and "workbench" in item["services"][service] and runtime_files:
                    results = runner.run(
                        (_DOCKER, "exec", cid, "sha256sum", *runtime_files)
                    ).stdout.splitlines()
                    checksums = {path: "sha256:" + sha for sha, path in (line.split(maxsplit=1) for line in results)}
                    aligned = checksums == runtime_files
                    receipt.update(mounted_configuration_aligned=aligned, aligned=aligned)
                    ready &= aligned
                    project_ready &= aligned
                for role in item["services"][service]:
                    observed[role] = receipt
            if name in publications:
                aligned = project_ready and publications[name].reconcile(action, rows)
                ready &= aligned
                for service_roles in item["services"].values():
                    if "workbench" in service_roles:
                        observed["workbench"]["permanent_deletion_bound"] = aligned and action != "remove"
                        observed["workbench"]["aligned"] = bool(observed["workbench"]["aligned"]) and aligned
        if action == "remove":
            transport.remove()
        return {"schema": NODE_SERVICES_SCHEMA, "instance": instance, "run_ref": run, "node": node_name,
                "configuration_digest": package["configuration_digest"], "node_digest": package["node_digest"],
                "action": action, "roles": observed, "exit_code": 0 if ready else 1}
