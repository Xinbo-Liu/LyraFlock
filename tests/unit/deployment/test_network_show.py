"""网络查询证明配置与来源，不把文件、容器或插件状态冒充连通性。"""

import json
import os
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Never

import pytest

from agent_contracts.deployment.configuration import deployment_input_specs_by_role, deployment_tls_bindings_by_role
from agent_contracts.deployment.container import DEPLOYMENT_GATEWAY_COMMAND_SPEC
from agent_contracts.deployment.layout import DeploymentLayout
from agent_contracts.runtime.network import NETWORK_SHOW_SCHEMA
from app.composition.network import NetworkConfigurationProjection
from app.settings.config import config_environment_name, load_runtime_settings_snapshot
from deploy.bounded_subprocess import BoundedProcessExecutable, BoundedProcessResult
from deploy.cli_contract import CliDocumentResult
from deploy.cli_presentation import render_human_document
from deploy.control_plane.contracts import CommandRunner, CompletedCommand
from deploy.host_file_security import read_stable_bytes
from deploy.network_control import _locate_sources, caddy_network
from deploy.operator_control import OperatorContext, _StatusQuery


def operator_context(root: Path, profile: Mapping[str, str]) -> OperatorContext:
    """使用真实查询合同绑定合成 Profile；不借助无类型对象绕过入口约束。"""
    return OperatorContext(root, root / "profile", profile, DeploymentLayout(root / "deployments"),
                           root / "instance", None)


def projection(root: Path, **updates: str) -> NetworkConfigurationProjection:
    """使用现有合成凭据和显式跨平台路径，不读取现场配置。"""
    environment = {
        "LYRAFLOCK_AI_CONVERSATION_POSTGRES_SECRET_FILE": str(root / "postgres-core.json"),
        "LYRAFLOCK_AI_WB_IDENTITY_POSTGRES_SECRET_FILE": str(root / "postgres-identity.json"),
        "LYRAFLOCK_AI_WB_UPLOAD_POSTGRES_SECRET_FILE": str(root / "postgres-upload.json"),
        "LYRAFLOCK_AI_WB_OCR_POSTGRES_SECRET_FILE": str(root / "postgres-ocr.json"),
        **updates,
    }
    return NetworkConfigurationProjection(load_runtime_settings_snapshot(environment, application_root=root), root)


def test_application_projects_a_single_session_authenticated_listener(tmp_path: Path) -> None:
    """网络查询只公开平台自身监听信息，不枚举不受支持的连接。"""
    item, = projection(tmp_path, LYRAFLOCK_AI_PORT="8102").application()
    assert item["ref"] == "application" and item["values"]["authentication"] == "session"
    assert item["values"]["port"] == 8102 and item["values"]["protocol"] == "http"
    assert item["verification"] == "not_checked"
    assert set(item["sources"]) == {"port", "bind_host"}


def test_default_and_explicit_equal_values_have_different_sources(tmp_path: Path) -> None:
    """来源由加载器的实际输入决定，不通过与默认值相等进行猜测。"""
    default = projection(tmp_path).application()[0]
    explicit = projection(tmp_path, LYRAFLOCK_AI_PORT=str(default["values"]["port"])).application()[0]
    assert default["sources"]["port"]["kind"] == "default"
    assert explicit["sources"]["port"]["kind"] == "environment"


def test_caddy_projection_uses_adapted_values_without_header_or_log_dump() -> None:
    """网关超时和来源来自正式解析结构；请求头与日志配置不进入投影。"""
    adapted = {"apps": {"http": {"servers": {"edge": {"listen": [":9443"], "read_timeout": 9,
        "routes": [{"match": [{"remote_ip": {"ranges": ["10.1.0.0/24"]}}],
            "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "backend:8000"}],
                        "transport": {"protocol": "http", "dial_timeout": 7},
                        "headers": {"request": {"set": {"Authorization": ["synthetic-private-header"]}}}}]}]}}}}}
    item = caddy_network(adapted)
    assert item["values"]["servers"][0]["read_timeout"] == 9
    assert item["values"]["upstreams"][0]["transport"]["dial_timeout"] == 7
    assert "synthetic-private-header" not in json.dumps(item)
    assert item["verification"] == "adapted_file_only"


def test_source_mapping_marks_creation_drift_and_preserves_host_location(tmp_path: Path) -> None:
    """配置、创建环境与挂载位置各自保留，差异不会被标成实际加载一致。"""

    item = projection(tmp_path).application()[0]
    locations = {"ca": "/run/secrets/gateway-ca"}
    key = "LYRAFLOCK_AI_PORT"
    _locate_sources([item], locations, context=operator_context(tmp_path, {key: "8100"}),
        environment={key: "8100"}, inspected={"Config": {"Env": [key + "=8200"]},
            "Mounts": [{"Source": "/host/secrets", "Destination": "/run/secrets"}]})
    assert item["verification"] == "creation_environment_differs"
    assert item["evidence"]["different_environment_keys"] == [key]
    assert locations["ca.host"] == "/host/secrets/gateway-ca"


def test_missing_creation_variable_preserves_default_source_and_reports_drift(tmp_path: Path) -> None:
    """省略的创建变量不能被其他匹配字段掩盖，也不能冒充 Profile 的显式来源。"""

    item = projection(tmp_path).application()[0]
    key = "LYRAFLOCK_AI_PORT"
    deadline = "LYRAFLOCK_AI_BIND_HOST"
    _locate_sources([item], {}, context=operator_context(tmp_path, {key: "8100"}),
        environment={key: "8100", deadline: "127.0.0.1"}, inspected={"Config": {"Env": [deadline + "=127.0.0.1"]}})
    assert item["verification"] == "creation_environment_differs"
    assert item["evidence"]["missing_environment_keys"] == [key]
    assert item["sources"]["port"]["kind"] == "default"
    assert item["sources"]["port"]["registered_source"]["kind"] == "profile"


def test_network_ingress_preserves_declared_sources_without_implicit_access() -> None:
    """边缘访问控制保留显式来源，未声明时不能推导出全网可达。"""
    from deploy.network_control import declared_ingress

    key = "EDGE_ALLOWED_SOURCE_CIDRS"
    item = declared_ingress({key: "10.20.0.1/32"}, profile={key: "10.20.0.1/32"})
    assert item["sources"]["edge_source_cidrs"] == {"key": key, "kind": "profile", "location_ref": "profile"}
    assert declared_ingress({}, profile={})["state"] == "unconfigured"
    assert declared_ingress({key: "invalid"}, profile={})["state"] == "invalid"


def test_secret_file_source_retains_runtime_key_file_and_mount_drift(tmp_path: Path) -> None:
    """数据库凭据的登记路径和实际挂载偏移必须可见且不回显内容。"""
    name = "conversation_postgres_secret_file"
    key = "LYRAFLOCK_AI_CONVERSATION_POSTGRES_SECRET_FILE"
    config = projection(tmp_path)
    item = config.settings_component("postgres.conversation", "outbound", (name,))
    runtime_path = "/run/secrets/app_core_postgres"
    config.locations[name] = runtime_path
    _locate_sources([item], config.locations, context=operator_context(tmp_path, {}),
        environment={"APP_CORE_POSTGRES_HOST_FILE": "/registered/core"},
        inspected={"Config": {"Env": [key + "=" + runtime_path]},
                   "Mounts": [{"Source": "/actual/core", "Destination": runtime_path}]})
    source = item["sources"][name]
    assert source["key"] == key
    assert source["location_ref"] == name and config.locations[name + ".host"] == "/actual/core"
    assert item["evidence"]["different_mount_keys"] == [key]
    assert item["values"][name] == {"location_ref": name}


def test_human_paths_are_complete_and_control_characters_are_escaped() -> None:
    """长路径完整显示；终端控制序列不能被配置文件注入执行。"""
    path = "/" + "/".join(["long-component"] * 60) + "/config.json"
    result = CliDocumentResult(NETWORK_SHOW_SCHEMA, {"schema": NETWORK_SHOW_SCHEMA, "components": [],
        "instance": {}, "sampled_at": "now", "issues": []}, {"locations": {"config": path + "\x1b[31m"}})
    text = render_human_document(result)
    assert path in text and "\x1b" not in text and "\\u001b" in text


@pytest.mark.parametrize(("provider", "path", "additional", "timeout"), [
    ("ollama_native_http_v2", "/api/chat", "", 30.0),
    ("vllm_chat_http_v1", "/v1/chat/completions", ";context_length=262144", None),
], ids=["ollama", "vllm"])
def test_models_project_through_registered_compilers_without_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, path: str, additional: str,
    timeout: float | None,
) -> None:
    """部署查询不伪造动态任务预算；静态提供方保留真实预算，查询不访问上游。"""
    import socket

    from safe_upstream import SafeUpstreamJsonClient

    def forbidden(*_args: object, **_kwargs: object) -> Never:
        raise AssertionError("网络查询不应创建客户端或解析 DNS")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(SafeUpstreamJsonClient, "__init__", forbidden)
    item = projection(tmp_path, LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF=provider,
        LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS=f"endpoint_url=http://model.invalid{path};model_id=unit;"
            "allowed_hosts=model.invalid,[2001:db8::7]:8400,[2001:db8::8];allowed_ip_cidrs=10.20.0.0/16" + additional
    ).models()[0]
    assert item["state"] == "configured"
    target = item["values"]["targets"][0]
    assert target["port"] == 80
    assert set(target["allowed_hosts"]) == {"model.invalid", "[2001:db8::7]:8400", "[2001:db8::8]"}
    assert target["transport_timeout_seconds"]["connect"] == 3.0
    assert target["total_timeout_seconds"] == timeout
    assert ("model_gateway_timeout_seconds" in item["sources"]) == (timeout is not None)
    if timeout is None:
        assert item["values"]["call_budget_source"] == "task_snapshot"


@pytest.mark.parametrize(("field", "value"), [
    ("model_gateway_additional_models", "invalid-list-content"),
    ("model_gateway_temperature", "0.9"),
])
def test_invalid_model_registration_reports_contributing_source(tmp_path: Path, field: str, value: str) -> None:
    """编译失败时仍可定位额外清单或档位参数，公开结果只包含配置来源。"""
    key = config_environment_name(field)
    item, = projection(tmp_path, LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF="vllm_chat_http_v1",
        LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS="endpoint_url=http://model.invalid/v1/chat/completions;"
            "model_id=unit;allowed_hosts=model.invalid;allowed_ip_cidrs=10.20.0.0/16;context_length=262144",
        **{key: value}).models()
    assert item["state"] == "invalid" and item["reason"] == "model_configuration_invalid"
    assert item["sources"][field] == {"kind": "environment", "key": key}
    assert ("model_gateway_additional_models" in item["sources"]) == (field == "model_gateway_additional_models")
    assert value not in json.dumps(item)


def test_plugin_projection_retains_disabled_targets_and_only_credential_locations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停用的已配置插件仍显示地址；凭据只定位，打开资源和读取凭据均禁止。"""
    from app.infrastructure.plugins.configuration import PluginDeploymentStore
    from app.infrastructure.plugins.mcp.runtime import McpPluginProvider
    from tests.mcp_test_support import mcp_deployment_binding

    path = tmp_path / "plugins.json"
    path.write_text("{}", encoding="utf-8")
    config = mcp_deployment_binding({"read": "internal.read"})

    def forbidden(*_args: object, **_kwargs: object) -> Never:
        raise AssertionError("网络查询不得打开插件或读取凭据")

    monkeypatch.setattr(PluginDeploymentStore, "load", lambda _self: (config,))
    monkeypatch.setattr(PluginDeploymentStore, "resolve_credential", forbidden)
    monkeypatch.setattr(McpPluginProvider, "open", forbidden)
    projected = projection(tmp_path, LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE=str(path))
    item = projected.plugins()[0]
    assert item["state"] == "configured" and item["values"]["targets"][0]["url"].endswith("/mcp")
    target = item["values"]["targets"][0]
    assert target["total_timeout_seconds"] > 0 and target["transport_timeout_seconds"] == {}
    key = item["values"]["credential_locations"]["service_token"]["location_ref"]
    assert projected.locations[key] == str(tmp_path / "secrets" / "fixture-reader")


def test_invalid_mcp_configuration_isolated_by_projection_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 MCP 编译失败只影响该插件；停用错误配置也不能中断整份查询或读取凭据。"""
    import scripts.operations.runtime.network_show as runtime
    from agent_contracts.plugins.models import PluginDeploymentBinding
    from app.infrastructure.plugins.configuration import PluginDeploymentStore

    path = tmp_path / "plugins.json"
    path.write_text("{}")
    config = projection(tmp_path, LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE=str(path))
    monkeypatch.setattr(runtime, "load_runtime_settings_snapshot", lambda **_kwargs: config.snapshot)
    monkeypatch.setattr(PluginDeploymentStore, "load", lambda _self: (
        PluginDeploymentBinding("broken", "mcp.streamable_http.v1", "{}", "{}"),))
    monkeypatch.setattr(PluginDeploymentStore, "resolve_credential",
                        lambda *_args: pytest.fail("unexpected credential read"))

    async def status(_projection: NetworkConfigurationProjection, _seconds: float) -> dict[str, object]:
        return {"exit_code": 0, "result": []}

    monkeypatch.setattr(runtime, "_plugin_status", status)
    items = {item["ref"]: item for item in runtime.project_network(tmp_path)["components"]}
    assert items["plugin.broken"]["state"] == "invalid"
    assert items["plugin.broken"]["reason"] == "plugin_configuration_invalid"
    assert items["application"]["state"] == "configured"


def test_public_certificate_summary_reads_no_private_key(tmp_path: Path) -> None:
    """公开 PEM 足以生成身份及有效期摘要，不要求私钥输入或握手。"""
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    from scripts.operations.runtime.network_show import _certificate_file

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "unit-network-ca")])
    now = datetime.now(UTC)
    certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
        .serial_number(1).not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("edge.test")]), critical=False)
        .sign(key, hashes.SHA256()))
    path = tmp_path / "public.crt"
    path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    item = _certificate_file(str(path))
    assert item["verification"] == "file_only"
    certificates = item["certificates"]
    assert isinstance(certificates, list) and isinstance(certificates[0], dict)
    assert certificates[0]["san"] == ["edge.test"]
    assert certificates[0]["sha256"] == certificate.fingerprint(hashes.SHA256()).hex()
    assert "PRIVATE KEY" not in json.dumps(item)


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
@pytest.mark.parametrize(("active_matches", "state", "pending", "verification"), [
    (True, "ready", False, "runtime_revision_matches"),
    (False, "ready", False, "runtime_revision_differs_or_inactive"),
    (True, "failed", False, "runtime_revision_differs_or_inactive"),
    (True, "ready", True, "runtime_revision_differs_or_inactive"),
])
def test_plugin_active_revision_is_evidence_not_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, active_matches: bool, state: str, pending: bool,
    verification: str,
) -> None:
    """真实部署投影与运行策略修订各自保留；运行失败、待转换或修订不同均不能标为已应用。"""
    import scripts.operations.runtime.network_show as runtime
    from tests.plugin_test_support import configuration_store

    store = configuration_store(tmp_path)
    binding = store.get("sample")
    desired = binding.runtime_configuration(enabled=True).revision
    config = projection(tmp_path, LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE=str(store.path))
    monkeypatch.setattr(runtime, "load_runtime_settings_snapshot", lambda **_kwargs: config.snapshot)

    async def status(_projection: NetworkConfigurationProjection, _seconds: float) -> dict[str, object]:
        return {"exit_code": 0, "result": [{"plugin_id": "sample", "state": state, "desired_revision": desired,
            "active_revision": desired if active_matches else "previous", "management_pending": pending}]}

    monkeypatch.setattr(runtime, "_plugin_status", status)
    document = runtime.project_network(tmp_path)
    item = next(row for row in document["components"] if row["ref"] == "plugin.sample")
    assert item["verification"] == verification
    assert item["values"]["deployment_revision"] == binding.revision != desired
    assert "desired_revision" not in item["values"] and item["evidence"]["desired_revision"] == desired
    assert next(row for row in document["components"] if row["ref"] == "application")["verification"] == "not_checked"


@pytest.mark.parametrize(("exit_code", "rows", "verification"), [
    (0, [], "not_registered_in_runtime"), (1, [], "runtime_unavailable"),
    (0, None, "runtime_unavailable"),
    (0, [{"plugin_id": "unit", "active_revision": "desired"}], "runtime_unavailable"),
    (0, [{"plugin_id": "unit", "state": "ready", "active_revision": "desired", "management_pending": False}],
     "runtime_unavailable"),
    (0, [{"plugin_id": "unit", "state": "ready", "desired_revision": "desired",
          "active_revision": "desired", "management_pending": False}] * 2,
     "runtime_unavailable"),
])
def test_plugin_runtime_absence_is_explicit_per_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int,
    rows: list[dict[str, object]] | None, verification: str,
) -> None:
    """未登记、通道失败和不完整回执分别归类；缺失状态字段不能误报为修订一致。"""
    import scripts.operations.runtime.network_show as runtime
    from agent_contracts.runtime.network import network_component

    config = projection(tmp_path)
    monkeypatch.setattr(runtime, "load_runtime_settings_snapshot", lambda **_kwargs: config.snapshot)
    item = network_component("plugin.unit", "outbound", {"plugin_id": "unit", "deployment_revision": "deployed"})
    monkeypatch.setattr(NetworkConfigurationProjection, "plugins", lambda _self: [item])

    async def status(_projection: NetworkConfigurationProjection, _seconds: float) -> dict[str, object]:
        return {"exit_code": exit_code, "result": rows}

    monkeypatch.setattr(runtime, "_plugin_status", status)
    runtime.project_network(tmp_path)
    assert item["verification"] == verification


def test_runtime_budget_preserves_partial_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """预算耗尽后停止采集，保留已取得的工作台网络配置。"""
    import scripts.operations.runtime.network_show as runtime

    config = projection(tmp_path)
    monkeypatch.setattr(runtime, "load_runtime_settings_snapshot", lambda **_kwargs: config.snapshot)
    ticks = iter([0.0, 0.0, 6.0, 6.0, 6.0, 6.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))
    document = runtime.project_network(tmp_path)
    assert {item["ref"] for item in document["components"]} == {
        "application",
        "model",
        "postgres",
        "plugins",
    }
    assert all(item["state"] == "unknown" for item in document["components"] if not item["values"])
    assert document["issues"] == ["models_budget_exhausted", "databases_budget_exhausted", "plugins_budget_exhausted"]


def test_failed_component_stays_visible_without_hiding_collected_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """组件异常只降级本组；未知项保留明确原因且不回显输入异常正文。"""
    import scripts.operations.runtime.network_show as runtime

    config = projection(tmp_path)
    monkeypatch.setattr(runtime, "load_runtime_settings_snapshot", lambda **_kwargs: config.snapshot)

    def unavailable(_self: NetworkConfigurationProjection) -> Never:
        raise ValueError("synthetic-private-input")

    monkeypatch.setattr(NetworkConfigurationProjection, "models", unavailable)
    document = runtime.project_network(tmp_path)
    model = next(item for item in document["components"] if item["ref"] == "model")
    assert model["state"] == "unknown" and model["reason"] == "models_configuration_unavailable"
    assert next(item for item in document["components"] if item["ref"] == "application")["state"] == "configured"
    assert "synthetic-private-input" not in json.dumps(document)


def test_gateway_materials_follow_adapted_mounts_and_never_read_private_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """覆盖证书挂载后只摘要实际公开材料；同文件复用读取并保留登记位置差异。"""

    import deploy.network_control as control

    public = tmp_path / "actual.crt"
    public.write_text("synthetic-public-pem", encoding="ascii")
    reads: list[Path] = []

    def only_public(path: Path, *, maximum_bytes: int) -> bytes:
        assert path == public
        reads.append(path)
        return read_stable_bytes(path, maximum_bytes=maximum_bytes)

    monkeypatch.setattr(control, "read_stable_bytes", only_public)
    locations = {"caddy.runtime.host": "/actual/Caddyfile"}
    files = {"certificate": "/tls/server.crt", "key": "/tls/server.key"}
    items, certificates = control._edge_materials(
        operator_context(tmp_path, {"DEPLOY_EDGE_TLS_ROOT": "/registered/tls"}),
        locations, adapted={"apps": {"tls": {"certificates": {"load_files": [files, files]}}}},
        inspected={"Mounts": [{"Source": str(public), "Destination": "/tls/server.crt"},
                              {"Source": "/actual/private.key", "Destination": "/tls/server.key"}]},
        deadline=float("inf"))
    assert reads == [public] and certificates["edge"] == "synthetic-public-pem"
    assert items[0]["verification"] == "adapted_file_only"
    assert items[0]["evidence"]["different_registered_files"] == ["certificate", "private_key"]
    assert locations["edge.private_key.host"] == "/actual/private.key"
    assert locations["edge.registered.certificate"] == str(Path("/registered/tls") / "server.crt")


@pytest.mark.parametrize("kind", [
    "missing", "directory", "oversized",
    pytest.param("fifo", marks=(pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="平台不提供 FIFO"),
                                pytest.mark.timeout(2))),
])
def test_certificate_readers_keep_unavailable_material_local(tmp_path: Path, kind: str) -> None:
    """缺失、非普通和超限文件只降级证书摘要；FIFO 不等待写入者。"""
    from deploy.network_control import _edge_materials
    from scripts.operations.runtime.network_show import _certificate_file

    path = tmp_path / deployment_tls_bindings_by_role()["certificate"].canonical_file_name
    if kind == "directory":
        path.mkdir()
    elif kind == "oversized":
        path.write_bytes(b"x" * (64 * 1024 + 1))
    elif kind == "fifo":
        os.mkfifo(path)
    profile_key = deployment_input_specs_by_role()["edge_tls_root"].name
    items, certificates = _edge_materials(operator_context(tmp_path, {profile_key: str(tmp_path)}), {},
        adapted=None, inspected={}, deadline=float("inf"))
    unavailable = {"state": "unknown", "reason": "certificate_unavailable_or_invalid"}
    assert not certificates
    assert items[0]["values"]["summary"] == unavailable
    assert _certificate_file(str(path)) == unavailable


@pytest.mark.parametrize("identifiers", ["a" * 64 + "\n" + "b" * 64, "malformed-id"])
def test_ambiguous_registered_container_identity_fails_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, identifiers: str,
) -> None:
    """真实登记容器解析拒绝多个匹配和非法 ID，网络查询不能降为部分成功。"""
    from types import SimpleNamespace

    import deploy.network_control as control
    from agent_contracts.deployment.layout import DeploymentLayout
    from agent_contracts.runtime_topology import RuntimeServiceRole
    from deploy.control_plane.contracts import DeploymentControlError
    from deploy.operator_control import OperatorContext

    layout = DeploymentLayout(tmp_path / "deployments")
    release = layout.release_layout("unit").root
    release.mkdir(parents=True)
    layout.active_release_pointer.parent.mkdir(parents=True, exist_ok=True)
    layout.active_release_pointer.write_bytes((release.as_posix() + "\n").encode())
    material = SimpleNamespace(release_root=release, instance_id="unit", environment={"PROJECT": "unit"},
        policy=SimpleNamespace(policy=SimpleNamespace(compose=SimpleNamespace(project_environment="PROJECT"))),
        topology=SimpleNamespace(service_bindings={RuntimeServiceRole.BACKEND: (
            SimpleNamespace(compose_service_name="backend", internal_http_port=8000), "10.20.0.2")}))
    monkeypatch.setattr(_StatusQuery, "release", lambda *_args: material)

    class Runner:
        control_environment: Mapping[str, str] = {}

        def run(self, args: Sequence[str], **_kwargs: object) -> CompletedCommand:
            assert args[:3] == ("docker", "container", "ls")
            return CompletedCommand(tuple(args), 0, identifiers, "")

    context = OperatorContext(tmp_path, tmp_path / "profile", {}, layout, tmp_path / "instance", release)
    with pytest.raises(DeploymentControlError) as caught:
        control.managed_network(context, runner=Runner())
    assert caught.value.diagnostics[0].code == "REGISTERED_SERVICE_CONTAINER_INVALID"


def test_gateway_timeouts_keep_route_match_context() -> None:
    """相同上游的不同超时仍可定位到其匹配路径，不输出请求凭据。"""
    routes = [{"match": [{"path": [path], "header": {"Authorization": ["synthetic-secret"]}}],
               "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "backend:8000"}],
                           "transport": {"response_header_timeout": seconds}}]}
              for path, seconds in (("/internal/*", 35), ("/api/*", 50))]
    item = caddy_network({"apps": {"http": {"servers": {"edge": {"routes": routes}}}}})
    upstreams = item["values"]["upstreams"]
    assert upstreams[0]["route_matches"] == [{"path": ["/internal/*"]}]
    assert upstreams[1]["transport"]["response_header_timeout"] == 50
    assert "synthetic-secret" not in json.dumps(item)


def test_plugin_file_change_during_query_invalidates_only_plugin_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """状态采集期间文件换修订，不把两个时点拼为活动一致的证据。"""
    import scripts.operations.runtime.network_show as runtime
    from agent_contracts.runtime.network import network_component

    path = tmp_path / "plugins.json"
    path.write_text("before")
    config = projection(tmp_path, LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE=str(path))
    monkeypatch.setattr(runtime, "load_runtime_settings_snapshot", lambda **_kwargs: config.snapshot)
    item = network_component("plugin.unit", "outbound", {"plugin_id": "unit", "deployment_revision": "deployed"})

    def plugins(self: NetworkConfigurationProjection) -> list[dict[str, object]]:
        self.plugin_file_snapshot = path.stat(follow_symlinks=False)
        return [item]

    async def status(_projection: NetworkConfigurationProjection, _seconds: float) -> dict[str, object]:
        path.write_text("changed after configuration snapshot")
        return {"exit_code": 0, "result": [{"plugin_id": "unit", "state": "ready", "desired_revision": "desired",
                                           "active_revision": "desired", "management_pending": False}]}

    monkeypatch.setattr(NetworkConfigurationProjection, "plugins", plugins)
    monkeypatch.setattr(runtime, "_plugin_status", status)
    document = runtime.project_network(tmp_path)
    assert item["verification"] == "configuration_changed_during_query"
    assert next(row for row in document["components"] if row["ref"] == "application")["verification"] == "not_checked"


def test_postgres_profile_projection_uses_real_parser_and_excludes_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """私密文件只替换读取边界，正式解析器及公开字段投影参与测试。"""
    from app.infrastructure.postgres import credentials

    password = "synthetic-network-private-password"
    raw = json.dumps({"format": "lyraflock-application-postgres-v1", "host": "db.test", "hostaddr": "10.20.0.5",
        "instance_id": "unit", "database_id": "unit", "storage_generation": "unit", "domain": "app_core",
        "port": 5432, "dbname": "unit", "user": "reader", "password": password, "sslmode": "verify-full",
        "sslrootcert": str(tmp_path / "ca.pem")}).encode()
    monkeypatch.setattr(credentials, "read_private_bytes", lambda *_args, **_kwargs: raw)
    items = projection(tmp_path).databases()
    assert all(item["values"]["tls_verification"] == "verify-full" for item in items)
    assert password not in json.dumps(items)


@pytest.mark.parametrize("failure", ["permission", "incomplete", "available"])
def test_backup_unavailable_preserves_registered_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """备份绑定不可核对时不能丢弃已确认的数据库登记参数。"""
    from types import SimpleNamespace

    import deploy.network_dependencies as dependencies

    path = tmp_path / "binding.json"
    path.write_text("{}")
    monkeypatch.setattr(dependencies, "application_postgres_binding_path", lambda _root: path)
    monkeypatch.setattr(dependencies, "load_application_postgres_binding", lambda _path: SimpleNamespace(
        instance_id="unit", postgres_bind_address="127.0.0.1", postgres_port=15432, container_name="unit-db",
        backup_binding=tmp_path / "missing.json", profiles={}))

    def unavailable(*_args: object, **_kwargs: object) -> dict[str, object]:
        if failure == "available":
            return {"tools": {"client_host": "db.test", "client_hostaddr": "10.20.0.3",
                              "client_port": 5432, "network": "unit-data"}, "command_timeout_seconds": 120}
        if failure == "incomplete":
            return {"tools": {}}
        raise PermissionError

    monkeypatch.setattr(dependencies, "read_managed_backup_binding", unavailable)
    items = dependencies.postgres_network(tmp_path, {})
    assert items[0]["values"]["listen_port"] == 15432
    assert items[1]["state"] == ("configured" if failure == "available" else "unknown")
    if failure == "available":
        assert items[1]["values"]["tls_verification"] == "disable"


def test_unknown_plugin_provider_is_not_reported_as_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺少实现投影不能伪装成已完整解析；不加载凭据或初始化未登记实现。"""
    from agent_contracts.plugins.models import PluginDeploymentBinding
    from app.composition import plugins
    from app.infrastructure.plugins.configuration import PluginDeploymentStore

    path = tmp_path / "plugins.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(plugins, "registered_plugin_providers", lambda _resolver: ())
    monkeypatch.setattr(PluginDeploymentStore, "load", lambda _self: (
        PluginDeploymentBinding("unit", "unavailable_provider_v1", "{}", "{}"),))
    item = projection(tmp_path, LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE=str(path)).plugins()[0]
    assert item["state"] == "unknown" and item["reason"] == "network_projection_unavailable"


@pytest.mark.parametrize("scenario", ["success", "timeout", "unavailable", "malformed"])
def test_local_projection_uses_bounded_application_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    """本地查询复用当前项目解释器与正式入口，导入失败或超时只返回未知组件。"""

    import deploy.network_control as control
    from agent_contracts.runtime.network import NETWORK_PROJECTION_SCHEMA

    calls: list[Sequence[str]] = []
    monkeypatch.setenv("LYRAFLOCK_AI_PORT", "8100")
    monkeypatch.setenv("UNRELATED_NETWORK_QUERY_INPUT", "must-not-inherit")

    def run(executable: BoundedProcessExecutable, arguments: Sequence[str], *, cwd: Path,
            env: Mapping[str, str], timeout_seconds: float, **_kwargs: object) -> BoundedProcessResult:
        calls.append(arguments)
        assert executable is BoundedProcessExecutable.CURRENT_PYTHON
        assert "scripts.operations.runtime.network_show" in arguments
        assert "--deadline-monotonic" in arguments and str(tmp_path) in arguments
        assert 0 < timeout_seconds <= 5
        assert env["LYRAFLOCK_AI_PORT"] == "8100"
        assert "UNRELATED_NETWORK_QUERY_INPUT" not in env
        if scenario == "unavailable":
            raise OSError("synthetic-private-error")
        return BoundedProcessResult(returncode=0, stderr=b"", timed_out=scenario == "timeout", capture_complete=True,
            stdout_truncated=False, stderr_truncated=False,
            stdout=json.dumps({"schema": NETWORK_PROJECTION_SCHEMA,
                               "components": [{}] if scenario == "malformed" else [], "issues": [],
                               "locations": {}}).encode())

    monkeypatch.setattr(control, "run_bounded_process", run)
    document = control.local_network(tmp_path).document
    assert len(calls) == 1 and document["exit_code"] == 0
    components, issues = document["components"], document["issues"]
    assert isinstance(components, list) and isinstance(issues, list)
    assert len(components) == 4
    if scenario == "timeout":
        assert "collection_budget_exhausted" in issues
    if scenario == "malformed":
        assert "runtime_projection_unavailable" in issues
    assert "synthetic-private-error" not in json.dumps(document)


def test_local_query_rejects_nonexistent_instance_before_collecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不存在的运行根属于实例选择错误，不以默认配置制造一个成功实例。"""
    import deploy.network_control as control
    from deploy.control_plane.contracts import DeploymentControlError

    monkeypatch.setattr(control, "run_bounded_process", lambda *_args, **_kwargs: pytest.fail("unexpected collection"))
    with pytest.raises(DeploymentControlError) as caught:
        control.local_network(tmp_path / "missing")
    assert caught.value.diagnostics[0].code == "NETWORK_RUNTIME_ROOT_UNAVAILABLE"


def test_knowledge_projection_uses_registered_endpoints_when_backup_binding_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """复用真实端点解析器；备份根权限不足不影响知识查询的登记事实。"""
    import deploy.control_plane.knowledge_query as query
    from agent_contracts.deployment.layout import DeploymentReleaseLayout
    from deploy.network_dependencies import knowledge_network
    from tests.unit.deployment.support import synthetic_knowledge_query_binding

    binding = synthetic_knowledge_query_binding()
    path = DeploymentReleaseLayout(tmp_path).knowledge_query_binding
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    monkeypatch.setattr(query, "load_release_query_binding", lambda _layout: binding)

    def unavailable(_binding: object) -> Never:
        raise PermissionError

    monkeypatch.setattr(query, "bind_query_instance_paths_v1", unavailable)
    items = knowledge_network(tmp_path, {})
    assert items[0]["values"]["qdrant"]["origin"].startswith("http://")
    assert items[0]["values"]["postgres_policy"]["sslmode"] == "disable"
    assert items[1]["state"] == "unknown"


@pytest.mark.parametrize("scenario", ["running", "stopped", "old", "release_changed", "budget",
                                      "gateway_layout", "malformed"])
def test_managed_query_is_bounded_cached_and_identity_stable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    """模拟 Docker 输出边界，真实查询预算、缓存、模块授权和活动指针参与测试。"""
    from types import SimpleNamespace

    import deploy.network_control as control
    import deploy.network_dependencies as dependencies
    from agent_contracts.deployment.layout import DeploymentLayout
    from agent_contracts.runtime.network import NETWORK_PROJECTION_SCHEMA, network_component
    from deploy.control_plane.contracts import DeploymentControlError
    from deploy.operator_control import OperatorContext
    from tests.unit.deployment.support import materialize_runtime_module_contracts

    layout = DeploymentLayout(tmp_path / "deployments")
    release = layout.release_layout("release-unit").root
    materialize_runtime_module_contracts(release)
    layout.active_release_pointer.parent.mkdir(parents=True, exist_ok=True)
    layout.active_release_pointer.write_bytes((release.as_posix() + "\n").encode())
    context = OperatorContext(tmp_path, tmp_path / "profile", {}, layout, tmp_path / "instance", release)
    environment = {
        "APP_PUBLIC_BINDINGS": '[{"bind_ipv4":"127.0.0.1","port":9443}]',
        "EDGE_ALLOWED_SOURCE_CIDRS": "10.20.0.1/32"}
    monkeypatch.setattr(_StatusQuery, "release", lambda *_args: SimpleNamespace(
        instance_id="unit", environment=environment, topology=SimpleNamespace(service_bindings={})))
    monkeypatch.setattr(dependencies, "postgres_network", lambda *_args: [])
    monkeypatch.setattr(dependencies, "knowledge_network", lambda *_args: [])
    commands: list[Sequence[str]] = []
    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    gateway_command = DEPLOYMENT_GATEWAY_COMMAND_SPEC
    if scenario == "gateway_layout":
        from dataclasses import replace
        from pathlib import PurePosixPath

        gateway_command = replace(gateway_command, executable="registered-gateway",
            configuration_path=PurePosixPath("/registered/edge/config"), configuration_adapter="registered-adapter")
        monkeypatch.setattr(control, "DEPLOYMENT_GATEWAY_COMMAND_SPEC", gateway_command)

    class Runner:
        control_environment: Mapping[str, str] = {}

        def run(self, args: Sequence[str], **_kwargs: object) -> CompletedCommand:
            commands.append(args)
            payload: object
            if args[:3] == ("docker", "container", "inspect"):
                payload = [{"State": {"Running": scenario != "stopped"}}]
            elif args[3:] == gateway_command.adaptation_command:
                payload = {"apps": {"http": {"servers": {}}}}
            elif "scripts.operations.runtime.network_show" in args:
                if scenario == "old":
                    raise OSError("old image lacks module")
                if scenario == "release_changed":
                    changed = layout.release_layout("new-release").root
                    changed.mkdir()
                    layout.active_release_pointer.write_bytes((changed.as_posix() + "\n").encode())
                if scenario == "budget":
                    clock[0] = 6.0
                components = [network_component("application", "inbound", {},
                    sources={"target": {"kind": "environment", "key": ["invalid-key"]}})
                    ] if scenario == "malformed" else []
                payload = {"schema": NETWORK_PROJECTION_SCHEMA, "components": components, "issues": [], "locations": {}}
            else:
                pytest.fail(f"unexpected command {args}")
            return CompletedCommand(tuple(args), 0, json.dumps(payload), "")

    def evidence(_release: Path, role: str, runner: CommandRunner, **_kwargs: object) -> dict[str, object]:
        runner.run(("docker", "container", "inspect", role))
        return {"container_id": role, "running": scenario != "stopped"}

    monkeypatch.setattr(control, "registered_service_runtime_evidence", evidence)
    if scenario == "release_changed":
        with pytest.raises(DeploymentControlError) as caught:
            control.managed_network(context, runner=Runner())
        assert caught.value.diagnostics[0].code == "ACTIVE_RELEASE_CHANGED_DURING_QUERY"
        return
    result = control.managed_network(context, runner=Runner())
    assert result.document["exit_code"] == 0 and result.document["connectivity_tested"] is False
    assert len([args for args in commands if args[:3] == ("docker", "container", "inspect")]) == 2
    components, issues = result.document["components"], result.document["issues"]
    assert isinstance(components, list) and isinstance(issues, list)
    if scenario == "gateway_layout":
        assert result.human_context is not None
        locations = result.human_context["locations"]
        assert isinstance(locations, dict)
        assert locations["caddy.runtime"] == "/registered/edge/config"
    if scenario == "malformed":
        assert "runtime_projection_unavailable" in issues
        assert next(item for item in components if item["ref"] == "registered_ingress")["values"]["public_bindings"]
    if scenario == "stopped":
        assert not any("exec" in args for args in commands)
    if scenario == "budget":
        assert "collection_budget_exhausted" in issues
        assert "scripts.operations.runtime.network_show" in commands[-1]
