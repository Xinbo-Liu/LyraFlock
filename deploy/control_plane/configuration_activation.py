"""从当前实例声明渲染应用节点的 Compose 配置与管理入口。"""

from __future__ import annotations

import hashlib
import os
import shlex
import sys
import tempfile
from copy import deepcopy
from pathlib import Path

from agent_contracts.deployment.docker_engine import DockerEngine
from agent_contracts.deployment.instance_spec import (
    ConfigurationInputError,
    ConfigurationObject,
    digest,
    identifier,
    image_digest,
)
from agent_contracts.deployment.node_identity import local_node_identity
from agent_contracts.deployment.runtime_layout import KNOWLEDGE_CANDIDATE_LOCK_PATH, WORKBENCH_OCI_CONFIG_PATH
from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from deploy.control_plane.configuration_plan import (
    frozen_products,
)
from deploy.node_services import require_service_image
from host_filesystem.durability import fsync_directory
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from scripts.common.repository_layout import REPOSITORY_ROOT


def instance_entry_bytes(root: Path) -> bytes:
    """由本发布的命令登记、解释器和实例目录生成可执行入口。"""
    from deploy.cli_catalog import COMMAND_DESCRIPTIONS
    routes: dict[str, list[str]] = {}
    for spec in COMMAND_DESCRIPTIONS:
        if spec.instance_argument:
            routes.setdefault(spec.instance_argument, []).append("/".join(spec.operator_path))
    bound_cases = []
    for flag, paths in routes.items():
        target = "$root/desired" if flag == "--desired" else "$root"
        bound_cases.append(f'  {"|".join(paths)}) set -- "$@" {flag} "{target}" ;;')
    q = shlex.quote
    registration = q(str(REPOSITORY_ROOT / "deploy/control_plane/model_registration.py"))
    return f"""#!/bin/sh
set -eu
root={q(str(root))}
scope=instance
if [ "${{1-}}" = "--operator" ]; then
  scope=operator
  shift
  if [ "$#" -eq 0 ]; then set -- --help; fi
elif [ "$#" -eq 0 ]; then
  set -- config status
fi
if [ "$#" -eq 1 ] && [ "$1" = "model-registration" ]; then
  exec {q(sys.executable)} -IB {registration} --instance-root "$root"
fi
case "${{1-}}/${{2-}}" in
{chr(10).join(bound_cases)}
  *)
    if [ "$scope" = instance ]; then
      echo '请选择实例支持的 config 或 node 子命令' >&2
      exit 2
    fi ;;
esac
exec {q(sys.executable)} -IB {q(str(REPOSITORY_ROOT / "deploy/deploy.py"))} --operator "$@"
""".encode()


def install_local_entry(directory: Path, root: Path) -> None:
    """安装本次发布的实例命令。已有入口只可核验，禁止覆盖。"""
    content = instance_entry_bytes(root)
    entry = directory / "lyfk"
    if entry.exists():
        old = read_trusted_root_regular_v1(entry, mode=0o700, maximum_bytes=16384)
        if old == content:
            fsync_directory(directory)
            return
        raise ConfigurationInputError("实例运维入口已由其他控制器绑定")
    with tempfile.TemporaryDirectory(dir=directory, prefix=".entry-") as tmp:
        pending = Path(tmp) / "command"
        with open(os.open(pending, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o700), "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(pending, entry)
    fsync_directory(directory)


def active_node(root: Path) -> tuple[Path, str]:
    """只认可本实例活动指针引用的机器分片；提供方节点无需复制业务输入。"""
    pointer = loads_strict_json(
        read_trusted_root_regular_v1(root / "active.json", mode=0o600, maximum_bytes=65536).decode()
    )
    if not isinstance(pointer, dict) or set(pointer) != {"schema", "configuration_digest", "instance", "nodes"}:
        raise ConfigurationInputError("configuration_pointer_invalid")
    if pointer["schema"] != "lyraflockActiveConfiguration/v1" or root.name != pointer["instance"]:
        raise ConfigurationInputError("configuration_pointer_owner_invalid")
    generation = image_digest(pointer["configuration_digest"], "active.configuration_digest")[7:]
    machine = local_node_identity(pointer["nodes"])
    name = identifier(pointer["nodes"][machine], "active.nodes")
    return root / "generations" / generation / f"node-{name}.json", pointer["configuration_digest"]


def application_products(
    root: Path,
    plan: ConfigurationObject,
    application: str,
    before: ConfigurationObject,
    *,
    templates: ConfigurationObject,
) -> ConfigurationObject:
    """从已核验的项目和实例声明冻结当前应用环境及挂载摘要。"""
    products = frozen_products(plan)
    node_file = f"node-{application}.json"
    # 修改冻结副本，保留未物化的跨平台编译结果。
    package = deepcopy(plan["nodes"][application])
    registration = package["node"].get("docker_engine")
    engine = DockerEngine.parse(registration) if registration is not None else None
    generation = root / "generations" / plan["configuration_digest"][7:]
    runtime_files = {
        str(WORKBENCH_OCI_CONFIG_PATH): before["workbench_sha"],
        plan["environment"]["LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE"]: before["plugins_sha"],
    }
    if plan["candidate_sha"] is not None:
        runtime_files[str(KNOWLEDGE_CANDIDATE_LOCK_PATH)] = before["candidate_sha"]
    package["node"]["runtime_files"] = runtime_files
    for index, item in enumerate(package["node"]["projects"]):
        template = templates[item["file"]]
        for service, roles in item["services"].items():
            if "workbench" in roles:
                template["services"][service]["environment"] = dict(plan["environment"])
        # 项目迁入冻结目录后，所有资源引用必须仍指向同一位置。
        if set(template) - {"name", "services", "networks", "volumes"}:
            raise ConfigurationInputError("Compose 含未支持的外部模板输入")
        for service in template["services"].values():
            require_service_image(service, (root.name, package["node"]["run_ref"]))
            if any(key in service for key in ("env_file", "extends", "build", "configs", "secrets", "label_file")):
                raise ConfigurationInputError("Compose 含需按原目录解释的输入")
            for mount in service.get("volumes", []):
                if (
                    not isinstance(mount, dict)
                    or mount.get("type") == "bind"
                    and not Path(mount["source"]).is_absolute()
                ):
                    raise ConfigurationInputError("Compose 含相对挂载")
                if (engine and mount.get("type") == "bind"
                        and mount.get("target") in ("/run/lyraflock-engine/docker.sock", "/var/run/docker.sock")):
                    mount["source"] = engine.socket_path
        filename = f"compose-{application}-{index}.json"
        products[filename] = template
        item.update(file=str(generation / filename),
                    sha256="sha256:" + hashlib.sha256(canonical_json_bytes(template) + b"\n").hexdigest())
    package["node_digest"] = digest(package["node"])
    from deploy.node_services import read_node_plan
    read_node_plan(package, package["node"]["machine_id"])
    products[node_file] = package
    return products
