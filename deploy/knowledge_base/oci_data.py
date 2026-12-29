"""在知识实例所属节点安装 PostgreSQL、Qdrant 和本地存储策略。"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import ISOLATED_KNOWLEDGE_RUN_LABEL, KNOWLEDGE_STORAGE_CAPACITY_PATH
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from deploy.knowledge_base import KnowledgeInstallationError
from deploy.knowledge_base.install_linux import (
    _POSTGRES_DATA_TARGET,
    _POSTGRES_TMPFS,
    _inspect,
    _postgres_service_arguments,
    ensure_knowledge_network,
    initialize_knowledge_postgres,
    install_knowledge_catalog,
    prepare_data_service_inputs,
    prepare_qdrant_mounts,
    run_knowledge_install_job,
)
from deploy.knowledge_base.install_support import (
    ensure_directory,
    write_install_file,
)
from deploy.knowledge_base.instance_directory import knowledge_run
from deploy.knowledge_base.network_preflight import require_available_network_plan
from deploy.network_inventory import ipv4_route_inventory
from deploy.protected_instances import check_protected_instances
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1


def install_data_catalog(
    isolated_root: Path, resources: KnowledgeInstanceResourcesV1, *, run_ref: str, backend_image_id: str,
    verifying: bool,
) -> None:
    """为新安装初始化 PostgreSQL 目录，或核验当前实例的目录身份。"""
    require_uuidv7_v1(run_ref, field_name="run_ref")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", backend_image_id):
        raise KnowledgeInstallationError("data_catalog_image_id_invalid")
    image = _inspect("image", backend_image_id)
    if (not image or image["Id"] != backend_image_id or image["Config"]["Labels"].get(
        "com.lyraflock.image.role"
    ) != "backend" or (image["Os"], image["Architecture"]) != ("linux", "amd64")):
        raise KnowledgeInstallationError("data_catalog_image_invalid")
    with knowledge_run(isolated_root, instance=resources.instance_id, run_ref=run_ref) as (root, _):

        def job(name: str, options: list[str], arguments: list[str]) -> dict[str, Any]:
            return run_knowledge_install_job(
                name, run_ref=run_ref, run_root=root, image_reference=backend_image_id,
                image_id=backend_image_id, options=options, arguments=arguments,
            )

        install_knowledge_catalog(root, root / "config/lyraflock-kb", resources,
                                  KnowledgeServiceEndpointsV1.from_instance(resources), job=job,
                                  python="/app/.venv/bin/python", verifying=verifying)


def _bind(source: Path, target: str, readonly: bool) -> dict[str, object]:
    return {"type": "bind", "source": str(source), "target": target, "read_only": readonly,
            "bind": {"create_host_path": False}}


def install_data_services(
    *, source: Path, isolated_root: Path, run_ref: str, resources: KnowledgeInstanceResourcesV1, protected: Path,
    storage_capacity_profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION,
) -> dict[str, str]:
    """只在独占实例根安装数据面，用完整镜像摘要及运行标签核对现有卷与服务。"""
    require_uuidv7_v1(run_ref, field_name="run_ref")
    plan = resources.network_plan
    check_protected_instances(protected, roots=(str(isolated_root),),
                              networks=(plan.data_subnet, plan.embedding_subnet, plan.application_subnet))
    with knowledge_run(isolated_root, instance=resources.instance_id, run_ref=run_ref, enroll=True) as (root, _):
        install_storage_capacity(root, resources, storage_capacity_profile)
        return _install_locked(source, root, resources, run_ref)


def install_storage_capacity(
    root: Path, resources: KnowledgeInstanceResourcesV1, profile: StorageCapacityProfileV1,
) -> Path:
    """独立数据部署只登记本节点的持久卷策略。模型服务自行管理推理容量。"""
    profile = StorageCapacityProfileV1.from_installation_value(profile)
    path = Path(resources.isolated_host_path(KNOWLEDGE_STORAGE_CAPACITY_PATH, root))
    ensure_directory(path.parent)
    write_install_file(path, canonical_json_bytes_v1({"storage_capacity_profile": profile.value,
        "colocated_embedding_gpu": None}))
    return path


def _install_locked(
    source: Path, root: Path, resources: KnowledgeInstanceResourcesV1, run_ref: str,
) -> dict[str, str]:
    plan = resources.network_plan
    ensure_directory(root, mode=0o700)
    endpoints = KnowledgeServiceEndpointsV1.from_instance(resources)
    candidate_bytes = (source / "docs/knowledge_base/contract/candidate-lock.json").read_bytes()
    candidate = json.loads(candidate_bytes)
    images = {}
    ids = {}
    for role, key in (("postgres", "postgresql-control-18.6"), ("qdrant", "qdrant-retrieval-1.20.0")):
        artifact = candidate["components"][key]["artifact"]
        reference = artifact["reference"].rsplit(":", 1)[0] + "@" + artifact["linux_amd64_manifest_digest"]
        image = _inspect("image", reference)
        if (not image or image["Os"] != "linux" or image["Architecture"] != "amd64"
                or reference not in image.get("RepoDigests", [])):
            raise KnowledgeInstallationError("installation_image_not_available:" + key)
        images[role], ids[role] = reference, image["Id"]
    names = subprocess.check_output(["docker", "network", "ls", "--format", "{{.ID}}", "--no-trunc"], text=True).split()
    networks = []
    for name in names:
        network = _inspect("network", name)
        if network is None:
            raise KnowledgeInstallationError("installation_network_inventory_changed")
        networks.append(network)
    routes = subprocess.check_output(["ip", "-o", "-4", "route", "show", "table", "all"], text=True)
    require_available_network_plan(resources, run_ref=run_ref, owner_label=ISOLATED_KNOWLEDGE_RUN_LABEL,
                                   networks=networks, routes=ipv4_route_inventory(routes))
    for role in ("data", "embedding", "application"):
        ensure_knowledge_network(getattr(resources, role + "_network"), run_ref=run_ref,
                                 subnet=getattr(plan, role + "_subnet"), gateway=plan.address(role, 1),
                                 internal=role != "application")

    config = ensure_directory(root / "config/lyraflock-kb")
    baseline = candidate["document_version"] + ":sha256:" + hashlib.sha256(candidate_bytes).hexdigest()
    prepare_data_service_inputs(config, endpoints, baseline=baseline)
    pgdata = ensure_directory(root / "data/lyraflock-kb/postgres", uid=999, gid=999, mode=0o700)

    def initialize(name: str, key: str, options: list[str], arguments: list[str]) -> dict[str, Any]:
        if key != "postgresql-control-18.6":
            raise KnowledgeInstallationError("data_service_bootstrap_image_invalid")
        return run_knowledge_install_job(name, run_ref=run_ref, run_root=root, image_reference=images["postgres"],
                                         image_id=ids["postgres"], options=options, arguments=arguments)

    initialize_knowledge_postgres(root, config, resources, endpoints, job=initialize)
    qdrant_volumes = prepare_qdrant_mounts(root, config, endpoints)
    labels = {ISOLATED_KNOWLEDGE_RUN_LABEL: run_ref}
    common = {"read_only": True, "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
              "restart": "unless-stopped", "init": True, "labels": labels,
              "logging": {"driver": "local", "options": {"max-size": "20m", "max-file": "5"}}}
    pg = candidate["components"]["postgresql-control-18.6"]["fixed_parameters"]
    project = "lyraflock-" + resources.instance_id + "-knowledge"
    owned = subprocess.check_output(["docker", "ps", "-aq", "--no-trunc", "--filter",
                                     "label=com.docker.compose.project=" + project], text=True).split()
    for cid in owned:
        previous = _inspect("container", cid)
        if not previous or previous["Config"]["Labels"].get(ISOLATED_KNOWLEDGE_RUN_LABEL) != run_ref:
            raise KnowledgeInstallationError("data_service_owner_conflict")
    services = {
        "postgres": {**common, "image": images["postgres"], "user": "999:999", "cpus": pg["cpu_limit"],
                     "pids_limit": pg["pids_limit"], "mem_limit": "4g", "entrypoint": ["postgres"],
                     "command": _postgres_service_arguments(candidate), "tmpfs": [_POSTGRES_TMPFS],
                     "volumes": [_bind(pgdata, _POSTGRES_DATA_TARGET, False)],
                     "networks": {"data": {"ipv4_address": endpoints.postgres_hostaddr}}},
        "qdrant": {**common, "image": images["qdrant"], "user": "1000:1000", "cpus": 2, "mem_limit": "8g",
                   "pids_limit": 512, "entrypoint": ["/qdrant/qdrant"],
                   "command": ["--config-path", qdrant_volumes[-1][1]],
                   "volumes": [_bind(*binding) for binding in qdrant_volumes],
                   "tmpfs": ["/tmp:rw,nodev,nosuid,noexec,uid=1000,gid=1000,mode=0700,size=64m"],
                   "environment": {"QDRANT_INIT_FILE_PATH": "/tmp/.qdrant-initialized"},
                   "networks": {"data": {"ipv4_address": endpoints.qdrant_host}}},
    }
    spec = root / "data-services.compose.json"
    write_install_file(spec, json.dumps({"name": project, "services": services,
                             "networks": {"data": {"external": True, "name": resources.data_network}}},
                            sort_keys=True).encode(), mode=0o600)
    compose = ["compose", "--project-name", project, "--file", str(spec)]
    subprocess.run(["docker", *compose, "up", "-d", "--no-build", "--pull", "never"], check=True, timeout=60)
    receipts = {}
    for role in services:
        cid = subprocess.check_output(["docker", *compose, "ps", "-q", role], text=True).strip()
        observed = _inspect("container", cid) if cid else None
        if (not observed or observed["Image"] != ids[role] or observed["Config"]["Labels"].get(
            ISOLATED_KNOWLEDGE_RUN_LABEL
        ) != run_ref or not observed["State"]["Running"]):
            raise KnowledgeInstallationError("data_service_start_failed:" + role)
        receipts[role] = observed["Id"]
    return receipts
