"""在业务节点发布冻结的模型配置；托管的 Web、推理中继和委托的数据服务按登记分工核验。"""

from __future__ import annotations

import hashlib
import subprocess
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from agent_contracts.deployment.docker_engine import DockerEngine
from agent_contracts.deployment.instance_spec import (
    CONFIGURATION_SCHEMA,
    MAX_SWITCH_WINDOW_SECONDS,
    ConfigurationInputError,
    ConfigurationObject,
    decode_configuration_object,
    digest,
    identifier,
    image_digest,
)
from agent_contracts.deployment.model_services import ChatModelRegistration
from agent_contracts.deployment.node_identity import local_node_identity
from agent_contracts.deployment.runtime_layout import (
    HOST_CONTROL_SECURE_PATH_V1,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_CONFIG_ROOT_PATH,
    KNOWLEDGE_STATIC_SECRET_ROOT_PATH,
    MODEL_CATALOG_FILENAME,
    MODEL_CHECKS_FILENAME,
    MODEL_GENERATION_FILENAME,
    PLUGIN_CONFIGURATION_RUNTIME_FILE,
    PLUGIN_CONFIGURATION_RUNTIME_ROOT,
    POSTGRES_MIGRATOR_CREDENTIAL_PATH,
    WORKBENCH_OCI_CONFIG_PATH,
)
from agent_contracts.foundation.strict_json import canonical_json_bytes
from agent_contracts.runtime.model_configuration import TEXT_CHECK_MAX_SECONDS
from app.schemas.model_catalog import ModelProtocolCheck
from deploy.control_plane.configuration_activation import (
    active_node,
    application_products,
    instance_entry_bytes,
)
from deploy.control_plane.configuration_consumers import ConsumerUpdate, consumer_impact
from deploy.control_plane.configuration_engine import bind_active_engine
from deploy.control_plane.configuration_plan import (
    compile_configuration,
    product_bytes,
    publish_files,
    read_document_bytes,
    read_json,
    read_sources,
)
from deploy.control_plane.configuration_provider import (
    PROVIDER_OBSERVATION_SCHEMA,
    observation_time,
    validate_observed_role,
)
from deploy.control_plane.configuration_status import active_configuration
from deploy.control_plane.configuration_switch import impact, run_window, write_json
from deploy.control_plane.configuration_transaction import (
    deployment_lock,
    edit_transition,
    frozen_sources,
    registered_lock_path,
)
from deploy.control_plane.contracts import CommandRunner
from deploy.control_plane.model_transport import RELAY_ADMIN_ADDRESS, RELAY_CONFIG_PATH
from deploy.node_services import manage_node_services, read_project_template
from host_filesystem.directory_lock import locked_directory
from host_filesystem.durability import fsync_directory
from host_filesystem.managed_file import replace_file
from host_filesystem.model_projection import model_projection_generation
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from runtime_control.model_switch import MODEL_DRAIN_FILENAME
from runtime_control.resource_files import prepare_capacity
from scripts.operations.edge_security import runtime
from scripts.operations.edge_security.runtime import resolve_host_control_executable


def _sha(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _select_model_projection(directory: Path, plan: ConfigurationObject) -> None:
    """活动指针与目录落盘后发布该代证明；读者不依靠目录和回执彼此自证。"""
    write_json(directory / MODEL_GENERATION_FILENAME,
               model_projection_generation(product_bytes(plan["catalog"]), plan["configuration_digest"]), 0o444)


def _docker(
    host: ConfigurationObject, args: list[str], payload: object | None = None, *,
    timeout: float = 30, deadline: float | None = None,
) -> bytes:
    engine = DockerEngine.parse(host.get("docker_engine"))
    environment = runtime.host_control_environment(tuple(Path(p) for p in HOST_CONTROL_SECURE_PATH_V1.split(":")))
    executable = resolve_host_control_executable(environment, "docker")
    raw = canonical_json_bytes(payload) if payload is not None else None
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise ConfigurationInputError("部署命令超过发布窗口")
    try:
        result = subprocess.run([executable, *engine.cli_host_arguments, *args], env=environment,
                                input=raw, capture_output=True, timeout=timeout, check=True)
    except (subprocess.SubprocessError, OSError) as error:
        raise ConfigurationInputError("部署命令失败 " + " ".join(args[:2])) from error
    if deadline is not None and time.monotonic() >= deadline:
        raise ConfigurationInputError("部署命令超过发布窗口")
    return result.stdout


def prepare_site(
    root: Path, sources: ConfigurationObject, *, update_consumers: bool = False
) -> tuple[ConfigurationObject, ConfigurationObject, ConfigurationObject]:
    plan = compile_configuration(sources)
    machine = local_node_identity(v["node"]["machine_id"] for v in plan["nodes"].values())
    (local,) = [
        n
        for n, v in plan["nodes"].items()
        if v["node"]["scope"] == "application" and v["node"]["machine_id"] == machine
    ]
    if plan["platform"] != "oci" or sources["instance.json"]["instance"] != root.name:
        raise ConfigurationInputError("业务节点与实例不匹配")
    projects = plan["nodes"][local]["node"]["projects"]
    registration = DockerEngine.parse(plan["nodes"][local]["node"].get("docker_engine"))
    host: dict[str, Any] = {"node": local, "docker_engine": registration.document()}
    before: ConfigurationObject = {}
    templates = {p["file"]: read_project_template(p) for p in projects}
    for project in projects:
        template = templates[project["file"]]
        for svc, roles in project["services"].items():
            item = template["services"][svc]
            if "workbench" in roles:
                binds = [v for v in item["volumes"] if v["type"] == "bind"]
                mounts = {v["target"]: Path(v["source"]) for v in binds}
                protected = {str(PLUGIN_CONFIGURATION_RUNTIME_ROOT), str(WORKBENCH_OCI_CONFIG_PATH)}
                candidate = str(KNOWLEDGE_CANDIDATE_LOCK_PATH)
                if plan["candidate_sha"] is not None:
                    protected.add(candidate)
                elif candidate in mounts:
                    raise ConfigurationInputError("未启用知识服务的实例不能挂载知识候选锁")
                if ("web_service" in host or len(mounts) != len(binds) or not protected <= mounts.keys()
                        or any(v.get("read_only") is not True for v in binds if v["target"] in protected)
                        or plan["environment"].get("LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE")
                        != str(PLUGIN_CONFIGURATION_RUNTIME_FILE)):
                    raise ConfigurationInputError("工作台配置必须来自本实例的唯一只读挂载")
                host.update(
                    web_project=template["name"],
                    web_service=svc,
                    plugin_dir=mounts[str(PLUGIN_CONFIGURATION_RUNTIME_ROOT)],
                    workbench=mounts[str(WORKBENCH_OCI_CONFIG_PATH)],
                )
                workbench_bytes = read_document_bytes(host["workbench"])
                plugin_bytes = read_document_bytes(host["plugin_dir"] / PLUGIN_CONFIGURATION_RUNTIME_FILE.name)
                before.update(workbench_sha=_sha(workbench_bytes),
                              plugins_sha=_sha(plugin_bytes))
                if decode_configuration_object(workbench_bytes.decode()) != plan["workbench"]:
                    raise ConfigurationInputError("在用工作台配置与登记不符")
                if (
                    sorted(decode_configuration_object(plugin_bytes.decode())["plugins"], key=lambda v: v["plugin_id"])
                    != plan["plugins"]["plugins"]
                ):
                    if not update_consumers:
                        raise ConfigurationInputError("在用插件声明与本次发布不符")
                    before["plugins_sha"] = _sha(product_bytes(plan["plugins"]))
                host["locks"] = {
                    row["directory"]: mounts[row["directory"]]
                    for row in plan["capacities"].values()
                    if row["directory"]
                }
                if candidate in mounts:
                    before["candidate_sha"] = _sha(read_document_bytes(mounts[candidate]))
                    if plan["candidate_sha"] != before["candidate_sha"]:
                        raise ConfigurationInputError("在用知识候选锁与本代编译输入不符")
                    secrets = KNOWLEDGE_STATIC_SECRET_ROOT_PATH.relative_to(KNOWLEDGE_CONFIG_ROOT_PATH)
                    host["knowledge_credential"] = (
                        mounts[candidate].parent / secrets / POSTGRES_MIGRATOR_CREDENTIAL_PATH.name
                    )
            if (relay := sources["models.json"].get("relay")) and svc == relay["service"]:
                if "inference-route" not in roles:
                    raise ConfigurationInputError("模型中继缺少已登记的生命周期角色")
                host.update(relay_service=svc, relay_project=template["name"])
    if "web_service" not in host or plan["workbench"] is None:
        raise ConfigurationInputError("缺少本机工作台配置或服务")
    products = application_products(root, plan, local, before, templates=templates)
    node_file = f"node-{local}.json"
    package = products[node_file]
    for project in package["node"]["projects"]:
        name = Path(project["file"]).name
        template = products[name]
        if template["name"] == host.get("relay_project"):
            relay_service = template["services"][host["relay_service"]]
            old, = [v for v in relay_service["volumes"] if v["target"] == str(RELAY_CONFIG_PATH)]
            if old["source"] != sources["models.json"]["relay"]["template_file"] or not old["read_only"]:
                raise ConfigurationInputError("推理中继模板挂载不符")
            old.update(source=str(root / "runtime/relay"), target=str(RELAY_CONFIG_PATH.parent))
        project["sha256"] = _sha(product_bytes(template))
    package["node"]["runtime_files"][str(PLUGIN_CONFIGURATION_RUNTIME_ROOT / MODEL_CATALOG_FILENAME)] = _sha(
        product_bytes(plan["catalog"])
    )
    package["node_digest"] = digest(package["node"])
    return plan, products, host


def _container(host: ConfigurationObject, project: str, service: str, *, deadline: float | None = None) -> str:
    data = _docker(host, ["ps", "-q", "--no-trunc", "--filter", "label=com.docker.compose.project=" + project,
                    "--filter", "label=com.docker.compose.service=" + service], deadline=deadline).decode().splitlines()
    if len(data) != 1 or len(data[0]) != 64:
        raise ConfigurationInputError("所选实例的运行服务不唯一")
    return data[0]


def application_probe(
    host: ConfigurationObject, payload: ConfigurationObject, deadline: float,
) -> ConfigurationObject:
    web = _container(host, host["web_project"], host["web_service"], deadline=deadline)
    command = ["python", "-B", "-m", "lyraflock_server.oci.model_verification"]
    args = ["exec", "-i", web, *command]
    return decode_configuration_object(_docker(host, args, payload, timeout=TEXT_CHECK_MAX_SECONDS + 7,
                                               deadline=deadline).decode())


def verify_consumers(
    host: ConfigurationObject,
    plan: ConfigurationObject,
    refs: list[str] | None = None,
    *,
    deadline: float | None = None,
) -> ConfigurationObject:
    uses = [b for s in plan["catalog"]["services"] for b in s["bindings"] if refs is None or b["binding_ref"] in refs]
    checks = {}
    for use in uses:
        ref = use["binding_ref"]
        for attempt in range(2):
            now = time.monotonic()
            # 为一次真实文本生成预留进程启停时间，仍服从外层发布截止时间。
            budget = TEXT_CHECK_MAX_SECONDS + 7 if use["purpose"] == "chat" else 22
            probe_deadline = min(now + budget, deadline) if deadline is not None else now + budget
            if probe_deadline <= now:
                raise ConfigurationInputError("模型协议核验超过发布窗口")
            try:
                observed = application_probe(host, {"action": "probe", "uses": [use]}, probe_deadline)
            except ConfigurationInputError as error:
                if time.monotonic() >= probe_deadline:
                    raise ConfigurationInputError("模型协议核验超过发布窗口") from error
                if attempt == 0 and use["purpose"] != "chat":
                    continue
                raise ConfigurationInputError("模型协议探针未完成 " + ref) from error
            allowed = ("verified", "unauthorized") if use["purpose"] == "ocr" else ("verified",)
            if set(observed) != {ref} or observed[ref]["result"] not in allowed:
                raise ConfigurationInputError("模型协议或身份不符 " + ref)
            try:
                ModelProtocolCheck.model_validate(observed[ref])
            except ValueError as error:
                raise ConfigurationInputError("模型协议回执无效 " + ref) from error
            checks.update(observed)
            break
    return {"configuration_digest": plan["configuration_digest"], "checks": checks}


def consumers_idle(
    host: ConfigurationObject, scopes: list[str], changes_route: bool, remaining: float,
) -> bool:
    deadline = time.monotonic() + remaining
    request = {"action": "pending", "scopes": scopes, "changing_endpoint": changes_route}
    result = application_probe(host, request, min(deadline, time.monotonic() + 15))
    if type(result.get("pending")) is not int or result["pending"] < 0:
        raise ConfigurationInputError("模型排队回执无效")
    if result["pending"]:
        return False
    if changes_route and any(s.startswith("chat:") for s in scopes):
        from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
        config = OciWorkbenchConfiguration.model_validate(read_json(host["workbench"]))
        endpoints = config.knowledge_service_endpoints
        if endpoints is None:
            return True
        network, ip = endpoints.control_container_network_address
        result = decode_configuration_object(
            _docker(
                host, [
                    "run",
                    "--rm",
                    "-i",
                    "--pull",
                    "never",
                    "--read-only",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--memory",
                    "192m",
                    "--pids-limit",
                    "48",
                    "--network",
                    network,
                    "--ip",
                    ip,
                    "--user",
                    "0:0",
                    "--mount",
                    f"type=bind,src={host['workbench']},dst={WORKBENCH_OCI_CONFIG_PATH},readonly",
                    "--mount",
                    f"type=bind,src={host['knowledge_credential']},dst={POSTGRES_MIGRATOR_CREDENTIAL_PATH},readonly",
                    "--entrypoint", "python", host["image"],
                    "-B", "-m", "lyraflock_server.oci.model_verification",
                ],
                {"action": "evaluations", "scopes": scopes},
                timeout=20,
                deadline=deadline,
            ).decode()
        )
    pending = result.get("pending")
    if type(pending) is not int or pending < 0:
        raise ConfigurationInputError("模型排队回执无效")
    return pending == 0


def guard_provider_receipts(plan: ConfigurationObject, directory: Path) -> None:
    for name, package in plan["nodes"].items():
        node = package["node"]
        if node["scope"] != "inference":
            continue
        proof = read_json(directory / f"node-{name}.json")
        try:
            clock = observation_time(proof["observed_at"])
            age = (datetime.now(UTC) - clock).total_seconds()
            if (
                not 0 <= age <= 900
                or proof["schema"] != PROVIDER_OBSERVATION_SCHEMA
                or proof["node"] != name
                or proof["machine_id"] != node["machine_id"]
                or proof["node_digest"] != package["node_digest"]
                or proof["configuration_digest"] != plan["configuration_digest"]
                or node["projects"]
                or not node["providers"]
                or set(proof["roles"]) != set(node["providers"])
            ):
                raise ValueError("provider_receipt_mismatch")
            for ref, owner in node["providers"].items():
                validate_observed_role(proof["roles"][ref], owner, clock)
        except (ValueError, KeyError, TypeError) as error:
            raise ConfigurationInputError("推理节点回读已过期、角色异常或不是本次计划") from error


def _reload(
    host: ConfigurationObject, root: Path, config: ConfigurationObject, *, deadline: float,
) -> None:
    relay = _container(host, host["relay_project"], host["relay_service"], deadline=deadline)
    _docker(host, ["exec", "-i", relay, "caddy", "reload", "--address", RELAY_ADMIN_ADDRESS, "--config", "-"], config,
            deadline=deadline)
    write_json(root / "runtime/relay/relay.json", config, 0o444)


def publish_release(root: Path, desired: Path, receipts: Path | None, expected: str, operation: str, window: int,
                    runner: CommandRunner, *, update_consumers: bool = False,
                    registration: ChatModelRegistration | None = None) -> ConfigurationObject:
    lock_file = registered_lock_path(root)
    with deployment_lock(lock_file):
        return _publish(
            root,
            desired,
            receipts,
            expected,
            operation,
            window,
            runner,
            lock_file,
            update_consumers,
            registration,
        )


def restore_model_projections(root: Path, expected: str, runner: CommandRunner) -> ConfigurationObject:
    """从当前活动代恢复只读模型展示，真实消费者与其他部署差异仍须通过核验。"""

    image_digest(expected, "expected")
    if not root.is_absolute() or root.resolve() != root:
        raise ConfigurationInputError("实例路径无效")
    with deployment_lock(registered_lock_path(root)), locked_directory(root.parent):
        node, current = active_node(root)
        if current != expected:
            raise ConfigurationInputError("活动版本已经变化")
        sources = frozen_sources(root, current)
        plan = compile_configuration(sources)
        if plan["configuration_digest"] != current:
            raise ConfigurationInputError("活动代的冻结源摘要不符")
        catalog = read_document_bytes(node.parent / MODEL_CATALOG_FILENAME)
        package = read_json(node)["node"]
        if catalog != product_bytes(plan["catalog"]) or package["runtime_files"].get(
            str(PLUGIN_CONFIGURATION_RUNTIME_ROOT / MODEL_CATALOG_FILENAME)
        ) != _sha(catalog):
            raise ConfigurationInputError("活动代未登记相同的冻结模型目录")
        observed = active_configuration(root, runner)
        allowed = {"runtime." + MODEL_CATALOG_FILENAME, "runtime.model-checks", "runtime.model-generation"}
        if set(observed["differences"]) - allowed:
            raise ConfigurationInputError("模型投影之外存在活动配置漂移")
        if manage_node_services(node, "status", runner=runner, expected_digest=current,
                                recovering_model_projections=True)["exit_code"]:
            raise ConfigurationInputError("活动代消费者尚未对齐")
        consumers = [(read_project_template(project), service)
                     for project in package["projects"] for service, roles in project["services"].items()
                     if "workbench" in roles]
        if len(consumers) != 1:
            raise ConfigurationInputError("活动代的工作台归属不唯一")
        template, service = consumers[0]
        locations = [Path(mount["source"]) for mount in template["services"][service]["volumes"]
                     if mount["type"] == "bind" and mount["target"] == str(PLUGIN_CONFIGURATION_RUNTIME_ROOT)]
        if len(locations) != 1:
            raise ConfigurationInputError("活动代的插件投影挂载不唯一")
        host = {"web_project": template["name"], "web_service": service, "plugin_dir": locations[0],
                "docker_engine": package.get("docker_engine")}
        checks = verify_consumers(host, plan)
        directory = host["plugin_dir"]
        replace_file(directory / MODEL_CATALOG_FILENAME, catalog, 0o444)
        write_json(directory / MODEL_CHECKS_FILENAME, checks, 0o444)
        if manage_node_services(node, "status", runner=runner, expected_digest=current)["exit_code"]:
            raise ConfigurationInputError("消费者未读取恢复后的模型目录")
        _select_model_projection(directory, plan)
        return {"schema": CONFIGURATION_SCHEMA, "configuration_digest": current, "differences": [], "exit_code": 0}


def _publish(
    root: Path,
    desired: Path,
    receipts: Path | None,
    expected: str,
    operation: str,
    window: int,
    runner: CommandRunner,
    lock_file: Path,
    update_consumers: bool,
    registration: ChatModelRegistration | None,
) -> ConfigurationObject:
    """用当前实例锁、配置摘要、节点回执和操作日志保护模型切换与同次失败恢复。"""
    image_digest(expected, "expected")
    identifier(operation, "operation")
    if not 1 <= window <= MAX_SWITCH_WINDOW_SECONDS or root.resolve() != root:
        raise ConfigurationInputError("发布窗口或实例路径无效")
    with locked_directory(root.parent):
        current_node, current = active_node(root)
        journal = root / "receipts" / f"publish-{operation}.json"
        inputs = journal.with_suffix(".inputs")
        prior = read_json(journal) if journal.exists() else None
        request: ConfigurationObject = {
            "action": "add-models" if update_consumers else "publish",
            "deployment_lock": str(lock_file),
        }
        if registration:
            request["registration"] = {"generation": expected, **asdict(registration)}
        def require_alignment() -> None:
            differences = active_configuration(root, runner)["differences"]
            if differences:
                raise ConfigurationInputError("活动配置存在漂移 " + ", ".join(differences))
        if prior:
            if prior.get("request") != request or prior["expected"] != expected:
                raise ConfigurationInputError("操作号已用于其他发布")
            if prior["phase"] == "complete":
                if prior["configuration_digest"] != current:
                    raise ConfigurationInputError("该操作已结束，活动版本已变化")
                require_alignment()
                if manage_node_services(current_node, "status", runner=runner, expected_digest=current)["exit_code"]:
                    raise ConfigurationInputError("已完成操作的运行角色发生漂移")
                return prior
            sources = frozen_sources(root, prior["configuration_digest"])
            edited = read_json(inputs / "edited.json")
        else:
            if current != expected:
                raise ConfigurationInputError("活动版本已经变化")
            edited = frozen_sources(root, expected) if registration else read_sources(root / "desired")
            sources = read_sources(desired)
        plan, products, host = prepare_site(root, sources, update_consumers=update_consumers)
        runner = bind_active_engine(root, host["docker_engine"], runner)
        if not prior:
            require_alignment()
        sha = plan["configuration_digest"]
        if prior and (prior["configuration_digest"] != sha or current not in (expected, sha)):
            raise ConfigurationInputError("活动版本或冻结操作输入已经变化")
        restoring = bool(prior and prior["phase"] == "restoring")
        marker = host["plugin_dir"] / MODEL_DRAIN_FILENAME
        if prior and (prior["phase"] == "restored" or current == sha != expected and prior["phase"] != "restoring"):
            active = active_configuration(root, runner)
            owns_drain = (marker.exists() and "affected" in prior
                and read_json(marker) == {"operation": operation, "scopes": prior["affected"]["scopes"]})
            if current == sha != expected:
                manage = manage_node_services(current_node, "status", runner=runner, expected_digest=sha)
                if manage["exit_code"]:
                    raise ConfigurationInputError("操作恢复时运行角色尚未对齐")
                if ("runtime.model-generation" in active["differences"]
                        and set(active["differences"]) <= {"runtime.model-generation", "runtime.model-drain"}
                        and ("runtime.model-drain" not in active["differences"] or owns_drain)):
                    _select_model_projection(host["plugin_dir"], plan)
                    active["differences"].remove("runtime.model-generation")
            if (
                owns_drain
                and active["differences"] == ["runtime.model-drain"]
            ):
                marker.unlink()
                fsync_directory(marker.parent)
                active["differences"].clear()
            if active["differences"]:
                raise ConfigurationInputError("操作恢复时活动投影与已提交的指针不符")
            if current == sha != expected:
                write_json(journal, {**prior, "phase": "complete"})
                return read_json(journal)
        if registration:
            baseline = frozen_sources(root, expected)
            entry = read_trusted_root_regular_v1(root / "lyfk", mode=0o700, maximum_bytes=16384)
            if (instance_entry_bytes(root) != entry
                    or not update_consumers
                    or registration.apply(baseline) != sources or baseline == sources):
                raise ConfigurationInputError("注册候选与活动服务授权不一致")
            # 仅模型名和用途绑定可变。物理推理分片须与已发布分片完全相同，服务协议仍须从工作台实测。
            for node_ref, package in plan["nodes"].items():
                if package["node"]["scope"] == "inference":
                    original = read_json(root / "generations" / expected[7:] / f"node-{node_ref}.json")
                    if package["node_digest"] != original["node_digest"]:
                        raise ConfigurationInputError("推理服务归属发生变化，请先发布该服务")
        elif not restoring:
            if receipts is None:
                raise ConfigurationInputError("模型配置变更需要本次编译的推理节点回执")
            guard_provider_receipts(plan, receipts)
        old_dir = root / "generations" / expected[7:]
        name = f"node-{host['node']}.json"
        old_node = old_dir / name
        generation = root / "generations" / sha[7:]
        publish_files(generation, products)
        pointer = read_json(root / "active.json")
        old_pointer = {**pointer, "configuration_digest":expected}
        new_pointer = {**pointer, "configuration_digest":sha}
        marker_dir = host["plugin_dir"]
        state = {"schema":CONFIGURATION_SCHEMA,"operation":operation,"expected":expected,"request":request,
                 "configuration_digest":sha,"node_digest":products[name]["node_digest"],"exit_code":0}
        def record(phase: str) -> None:
            write_json(journal, {**state, "phase":phase, "exit_code": int(phase == "restored")})
        def publish_inputs() -> None:
            edit_transition(root, edited, sources)
        def live_status(path: Path, generation_sha: str, action: Literal["status", "apply", "remove"]) -> None:
            result = manage_node_services(path, action, runner=runner, expected_digest=generation_sha)
            if result["exit_code"]:
                raise ConfigurationInputError("运行角色未与已选择的节点投影对齐")
        old_sources = frozen_sources(root, expected)
        previous = compile_configuration(old_sources)
        if previous["configuration_digest"] != expected:
            raise ConfigurationInputError("上一代冻结输入摘要不符")
        if sha == current and not restoring:
            require_alignment()
            live_status(current_node, current, "status")
            record("complete")
            return read_json(journal)
        change = consumer_impact(previous, plan) if update_consumers else impact(previous, plan)
        if not update_consumers and not change["capacities"] and not change["routes"]:
            raise ConfigurationInputError("本次发布没有可执行的模型变更")
        state["affected"] = change
        update = (
            ConsumerUpdate.prepare(
                previous, plan, host, read_json(old_node)["node"], products[name]["node"], products
            )
            if update_consumers
            else None
        )
        layouts = []
        for ref, cap in plan["capacities"].items():
            if cap["directory"] and ref in previous["capacities"] and (
                update or cap["capacity_ref"] in change["capacities"] or any(
                    s["capacity_ref"] == cap["capacity_ref"] and s["service_ref"] in change["routes"]
                    for s in plan["catalog"]["services"]
                )
            ):
                directory = host["locks"][cap["directory"]]
                path, new = prepare_capacity(directory, ref, cap["slots"])
                _, old = prepare_capacity(directory, ref, previous["capacities"][ref]["slots"])
                layouts.append((path, ref, old, new))
        checks: ConfigurationObject = {}
        baseline_checks = {}
        prior_file = marker_dir / MODEL_CHECKS_FILENAME
        if prior or prior_file.exists():
            retained = read_json(inputs / "checks.json") if prior else read_json(prior_file)
            if retained["configuration_digest"] == expected:
                baseline_checks = retained["checks"]
        probe_refs = change["bindings"]
        if registration:
            # 追加注册保留旧绑定的实测回执；新绑定和缺失回执的服务才消耗本次探针窗口。
            existing = {b["binding_ref"] for svc in previous["catalog"]["services"] for b in svc["bindings"]}
            probe_refs = [ref for ref in probe_refs if ref not in existing or ref not in baseline_checks]
        def apply() -> None:
            if update:
                write_json(marker_dir / MODEL_CATALOG_FILENAME, plan["catalog"], 0o444)
                update.apply(
                    inputs, forward=True, budget=lambda: int(window_end - time.monotonic()),
                    node=generation / name, expected=sha, runner=runner,
                )
            if change["routes"]:
                _reload(host, root, plan["relay"], deadline=window_end)
        def chat_bindings(compiled: ConfigurationObject) -> set[str]:
            return {b["binding_ref"] for svc in compiled["catalog"]["services"] for b in svc["bindings"]
                    if b["purpose"] == "chat"}
        def verify() -> None:
            observed = verify_consumers(host, plan, probe_refs, deadline=window_end)
            if (update and chat_bindings(plan) - chat_bindings(previous)
                    and application_probe(host, {"action": "prepare"}, window_end)
                    != {"exit_code": 0}):
                raise ConfigurationInputError("新模型的首版策略未准备成功")
            observed["checks"] = {**baseline_checks, **observed["checks"]}
            checks.update(observed)
        def restore() -> None:
            restore_end = time.monotonic() + window
            if update:
                write_json(marker_dir / MODEL_CATALOG_FILENAME, previous["catalog"], 0o444)
                update.apply(inputs, forward=False, budget=lambda: int(restore_end - time.monotonic()),
                             node=old_node, expected=expected, runner=runner)
            if change["routes"]:
                _reload(host, root, previous["relay"], deadline=restore_end)
            recovered = verify_consumers(host, previous, probe_refs, deadline=restore_end)
            recovered["checks"] = {**baseline_checks, **recovered["checks"]}
            write_json(marker_dir / MODEL_CATALOG_FILENAME, previous["catalog"], 0o444)
            write_json(marker_dir / MODEL_CHECKS_FILENAME, recovered, 0o444)
            edit_transition(root, sources, edited)
            write_json(root / "active.json", old_pointer)
            _select_model_projection(marker_dir, previous)
            record("restored")
        def commit() -> None:
            write_json(marker_dir / MODEL_CATALOG_FILENAME, plan["catalog"], 0o444)
            write_json(marker_dir / MODEL_CHECKS_FILENAME, checks, 0o444)
            live_status(generation / name, sha, "status")
            publish_inputs()
            write_json(root / "active.json", new_pointer)
            _select_model_projection(marker_dir, plan)
        if not prior:
            live_status(old_node, expected, "status")
            snapshots = {
                "edited.json": edited,
                "checks.json": {"configuration_digest": expected, "checks": baseline_checks},
            }
            if update:
                snapshots.update(update.original_files())
            publish_files(inputs, snapshots)
            record("prepared")
        # applying/restoring 在排空并取锁后持久化；原关闭标记仍在时，恢复不依赖已停止的工作台。
        # run_window 先核对同号用途标记，再重新取得全部容量锁。
        drained = bool(update and prior and prior["phase"] in ("applying", "restoring")
                       and prior.get("affected") == change and marker.exists())
        window_end = time.monotonic() + window
        run_window(
            marker_dir=marker_dir,
            operation=operation,
            change=change,
            layouts=layouts,
            timeout=window,
            idle=lambda t: drained or consumers_idle(host, change["scopes"], bool(change["routes"]) and not update, t),
            phase_changed=record,
            apply=apply,
            verify=verify,
            restore=restore,
            commit=commit,
            recovering=bool(
                prior and prior["phase"] != "complete" and (marker_dir / MODEL_DRAIN_FILENAME).exists()
            ),
            restoring=restoring,
        )
        if not restoring:
            record("complete")
        return read_json(journal)
