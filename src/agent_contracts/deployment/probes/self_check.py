"""定义部署候选业务自检收据与临时存储容量。

本合同只记录候选镜像内的自检结果，不接收端点、凭据、会话内容或外部服务响应。控制面负责把
收据与 plan、镜像和冻结配置摘要绑定；本模块不执行 Docker，也不解释部署状态。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json

DEPLOYMENT_SELF_CHECK_SCHEMA: Final[str] = "lyraflockDeploymentSelfCheck/v2"
DEPLOYMENT_SELF_CHECK_TMPFS_BYTES: Final[int] = 32 * 1024 * 1024
_SHA256_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_CATALOG_VERSION_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9._-]{1,128}")
_EXPECTED_CHECKS: Final[tuple[str, ...]] = (
    "unauthenticated_boundary",
    "capability_catalog",
    "conversation_crud",
    "deterministic_message",
    "plugin_execution",
)


class DeploymentSelfCheckContractError(ValueError):
    """表示部署自检输出不符合字段闭集或成功语义。"""


@dataclass(frozen=True, slots=True)
class DeploymentSelfCheckReceipt:
    """保存宿主授权支持目录与隔离插件执行结果；两类身份分别计算。"""

    plugin_api_version: int
    tool_catalog_version: str
    tool_catalog_hash: str
    supported_tool_count: int
    supported_sha256: str
    active_tool_count: int
    active_sha256: str
    checks: tuple[str, ...]

    def __post_init__(self) -> None:
        """验证开关、数量、摘要和检查闭集均为确定性成功值。"""

        if type(self.plugin_api_version) is not int or self.plugin_api_version != 1:
            raise DeploymentSelfCheckContractError("插件 API 版本不受支持")
        if _CATALOG_VERSION_PATTERN.fullmatch(self.tool_catalog_version) is None:
            raise DeploymentSelfCheckContractError("Tool Catalog 版本非法")
        if _SHA256_PATTERN.fullmatch(self.tool_catalog_hash) is None:
            raise DeploymentSelfCheckContractError("Tool Catalog 摘要非法")
        if type(self.supported_tool_count) is not int or not 1 <= self.supported_tool_count <= 256:
            raise DeploymentSelfCheckContractError("supported 工具数量非法")
        if type(self.active_tool_count) is not int or not 0 <= self.active_tool_count <= 256:
            raise DeploymentSelfCheckContractError("active 工具数量非法")
        if _SHA256_PATTERN.fullmatch(self.supported_sha256) is None:
            raise DeploymentSelfCheckContractError("supported 工具摘要非法")
        if _SHA256_PATTERN.fullmatch(self.active_sha256) is None:
            raise DeploymentSelfCheckContractError("active 工具摘要非法")
        if self.checks != _EXPECTED_CHECKS:
            raise DeploymentSelfCheckContractError("部署自检项未形成固定闭集")
        if self.active_tool_count != 1:
            raise DeploymentSelfCheckContractError("确定性自检必须执行一个隔离的专项插件工具")


def deployment_tool_refs_sha256(tool_refs: Sequence[str]) -> str:
    """计算有序工具引用序列的规范 SHA-256，不接受重复或不安全引用。

    参数:
        tool_refs（Sequence[str]）表示保持调用方语义顺序的工具引用序列。

    返回:
        str: 规范紧凑 JSON 字节的小写 SHA-256。
    """

    if isinstance(tool_refs, str | bytes) or not isinstance(tool_refs, Sequence):
        raise DeploymentSelfCheckContractError("工具引用摘要输入必须是有序序列")
    normalized = tuple(tool_refs)
    if (
        len(normalized) > 256
        or len(normalized) != len(set(normalized))
        or any(
            not isinstance(tool_ref, str)
            or _CATALOG_VERSION_PATTERN.fullmatch(tool_ref) is None
            for tool_ref in normalized
        )
    ):
        raise DeploymentSelfCheckContractError("工具引用摘要输入非法")
    canonical = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def deployment_self_check_receipt_document(
    receipt: DeploymentSelfCheckReceipt,
) -> dict[str, object]:
    """把已验证收据投影为严格 JSON 文档。

    参数:
        receipt（DeploymentSelfCheckReceipt）表示已完成字段闭集校验的自检收据。

    返回:
        dict[str, object]: 可直接稳定编码的成功收据 JSON 对象。
    """

    if not isinstance(receipt, DeploymentSelfCheckReceipt):
        raise TypeError("部署自检收据类型非法")
    return {
        "schema": DEPLOYMENT_SELF_CHECK_SCHEMA,
        "status": "passed",
        "plugin_api_version": receipt.plugin_api_version,
        "tool_catalog_version": receipt.tool_catalog_version,
        "tool_catalog_hash": receipt.tool_catalog_hash,
        "supported_tool_count": receipt.supported_tool_count,
        "supported_sha256": receipt.supported_sha256,
        "active_tool_count": receipt.active_tool_count,
        "active_sha256": receipt.active_sha256,
        "checks": list(receipt.checks),
    }


def parse_deployment_self_check_receipt_bytes(raw: bytes) -> DeploymentSelfCheckReceipt:
    """解析一次无重复键、无扩展字段且仅接受成功状态的自检输出。

    参数:
        raw（bytes）表示自检进程 stdout 返回的受限 UTF-8 JSON 字节。

    返回:
        DeploymentSelfCheckReceipt: 已验证 Schema、状态、摘要和检查闭集的不可变收据。
    """

    if not isinstance(raw, bytes) or not raw or len(raw) > 4096:
        raise DeploymentSelfCheckContractError("部署自检收据字节边界非法")

    try:
        document = loads_strict_json(raw.decode("utf-8"))
    except (UnicodeError, StrictJsonError) as exc:
        raise DeploymentSelfCheckContractError("部署自检收据不是严格 JSON") from exc
    expected_fields = {
        "schema",
        "status",
        "plugin_api_version",
        "tool_catalog_version",
        "tool_catalog_hash",
        "supported_tool_count",
        "supported_sha256",
        "active_tool_count",
        "active_sha256",
        "checks",
    }
    if not isinstance(document, Mapping) or set(document) != expected_fields:
        raise DeploymentSelfCheckContractError("部署自检收据字段闭集不一致")
    checks = document.get("checks")
    if (
        document.get("schema") != DEPLOYMENT_SELF_CHECK_SCHEMA
        or document.get("status") != "passed"
        or type(document.get("plugin_api_version")) is not int
        or not isinstance(document.get("tool_catalog_version"), str)
        or not isinstance(document.get("tool_catalog_hash"), str)
        or type(document.get("supported_tool_count")) is not int
        or not isinstance(document.get("supported_sha256"), str)
        or type(document.get("active_tool_count")) is not int
        or not isinstance(document.get("active_sha256"), str)
        or not isinstance(checks, list)
        or any(not isinstance(item, str) for item in checks)
    ):
        raise DeploymentSelfCheckContractError("部署自检收据字段值非法")
    return DeploymentSelfCheckReceipt(
        plugin_api_version=int(document["plugin_api_version"]),
        tool_catalog_version=str(document["tool_catalog_version"]),
        tool_catalog_hash=str(document["tool_catalog_hash"]),
        supported_tool_count=int(document["supported_tool_count"]),
        supported_sha256=str(document["supported_sha256"]),
        active_tool_count=int(document["active_tool_count"]),
        active_sha256=str(document["active_sha256"]),
        checks=tuple(checks),
    )


def render_deployment_self_check_receipt(receipt: DeploymentSelfCheckReceipt) -> bytes:
    """以稳定 UTF-8 JSON 编码输出部署自检收据。

    参数:
        receipt（DeploymentSelfCheckReceipt）表示待输出的已验证自检收据。

    返回:
        bytes: 按键排序、紧凑编码并以换行结尾的 UTF-8 JSON。
    """

    return (
        json.dumps(
            deployment_self_check_receipt_document(receipt),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        + b"\n"
    )


__all__ = [
    "DEPLOYMENT_SELF_CHECK_SCHEMA",
    "DEPLOYMENT_SELF_CHECK_TMPFS_BYTES",
    "DeploymentSelfCheckContractError",
    "DeploymentSelfCheckReceipt",
    "deployment_tool_refs_sha256",
    "deployment_self_check_receipt_document",
    "parse_deployment_self_check_receipt_bytes",
    "render_deployment_self_check_receipt",
]
