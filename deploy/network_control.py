"""实例网络查询的宿主编排；复用登记身份和有界查询，不创建容器或探测外部网络。"""

from __future__ import annotations

import base64
import os
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_INPUT_SPECS,
    DEPLOYMENT_SECRET_BINDINGS,
    RUNTIME_CONFIG_ENVIRONMENT_PREFIX,
    deployment_input_specs_by_role,
    deployment_tls_bindings_by_role,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_CONTAINER_FILESYSTEM,
    DEPLOYMENT_GATEWAY_COMMAND_SPEC,
    DEPLOYMENT_SERVICE_ROLES,
)
from agent_contracts.deployment.layout import DeploymentReleaseLayout
from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID, compose_application_root_path
from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.runtime.network import (
    NETWORK_DOCUMENT_MAX_BYTES,
    NETWORK_QUERY_BUDGET_SECONDS,
    NETWORK_SHOW_SCHEMA,
    network_component,
    parse_network_projection,
    unavailable_runtime_components,
)
from deploy.bounded_subprocess import BoundedProcessExecutable, run_bounded_process
from deploy.cli_contract import CliDocumentResult
from deploy.control_plane.contracts import CommandRunner, DeploymentControlError, Diagnostic
from deploy.control_plane.runtime_evidence import registered_service_runtime_evidence
from deploy.host_file_security import read_stable_bytes
from deploy.operator_control import _require_active_release_unchanged, _StatusQuery
from deploy.runtime_module_authorization import authorized_python_module_args

if TYPE_CHECKING:
    from deploy.operator_control import OperatorContext


def _document(instance: dict[str, object]) -> dict[str, Any]:
    """构造网络查询文档；组件状态未知不改变查询成功退出码。"""
    return {"schema": NETWORK_SHOW_SCHEMA, "instance": instance, "sampled_at": datetime.now(UTC).isoformat(),
            "components": [], "issues": [], "exit_code": 0, "connectivity_tested": False}


def _merge_projection(document: dict[str, Any], locations: dict[str, str], projection: dict[str, Any]) -> None:
    """人工定位与可版本化机器事实分别传递，不把文件路径塞进稳定错误。"""
    document["components"].extend(projection["components"])
    document["issues"].extend(projection["issues"])
    locations.update(projection["locations"])
    document["instance"]["configuration_identity"] = projection.get("identity", {})
    for name, summary in projection.get("public_certificates", {}).items():
        item = next((item for item in document["components"] if item["ref"] == "certificate." + name), None)
        if item is not None:
            item["values"]["summary"] = summary


def _container_network(role: str, inspected: Mapping[str, Any], evidence: dict[str, object]) -> dict[str, Any]:
    """只投影 inspect 的网络字段，不输出完整 Env、命令、标签或挂载正文。"""
    network = inspected.get("NetworkSettings", {})
    item = network_component("container." + role, "topology", {
        "port_bindings": inspected.get("HostConfig", {}).get("PortBindings", {}),
        "networks": {name: {key: value.get(key) for key in ("IPAddress", "IPPrefixLen", "Gateway",
                                                          "GlobalIPv6Address", "GlobalIPv6PrefixLen")}
                     for name, value in network.get("Networks", {}).items()},
    })
    item["verification"], item["evidence"] = "container_identity_verified", evidence
    return item


def _environment(inspected: Mapping[str, Any]) -> dict[str, str]:
    """内部读取创建环境供逐键核对；未选中的值永不序列化或记录。"""
    return dict(value.split("=", 1) for value in inspected.get("Config", {}).get("Env", [])
                if isinstance(value, str) and "=" in value)


def _locate_mounts(locations: dict[str, str], inspected: Mapping[str, Any]) -> None:
    """按实际挂载关联容器路径；不把登记路径当成已核对的宿主文件。"""
    mounts = inspected.get("Mounts", [])
    ordered = sorted(mounts, key=lambda row: len(row.get("Destination", "")), reverse=True)
    for key, location in tuple(locations.items()):
        for mount in ordered:
            destination, source = mount.get("Destination"), mount.get("Source")
            if isinstance(destination, str) and isinstance(source, str):
                try:
                    relative = PurePosixPath(location).relative_to(destination)
                except ValueError:
                    continue
                locations[key + ".host"] = str(PurePosixPath(source) / relative)
                break


def _locate_sources(components: list[dict[str, Any]], locations: dict[str, str], *, context: OperatorContext,
                    environment: Mapping[str, str], inspected: Mapping[str, Any]) -> None:
    """保留实际加载来源，并关联中央部署别名、文件投影及创建环境差异。"""
    created = _environment(inspected)
    _locate_mounts(locations, inspected)
    inputs = {spec.backend_environment_name or spec.name: spec for spec in DEPLOYMENT_INPUT_SPECS}
    secrets = {binding.runtime_environment_name: binding for binding in DEPLOYMENT_SECRET_BINDINGS}
    for item in components:
        compared, drift, missing, mount_drift, mount_unknown = [], [], [], [], []
        for source in item.get("sources", {}).values():
            key = source.get("key")
            spec, binding = inputs.get(key), secrets.get(key)
            registered_key = binding.host_environment_name if binding else spec.name if spec else key
            if registered_key not in environment:
                if key in created and source.get("kind") == "environment":
                    source["kind"] = "container_creation_environment"
                continue
            expected = (str(DEPLOYMENT_CONTAINER_FILESYSTEM.secret_target(binding.target_name))
                        if binding else environment[registered_key])
            kind = ("deployment_projection" if binding else "profile" if registered_key in context.profile
                    else "deployment_derived" if spec and spec.derived_value_kind else "deployment_default")
            registered = {"kind": kind, "key": registered_key,
                "location_ref": "profile" if registered_key in context.profile else "resolved_environment"}
            source["registered_source"] = registered
            if binding:
                ref = "registered." + registered_key
                locations[ref] = environment[registered_key]
                registered["file_location_ref"] = ref
            compared.append(key)
            if key not in created:
                missing.append(key)
            elif created[key] != expected:
                drift.append(key)
                if source.get("kind") == "environment":
                    source["kind"] = "container_creation_environment"
            elif source.get("kind") == "environment":
                source["kind"] = kind
            if "location_ref" not in source:
                source["location_ref"] = registered["location_ref"]
            if binding and (location := source.get("location_ref")):
                actual = locations.get(location + ".host")
                if actual is None:
                    mount_unknown.append(key)
                elif actual != environment[registered_key]:
                    mount_drift.append(key)
        if compared:
            item["evidence"]["creation_environment_keys"] = compared
            item["evidence"]["different_environment_keys"] = drift
            item["evidence"]["missing_environment_keys"] = missing
            item["evidence"]["different_mount_keys"] = mount_drift
            item["evidence"]["unverified_mount_keys"] = mount_unknown
            if item["verification"] == "not_checked":
                item["verification"] = ("creation_environment_differs" if drift or missing or mount_drift
                                        else "creation_environment_matches")


def caddy_network(configuration: Mapping[str, Any]) -> dict[str, Any]:
    """读取 Caddy 官方 adapt JSON 的网络结构；不解析 Caddyfile 语法或复制默认值。"""
    http = configuration.get("apps", {}).get("http", {})
    values: dict[str, Any] = {"servers": [], "upstreams": [], "source_rules": [],
        "tls": {"certificates_configured": bool(configuration.get("apps", {}).get("tls", {}).get("certificates"))}}

    def routes(value: object, matches: tuple[dict[str, Any], ...] = ()) -> None:
        """只收集原配置树中的网络白名单字段，忽略日志及任意请求 Header。"""
        if isinstance(value, list):
            for entry in value:
                routes(entry, matches)
        elif isinstance(value, dict):
            local = tuple({key: match[key] for key in ("path", "path_regexp", "method", "remote_ip") if key in match}
                          for match in value.get("match", []))
            matches += tuple(match for match in local if match)
            if value.get("handler") == "reverse_proxy":
                transport = value.get("transport", {})
                values["upstreams"].append({"route_matches": list(matches), "upstreams": [{"dial": upstream.get("dial")}
                    for upstream in value.get("upstreams", [])], "transport": {key: transport[key] for key in
                    ("protocol", "dial_timeout", "response_header_timeout", "read_timeout", "write_timeout")
                    if key in transport}, "trusted_proxies": value.get("trusted_proxies", [])})
            if "remote_ip" in value:
                values["source_rules"].append(value["remote_ip"])
            for key in ("routes", "handle", "match"):
                if key in value:
                    routes(value[key], matches)

    for name, server in http.get("servers", {}).items():
        policies = [{**{key: policy[key] for key in ("protocol_min", "protocol_max", "alpn") if key in policy},
                     "client_certificate_authentication": policy.get("client_authentication", {}).get(
                         "mode", "not_required")} for policy in server.get("tls_connection_policies", [])]
        values["servers"].append({"name": name, "tls_connection_policies": policies, **{key: server[key] for key in
            ("listen", "protocols", "read_timeout", "read_header_timeout", "write_timeout", "idle_timeout",
             ) if key in server}})
        routes(server.get("routes", []))
    item = network_component("gateway", "inbound_and_forward", values)
    item["verification"] = "adapted_file_only"
    return item


def _edge_materials(context: OperatorContext, locations: dict[str, str], *,
                    adapted: Mapping[str, Any] | None, inspected: Mapping[str, Any],
                    deadline: float) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """优先定位正式 adapt 引用的实际挂载；登记材料单独标注，私钥只记录位置。"""
    role = deployment_input_specs_by_role()["edge_tls_root"].name
    root = context.profile.get(role)
    bindings = deployment_tls_bindings_by_role()
    registered = {name: str(Path(root) / bindings[name].canonical_file_name)
                  for name in ("certificate", "private_key")} if root else {}
    files = (adapted.get("apps", {}).get("tls", {}).get("certificates", {}).get("load_files", [])
             if adapted is not None else [])
    if adapted is None:
        files = [{"certificate": registered.get("certificate"), "key": registered.get("private_key")}]
    items: list[dict[str, Any]] = []
    certificates: dict[str, str] = {}
    cache: dict[str, str | None] = {}
    for index, fileset in enumerate(files):
        name = "edge" if index == 0 else f"edge.{index}"
        paths = {name + "." + field: fileset[key] for field, key in
                 (("certificate", "certificate"), ("private_key", "key")) if isinstance(fileset.get(key), str)}
        if adapted is not None:
            _locate_mounts(paths, inspected)
        locations.update(paths)
        item = network_component("certificate." + name, "inbound", {
            field + "_file": {"location_ref": name + "." + field} for field in ("certificate", "private_key")
            if name + "." + field in paths}, state="configured" if paths else "unconfigured",
            sources={"materials": {"kind": "adapted_file" if adapted is not None else "profile",
                "key": "apps.tls.certificates.load_files" if adapted is not None else role,
                "location_ref": ("caddy.runtime.host" if "caddy.runtime.host" in locations else "caddy.runtime")
                    if adapted is not None else "profile"}})
        item["verification"] = "adapted_file_only" if adapted is not None else "registered_file_only"
        for field, registered_path in registered.items():
            ref = "edge.registered." + field
            locations[ref] = registered_path
            item["values"]["registered_" + field + "_file"] = {"location_ref": ref}
        if adapted is not None:
            item["evidence"]["different_registered_files"] = [field for field, path in registered.items()
                if (actual := paths.get(name + "." + field + ".host")) is not None and actual != path]
        path = paths.get(name + ".certificate" + (".host" if adapted is not None else ""))
        reason = "certificate_summary_not_collected"
        if path is not None and time.monotonic() < deadline:
            if path not in cache:
                try:
                    cache[path] = read_stable_bytes(Path(path), maximum_bytes=64 * 1024).decode("ascii")
                except (OSError, UnicodeError):
                    cache[path] = None
            if (public_pem := cache[path]) is not None:
                certificates[name] = public_pem
            else:
                reason = "certificate_unavailable_or_invalid"
        elif path is not None:
            reason = "collection_budget_exhausted"
        item["values"]["summary"] = {"state": "unknown", "reason": reason}
        items.append(item)
    if not items:
        items.append(dict(network_component("certificate.edge", "inbound", {}, state="unknown"),
                          reason="adapted_certificate_files_unavailable"))
    return items, certificates



def declared_ingress(environment: Mapping[str, str], *, profile: Mapping[str, str]) -> dict[str, Any]:
    """中央部署字段保留登记入口、来源和容器网段；不推断 NAT 或网关未声明的默认值。"""
    values, sources, invalid = {}, {}, []
    for role in ("public_bindings", "edge_source_cidrs", "network_cidr"):
        spec = deployment_input_specs_by_role()[role]
        if spec.name in environment:
            try:
                values[role] = spec.parser(environment[spec.name])
            except ValueError:
                invalid.append(spec.name)
            sources[role] = {"key": spec.name, "kind": "profile" if spec.name in profile else "deployment_derived",
                             "location_ref": "profile" if spec.name in profile else "resolved_environment"}
    item = network_component("registered_ingress", "inbound_and_topology", values,
                             state="invalid" if invalid else "configured" if values else "unconfigured",
                             sources=sources)
    if invalid:
        item["evidence"]["invalid_fields"] = invalid
    return item


def managed_network(context: OperatorContext, *, runner: CommandRunner) -> CliDocumentResult:
    """在同一五秒预算和精确活动实例上采集；结束前复核活动指针未切换。"""
    _require_active_release_unchanged(context)
    query = _StatusQuery(runner, time.monotonic() + NETWORK_QUERY_BUDGET_SECONDS)
    locations = {"profile": str(context.profile_path), "instance": str(context.instance_root)}
    document = _document({"kind": "compose", "release_id": context.active_release.name
                          if context.active_release is not None else None})
    if context.active_release is None:
        document["components"].append(declared_ingress(context.profile, profile=context.profile))
        document["issues"].append("active_release_unavailable")
        document["components"].extend(unavailable_runtime_components(
            "active_release_unavailable", existing=document["components"]))
        _require_active_release_unchanged(context)
        return CliDocumentResult(NETWORK_SHOW_SCHEMA, document, {"locations": locations})
    release = context.active_release
    material = query.release(release)
    document["instance"]["instance_id"] = material.instance_id
    ingress = declared_ingress(material.environment, profile=context.profile)
    topology = material.topology
    ingress["values"]["registered_services"] = {role.value: {
        "service": endpoint.compose_service_name, "internal_port": endpoint.internal_http_port,
        "container_ipv4": str(address)} for role, (endpoint, address) in topology.service_bindings.items()}
    locations["runtime_topology"] = str(DeploymentReleaseLayout(release).instance_runtime_topology)
    ingress["sources"]["registered_services"] = {"kind": "deployment_projection", "location_ref": "runtime_topology"}
    document["components"].append(ingress)
    locations["resolved_environment"] = str(DeploymentReleaseLayout(release).resolved_environment)
    containers: dict[str, tuple[str, dict[str, Any]]] = {}
    for role in DEPLOYMENT_SERVICE_ROLES:
        try:
            evidence = registered_service_runtime_evidence(release, role, query, query=material)
            identifier = str(evidence["container_id"])
            payload = loads_strict_json(query.run(("docker", "container", "inspect", identifier)).stdout)
            if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
                raise ValueError("network_container_inspect_invalid")
            inspected = payload[0]
            document["components"].append(_container_network(role, inspected, evidence))
            containers[role] = identifier, inspected
        except DeploymentControlError as error:
            if any(diagnostic.code in {"REGISTERED_SERVICE_IDENTITY_INVALID", "REGISTERED_SERVICE_CONTAINER_INVALID"}
                   for diagnostic in error.diagnostics):
                raise
            document["issues"].append(role + "_runtime_unavailable")
        except (OSError, ValueError, KeyError, TypeError):
            document["issues"].append(role + "_runtime_unavailable")
    adapted: dict[str, Any] | None = None
    gateway_inspected: dict[str, Any] = {}
    if "gateway" in containers and containers["gateway"][1].get("State", {}).get("Running"):
        identifier, gateway_inspected = containers["gateway"]
        try:
            result = query.run(("docker", "exec", identifier, *DEPLOYMENT_GATEWAY_COMMAND_SPEC.adaptation_command))
            parsed = loads_strict_json(result.stdout)
            if not isinstance(parsed, dict):
                raise ValueError("network_gateway_configuration_invalid")
            item = caddy_network(parsed)
            mounted = {"caddy.runtime": str(DEPLOYMENT_GATEWAY_COMMAND_SPEC.configuration_path)}
            _locate_mounts(mounted, gateway_inspected)
            locations.update(mounted)
            item["sources"] = {"configuration": {"kind": "adapted_file", "location_ref": (
                "caddy.runtime.host" if "caddy.runtime.host" in locations else "caddy.runtime")}}
            document["components"].append(item)
            adapted = parsed
        except (DeploymentControlError, OSError, ValueError):
            document["issues"].append("gateway_configuration_unavailable")
    if adapted is None:
        document["components"].append(dict(network_component("gateway", "inbound_and_forward", {}, state="unknown"),
                                            reason="gateway_configuration_unavailable"))
    materials, certificates = _edge_materials(context, locations, adapted=adapted,
        inspected=gateway_inspected, deadline=query.deadline)
    document["components"].extend(materials)
    if "backend" in containers and containers["backend"][1].get("State", {}).get("Running"):
        identifier, inspected = containers["backend"]
        try:
            module = authorized_python_module_args(release, "backend", "scripts.operations.runtime.network_show")
            args = ["docker", "exec", "--user", f"{RUNTIME_UID}:{RUNTIME_GID}", identifier, "python", "-B", *module,
                    "--runtime-root", str(compose_application_root_path()), "--budget-seconds",
                    str(min(NETWORK_QUERY_BUDGET_SECONDS, query.remaining())),
                    "--deadline-monotonic", str(query.deadline - 0.1)]
            if certificates:
                args.extend(("--public-certificates", base64.b64encode(
                    dumps_canonical_json(certificates).encode("utf-8")).decode("ascii")))
            result = query.run(tuple(args))
            projection = parse_network_projection(result.stdout)
            _locate_sources(projection["components"], projection["locations"], context=context,
                            environment=material.environment, inspected=inspected)
            _merge_projection(document, locations, projection)
        except (DeploymentControlError, OSError, ValueError):
            document["issues"].append("runtime_projection_unavailable")
    document["components"].extend(unavailable_runtime_components(
        "runtime_projection_unavailable", existing=document["components"]))
    from deploy.network_dependencies import knowledge_network, postgres_network

    for name, action, target in (("managed_postgres", postgres_network, context.instance_root),
                                 ("knowledge", knowledge_network, release)):
        try:
            document["components"].extend(query.collect(name, action, target, locations))
        except (DeploymentControlError, OSError, ValueError, ImportError):
            document["components"].append(dict(network_component(name, "managed_service", {}, state="unknown"),
                                                reason="registered_configuration_unavailable"))
            document["issues"].append(name + "_configuration_unavailable")
    _require_active_release_unchanged(context)
    if query.uncollected:
        document["issues"].append("collection_budget_exhausted")
    return CliDocumentResult(NETWORK_SHOW_SCHEMA, document, {"locations": locations})


def local_network(root: Path) -> CliDocumentResult:
    """沿本地工具入口使用当前项目解释器；应用依赖及导入耗时也受同一查询预算约束。"""
    from deploy.control_plane.local_io import isolated_host_python_environment
    from scripts.common.repository_layout import REPOSITORY_ROOT

    root = root.resolve()
    if not root.is_dir():
        raise DeploymentControlError(Diagnostic("NETWORK_RUNTIME_ROOT_UNAVAILABLE", "runtime root",
            "本地运行根不存在或不是目录", "指定已有应用的运行根"))
    deadline = time.monotonic() + NETWORK_QUERY_BUDGET_SECONDS
    document = _document({"kind": "local", "configuration_context": "query_environment"})
    locations = {"runtime_root": str(root)}
    environment = isolated_host_python_environment(import_root=REPOSITORY_ROOT)
    environment.update({key: value for key, value in os.environ.items()
                        if key.startswith(RUNTIME_CONFIG_ENVIRONMENT_PREFIX)})
    if os.name == "nt" and "SYSTEMROOT" in os.environ:
        environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    reason = "runtime_projection_unavailable"
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            reason = "collection_budget_exhausted"
            raise ValueError("network_collection_budget_exhausted")
        result = run_bounded_process(BoundedProcessExecutable.CURRENT_PYTHON,
            ["-B", "-m", "scripts.operations.runtime.network_show", "--runtime-root", str(root),
             "--deadline-monotonic", str(deadline - 0.1)], cwd=REPOSITORY_ROOT, env=environment,
            timeout_seconds=remaining,
            maximum_stdout_bytes=NETWORK_DOCUMENT_MAX_BYTES, maximum_stderr_bytes=NETWORK_DOCUMENT_MAX_BYTES)
        if result.timed_out:
            reason = "collection_budget_exhausted"
        if (result.returncode != 0 or result.timed_out or not result.capture_complete
                or result.stdout_truncated or result.stderr_truncated):
            raise ValueError("network_projection_incomplete")
        _merge_projection(document, locations, parse_network_projection(result.stdout.decode("utf-8")))
    except (OSError, ValueError):
        document["issues"].append(reason)
    document["components"].extend(unavailable_runtime_components(reason, existing=document["components"]))
    document["issues"].append("process_configuration_not_observed")
    return CliDocumentResult(NETWORK_SHOW_SCHEMA, document, {"locations": locations})
