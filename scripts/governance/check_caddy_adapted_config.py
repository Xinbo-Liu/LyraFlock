"""校验正式 Caddy ``adapt`` 输出的工作台 单入口安全语义。

正式网关只监听拓扑合同声明的容器端口，并只允许受控客户端来源进入SSE 与工作台两类
反代分支。网关不得读取或改写认证凭据，也不得承载静态文件、认证处理器、维护旁路、动态上游或
未经脱敏的访问日志。本模块只读取 Caddy 官方 adapter JSON，并用同一 release 的发布面、边缘策略
和内部拓扑验证最终执行树及脱敏访问日志。
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping, Sequence
from ipaddress import ip_network
from pathlib import Path
from typing import Any, Final

from agent_contracts.foundation.references import WIRE_SAFE_REFERENCE_PATH_SEGMENT_PATTERN_TEXT
from agent_contracts.observability.http import (
    HTTP_DIRECT_EDGE_STATUS_BY_ROUTE_CLASS,
    HTTP_EDGE_REQUEST_COMPLETED_EVENT,
    HTTP_OTHER_METHOD,
    HttpDirection,
    HttpEdgeRouteClass,
)
from agent_contracts.runtime_topology import (
    RuntimeTopologyProjection,
    load_runtime_topology_projection,
)
from business_workbench.transport import BUSINESS_WORKBENCH_TASKS_PATH
from scripts.common.repository_layout import (
    EDGE_RUNTIME_POLICY_PATH,
    PUBLIC_SURFACE_POLICY_PATH,
    RUNTIME_TOPOLOGY_PATH,
)
from scripts.governance.public_surface_policy import (
    PublicSurfacePolicy,
    load_public_surface_policy,
)
from scripts.operations.edge_security.runtime import (
    EdgeRuntimePolicy,
    EdgeSecurityError,
    load_edge_runtime_policy,
)

EXPECTED_SERVER_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "automatic_https",
        "idle_timeout",
        "listen",
        "logs",
        "max_header_bytes",
        "read_header_timeout",
        "read_timeout",
        "routes",
        "protocols",
        "tls_connection_policies",
        "write_timeout",
    }
)
EXPECTED_SERVER_LIMITS: Final[dict[str, int]] = {
    "read_timeout": 15_000_000_000,
    "read_header_timeout": 5_000_000_000,
    "write_timeout": 60_000_000_000,
    "idle_timeout": 120_000_000_000,
    "max_header_bytes": 64_000,
}
EXPECTED_SECURITY_HEADERS: Final[dict[str, list[str]]] = {
    "Cache-Control": ["no-store"],
    "Referrer-Policy": ["no-referrer"],
    "X-Content-Type-Options": ["nosniff"],
}
EXPECTED_ACCESS_LOGGING: Final[dict[str, object]] = {
    "logs": {
        "access": {
            "writer": {"output": "stdout"},
            "encoder": {
                "fields": {
                    "request": {"filter": "delete"},
                    "resp_headers": {"filter": "delete"},
                    "user_id": {"filter": "delete"},
                    "uuid": {"filter": "delete"},
                },
                "format": "filter",
                "wrap": {"format": "json"},
            },
            "include": ["http.log.access.access"],
        },
        "default": {"exclude": ["http.log.access.access"]},
    }
}
EXPECTED_EVENTS_PATTERN: Final[str] = (
    f"^{BUSINESS_WORKBENCH_TASKS_PATH}/{WIRE_SAFE_REFERENCE_PATH_SEGMENT_PATTERN_TEXT}/rounds/[1-9][0-9]*/stream$"
)
EXPECTED_PROXY_TRANSPORTS: Final[dict[str, dict[str, int | str]]] = {
    HttpEdgeRouteClass.EVENTS.value: {
        "compression": False,
        "dial_timeout": 3_000_000_000,
        "protocol": "http",
        "read_timeout": 60_000_000_000,
        "response_header_timeout": 15_000_000_000,
        "write_timeout": 10_000_000_000,
    },
    HttpEdgeRouteClass.WORKBENCH.value: {
        "compression": False,
        "dial_timeout": 3_000_000_000,
        "protocol": "http",
        "read_timeout": 55_000_000_000,
        "response_header_timeout": 50_000_000_000,
        "write_timeout": 10_000_000_000,
    },
}
FORBIDDEN_HANDLER_NAMES: Final[frozenset[str]] = frozenset(
    {"authentication", "encode", "error", "file_server", "rewrite", "templates", "vars"}
)
_CIDR_SPLIT_PATTERN: Final[re.Pattern[str]] = re.compile(r"[\s,]+")


def find_caddy_adapted_config_failures(
    config: Mapping[str, Any],
    policy: PublicSurfacePolicy,
    edge_policy: EdgeRuntimePolicy,
    *,
    expected_source_cidrs: Sequence[str],
    topology: RuntimeTopologyProjection,
) -> list[str]:
    """检查 adapter JSON 是否保持工作台 单入口的固定安全执行树。

    参数:
        config（Mapping[str, Any]）表示 ``caddy adapt`` 生成的完整 JSON object。
        policy（PublicSurfacePolicy）表示后端和网关共同消费的不可变发布面策略。
        edge_policy（EdgeRuntimePolicy）表示 TLS 文件、版本和协议的独立边缘策略。
        expected_source_cidrs（Sequence[str]）表示部署预检传给 adapter 的客户端来源 CIDR；为空、
            非法或与执行树不一致时均失败。
        topology（RuntimeTopologyProjection）表示被校验 gateway 所属 release 的服务名与容器内端口。

    返回:
        list[str]: 排序去重后的脱敏失败原因；空列表表示执行树满足当前发布边界。

    安全:
        失败文本不回显 adapter 中的 Header、CIDR 或其他运行值，避免治理日志泄露配置材料。
    """

    failures: list[str] = []
    if set(config) != {"admin", "apps", "logging"}:
        failures.append("Caddy adapter 根配置必须保持 admin、apps 与脱敏 logging 固定闭集")
    if _mapping(config.get("admin")) != {"disabled": True, "config": {"persist": False}}:
        failures.append("Caddy adapter 必须同时关闭管理 API 与运行配置持久化")
    apps = _mapping(config.get("apps"))
    if set(apps) != {"http", "tls"}:
        failures.append("Caddy adapter 只允许启用受治理的 HTTP app 与 TLS app")
    failures.extend(_validate_tls_app(_mapping(apps.get("tls")), edge_policy))
    if _mapping(config.get("logging")) != EXPECTED_ACCESS_LOGGING:
        failures.append("Caddy 访问日志必须写 stdout、关闭采样并删除完整请求、响应头和用户字段")
    http_app = _mapping(apps.get("http"))
    if set(http_app) != {"servers"}:
        failures.append("Caddy HTTP app 不得包含 server 路由树之外的执行入口")
    servers = _mapping(http_app.get("servers"))
    if len(servers) != 1:
        failures.append("Caddy adapter 必须且只能生成一个工作台 HTTP server")
        return sorted(set(failures))
    server = _mapping(next(iter(servers.values()), None))
    failures.extend(
        _validate_server(
            server,
            policy,
            edge_policy,
            expected_source_cidrs=expected_source_cidrs,
            topology=topology,
        )
    )
    serialized = json.dumps(config, ensure_ascii=False).lower()
    if '"authorization"' in serialized:
        failures.append("Caddy adapter 不得读取、生成或改写 Authorization 凭据")
    forbidden_handlers = sorted(name for name in FORBIDDEN_HANDLER_NAMES if f'"handler": "{name}"' in serialized)
    if forbidden_handlers:
        failures.append("Caddy adapter 不得承载认证、压缩、静态文件、模板或维护旁路 handler")
    return sorted(set(failures))


def _validate_server(
    server: Mapping[str, Any],
    policy: PublicSurfacePolicy,
    edge_policy: EdgeRuntimePolicy,
    *,
    expected_source_cidrs: Sequence[str],
    topology: RuntimeTopologyProjection,
) -> list[str]:
    """校验唯一工作台 server 的限额、来源门禁和闭集路由。

    参数:
        server（Mapping[str, Any]）表示待检查的 adapter server object。
        policy（PublicSurfacePolicy）表示共享发布面策略。
        edge_policy（EdgeRuntimePolicy）表示 TLS 版本和应用协议真源。
        expected_source_cidrs（Sequence[str]）表示部署预检真源中的来源 CIDR。
        topology（RuntimeTopologyProjection）表示被校验 release 的服务名与容器内端口。

    返回:
        list[str]: 当前 server 的脱敏失败原因。
    """

    failures: list[str] = []
    if set(server) != EXPECTED_SERVER_FIELDS:
        failures.append("Caddy HTTP server 结构必须保持固定闭集，禁止 listener wrapper 或命名旁路")
    expected_listen_address = f":{topology.gateway.internal_http_port}"
    if _string_list(server.get("listen")) != [expected_listen_address]:
        failures.append("Caddy HTTP server 必须唯一监听当前 release 拓扑登记的容器内端口")
    if _mapping(server.get("automatic_https")) != {"disable": True}:
        failures.append("Caddy adapter 必须保持 auto HTTPS 关闭的既定职责边界")
    if _string_list(server.get("protocols")) != list(edge_policy.tls.application_protocols):
        failures.append("Caddy HTTP server 必须只启用策略声明的 h1 与 h2")
    expected_tls_policy = {
        "certificate_selection": {"any_tag": ["cert0"]},
        "protocol_min": edge_policy.tls.minimum_version,
        "protocol_max": edge_policy.tls.maximum_version,
    }
    if _mapping_list(server.get("tls_connection_policies")) != [expected_tls_policy]:
        failures.append("Caddy TLS 连接策略必须固定证书身份及 TLS 1.2 至 1.3")
    if any(server.get(name) != value for name, value in EXPECTED_SERVER_LIMITS.items()):
        failures.append("Caddy HTTP server 的请求头、读写和空闲超时必须保持固定上限")

    if _mapping(server.get("logs")) != {"default_logger_name": "access"}:
        failures.append("Caddy HTTP server 必须只绑定受治理的 access logger")

    routes = _mapping_list(server.get("routes"))
    if len(routes) != 3:
        failures.append("Caddy 顶层路由必须严格由日志前置、客户端来源允许分支和最终 403 分支组成")
        return failures
    log_prelude_route, source_route, forbidden_route = routes
    failures.extend(_validate_access_log_prelude(log_prelude_route))
    failures.extend(
        _validate_source_route(
            source_route,
            policy,
            expected_source_cidrs=expected_source_cidrs,
            expected_backend_dial=(
                f"{topology.backend.compose_service_name}:" f"{topology.backend.internal_http_port}"
            ),
        )
    )
    if not _is_logged_static_response(
        forbidden_route,
        route_class=HttpEdgeRouteClass.SOURCE_DENIED.value,
        status_code=HTTP_DIRECT_EDGE_STATUS_BY_ROUTE_CLASS[HttpEdgeRouteClass.SOURCE_DENIED.value],
        body="Forbidden",
    ):
        failures.append("Caddy 来源门禁外层必须以固定 403 响应失败关闭")
    return failures


def _validate_access_log_prelude(route: Mapping[str, Any]) -> list[str]:
    """校验所有请求共用的方法归一化与边缘候选固定字段。

    参数:
        route（Mapping[str, Any]）表示 adapter 生成的顶层日志前置路由。

    返回:
        list[str]: 配置精确匹配时为空列表，否则返回一条稳定漂移原因。
    """

    handlers = _mapping_list(route.get("handle"))
    if set(route) != {"handle"} or len(handlers) != 4:
        return ["Caddy 访问日志前置链必须固定归一化方法并写入边缘候选字段"]
    method_handler = handlers[0]
    if (
        set(method_handler) != {"defaults", "destinations", "handler", "mappings", "source"}
        or method_handler.get("defaults") != [HTTP_OTHER_METHOD]
        or method_handler.get("destinations") != ["{safe_http_method}"]
        or method_handler.get("handler") != "map"
        or method_handler.get("source") != "{http.request.method}"
    ):
        return ["Caddy 访问日志前置链必须固定归一化方法并写入边缘候选字段"]
    actual_method_mappings: dict[str, str] = {}
    for mapping in _mapping_list(method_handler.get("mappings")):
        input_method = mapping.get("input")
        outputs = _string_list(mapping.get("outputs"))
        if (
            set(mapping) != {"input", "outputs"}
            or not isinstance(input_method, str)
            or len(outputs) != 1
            or input_method in actual_method_mappings
        ):
            return ["Caddy 访问日志前置链必须固定归一化方法并写入边缘候选字段"]
        actual_method_mappings[input_method] = outputs[0]
    expected_methods = frozenset({"GET", "POST", "DELETE", "PATCH", "PUT"})
    if actual_method_mappings != {method: method for method in expected_methods}:
        return ["Caddy 访问日志方法闭集必须从当前工作台 操作目录完整派生"]
    expected_append_handlers = [
        _log_append("event_name", HTTP_EDGE_REQUEST_COMPLETED_EVENT),
        _log_append("direction", HttpDirection.EDGE.value),
        _log_append("http_method", "{safe_http_method}"),
    ]
    if handlers[1:] != expected_append_handlers:
        return ["Caddy 访问日志前置链必须固定归一化方法并写入边缘候选字段"]
    return []


def _validate_tls_app(
    tls_app: Mapping[str, Any],
    edge_policy: EdgeRuntimePolicy,
) -> list[str]:
    """校验手工服务器证书的唯一文件加载入口。

    参数:
        tls_app（Mapping[str, Any]）表示 adapter 生成的 TLS app。
        edge_policy（EdgeRuntimePolicy）表示证书和私钥容器路径真源。

    返回:
        list[str]: TLS app 结构或文件身份漂移时的脱敏失败原因。
    """

    certificates = _mapping(tls_app.get("certificates"))
    load_files = _mapping_list(certificates.get("load_files"))
    expected = [
        {
            "certificate": edge_policy.tls.certificate_container_path,
            "key": edge_policy.tls.private_key_container_path,
            "tags": ["cert0"],
        }
    ]
    if set(tls_app) != {"certificates"} or set(certificates) != {"load_files"} or load_files != expected:
        return ["Caddy TLS app 必须且只能加载策略声明的服务器证书与私钥"]
    return []


def _validate_source_route(
    route: Mapping[str, Any],
    policy: PublicSurfacePolicy,
    *,
    expected_source_cidrs: Sequence[str],
    expected_backend_dial: str,
) -> list[str]:
    """校验客户端来源 matcher 及其受保护子路由顺序。

    参数:
        route（Mapping[str, Any]）表示最外层客户端来源允许路由。
        policy（PublicSurfacePolicy）表示共享发布面策略。
        expected_source_cidrs（Sequence[str]）表示部署预检真源中的来源 CIDR。
        expected_backend_dial（str）表示当前 release 拓扑派生的唯一 backend 上游。

    返回:
        list[str]: 来源与受保护子路由的脱敏失败原因。
    """

    failures: list[str] = []
    if set(route) != {"match", "handle"}:
        failures.append("Caddy 客户端来源路由必须保持 matcher 与 handle 固定闭集")
    matchers = _mapping_list(route.get("match"))
    source_matcher = matchers[0] if len(matchers) == 1 else {}
    if set(source_matcher) != {"remote_ip"} or "client_ip" in source_matcher:
        failures.append("Caddy 来源门禁必须且只能使用不受转发头影响的 remote_ip")
        actual_ranges: list[str] = []
    else:
        remote_ip = _mapping(source_matcher.get("remote_ip"))
        if set(remote_ip) != {"ranges"}:
            failures.append("Caddy remote_ip matcher 必须只声明来源 ranges")
        actual_ranges = _string_list(remote_ip.get("ranges"))
    failures.extend(
        _validate_source_cidrs(
            actual_ranges,
            expected_source_cidrs,
        )
    )
    handles = _mapping_list(route.get("handle"))
    if len(handles) != 1 or set(handles[0]) != {"handler", "routes"} or handles[0].get("handler") != "subroute":
        failures.append("Caddy 客户端来源允许分支必须只有一个受控 subroute")
        return failures
    protected_routes = _mapping_list(handles[0].get("routes"))
    if len(protected_routes) != 4:
        failures.append("Caddy 受保护子路由必须依次为安全响应头、SSE、工作台和 404")
        return failures
    header_route, events_route, workbench_route, not_found_route = protected_routes
    failures.extend(_validate_security_header_route(header_route))
    failures.extend(_validate_route_groups(events_route, workbench_route))
    failures.extend(
        _validate_events_route(
            events_route,
            expected_backend_dial=expected_backend_dial,
        )
    )
    failures.extend(
        _validate_proxy_route(
            workbench_route,
            expected_match={"path": list(policy.gateway_proxy_prefixes.all_patterns)},
            route_kind=HttpEdgeRouteClass.WORKBENCH.value,
            expected_backend_dial=expected_backend_dial,
        )
    )
    if not _is_logged_static_response(
        not_found_route,
        route_class=HttpEdgeRouteClass.ALLOWED_UNKNOWN.value,
        status_code=HTTP_DIRECT_EDGE_STATUS_BY_ROUTE_CLASS[HttpEdgeRouteClass.ALLOWED_UNKNOWN.value],
        body="Not Found",
    ):
        failures.append("Caddy 受保护路由末尾必须固定返回 404")
    return failures


def _validate_security_header_route(route: Mapping[str, Any]) -> list[str]:
    """校验受保护分支最前置的公共响应头处理器。

    参数:
        route（Mapping[str, Any]）表示候选响应头路由。

    返回:
        list[str]: 响应头闭集或顺序不符时的失败原因。
    """

    if set(route) != {"handle"}:
        return ["Caddy 安全响应头必须在所有业务终点之前无条件执行"]
    handlers = _mapping_list(route.get("handle"))
    if len(handlers) != 1 or handlers[0].get("handler") != "headers":
        return ["Caddy 受保护分支首个 handler 必须是安全响应头"]
    response = _mapping(handlers[0].get("response"))
    if (
        set(handlers[0]) != {"handler", "response"}
        or response.get("deferred") is not True
        or _string_list(response.get("delete")) != ["Server"]
        or _mapping(response.get("set")) != EXPECTED_SECURITY_HEADERS
        or set(response) != {"deferred", "delete", "set"}
    ):
        return ["Caddy 安全响应头必须删除 Server 并固定 no-store、no-referrer 与 nosniff"]
    return []


def _validate_route_groups(*routes: Mapping[str, Any]) -> list[str]:
    """校验三个 handle 分支共享同一互斥组。

    参数:
        routes（Mapping[str, Any]）表示SSE 与工作台路由。

    返回:
        list[str]: 缺少互斥组或组引用不一致时的失败原因。
    """

    groups = [route.get("group") for route in routes]
    if any(not isinstance(group, str) or not group for group in groups) or len(set(groups)) != 1:
        return ["Caddy 两类 handle 必须共享同一互斥路由组，禁止重复反代"]
    return []


def _validate_proxy_route(
    route: Mapping[str, Any],
    *,
    expected_match: Mapping[str, object],
    route_kind: str,
    expected_backend_dial: str,
) -> list[str]:
    """校验工作台 path 分支及其反代。

    参数:
        route（Mapping[str, Any]）表示候选 handle 路由。
        expected_match（Mapping[str, object]）表示必须与策略一致的单个 matcher。
        route_kind（str）表示 ``private_service`` 或 ``business``，用于选择固定传输上限。
        expected_backend_dial（str）表示当前 release 拓扑派生的唯一 backend 上游。

    返回:
        list[str]: matcher、结构或反代语义不符时的失败原因。
    """

    failures: list[str] = []
    if not _route_has_match(route, expected_match):
        failures.append(f"Caddy {route_kind} matcher 必须与发布面 policy 完全一致")
    handlers = _subroute_handlers(route)
    expected_prefix = [
        _log_append("route_class", route_kind),
        _log_append("trace_id", "{http.response.header.X-Trace-Id}"),
    ]
    if handlers[:-1] != expected_prefix or handlers[-1].get("handler") != "reverse_proxy":
        failures.append(f"Caddy {route_kind} 分支必须先写固定分类和响应 Trace，再执行一个反向代理")
        return failures
    failures.extend(
        _validate_proxy(
            handlers[-1],
            route_kind=route_kind,
            sse=False,
            expected_backend_dial=expected_backend_dial,
        )
    )
    return failures


def _validate_events_route(
    route: Mapping[str, Any],
    *,
    expected_backend_dial: str,
) -> list[str]:
    """校验 SSE 精确路径、禁缓存响应头和流式反代。

    参数:
        route（Mapping[str, Any]）表示候选 SSE handle 路由。
        expected_backend_dial（str）表示当前 release 拓扑派生的唯一 backend 上游。

    返回:
        list[str]: SSE matcher、Header、flush 或传输上限不符时的失败原因。
    """

    failures: list[str] = []
    matchers = _mapping_list(route.get("match"))
    matcher = matchers[0] if len(matchers) == 1 else {}
    regexp = _mapping(matcher.get("path_regexp"))
    if (
        set(matcher) != {"path_regexp"}
        or regexp.get("pattern") != EXPECTED_EVENTS_PATTERN
        or set(regexp) - {"name", "pattern"}
    ):
        failures.append("Caddy SSE matcher 必须只覆盖受控任务轮次正文路径")
    handlers = _subroute_handlers(route)
    expected_prefix = [
        _log_append("route_class", HttpEdgeRouteClass.EVENTS.value),
        _log_append("trace_id", "{http.response.header.X-Trace-Id}"),
    ]
    if (
        handlers[:2] != expected_prefix
        or len(handlers) != 4
        or [item.get("handler") for item in handlers[2:]]
        != [
            "headers",
            "reverse_proxy",
        ]
    ):
        failures.append("Caddy SSE 分支必须记录固定分类和响应 Trace，再设置流式响应头并反代")
        return failures
    response = _mapping(handlers[2].get("response"))
    if _mapping(response.get("set")) != {
        "Cache-Control": ["no-store"],
        "Content-Encoding": ["identity"],
        "X-Accel-Buffering": ["no"],
    }:
        failures.append("Caddy SSE 必须显式关闭缓存、压缩与代理缓冲")
    failures.extend(
        _validate_proxy(
            handlers[3],
            route_kind=HttpEdgeRouteClass.EVENTS.value,
            sse=True,
            expected_backend_dial=expected_backend_dial,
        )
    )
    return failures


def _validate_proxy(
    proxy: Mapping[str, Any],
    *,
    route_kind: str,
    sse: bool,
    expected_backend_dial: str,
) -> list[str]:
    """校验固定后端、直接对端来源头与分支传输时限。

    参数:
        proxy（Mapping[str, Any]）表示 adapter 生成的 reverse_proxy handler。
        route_kind（str）表示反代分支种类，用于读取固定 transport 合同。
        sse（bool）表示是否要求无限次即时 flush 的 SSE 语义。
        expected_backend_dial（str）表示当前 release 拓扑派生的唯一 backend 上游。

    返回:
        list[str]: 上游、请求头、动态发现、flush 或 transport 漂移原因。
    """

    failures: list[str] = []
    expected_fields = {"handler", "headers", "transport", "upstreams"}
    if sse:
        expected_fields.add("flush_interval")
    if set(proxy) != expected_fields or proxy.get("handler") != "reverse_proxy":
        failures.append(f"Caddy {route_kind} 反代只允许固定字段，禁止动态上游和隐式执行能力")
    if _mapping_list(proxy.get("upstreams")) != [{"dial": expected_backend_dial}]:
        failures.append(f"Caddy {route_kind} 反代必须且只能连接当前 release 拓扑登记的 backend 上游")
    request_headers = _mapping(_mapping(proxy.get("headers")).get("request"))
    normalized_delete = [name.lower() for name in _string_list(request_headers.get("delete"))]
    if set(request_headers) != {"delete"} or normalized_delete != ["forwarded", "x-forwarded-*", "x-real-ip"]:
        failures.append(f"Caddy {route_kind} 反代必须删除客户端提交的所有代理来源头")
    if _mapping(proxy.get("transport")) != EXPECTED_PROXY_TRANSPORTS[route_kind]:
        failures.append(f"Caddy {route_kind} 反代连接与读写时限必须保持固定边界")
    if sse and proxy.get("flush_interval") != -1:
        failures.append("Caddy SSE 反代必须关闭响应缓冲并逐事件 flush")
    return failures


def _validate_source_cidrs(
    actual_values: Sequence[str],
    expected_values: Sequence[str],
) -> list[str]:
    """校验来源 CIDR 合法性及与部署注入值的一致性。

    参数:
        actual_values（Sequence[str]）表示 adapter 展开的来源范围。
        expected_values（Sequence[str]）表示 CI 或部署预检入口声明的期望来源范围。

    返回:
        list[str]: 空集合、非法 CIDR、重复、全网前缀或替换漂移的脱敏原因。
    """

    actual = _normalize_cidrs(actual_values)
    if actual is None:
        return ["Caddy remote_ip 来源 ranges 必须非空、唯一、合法且不得包含全网前缀"]
    expected_flat = parse_expected_source_cidrs(expected_values)
    if not expected_flat:
        return ["Caddy 来源 CIDR 期望值不能为空，必须由部署预检真源提供"]
    expected = _normalize_cidrs(expected_flat)
    if expected is None:
        return ["Caddy 来源 CIDR 期望值不合法，门禁拒绝继续比较"]
    if set(actual) == set(expected):
        return []
    return ["Caddy adapter 展开来源与部署注入值不一致"]


def _normalize_cidrs(values: Sequence[str]) -> tuple[object, ...] | None:
    """把 CIDR 文本严格规范化为不可变网络对象集合。

    参数:
        values（Sequence[str]）表示不可信来源 CIDR 文本。

    返回:
        tuple[object, ...] | None: 合法且唯一时返回网络对象；否则返回 ``None``。
    """

    if not values:
        return None
    networks: list[object] = []
    try:
        for value in values:
            network = ip_network(value, strict=False)
            if network.prefixlen == 0:
                return None
            networks.append(network)
    except ValueError:
        return None
    if len(networks) != len(set(networks)):
        return None
    return tuple(networks)


def parse_expected_source_cidrs(values: Sequence[str]) -> tuple[str, ...]:
    """展开 CLI 中按空格或逗号组合传入的来源 CIDR。

    参数:
        values（Sequence[str]）表示一个或多个 CLI 原始参数。

    返回:
        tuple[str, ...]: 保持输入顺序、去除空片段后的 CIDR 文本。
    """

    return tuple(part for value in values for part in _CIDR_SPLIT_PATTERN.split(value.strip()) if part)


def _route_has_match(route: Mapping[str, Any], expected: Mapping[str, object]) -> bool:
    """判断路由是否只有一个与期望完全相同的 matcher。

    参数:
        route（Mapping[str, Any]）表示候选 adapter 路由。
        expected（Mapping[str, object]）表示期望 matcher object。

    返回:
        bool: 路由 matcher 数组只有一个成员且完全一致时返回 ``True``。
    """

    matchers = _mapping_list(route.get("match"))
    return len(matchers) == 1 and matchers[0] == dict(expected)


def _subroute_handlers(route: Mapping[str, Any]) -> list[dict[str, Any]]:
    """提取 handle 路由中无条件执行的扁平 handler 序列。

    参数:
        route（Mapping[str, Any]）表示应只含单个 subroute handle 的候选路由。

    返回:
        list[dict[str, Any]]: 结构严格时返回内部 handler；任何额外 matcher 或异形节点返回空列表。
    """

    if set(route) - {"group", "handle", "match"}:
        return []
    handles = _mapping_list(route.get("handle"))
    if len(handles) != 1 or set(handles[0]) != {"handler", "routes"} or handles[0].get("handler") != "subroute":
        return []
    handlers: list[dict[str, Any]] = []
    for inner_route in _mapping_list(handles[0].get("routes")):
        if set(inner_route) != {"handle"}:
            return []
        inner_handlers = _mapping_list(inner_route.get("handle"))
        if not inner_handlers:
            return []
        handlers.extend(inner_handlers)
    return handlers


def _is_logged_static_response(
    route: Mapping[str, Any],
    *,
    route_class: str,
    status_code: int,
    body: str,
) -> bool:
    """判断路由是否只追加固定分类并返回静态拒绝。

    参数:
        route（Mapping[str, Any]）表示候选 adapter 路由。
        route_class（str）表示直接响应必须追加的固定安全路由类别。
        status_code（int）表示期望的 403 或 404 状态码。
        body（str）表示期望的固定响应正文。

    返回:
        bool: 本地生成的 Trace 同时进入响应和日志，路由类别、状态与正文均匹配时为 ``True``。
    """

    handlers = _mapping_list(route.get("handle"))
    if len(handlers) == 1 and handlers[0].get("handler") == "subroute":
        handlers = _subroute_handlers(route)
    return handlers == [
        _log_append("route_class", route_class),
        _log_append("trace_id", "{http.request.uuid}"),
        {"handler": "headers", "response": {"set": {"X-Trace-Id": ["{http.request.uuid}"]}}},
        {"handler": "static_response", "status_code": status_code, "body": body},
    ]


def _log_append(key: str, value: str) -> dict[str, str]:
    """构造治理检查复用的精确 ``log_append`` handler。

    参数:
        key（str）表示写入 Caddy access 事件的固定字段名。
        value（str）表示固定值或允许的晚期响应 Header 占位符。

    返回:
        dict[str, str]: 可与 adapter JSON 逐字段比较的 ``log_append`` handler。
    """

    return {"handler": "log_append", "key": key, "value": value}


def _mapping(value: object) -> dict[str, Any]:
    """把键均为字符串的 Mapping 收窄为普通字典。

    参数:
        value（object）表示来自不可信 adapter JSON 的任意节点。

    返回:
        dict[str, Any]: 结构合法时返回浅复制；否则返回空字典以触发上层失败关闭。
    """

    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        return {}
    return dict(value)


def _mapping_list(value: object) -> list[dict[str, Any]]:
    """把成员均为字符串键 Mapping 的 JSON array 收窄为字典列表。

    参数:
        value（object）表示来自不可信 adapter JSON 的任意节点。

    返回:
        list[dict[str, Any]]: 全部成员合法时返回浅复制列表；否则返回空列表。
    """

    if not isinstance(value, list) or any(not isinstance(item, Mapping) for item in value):
        return []
    mapped = [_mapping(item) for item in value]
    return mapped if all(mapped) else []


def _string_list(value: object) -> list[str]:
    """把成员均为字符串的 JSON array 收窄为字符串列表。

    参数:
        value（object）表示来自不可信 adapter JSON 的任意节点。

    返回:
        list[str]: 全部成员合法时返回浅复制列表；否则返回空列表。
    """

    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        return []
    return list(value)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """解析发布面、边缘、拓扑、adapter JSON 和来源 CIDR 参数。

    参数:
        argv（Sequence[str] | None）表示可注入参数；为空时读取当前进程命令行。

    返回:
        argparse.Namespace: 含三类契约路径、adapter JSON 路径和来源 CIDR 的命名空间。
    """

    parser = argparse.ArgumentParser(description="校验 Caddy adapt JSON 的客户端来源与路由执行语义")
    parser.add_argument("--policy", type=Path, default=PUBLIC_SURFACE_POLICY_PATH)
    parser.add_argument(
        "--edge-policy",
        type=Path,
        default=EDGE_RUNTIME_POLICY_PATH,
    )
    parser.add_argument(
        "--topology",
        type=Path,
        default=RUNTIME_TOPOLOGY_PATH,
    )
    parser.add_argument("--adapted-json", required=True, type=Path)
    parser.add_argument("--expected-source-cidrs", nargs="+", required=True)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """执行 Caddy adapter 语义门禁并输出脱敏结果。

    参数:
        argv（Sequence[str] | None）表示可注入参数；为空时读取当前进程命令行。

    返回:
        int: 全部检查通过返回 ``0``；文件、结构或安全语义失败返回 ``1``。
    """

    args = _parse_args(argv)
    try:
        policy = load_public_surface_policy(args.policy)
        edge_policy = load_edge_runtime_policy(args.edge_policy)
        topology = load_runtime_topology_projection(args.topology)
        raw_config = json.loads(args.adapted_json.read_text(encoding="utf-8"))
    except (
        EdgeSecurityError,
        OSError,
        ValueError,
    ):
        print("[失败] Caddy adapter JSON 或发布契约不可读取")
        return 1
    if not isinstance(raw_config, Mapping):
        print("[失败] Caddy adapter 根节点必须是 JSON object")
        return 1
    failures = find_caddy_adapted_config_failures(
        raw_config,
        policy,
        edge_policy,
        expected_source_cidrs=parse_expected_source_cidrs(args.expected_source_cidrs),
        topology=topology,
    )
    if failures:
        print("[失败] Caddy adapter 路由语义门禁")
        for failure in failures:
            print(f"[详情] {failure}")
        return 1
    print("[通过] Caddy adapter 路由语义门禁")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
