"""核对 Caddy 适配结果中的监听、业务反向代理及访问日志字段。"""

import json
import re
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.runtime_topology import RuntimeTopologyProjection, load_frozen_runtime_topology
from scripts.common.repository_layout import EDGE_RUNTIME_POLICY_PATH
from scripts.governance import check_caddy_adapted_config as caddy_governance
from scripts.governance.check_caddy_adapted_config import (
    EXPECTED_EVENTS_PATTERN,
    find_caddy_adapted_config_failures,
)
from scripts.governance.public_surface_policy import load_public_surface_policy
from scripts.operations.edge_security.runtime import load_edge_runtime_policy

_FROZEN_RUNTIME_TOPOLOGY = load_frozen_runtime_topology()
_PUBLIC_SURFACE_POLICY = load_public_surface_policy()
EDGE_POLICY = load_edge_runtime_policy(EDGE_RUNTIME_POLICY_PATH)
_RUNTIME_GATEWAY_CIDR = "192.0.2.1/32"
_CANONICAL_SOURCE_CIDRS = ("127.0.0.1/32", "192.0.2.10/32")


def _canonical_caddy_adapted_config() -> dict[str, Any]:
    """读取锁定 Caddy 对正式网关和两个合成来源的 adapt 输出。"""
    data: dict[str, Any] = json.loads(Path(__file__).with_name("caddy-workbench.json").read_text(encoding="utf-8"))
    return data


def _canonical_caddy_nodes(config: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """提取合成 Caddy 配置中的唯一 server 与受保护路由，供变异测试复用。

    参数:
        config（dict[str, Any]）表示由规范 fixture 创建的独立配置。

    返回:
        tuple[dict[str, Any], list[dict[str, Any]]]: 唯一 server 和五段受保护子路由。
    """

    server = next(iter(config["apps"]["http"]["servers"].values()))
    protected_routes = server["routes"][1]["handle"][0]["routes"]
    return server, protected_routes


def _find_caddy_failures(
    config: dict[str, Any],
    *,
    expected_source_cidrs: tuple[str, ...] = _CANONICAL_SOURCE_CIDRS,
    topology: RuntimeTopologyProjection = _FROZEN_RUNTIME_TOPOLOGY,
) -> list[str]:
    """用当前 release 的全部显式真源校验一份合成 adapter 配置。

    参数:
        config（dict[str, Any]）表示待校验的合成 Caddy adapter 执行树。
        expected_source_cidrs（tuple[str, ...]）表示部署层显式传入的客户端来源集合。
        topology（RuntimeTopologyProjection）表示当前测试显式选择的 release 拓扑。

    返回:
        list[str]: 排序去重后的脱敏失败原因。
    """

    return find_caddy_adapted_config_failures(
        config,
        _PUBLIC_SURFACE_POLICY,
        EDGE_POLICY,
        expected_source_cidrs=expected_source_cidrs,
        topology=topology,
    )


def test_caddy_adapted_config_accepts_current_workbench_only_route_tree() -> None:
    """规范单监听树必须通过，并与显式客户端来源 CIDR 完全一致。"""

    failures = _find_caddy_failures(
        _canonical_caddy_adapted_config(),
        expected_source_cidrs=(" ".join(_CANONICAL_SOURCE_CIDRS),),
    )

    assert failures == []


def test_caddy_adapted_config_uses_the_selected_release_topology() -> None:
    """跨 release 验收必须使用被校验版本的端口和服务名，不能读取校验器版本的全局拓扑。"""

    topology = replace(
        _FROZEN_RUNTIME_TOPOLOGY,
        backend=replace(
            _FROZEN_RUNTIME_TOPOLOGY.backend,
            compose_service_name="previous-backend",
            internal_http_port=18000,
        ),
        gateway=replace(_FROZEN_RUNTIME_TOPOLOGY.gateway, internal_http_port=18080),
    )
    config = _canonical_caddy_adapted_config()
    server, routes = _canonical_caddy_nodes(config)
    server["listen"] = [f":{topology.gateway.internal_http_port}"]
    _, events_route, workbench_route, _ = routes
    proxies = (
        events_route["handle"][0]["routes"][0]["handle"][-1],
        workbench_route["handle"][0]["routes"][0]["handle"][-1],
    )
    for proxy in proxies:
        proxy["upstreams"] = [
            {
                "dial": (
                    f"{topology.backend.compose_service_name}:"
                    f"{topology.backend.internal_http_port}"
                )
            }
        ]

    assert _find_caddy_failures(config, topology=topology) == []


def test_caddy_cli_requires_deployment_source_cidrs() -> None:
    """CLI 必须显式接收部署来源真源，不能以缺省空集合运行。"""

    with pytest.raises(SystemExit):
        caddy_governance._parse_args(["--adapted-json", "adapted.json"])

    args = caddy_governance._parse_args(
        [
            "--adapted-json",
            "adapted.json",
            "--expected-source-cidrs",
            *_CANONICAL_SOURCE_CIDRS,
        ]
    )

    assert tuple(args.expected_source_cidrs) == _CANONICAL_SOURCE_CIDRS


def test_caddy_sse_pattern_uses_the_exact_frozen_safe_ref_path_boundary() -> None:
    """SSE matcher 必须接受完整 SafeRef 闭集并拒绝越界字符及长度旁路。"""

    maximum_ref = "a" + ":" * 255
    assert re.fullmatch(EXPECTED_EVENTS_PATTERN, f"/business-workbench-api/v1/tasks/{maximum_ref}/rounds/1/stream")
    assert re.fullmatch(EXPECTED_EVENTS_PATTERN, "/business-workbench-api/v1/tasks/a:b/rounds/1/stream")
    assert re.fullmatch(EXPECTED_EVENTS_PATTERN, "/business-workbench-api/v1/tasks/.hidden/rounds/1/stream") is None
    assert re.fullmatch(EXPECTED_EVENTS_PATTERN, "/business-workbench-api/v1/tasks/a~b/rounds/1/stream") is None
    assert (
        re.fullmatch(EXPECTED_EVENTS_PATTERN, f"/business-workbench-api/v1/tasks/{maximum_ref}x/rounds/1/stream")
        is None
    )


def test_caddy_adapted_config_ignores_generated_server_name() -> None:
    """Caddy 自动生成的 server 名可变化，监听身份与执行树不得变化。"""

    config = _canonical_caddy_adapted_config()
    servers = config["apps"]["http"]["servers"]
    server = servers.pop("srv0")
    servers["srv_renamed_by_adapter"] = server

    assert _find_caddy_failures(config) == []


@pytest.mark.parametrize(
    ("mutation", "expected_fragment"),
    (
        ("root_field", "根配置"),
        ("admin", "管理 API"),
        ("extra_app", "HTTP app"),
        ("second_server", "只能生成一个"),
        ("listen", "唯一监听"),
        ("auto_https", "auto HTTPS"),
        ("server_limit", "固定上限"),
        ("server_field", "server 结构"),
        ("http_protocol", "h1 与 h2"),
        ("tls_protocol", "TLS 连接策略"),
        ("tls_app", "TLS app"),
        ("client_ip", "remote_ip"),
        ("empty_cidrs", "来源 ranges"),
        ("duplicate_cidrs", "来源 ranges"),
        ("top_route", "顶层路由"),
        ("fallback", "固定 403"),
        ("protected_count", "依次为安全响应头"),
        ("security_headers", "安全响应头"),
        ("private_matcher", "workbench matcher"),
        ("route_group", "互斥路由组"),
        ("upstream", "当前 release 拓扑"),
        ("dynamic_upstream", "固定字段"),
        ("forwarded_passthrough", "代理来源头"),
        ("trusted_proxy", "固定字段"),
        ("credential_rewrite", "Authorization"),
        ("transport", "固定边界"),
        ("events_pattern", "SSE matcher"),
        ("events_headers", "关闭缓存"),
        ("events_flush", "逐事件 flush"),
        ("workbench_matcher", "workbench matcher"),
        ("static_file_handler", "静态文件"),
        ("access_logging", "访问日志"),
        ("method_logging", "日志前置"),
        ("method_catalog", "方法闭集"),
        ("route_logging", "固定分类"),
        ("trace_logging", "响应 Trace"),
        ("direct_logging", "固定返回 404"),
    ),
)
def test_caddy_adapted_config_rejects_each_security_boundary_drift(
    mutation: str,
    expected_fragment: str,
) -> None:
    """单监听网关任一来源、路由、SSE 或反代边界漂移都必须失败关闭。

    参数:
        mutation（str）表示注入到合成 adapter 树的偏离类型。
        expected_fragment（str）表示对应脱敏失败原因的稳定文本片段。
    """

    config = _canonical_caddy_adapted_config()
    server, routes = _canonical_caddy_nodes(config)
    events_handlers = routes[1]["handle"][0]["routes"][0]["handle"]
    events_proxy = events_handlers[-1]
    workbench_handlers = routes[2]["handle"][0]["routes"][0]["handle"]
    workbench_proxy = workbench_handlers[-1]

    if mutation == "root_field":
        config["unexpected"] = {}
    elif mutation == "admin":
        config["admin"]["disabled"] = False
    elif mutation == "extra_app":
        config["apps"]["layer4"] = {}
    elif mutation == "second_server":
        config["apps"]["http"]["servers"]["extra"] = deepcopy(server)
    elif mutation == "listen":
        server["listen"] = [":8081"]
    elif mutation == "auto_https":
        server["automatic_https"]["disable"] = False
    elif mutation == "server_limit":
        server["read_timeout"] = 1
    elif mutation == "server_field":
        server["listener_wrappers"] = []
    elif mutation == "http_protocol":
        server["protocols"] = ["h2"]
    elif mutation == "tls_protocol":
        server["tls_connection_policies"][0]["protocol_min"] = "tls1.0"
    elif mutation == "tls_app":
        config["apps"]["tls"]["certificates"]["load_files"][0]["key"] = (
            "/run/unmanaged.key"
        )
    elif mutation == "client_ip":
        source = server["routes"][1]["match"][0]
        source["client_ip"] = source.pop("remote_ip")
    elif mutation == "empty_cidrs":
        server["routes"][1]["match"][0]["remote_ip"]["ranges"] = []
    elif mutation == "duplicate_cidrs":
        server["routes"][1]["match"][0]["remote_ip"]["ranges"] = [
            "127.0.0.1/32",
            "127.0.0.1/32",
        ]
    elif mutation == "top_route":
        server["routes"].insert(1, {"handle": []})
    elif mutation == "fallback":
        server["routes"][2]["handle"][0]["routes"][0]["handle"][1]["status_code"] = 200
    elif mutation == "protected_count":
        routes.pop()
    elif mutation == "security_headers":
        routes[0]["handle"][0]["response"]["set"]["Cache-Control"] = ["public"]
    elif mutation == "private_matcher":
        routes[2]["match"][0]["path"].append("/internal/*")
    elif mutation == "route_group":
        routes[2]["group"] = "different"
    elif mutation == "upstream":
        events_proxy["upstreams"][0]["dial"] = (
            f"shadow:{_FROZEN_RUNTIME_TOPOLOGY.backend.internal_http_port}"
        )
    elif mutation == "dynamic_upstream":
        workbench_proxy["dynamic_upstreams"] = {"source": "srv"}
    elif mutation == "forwarded_passthrough":
        events_proxy["headers"]["request"]["set"] = {
            "X-Forwarded-For": ["{http.request.header.X-Forwarded-For}"]
        }
    elif mutation == "trusted_proxy":
        events_proxy["trusted_proxies"] = ["198.51.100.0/24"]
    elif mutation == "credential_rewrite":
        events_proxy["headers"]["request"]["set"] = {"Authorization": ["Bearer placeholder"]}
    elif mutation == "transport":
        workbench_proxy["transport"]["dial_timeout"] = 1
    elif mutation == "events_pattern":
        routes[1]["match"][0]["path_regexp"]["pattern"] = "^/api/.*$"
    elif mutation == "events_headers":
        events_handlers[2]["response"]["set"]["Content-Encoding"] = ["gzip"]
    elif mutation == "events_flush":
        events_proxy["flush_interval"] = 1
    elif mutation == "workbench_matcher":
        routes[2]["match"][0]["path"] = ["/api/*"]
    elif mutation == "static_file_handler":
        routes[3]["handle"].insert(0, {"handler": "file_server", "root": "/srv"})
    elif mutation == "access_logging":
        config["logging"] = {"logs": {"default": {}}}
    elif mutation == "method_logging":
        server["routes"][0]["handle"][0]["defaults"] = ["GET"]
    elif mutation == "method_catalog":
        server["routes"][0]["handle"][0]["mappings"].pop()
    elif mutation == "route_logging":
        events_handlers[0]["value"] = "invalid"
    elif mutation == "trace_logging":
        workbench_handlers[1]["value"] = "{http.request.header.X-Trace-Id}"
    else:
        routes[3]["handle"][0]["value"] = "source_denied"

    failures = _find_caddy_failures(config)

    assert any(expected_fragment in failure for failure in failures)


def test_caddy_matchers_are_derived_from_shared_release_policy() -> None:
    """工作台 matcher 必须消费共享 policy，不能在检查器内形成第二份真源。"""

    changed = replace(
        _PUBLIC_SURFACE_POLICY,
        gateway_proxy_prefixes=replace(
            _PUBLIC_SURFACE_POLICY.gateway_proxy_prefixes,
            assets="/different/static",
            api="/different/api",
        ),
    )

    failures = find_caddy_adapted_config_failures(
        _canonical_caddy_adapted_config(),
        changed,
        EDGE_POLICY,
        expected_source_cidrs=_CANONICAL_SOURCE_CIDRS,
        topology=_FROZEN_RUNTIME_TOPOLOGY,
    )

    assert any("matcher 必须与发布面 policy 完全一致" in failure for failure in failures)


def test_caddy_adapted_config_rejects_source_substitution_without_echoing_values() -> None:
    """来源 CIDR 与部署注入不一致时失败，且错误文本不得回显实际网段。"""

    failures = _find_caddy_failures(
        _canonical_caddy_adapted_config(),
        expected_source_cidrs=("198.51.100.20/32",),
    )

    assert any("注入值不一致" in failure for failure in failures)
    assert all("198.51.100.20" not in failure and "192.0.2.10" not in failure for failure in failures)


def test_caddy_adapted_config_rejects_unregistered_runtime_gateway_source() -> None:
    """即使额外来源是私有单主机网段，也不得绕过部署预检真源。"""

    config = _canonical_caddy_adapted_config()
    server, routes = _canonical_caddy_nodes(config)
    server["routes"][1]["match"][0]["remote_ip"]["ranges"].append(_RUNTIME_GATEWAY_CIDR)

    failures = _find_caddy_failures(config)

    assert any("注入值不一致" in failure for failure in failures)


def test_caddy_adapted_config_requires_nonempty_deployment_source_cidrs() -> None:
    """调用方遗漏部署来源真源时不得退化成仅检查 adapter 自报集合。"""

    failures = _find_caddy_failures(
        _canonical_caddy_adapted_config(),
        expected_source_cidrs=(),
    )

    assert any("期望值不能为空" in failure for failure in failures)


def test_caddy_adapted_config_rejects_invalid_expected_source_without_echo() -> None:
    """门禁输入本身不是 CIDR 时必须失败关闭且不回显原值。"""

    invalid = "not-a-cidr"
    failures = _find_caddy_failures(
        _canonical_caddy_adapted_config(),
        expected_source_cidrs=(invalid,),
    )

    assert any("期望值不合法" in failure for failure in failures)
    assert all(invalid not in failure for failure in failures)
