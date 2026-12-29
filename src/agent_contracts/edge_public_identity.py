"""定义正式 TLS 公共 IPv4 身份的版本化标准库合同。"""

from __future__ import annotations

import ipaddress
import json
from dataclasses import dataclass
from typing import Final

from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json

EDGE_PUBLIC_IDENTITY_SCHEMA: Final[str] = "lyraflockEdgePublicIdentity/v2"


class EdgePublicIdentityContractError(ValueError):
    """表示公共身份文档不符合字段闭集或 IPv4 语义。"""


@dataclass(frozen=True, slots=True)
class EdgePublicIdentityDocument:
    """登记外部调用方使用且必须由叶证书唯一覆盖的 IPv4。"""

    public_ipv4s: tuple[str, ...]


def parse_public_ipv4(value: object) -> str:
    """解析允许经 NAT 暴露的规范单播 IPv4，不推断宿主本地接口。

    参数:
        value（object）表示尚未信任的公共身份值。

    返回:
        str: 通过规范单播约束的 IPv4 文本。
    """

    if not isinstance(value, str):
        raise EdgePublicIdentityContractError("TLS 公共身份 IPv4 必须是文本")
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError as exc:
        raise EdgePublicIdentityContractError("TLS 公共身份不是合法 IPv4") from exc
    if (
        str(address) != value
        or address.is_loopback
        or address.is_unspecified
        or address.is_multicast
        or address.is_reserved
        or address.is_link_local
    ):
        raise EdgePublicIdentityContractError("TLS 公共身份必须是规范单播 IPv4")
    return value


def parse_edge_public_identity_bytes(raw: bytes) -> EdgePublicIdentityDocument:
    """从有界稳定字节解析字段闭合的公共身份文档。

    参数:
        raw（bytes）表示宿主稳定读取边界取得的完整 UTF-8 JSON 字节。

    返回:
        EdgePublicIdentityDocument: Schema、字段和 IPv4 均闭合的身份值。
    """

    try:
        document = loads_strict_json(raw.decode("utf-8"))
    except (UnicodeError, StrictJsonError) as exc:
        raise EdgePublicIdentityContractError("TLS 公共身份不是合法 UTF-8 JSON") from exc
    if not isinstance(document, dict):
        raise EdgePublicIdentityContractError("TLS 公共身份字段闭集不一致")
    schema = document.get("schema")
    if schema != EDGE_PUBLIC_IDENTITY_SCHEMA:
        raise EdgePublicIdentityContractError("TLS 公共身份 Schema 不受支持")
    if set(document) != {"schema", "public_ipv4s"} or not isinstance(document["public_ipv4s"], list):
        raise EdgePublicIdentityContractError("TLS 公共身份字段闭集不一致")
    identities = normalize_public_ipv4s(document["public_ipv4s"])
    return EdgePublicIdentityDocument(identities)


def normalize_public_ipv4s(values: object) -> tuple[str, ...]:
    """校验非空、唯一的 IPv4 身份集合，以数值顺序生成稳定表示。"""
    if not isinstance(values, list | tuple) or not values:
        raise EdgePublicIdentityContractError("TLS 公共身份必须是非空 IPv4 数组")
    addresses = tuple(parse_public_ipv4(item) for item in values)
    if len(addresses) != len(set(addresses)):
        raise EdgePublicIdentityContractError("TLS 公共身份不得重复")
    return tuple(sorted(addresses, key=ipaddress.IPv4Address))


def render_edge_public_identity(document: EdgePublicIdentityDocument) -> bytes:
    """生成摘要和受控文件写入共用的规范 JSON 字节。

    参数:
        document（EdgePublicIdentityDocument）表示待规范化的公共身份。

    返回:
        bytes: 排序、紧凑且以换行结尾的 UTF-8 JSON 字节。
    """

    addresses = normalize_public_ipv4s(document.public_ipv4s)
    return (
        json.dumps(
            {"schema": EDGE_PUBLIC_IDENTITY_SCHEMA, "public_ipv4s": list(addresses)},
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")


__all__ = [
    "EDGE_PUBLIC_IDENTITY_SCHEMA",
    "EdgePublicIdentityContractError",
    "EdgePublicIdentityDocument",
    "parse_edge_public_identity_bytes",
    "parse_public_ipv4",
    "render_edge_public_identity",
]
