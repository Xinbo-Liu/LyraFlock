"""注册目录和聊天调用共用的 HTTP 端点规则，路径与响应字段由各提供方声明。"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from agent_contracts.runtime.model_configuration import is_registered_model_id
from safe_upstream import (
    AllowedUpstreamEndpoint,
    AllowedUpstreamHost,
    IpNetwork,
    SafeUpstreamPolicy,
    normalize_allowed_upstream_url,
    parse_allowed_ip_cidrs,
    parse_allowed_upstream_hosts,
    url_uses_domain,
)


def declared_capability(options: Mapping[str, str], name: str) -> bool:
    """只启用显式声明的能力，拒绝无法解析的选项值。"""
    value = options.get(name, "false")
    if value not in ("true", "false"):
        raise ValueError("model_capability_invalid")
    return value == "true"


class MissingServiceNetworks(ValueError):
    """域名端点缺少用于验证 DNS 结果的允许网段。"""


@dataclass(frozen=True, slots=True)
class ChatHttpCatalog:
    chat_path: str
    catalog_path: str
    collection: str
    model_field: str

    def connection(
        self, options: Mapping[str, str],
    ) -> tuple[str, tuple[AllowedUpstreamHost, ...], tuple[IpNetwork, ...]]:
        """按同一套网络授权和协议路径编译服务，保留由部署声明的路径前缀。"""
        hosts = parse_allowed_upstream_hosts(options["allowed_hosts"], "allowed_hosts")
        networks = parse_allowed_ip_cidrs(options.get("allowed_ip_cidrs"), "allowed_ip_cidrs")
        endpoint = normalize_allowed_upstream_url(options["endpoint_url"], hosts, "endpoint_url")
        parsed = urlsplit(endpoint)
        if not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*" + re.escape(self.chat_path), parsed.path):
            raise ValueError("chat_service_path_invalid")
        if url_uses_domain(endpoint) and not networks:
            raise MissingServiceNetworks("chat_service_networks_required")
        default_port = 443 if parsed.scheme == "https" else 80
        canonical_hosts = (AllowedUpstreamHost(host=h.host, port=None if h.port == default_port else h.port)
                           for h in hosts)
        return (endpoint, tuple(sorted(canonical_hosts, key=lambda h: (h.host, h.port or 0))),
                tuple(sorted(networks, key=lambda n: n.with_prefixlen)))

    def listed_models(self, reply: Mapping[str, object]) -> dict[str, object]:
        """只列出注册接口和部署参数共同接受的模型名。"""
        rows = reply.get(self.collection)
        if not isinstance(rows, list):
            raise ValueError("model_catalog_shape_invalid")
        names = (row.get(self.model_field) for row in rows if isinstance(row, dict))
        models = sorted({name for name in names if is_registered_model_id(name)})
        limit = 50
        return {"models": models[:limit], "status": "partial" if len(models) > limit else "available"}


def service_request_policy(
    hosts: tuple[AllowedUpstreamHost, ...], networks: tuple[IpNetwork, ...], *urls: str,
) -> SafeUpstreamPolicy:
    """每次调用仅授权当前协议操作使用的精确路径。"""
    return SafeUpstreamPolicy(endpoints=tuple(AllowedUpstreamEndpoint(host=h.host, port=h.port) for h in hosts),
                              allowed_ip_networks=networks, allowed_paths=tuple(urlsplit(url).path for url in urls))
