"""实例配置的稳定身份、宿主归属和只读资产引用。实例声明不保存容器 ID。"""

from __future__ import annotations

import hashlib
import re
from pathlib import PurePosixPath
from typing import Any

from agent_contracts.deployment.docker_engine import DockerEngine
from agent_contracts.deployment.node_identity import valid_node_identity
from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from agent_contracts.knowledge.primitives import require_uuidv7_v1

type ConfigurationObject = dict[str, Any]

COMPILER_CONTRACT = "lyraflockConfiguration/2"
INSTANCE_SCHEMA = "lyraflockInstance/v1"
NODE_PLAN_SCHEMA = "lyraflockNodePlan/v1"
CONFIGURATION_SCHEMA = "lyraflockConfigurationCheck/v1"
DEFAULT_SWITCH_WINDOW_SECONDS = 60
MAX_SWITCH_WINDOW_SECONDS = 600
EMBEDDING_BINDING_REF = "knowledge-embedding"
INFERENCE_ROLES = frozenset({"generation", "embedding", "reranking", "ocr-inference"})


class ConfigurationInputError(ValueError):
    """仅包含声明位置与可安全披露的失败原因。"""


def decode_configuration_object(text: str) -> ConfigurationObject:
    """解码节点配置或回执，拒绝在需要对象的位置传入数组或标量。"""
    value = loads_strict_json(text)
    if not isinstance(value, dict):
        raise ConfigurationInputError("配置输入须为 JSON 对象")
    return value


def fields(value: object, required: str, location: str) -> dict[str, Any]:
    """精确核对字段集合，报错指到声明位置，避免将现场值写入日志。"""
    if not isinstance(value, dict) or set(value) != set(required.split()):
        raise ConfigurationInputError(f"{location}:字段集合不符")
    return value


def table(value: object, location: str) -> dict[str, Any]:
    if not isinstance(value, dict) or len(value) > 512:
        raise ConfigurationInputError(f"{location}:预期有界对象")
    for key in value:
        identifier(key, location)
    return value


def identifier(value: object, location: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", value):
        raise ConfigurationInputError(f"{location}:引用无效")
    return value


def path_ref(value: object, location: str) -> str:
    if (not isinstance(value, str) or not value.startswith("/") or value.startswith("//")
            or str(PurePosixPath(value)) != value or ".." in PurePosixPath(value).parts or "\x00" in value):
        raise ConfigurationInputError(f"{location}:预期规范绝对路径")
    return value


def image_digest(value: object, location: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise ConfigurationInputError(f"{location}:摘要无效")
    return value


def digest(document: object) -> str:
    return "sha256:" + hashlib.sha256(canonical_json_bytes(document)).hexdigest()


def validate_owner(owner: object, nodes: ConfigurationObject, location: str) -> None:
    if not isinstance(owner, dict) or owner.get("node") not in nodes:
        raise ConfigurationInputError(f"{location}.node:未知节点")
    kind = owner.get("kind")
    if kind == "managed":
        fields(owner, "kind node project service", location)
        if owner["project"] not in nodes[owner["node"]]["projects"]:
            raise ConfigurationInputError(f"{location}.project:未知项目")
        identifier(owner["service"], location)
    elif kind in ("external", "delegated"):
        fields(owner, "kind node container image", location)
        if not isinstance(owner["container"], str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", owner["container"]
        ):
            raise ConfigurationInputError(f"{location}.container:预期稳定容器名")
        image_digest(owner["image"], location)
    else:
        raise ConfigurationInputError(f"{location}.kind:未知生命周期所有者")


def validate_instance(value: object) -> dict[str, Any]:
    src = fields(
        value, "schema instance run_ref nodes services settings workbench profile secret_slots", "instance.json"
    )
    if src["schema"] != INSTANCE_SCHEMA:
        raise ConfigurationInputError("instance.json.schema:不支持的配置版本")
    identifier(src["instance"], "instance.json.instance")
    require_uuidv7_v1(src["run_ref"], field_name="run_ref")
    nodes = table(src["nodes"], "instance.json.nodes")
    if not nodes:
        raise ConfigurationInputError("instance.json.nodes:缺少节点")
    machines = set()
    for key, node in nodes.items():
        loc = f"instance.json.nodes.{key}"
        oci = isinstance(node, dict) and node.get("platform") == "oci"
        fields(node, "machine_id scope platform projects" + (" docker_engine" if oci else ""), loc)
        if oci:
            try:
                DockerEngine.parse(node["docker_engine"])
            except ValueError as exc:
                raise ConfigurationInputError(f"{loc}.docker_engine:本地端点、服务或引擎身份无效") from exc
        if (node["scope"] not in ("application", "inference") or node["platform"] not in ("oci", "native")
                or not valid_node_identity(node["machine_id"])
                or node["machine_id"] in machines):
            raise ConfigurationInputError(f"{loc}:节点身份或平台冲突")
        machines.add(node["machine_id"])
        paths = set()
        for ref, project in table(node["projects"], loc).items():
            fields(project, "file sha256", f"{loc}.projects.{ref}")
            path = path_ref(project["file"], loc)
            if path in paths or node["platform"] != "oci":
                raise ConfigurationInputError(f"{loc}.projects:项目重复或平台不支持")
            paths.add(path)
            image_digest(project["sha256"], loc)
    roles = set()
    for key, service in table(src["services"], "instance.json.services").items():
        loc = f"instance.json.services.{key}"
        fields(service, "owner roles", loc)
        validate_owner(service["owner"], nodes, loc)
        if (
            nodes[service["owner"]["node"]]["scope"] != "application"
            or not isinstance(service["roles"], list)
            or not service["roles"]
        ):
            raise ConfigurationInputError(f"{loc}:应用服务归属或角色无效")
        for role in service["roles"]:
            identifier(role, loc)
            if role in roles or role in INFERENCE_ROLES:
                raise ConfigurationInputError(f"{loc}:角色归属冲突")
            roles.add(role)
    for slot, target in table(src["secret_slots"], "instance.json.secret_slots").items():
        if not isinstance(target, str) or not target or target in (".", ".."):
            raise ConfigurationInputError(f"instance.json.secret_slots.{slot}:凭据引用无效")
        if not re.fullmatch(r"[\w.-]+", target):
            path_ref(target, f"instance.json.secret_slots.{slot}")
    if not isinstance(src["settings"], dict):
        raise ConfigurationInputError("instance.json.settings:预期设置映射")
    if not isinstance(src["profile"], dict) or not all(isinstance(v, str) for v in src["profile"].values()):
        raise ConfigurationInputError("instance.json.profile:预期字符串映射")
    if src["workbench"] is not None and not isinstance(src["workbench"], dict):
        raise ConfigurationInputError("instance.json.workbench:格式无效")
    return src
