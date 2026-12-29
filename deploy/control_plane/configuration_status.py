"""独立核对编辑区、冻结代及应用和模型实际挂载，草稿错误不会遮挡活动代。"""

from __future__ import annotations

import hashlib
from pathlib import Path, PurePosixPath

from agent_contracts.deployment.instance_spec import (
    CONFIGURATION_SCHEMA,
    ConfigurationInputError,
    ConfigurationObject,
    decode_configuration_object,
)
from agent_contracts.deployment.runtime_layout import (
    MODEL_CATALOG_FILENAME,
    MODEL_CHECKS_FILENAME,
    MODEL_GENERATION_FILENAME,
    PLUGIN_CONFIGURATION_RUNTIME_ROOT,
)
from app.schemas.model_catalog import DeploymentModelCatalog, ModelProtocolCheck
from deploy.control_plane.configuration_activation import active_node
from deploy.control_plane.configuration_plan import (
    MAX_DOCUMENT,
    SOURCE_FILES,
    compile_configuration,
    frozen_products,
    product_matches,
    read_document_bytes,
    read_json,
    read_sources,
)
from deploy.control_plane.contracts import CommandRunner, DeploymentControlError
from deploy.instance_engine import bind_engine
from deploy.node_services import read_node_plan, read_project_template
from host_filesystem.model_projection import model_projection_matches, read_model_projection
from runtime_control.capacity import ResourceCapacityUnavailable
from runtime_control.model_switch import MODEL_DRAIN_FILENAME
from runtime_control.resource_files import verify_capacity

_INPUT_ERRORS = (OSError, ValueError, KeyError, TypeError, ResourceCapacityUnavailable, DeploymentControlError)


def _mounted_path(volumes: list[ConfigurationObject], target: str) -> Path:
    leaf = PurePosixPath(target)
    for parent in (leaf, *leaf.parents):
        matches = [v for v in volumes if v["type"] == "bind" and v["target"] == str(parent)]
        if matches:
            if len(matches) != 1:
                break
            return Path(matches[0]["source"]).joinpath(*leaf.relative_to(parent).parts)
    raise ConfigurationInputError("工作台缺少唯一的配置挂载")


def _inspect_mounts(
    node: ConfigurationObject,
    volumes: list[ConfigurationObject],
    generation: Path,
    catalog: DeploymentModelCatalog,
    differences: list[str],
) -> None:
    catalog_raw: bytes | None = None
    for target, expected in node["runtime_files"].items():
        try:
            mounted = _mounted_path(volumes, target)
            if mounted.is_symlink() or not mounted.is_file() or mounted.stat().st_size > MAX_DOCUMENT:
                raise ValueError("runtime_file_invalid")
            raw = (
                read_model_projection(mounted, maximum=MAX_DOCUMENT)
                if target == str(PLUGIN_CONFIGURATION_RUNTIME_ROOT / MODEL_CATALOG_FILENAME)
                else read_document_bytes(mounted)
            )
            if "sha256:" + hashlib.sha256(raw).hexdigest() != expected:
                differences.append("runtime." + PurePosixPath(target).name)
            if target == str(PLUGIN_CONFIGURATION_RUNTIME_ROOT / MODEL_CATALOG_FILENAME):
                catalog_raw = raw
        except _INPUT_ERRORS:
            differences.append("runtime." + PurePosixPath(target).name)
    if str(PLUGIN_CONFIGURATION_RUNTIME_ROOT / MODEL_CATALOG_FILENAME) not in node["runtime_files"]:
        return
    directory = _mounted_path(volumes, str(PLUGIN_CONFIGURATION_RUNTIME_ROOT))
    if (directory / MODEL_DRAIN_FILENAME).exists() or (directory / MODEL_DRAIN_FILENAME).is_symlink():
        differences.append("runtime.model-drain")
    try:
        selected = decode_configuration_object(
            read_model_projection(directory / MODEL_GENERATION_FILENAME, maximum=32768).decode()
        )
        if catalog_raw is None or not model_projection_matches(selected, catalog_raw, catalog.configuration_digest):
            raise ValueError("model_generation_mismatch")
    except _INPUT_ERRORS:
        differences.append("runtime.model-generation")
    try:
        checks = decode_configuration_object(
            read_model_projection(directory / MODEL_CHECKS_FILENAME, maximum=MAX_DOCUMENT).decode()
        )
        uses = {u.binding_ref: u for service in catalog.services for u in service.bindings}
        if checks["configuration_digest"] != catalog.configuration_digest or set(checks["checks"]) != set(uses):
            raise ValueError("model_check_generation_mismatch")
        for ref, value in checks["checks"].items():
            result = ModelProtocolCheck.model_validate(value).result
            if result != "verified" and not (uses[ref].purpose == "ocr" and result == "unauthorized"):
                raise ValueError("model_check_failed")
    except _INPUT_ERRORS:
        differences.append("runtime.model-checks")
    for resource, spec in read_json(generation / "model-capacities.json").items():
        if spec["directory"]:
            try:
                verify_capacity(_mounted_path(volumes, spec["directory"]), resource, spec["slots"])
            except _INPUT_ERRORS:
                differences.append("runtime.capacity." + spec["capacity_ref"])


def active_configuration(root: Path, runner: CommandRunner) -> ConfigurationObject:
    file, sha = active_node(root)
    differences = []
    services = {}
    node_digest = None
    try:
        package = read_node_plan(read_json(file))
        node = package["node"]
        if "docker_engine" in node:
            runner = bind_engine(runner, node["docker_engine"])
        elif node["projects"] or node["providers"]:
            return {"schema": CONFIGURATION_SCHEMA, "configuration_digest": sha, "node_digest": package["node_digest"],
                    "services": {}, "differences": ["node.docker_engine"], "exit_code": 1}
        node_digest = package["node_digest"]
        if package["configuration_digest"] != sha:
            differences.append("node")
        frozen = {k: read_json(file.parent / ("source-" + k)) for k in SOURCE_FILES}
        plan = compile_configuration(frozen)
        if plan["configuration_digest"] != sha:
            differences.append("frozen.sources")
        # 本机节点含现场物化后的文件引用，单独核验。其余节点应等于编译结果。
        for name, doc in frozen_products(plan).items():
            if name != file.name:
                try:
                    if not product_matches(file.parent / name, doc):
                        differences.append(name)
                except _INPUT_ERRORS:
                    differences.append(name)
        spec = plan["nodes"][node["node"]]["node"]
        if any(node[k] != spec[k] for k in spec if k not in ("runtime_files", "projects")) or (
                [p["services"] for p in node["projects"]] != [p["services"] for p in spec["projects"]]):
            differences.append("node")
        catalog = DeploymentModelCatalog.model_validate(plan["catalog"])
        services = {s.service_ref: s.model_dump(mode="json") for s in catalog.services}
        for index, project in enumerate(node["projects"]):
            try:
                target = Path(project["file"])
                if target.parent != file.parent:
                    raise ValueError("frozen_project_owner_mismatch")
                template = read_project_template(project)
                for service, roles in project["services"].items():
                    volumes = template["services"][service].get("volumes", [])
                    if "workbench" in roles:
                        _inspect_mounts(node, volumes, file.parent, catalog, differences)
                    if "inference-route" in roles and plan["relay"] is not None:
                        from deploy.control_plane.model_transport import RELAY_CONFIG_PATH, running_relay_matches
                        if not product_matches(_mounted_path(volumes, str(RELAY_CONFIG_PATH)), plan["relay"]):
                            differences.append("runtime.relay.file")
                        if not running_relay_matches(runner, template["name"], service, plan["relay"]):
                            differences.append("runtime.relay.active")
            except _INPUT_ERRORS:
                differences.append(f"node.projects.{index}")
    except _INPUT_ERRORS:
        differences.append("frozen.configuration")
    return {"schema": CONFIGURATION_SCHEMA, "configuration_digest": sha, "node_digest": node_digest,
            "services": services, "differences": sorted(set(differences)), "exit_code": int(bool(differences))}


def configuration_status(root: Path, runner: CommandRunner) -> ConfigurationObject:
    result = active_configuration(root, runner)
    try:
        desired = compile_configuration(read_sources(root / "desired"))["configuration_digest"]
        if desired != result["configuration_digest"]:
            result["differences"].append("desired")
    except _INPUT_ERRORS:
        desired = None
        result["differences"].append("desired.invalid")
    result["desired_digest"] = desired
    result["exit_code"] = int(bool(result["differences"]))
    return result
