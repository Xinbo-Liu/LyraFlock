"""网络配置诊断的无资源合同；只传递公开参数，不代表可达性或进程内存状态。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

from agent_contracts.foundation.strict_json import loads_strict_json

NETWORK_SHOW_SCHEMA = "lyraflockNetworkStatus/v1"
NETWORK_PROJECTION_SCHEMA = "lyraflockNetworkProjection/v1"
NETWORK_QUERY_BUDGET_SECONDS = 5.0
NETWORK_DOCUMENT_MAX_BYTES = 2 * 1024 * 1024

# 这里只登记结果中的组件族；具体 provider、字段、路径和解析器仍由所属组件决定。
_RUNTIME_COMPONENTS = (
    ("application", "application", "inbound"),
    ("model", "model", "outbound"), ("plugins", "plugin", "outbound"), ("postgres", "postgres", "outbound"),
)


@dataclass(frozen=True, slots=True)
class NetworkEndpoint:
    """实现从已校验 profile 贡献的网络事实，不携带凭据或构造客户端。"""

    url: str
    allowed_hosts: tuple[str, ...] = ()
    allowed_ip_cidrs: tuple[str, ...] = ()
    timeout_seconds: float | None = None
    tls_verification: str = "system_ca"
    transport_timeouts: tuple[tuple[str, float | None], ...] = ()

    def document(self) -> dict[str, object]:
        """按 URL 投影协议及默认端口；拒绝把用户信息、查询或片段当作公开地址。"""
        parsed = urlsplit(self.url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment):
            raise ValueError("network_endpoint_not_public")
        return {"url": self.url, "protocol": parsed.scheme, "host": parsed.hostname,
                "port": parsed.port or (443 if parsed.scheme == "https" else 80),
                "allowed_hosts": list(self.allowed_hosts), "allowed_ip_cidrs": list(self.allowed_ip_cidrs),
                "total_timeout_seconds": self.timeout_seconds,
                "transport_timeout_seconds": dict(self.transport_timeouts),
                "tls_verification": self.tls_verification if parsed.scheme == "https" else "not_applicable"}


def network_component(
    reference: str, direction: str, values: dict[str, Any], *,
    state: Literal["configured", "disabled", "unconfigured", "invalid", "unknown"] = "configured",
    sources: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """统一组件外壳；字段语义及来源由拥有配置的组件提供。"""
    return {"ref": reference, "direction": direction, "state": state, "values": values,
            "sources": sources or {}, "verification": "not_checked", "evidence": {}}


def unavailable_runtime_components(
    reason: str, *, existing: Sequence[dict[str, Any]] = (), references: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """宿主降级与运行组失败共用组件族；保留已有子组件，避免追加重复或遗漏的未知条目。"""
    return [dict(network_component(name, direction, {}, state="unknown"), reason=reason)
        for name, prefix, direction in _RUNTIME_COMPONENTS
        if (references is None or name in references)
        and not any(item["ref"] == name or item["ref"].startswith(prefix + ".") for item in existing)]


def parse_network_projection(stdout: str) -> dict[str, Any]:
    """在进程边界一次核验消费端需要的结构；损坏结果不进入来源关联或展示，不回显正文。"""
    if len(stdout.encode("utf-8")) > NETWORK_DOCUMENT_MAX_BYTES:
        raise ValueError("network_projection_too_large")
    value = loads_strict_json(stdout)
    if (not isinstance(value, dict) or value.get("schema") != NETWORK_PROJECTION_SCHEMA
            or not isinstance(value.get("components"), list) or not isinstance(value.get("locations"), dict)
            or not all(isinstance(key, str) and isinstance(path, str) for key, path in value["locations"].items())
            or not isinstance(value.get("issues"), list) or not all(isinstance(item, str) for item in value["issues"])
            or not isinstance(value.get("identity", {}), dict)
            or not isinstance(value.get("public_certificates", {}), dict)
            or not all(isinstance(summary, dict) for summary in value.get("public_certificates", {}).values())):
        raise ValueError("network_projection_invalid")
    references = set()
    for item in value["components"]:
        if (not isinstance(item, dict)
                or not all(isinstance(item.get(key), str) and item[key]
                           for key in ("ref", "direction", "state", "verification"))
                or not all(isinstance(item.get(key), dict) for key in ("values", "sources", "evidence"))
                or item["ref"] in references):
            raise ValueError("network_projection_component_invalid")
        references.add(item["ref"])
        for source in item["sources"].values():
            if (not isinstance(source, dict) or any(key in source and not isinstance(source[key], str)
                    for key in ("kind", "key", "location_ref"))):
                raise ValueError("network_projection_source_invalid")
    return value
