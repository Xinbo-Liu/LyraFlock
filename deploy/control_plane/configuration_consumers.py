"""工作台软件更新和追加模型绑定的发布边界。已登记用途保留原快照与所有者。"""

import stat
from collections.abc import Callable
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from agent_contracts.deployment.instance_spec import (
    ConfigurationInputError,
    ConfigurationObject,
    decode_configuration_object,
    image_digest,
)
from agent_contracts.deployment.model_services import MODEL_ENV
from agent_contracts.deployment.runtime_layout import PLUGIN_CONFIGURATION_RUNTIME_FILE
from deploy.control_plane.configuration_plan import product_bytes, read_document_bytes, read_json
from deploy.control_plane.configuration_transaction import restore_files, snapshot_files
from deploy.control_plane.contracts import CommandRunner
from deploy.node_services import manage_node_services, read_project_template
from host_filesystem.managed_file import replace_file
from runtime_control.capacity import capacity_selector_path, resource_lock_path
from runtime_control.resource_files import enable_capacity


def consumer_impact(previous: ConfigurationObject, candidate: ConfigurationObject) -> ConfigurationObject:
    """追加授权范围内的模型与用途绑定，保持实例归属和现有模型不变。"""
    old, new = previous["sources"], candidate["sources"]
    original, proposed = old["instance.json"], deepcopy(new["instance.json"])
    if any(proposed["secret_slots"].get(k) != v for k, v in original["secret_slots"].items()):
        raise ConfigurationInputError("消费者发布不能替换既有凭据槽")
    proposed["secret_slots"] = original["secret_slots"]
    if proposed != original or old["plugins.source.json"] != new["plugins.source.json"]:
        raise ConfigurationInputError("消费者发布要求保留应用设置、数据服务和其他插件")
    models, target = old["models.json"], new["models.json"]
    changing = {"services", "capacities", "bindings", "relay"}
    if {k: v for k, v in target.items() if k not in changing} != {k: v for k, v in models.items() if k not in changing}:
        raise ConfigurationInputError("消费者发布要求保留嵌入与准入策略")
    old_relay, new_relay = models.get("relay", {}), target.get("relay", {})
    old_routes, new_routes = old_relay.get("routes", {}), new_relay.get("routes", {})
    if ({k: v for k, v in old_relay.items() if k != "routes"} != {k: v for k, v in new_relay.items() if k != "routes"}
            or any(new_routes.get(k) != v for k, v in old_routes.items())):
        raise ConfigurationInputError("消费者发布只能向现有中继追加独立服务路由")
    for key, cap in models["capacities"].items():
        if target["capacities"].get(key) != cap:
            raise ConfigurationInputError("消费者发布要求保留现有容量和锁")
    for key, service in models["services"].items():
        adopted = target["services"].get(key, {})
        if ({k: v for k, v in adopted.items() if k not in ("models", "registration")} != {
                k: v for k, v in service.items() if k not in ("models", "registration")}
                or any(adopted["models"].get(alias) != model for alias, model in service["models"].items())):
            raise ConfigurationInputError("消费者发布不能替换已登记的服务或模型")
    existing = {b["binding_ref"] for b in models["bindings"]}
    if [b for b in target["bindings"] if b["binding_ref"] in existing] != models["bindings"]:
        raise ConfigurationInputError("消费者发布须保留已有用途的顺序、模型身份和访问授权")
    prior_chat = next((b for b in models["bindings"] if b["purpose"] == "chat"), None)
    if prior_chat and next(b for b in target["bindings"] if b["purpose"] == "chat") != prior_chat:
        raise ConfigurationInputError("消费者发布不能隐式切换主绑定")
    uses = [u for s in candidate["catalog"]["services"] for u in s["bindings"]]
    return {"capacities": [], "routes": sorted(new_routes.keys() - old_routes.keys()),
            "services": [s["service_ref"] for s in candidate["catalog"]["services"]],
            "bindings": [u["binding_ref"] for u in uses],
            "scopes": sorted({u["purpose"] + ":" + u["policy_ref"] for u in uses if u["purpose"] in ("chat", "ocr")})}


def consumer_projects(
    previous: ConfigurationObject, candidate: ConfigurationObject, products: ConfigurationObject, *, restart_web: bool
) -> dict[str, list[str]]:
    """只允许更新模型环境与插件投影，所有服务的镜像和挂载保持不变。"""
    old = {}
    for project in previous["projects"]:
        spec = read_project_template(project)
        old[spec["name"]] = spec
    updates = {}
    next_projects = {products[Path(p["file"]).name]["name"]: p for p in candidate["projects"]}
    if set(next_projects) != set(old) or len(next_projects) != len(candidate["projects"]):
        raise ConfigurationInputError("消费者发布不能改变项目名称或归属")
    for name, p in next_projects.items():
        template = deepcopy(products[Path(p["file"]).name])
        before = old[name]
        if template["services"].keys() != before["services"].keys():
            raise ConfigurationInputError("消费者发布不能增减应用容器")
        selected = []
        for svc, item in template["services"].items():
            prior = before["services"][svc]
            image_digest(item["image"].rsplit("@", 1)[-1], "consumer.image")
            if item != prior or restart_web and "workbench" in p["services"][svc]:
                selected.append(svc)
            if "workbench" in p["services"][svc] and "environment" in item and "environment" in prior:
                item["environment"] = {**{k: v for k, v in item["environment"].items() if k not in MODEL_ENV},
                                       **{k: v for k, v in prior["environment"].items() if k in MODEL_ENV}}
        if template != before:
            raise ConfigurationInputError("追加模型不能改变软件镜像、服务或挂载")
        if selected:
            updates[name] = selected
    return updates


@dataclass
class ConsumerUpdate:
    projects: dict[str, list[str]]
    new_resources: list[tuple[Path, str, int]]
    lock_files: dict[Path, int]
    plugin: Path
    previous_plugins: ConfigurationObject
    plugins: ConfigurationObject

    @classmethod
    def prepare(
        cls,
        previous: ConfigurationObject,
        plan: ConfigurationObject,
        host: ConfigurationObject,
        old_node: ConfigurationObject,
        node: ConfigurationObject,
        products: ConfigurationObject,
    ) -> Self:
        plugin = host["plugin_dir"] / PLUGIN_CONFIGURATION_RUNTIME_FILE.name
        projects = consumer_projects(old_node, node, products, restart_web=previous["plugins"] != plan["plugins"])
        resources, files = [], {}
        for ref, cap in plan["capacities"].items():
            if ref not in previous["capacities"] and cap["directory"]:
                directory = host["locks"][cap["directory"]]
                lock = resource_lock_path(directory, ref)
                files[lock] = files[capacity_selector_path(lock)] = 0o444
                resources.append((directory, ref, cap["slots"]))
        return cls(projects, resources, files, plugin, previous["plugins"], plan["plugins"])

    def original_files(self) -> ConfigurationObject:
        result: ConfigurationObject = {}
        if self.lock_files:
            result["new-locks.json"] = snapshot_files(self.lock_files)
        if self.previous_plugins != self.plugins:
            raw = read_document_bytes(self.plugin)
            info = self.plugin.lstat()
            if (
                sorted(decode_configuration_object(raw.decode())["plugins"], key=lambda v: v["plugin_id"])
                != self.previous_plugins["plugins"]
            ):
                raise ConfigurationInputError("在用插件声明已经变化")
            result["plugin.json"] = {
                "raw": raw.decode(),
                "mode": stat.S_IMODE(info.st_mode),
                "uid": info.st_uid,
                "gid": info.st_gid,
            }
        return result

    def apply(
        self, inputs: Path, *, forward: bool, budget: Callable[[], int], node: Path,
        expected: str, runner: CommandRunner,
    ) -> None:
        if forward:
            for directory, ref, slots in self.new_resources:
                enable_capacity(directory, ref, slots)
        if self.previous_plugins != self.plugins:
            original = read_json(inputs / "plugin.json")
            raw = product_bytes(self.plugins) if forward else original["raw"].encode()
            replace_file(self.plugin, raw, original["mode"], uid=original["uid"], gid=original["gid"])
        def remaining() -> int:
            seconds = budget()
            if seconds <= 0:
                raise ConfigurationInputError("消费者切换已超过操作窗口")
            return seconds
        limit = getattr(runner, "limit_command_timeout", None)
        with limit(remaining) if callable(limit) else nullcontext():
            result = manage_node_services(
                node, "apply", runner=runner, expected_digest=expected, recreate=self.projects, wait_budget=remaining,
            )
            if result["exit_code"]:
                raise ConfigurationInputError("消费者未与已选择的节点投影对齐")
        if not forward and self.lock_files:
            restore_files(self.lock_files, read_json(inputs / "new-locks.json"))
