"""正式发布冻结知识查询绑定的纯投影；不读取安装、不创建资源、不包含凭据原文。"""

from __future__ import annotations

import ipaddress
import re
import stat
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Final

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.layout import DeploymentReleaseLayout
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_APPLICATION_READER_PATH,
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_EMBEDDING_INSTANCE_PATH,
    KNOWLEDGE_STORAGE_CAPACITY_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
    MODEL_RESOURCE_LOCK_DIRECTORY_PATH,
)

KNOWLEDGE_QUERY_SECRET_NAMES: Final = ("postgres_query_reader_credentials", "qdrant_read_only_api_key")


def _path(value: object) -> PurePosixPath:
    """只接受规范绝对 POSIX 路径，不消解现场链接或授予宿主访问能力。"""
    if not isinstance(value, str):
        raise ValueError("knowledge_query_binding_invalid")
    path = PurePosixPath(value)
    if (not path.is_absolute() or path.as_posix() != value or ".." in path.parts
            or any(character in value for character in "\x00\r\n\\")):
        raise ValueError("knowledge_query_binding_invalid")
    return path


def _fact(value: object, *, directory: bool, allow_files: bool = False) -> None:
    """闭合身份事实；目录不接受大小、时间或递归树摘要。"""
    required = {"source", "kind", "device", "inode", "uid", "gid", "mode"}
    if not directory:
        required |= {"size", "sha256"}
    if (not isinstance(value, dict) or not required <= value.keys()
            or not value.keys() - required <= {"acl_sha256", "files"}):
        raise ValueError("knowledge_query_binding_invalid")
    if "files" in value and not allow_files:
        raise ValueError("knowledge_query_binding_invalid")
    source = _path(value["source"])
    if value["kind"] != ("directory" if directory else "file"):
        raise ValueError("knowledge_query_binding_invalid")
    for field in ("device", "inode", "uid", "gid", "mode"):
        if type(value[field]) is not int or not 0 <= value[field] <= 9_007_199_254_740_991:
            raise ValueError("knowledge_query_binding_invalid")
    if (value["uid"], value["gid"]) != (0, 0) or value["mode"] & 0o022:
        raise ValueError("knowledge_query_binding_invalid")
    if (not stat.S_ISDIR(value["mode"]) if directory else not stat.S_ISREG(value["mode"])):
        raise ValueError("knowledge_query_binding_invalid")
    for field in ({"acl_sha256"} & value.keys()) | (set() if directory else {"sha256"}):
        if not isinstance(value[field], str) or re.fullmatch(r"[0-9a-f]{64}", value[field]) is None:
            raise ValueError("knowledge_query_binding_invalid")
    if not directory and (type(value["size"]) is not int or not 0 < value["size"] <= 67_108_864):
        raise ValueError("knowledge_query_binding_invalid")
    if allow_files:
        if not isinstance(value.get("files"), dict) or len(value["files"]) != 4:
            raise ValueError("knowledge_query_binding_invalid")
        for name, entry in value["files"].items():
            if not isinstance(name, str) or PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts:
                raise ValueError("knowledge_query_binding_invalid")
            _fact(entry, directory=False)
            if _path(entry["source"]) != source / name:
                raise ValueError("knowledge_query_binding_invalid")


def validate_knowledge_query_binding(value: object) -> Mapping[str, Any]:
    """核验部署投影消费的字段；宿主身份子域由 KB adapter 的唯一身份合同验证。"""
    required = {
        "schema_version", "instance_id", "deployment_identity", "root_directories", "network_plan", "source_commit",
        "candidate_lock_sha256", "installation_record_sha256", "mounts", "query_secrets", "networks",
    }
    if (not isinstance(value, dict) or set(value) != required
            or type(value["schema_version"]) is not int or value["schema_version"] != 3):
        raise ValueError("knowledge_query_binding_invalid")
    for key in ("candidate_lock_sha256", "installation_record_sha256"):
        if not isinstance(value[key], str) or re.fullmatch(r"[0-9a-f]{64}", value[key]) is None:
            raise ValueError("knowledge_query_binding_invalid")
    if not isinstance(value["mounts"], dict) or len(value["mounts"]) != 9:
        raise ValueError("knowledge_query_binding_invalid")
    if (not isinstance(value["source_commit"], str)
            or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value["source_commit"]) is None
            or not isinstance(value["deployment_identity"], dict) or not isinstance(value["root_directories"], dict)
            or set(value["root_directories"]) != {"approved", "run"}):
        raise ValueError("knowledge_query_binding_invalid")
    for root in value["root_directories"].values():
        if (not isinstance(root, dict) or set(root) != {"device", "inode", "mode", "uid", "gid"}
                or any(type(number) is not int or number < 0 for number in root.values())
                or not stat.S_ISDIR(root["mode"]) or (root["uid"], root["gid"]) != (0, 0)
                or root["mode"] & 0o022):
            raise ValueError("knowledge_query_binding_invalid")
    fixed = {str(target) for target in (
        KNOWLEDGE_APPLICATION_READER_PATH,
        KNOWLEDGE_BINDING_PROBE_PATH, KNOWLEDGE_BINDING_RECORD_ROOT_PATH, KNOWLEDGE_CANDIDATE_LOCK_PATH,
        KNOWLEDGE_CANONICAL_ROOT_PATH, KNOWLEDGE_STORAGE_CAPACITY_PATH, KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
    )}
    targets = set(value["mounts"])
    dynamic = targets - fixed - {str(KNOWLEDGE_EMBEDDING_INSTANCE_PATH)}
    if not fixed <= targets or len(dynamic) != 2:
        raise ValueError("knowledge_query_binding_invalid")
    tokenizer = [target for target in dynamic
                 if isinstance(target, str) and _path(target).parent == PurePosixPath("/data")]
    timezone = [target for target in dynamic if isinstance(target, str)
                and _path(target).parent == PurePosixPath("/opt/lyraflock-kb/tzdb") and target.endswith(".whl")]
    if len(tokenizer) != 1 or len(timezone) != 1:
        raise ValueError("knowledge_query_binding_invalid")
    for target, entry in value["mounts"].items():
        if (not isinstance(target, str) or not isinstance(entry, dict)
                or not isinstance(entry.get("source"), str)):
            raise ValueError("knowledge_query_binding_invalid")
        _path(target)
        _fact(entry, directory=target in {str(KNOWLEDGE_BINDING_RECORD_ROOT_PATH),
                                         str(KNOWLEDGE_CANONICAL_ROOT_PATH), tokenizer[0]},
              allow_files=target == tokenizer[0])
    if not isinstance(value["query_secrets"], dict) or set(value["query_secrets"]) != set(KNOWLEDGE_QUERY_SECRET_NAMES):
        raise ValueError("knowledge_query_binding_invalid")
    for name, entry in value["query_secrets"].items():
        _fact(entry, directory=False)
        if (not isinstance(entry, dict) or entry.get("kind") != "file"
                or (entry.get("uid"), entry.get("gid"), entry.get("mode")) != (0, 0, 0o100400)
                or not isinstance(entry.get("sha256"), str) or re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]) is None
                or type(entry.get("size")) is not int or not 0 < entry["size"] <= 65536
                or not isinstance(entry.get("source"), str)
                or PurePosixPath(entry["source"]).name != name):
            raise ValueError("knowledge_query_binding_invalid")
    if not isinstance(value["networks"], dict) or set(value["networks"]) != {"knowledge_data", "knowledge_embedding"}:
        raise ValueError("knowledge_query_binding_invalid")
    resources = KnowledgeInstanceResourcesV1.from_object(value["deployment_identity"].get("instance_resources"))
    if (value["instance_id"] != resources.instance_id
            or value["network_plan"] != resources.network_plan.to_json_object()):
        raise ValueError("knowledge_query_instance_binding_invalid")
    for name, entry in value["networks"].items():
        if (not isinstance(entry, dict)
                or set(entry) != {"name", "id", "production_address", "candidate_address"}
                or entry["name"] != resources.network(name)
                or not isinstance(entry["id"], str) or re.fullmatch(r"[0-9a-f]{64}", entry["id"]) is None):
            raise ValueError("knowledge_query_binding_invalid")
        role = "data" if name == "knowledge_data" else "embedding"
        if (entry["production_address"], entry["candidate_address"]) != (
            resources.network_plan.address(role, 20), resources.network_plan.address(role, 21),
        ):
            raise ValueError("knowledge_query_network_plan_binding_invalid")
        for field in ("production_address", "candidate_address"):
            if not isinstance(entry[field], str) or str(ipaddress.IPv4Address(entry[field])) != entry[field]:
                raise ValueError("knowledge_query_binding_invalid")
    return value


def knowledge_query_network_addresses(binding: Mapping[str, Any], *, candidate: bool) -> dict[str, str]:
    """消费由 KB domain 冻结的阶段地址声明，纯预检不复制 endpoint profile 地址表。"""
    checked = validate_knowledge_query_binding(dict(binding))
    field = "candidate_address" if candidate else "production_address"
    return {name: entry[field] for name, entry in checked["networks"].items()}


def knowledge_query_compose_fragment(
    binding: Mapping[str, Any], release: DeploymentReleaseLayout, *, network_addresses: Mapping[str, str],
) -> dict[str, Any]:
    """投影后端只读查询附件与共享模型许可；网关和维护进程不取得查询凭据。"""
    checked = validate_knowledge_query_binding(dict(binding))
    if set(network_addresses) != set(checked["networks"]):
        raise ValueError("knowledge_query_network_addresses_invalid")
    volumes = [{"type": "bind", "source": fact["source"], "target": target, "read_only": True,
                "bind": {"create_host_path": False}}
               for target, fact in checked["mounts"].items()]
    volumes.extend({"type": "bind", "source": str(release.knowledge_query_secret_root / name),
                    "target": "/run/secrets/" + name, "read_only": True,
                    "bind": {"create_host_path": False}} for name in KNOWLEDGE_QUERY_SECRET_NAMES)
    volumes.append({"type": "bind", "source": str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH),
                    "target": str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH), "read_only": True,
                    "bind": {"create_host_path": False}})
    return {"services": {"backend": {"volumes": volumes,
                                      "networks": {name: {"ipv4_address": address}
                                                   for name, address in network_addresses.items()}}},
            "networks": {name: {"external": True, "name": fact["name"]}
                         for name, fact in checked["networks"].items()}}


def knowledge_query_generated_files(release: DeploymentReleaseLayout) -> tuple[Path, ...]:
    """返回 release 的查询绑定、Compose 片段与查询凭据副本路径。"""
    return (release.knowledge_query_binding, release.knowledge_compose,
            *(release.knowledge_query_secret_root / name for name in KNOWLEDGE_QUERY_SECRET_NAMES))


__all__ = ["KNOWLEDGE_QUERY_SECRET_NAMES", "knowledge_query_compose_fragment", "knowledge_query_generated_files",
           "knowledge_query_network_addresses",
           "validate_knowledge_query_binding"]
