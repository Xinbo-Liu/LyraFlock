"""工作台实例只接受明确登记的访问来源和页面监听。"""

import json

import pytest

from scripts.operations.edge_security.runtime import ProductionEdgeExposure, ProductionEdgeExposureError

_BINDINGS = '[{"bind_ipv4":"192.0.2.6","port":19081}]'


@pytest.mark.parametrize("source", (
    "", "0.0.0.0/0", "::/0", "127.0.0.1/32", "169.254.1.1/32", "0.0.0.0/32", "224.0.0.1/32",
    "192.0.2.10", "192.0.2.1/24", "192.0.2.0/24", "192.0.2.10/32 192.0.2.10/32",
    "192.0.2.10/32,192.0.2.11/32", "192.0.2.10/32  192.0.2.11/32", " 192.0.2.10/32", "192.0.2.10/32 ",
))
def test_source_policy_rejects_ambiguous_or_unbounded_sources(source: str) -> None:
    """正式网关只接受唯一的单主机来源。"""
    with pytest.raises(ProductionEdgeExposureError):
        ProductionEdgeExposure.parse(public_bindings=_BINDINGS, source_cidr=source)


@pytest.mark.parametrize("host", ("", "127.0.0.1", "localhost", "::1", "0.0.0.0", "239.0.0.1", "192.0.2.6:80"))
def test_edge_binding_is_an_explicit_unicast_address(host: str) -> None:
    """公开监听不接受隐式、回环、组播和歧义地址。"""
    with pytest.raises(ProductionEdgeExposureError):
        ProductionEdgeExposure.parse(
            public_bindings=json.dumps([{"bind_ipv4": host, "port": 443}]), source_cidr="192.0.2.50/32",
        )


def test_edge_binding_preserves_registered_sources_and_port() -> None:
    """客户端列表保留完整顺序和端口。"""
    plan = ProductionEdgeExposure.parse(public_bindings=_BINDINGS, source_cidr="192.0.2.1/32 192.0.2.2/32")
    assert plan.canonical_bindings == _BINDINGS
    assert tuple(map(str, plan.source_networks)) == ("192.0.2.1/32", "192.0.2.2/32")
