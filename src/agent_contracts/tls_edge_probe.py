"""定义无凭据 TLS 边缘探针的接口身份与闭合回执合同。"""

from __future__ import annotations

from typing import Final

TLS_EDGE_PROBE_SCHEMA: Final[str] = "lyraflockTlsEdgeProbe/v1"
TLS_EDGE_PROBE_HEALTH_PATH: Final[str] = "/business-workbench-api/v1/bootstrap"
TLS_EDGE_PROBE_AUTHENTICATION_ERROR_CODE: Final[str] = "login_required"
_TLS_EDGE_PROBE_RECEIPT_ITEMS: Final[tuple[tuple[str, str], ...]] = (
    ("tls_identity", "verified"),
    ("backend_route", "verified"),
    ("authentication_boundary", "enforced"),
)


def tls_edge_probe_document() -> dict[str, str]:
    """返回 operations 进程输出的闭合成功文档。

    返回:
        dict[str, str]: 包含 Schema 和三项固定通过证据的独立字典。
    """

    return {
        "schema": TLS_EDGE_PROBE_SCHEMA,
        **dict(_TLS_EDGE_PROBE_RECEIPT_ITEMS),
    }


def tls_edge_probe_receipt() -> dict[str, str]:
    """返回发布回执内不重复 Schema 的固定边缘证据。

    返回:
        dict[str, str]: TLS 身份、backend 路由和认证拒绝边界投影。
    """

    return dict(_TLS_EDGE_PROBE_RECEIPT_ITEMS)


__all__ = [
    "TLS_EDGE_PROBE_SCHEMA",
    "TLS_EDGE_PROBE_AUTHENTICATION_ERROR_CODE",
    "TLS_EDGE_PROBE_HEALTH_PATH",
    "tls_edge_probe_document",
    "tls_edge_probe_receipt",
]
