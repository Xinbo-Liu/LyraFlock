"""定义 readiness 运维安全投影及可选外部目标的 provider/adapter 中立网络契约。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from ipaddress import IPv4Network, IPv6Network
from typing import Final

from agent_contracts.foundation.safety import validate_safe_reference_text

PROCESS_HEALTH_PATH: Final[str] = "/healthz"
STORAGE_READINESS_PATH: Final[str] = "/readyz"

READINESS_CHECK_REF_MAX_LENGTH: Final[int] = 64
READINESS_LOCAL_CHECK_REF_MAX_LENGTH: Final[int] = 32
READINESS_CHECKS_MAX_COUNT: Final[int] = 32
_READINESS_STATUS_VALUES: Final[frozenset[str]] = frozenset(
    {"ready", "degraded", "not_ready"}
)
_READINESS_REASON_CODE_MAX_LENGTH: Final[int] = 64


def validate_readiness_check_ref(
    value: object,
    field_name: object = "check_ref",
    *,
    max_length: object = READINESS_CHECK_REF_MAX_LENGTH,
) -> str:
    """校验 readiness 检查身份的安全文本与统一长度上限。

    参数:
        value（object）表示待校验的检查引用。
        field_name（object）表示错误消息使用的字段定位。
        max_length（object）表示调用场景允许的最大字符数。

    返回:
        str: 已通过安全文本和长度边界校验的检查引用。
    """

    if not isinstance(field_name, str):
        raise ValueError("readiness check_ref 字段定位必须是字符串")
    if isinstance(max_length, bool) or not isinstance(max_length, int) or max_length <= 0:
        raise ValueError("readiness check_ref 最大长度必须是正整数")
    checked = validate_safe_reference_text(value, field_name)
    if len(checked) > max_length:
        raise ValueError(f"{field_name} 不得超过 {max_length} 字符")
    return checked


def validate_readiness_projection(value: object) -> dict[str, object]:
    """闭合验证维护探针可持久化的 readiness 安全投影。

    参数:
        value（object）表示待验证的 readiness 聚合对象。

    返回:
        dict[str, object]: 字段闭合、引用唯一且聚合状态一致的安全副本。
    """

    if not isinstance(value, Mapping) or set(value) != {"status", "checks"}:
        raise ValueError("readiness 投影字段不符合合同")
    aggregate_status = value.get("status")
    raw_checks = value.get("checks")
    if (
        not isinstance(aggregate_status, str)
        or aggregate_status not in _READINESS_STATUS_VALUES
        or not isinstance(raw_checks, list)
        or not 1 <= len(raw_checks) <= READINESS_CHECKS_MAX_COUNT
    ):
        raise ValueError("readiness 聚合状态或检查数量不符合合同")

    checks: list[dict[str, object]] = []
    seen_refs: set[str] = set()
    for raw_check in raw_checks:
        if not isinstance(raw_check, Mapping) or set(raw_check) != {
            "check_ref",
            "status",
            "required",
            "reason_code",
        }:
            raise ValueError("readiness 检查字段不符合合同")
        check_ref = validate_readiness_check_ref(raw_check.get("check_ref"))
        check_status = raw_check.get("status")
        required = raw_check.get("required")
        reason_code = validate_safe_reference_text(
            raw_check.get("reason_code"),
            "reason_code",
        )
        if (
            check_ref in seen_refs
            or not isinstance(check_status, str)
            or check_status not in _READINESS_STATUS_VALUES
            or type(required) is not bool
            or len(reason_code) > _READINESS_REASON_CODE_MAX_LENGTH
        ):
            raise ValueError("readiness 检查身份、状态或原因码不符合合同")
        seen_refs.add(check_ref)
        checks.append(
            {
                "check_ref": check_ref,
                "status": check_status,
                "required": required,
                "reason_code": reason_code,
            }
        )

    expected_status = _aggregate_readiness_projection(checks)
    if aggregate_status != expected_status:
        raise ValueError("readiness 聚合状态与检查项不一致")
    return {"status": aggregate_status, "checks": checks}


def _aggregate_readiness_projection(checks: list[dict[str, object]]) -> str:
    """按公开 readiness 规则计算维护投影的聚合状态。"""

    if any(
        check["required"] is True and check["status"] == "not_ready"
        for check in checks
    ):
        return "not_ready"
    if any(check["status"] != "ready" for check in checks):
        return "degraded"
    return "ready"


class ExternalDependencyReadinessObligation(StrEnum):
    """注册实现对外部依赖 readiness 的中立声明。

    枚举值:
        NONE 表示实现没有需要由当前运行时探测的外部网络依赖，readiness 贡献必须为空。
        NETWORK 表示实现依赖外部网络目标，必须贡献至少一个具名 TCP/TLS 可达性规格。

    边界:
        本枚举不描述具体传输、provider、adapter 或业务协议，只约束注册实现是否必须向统一 readiness
        聚合器声明网络依赖。无法表达为当前稳定契约的外部资源不属于注册边界，不能借 ``NONE`` 静默
        跳过探测。
    """

    NONE = "none"
    NETWORK = "network"


@dataclass(frozen=True, slots=True)
class NetworkReachabilitySpec:
    """具体实现向组合根贡献的已解析 TCP/TLS 可达性规格。

    字段:
        host（str）表示具体实现已经规范化的 DNS 名称或标准 IP 字面量，不含 scheme、path 或凭证。
        port（int）表示具体实现已经解析出的明确 TCP 端口，不使用协议默认值占位。
        allowed_ip_networks（tuple[IPv4Network | IPv6Network, ...]）表示 DNS 全部候选必须命中的已解析
            IP 网段；IP 字面量目标可使用空元组。
        use_tls（bool）表示连接成功前是否必须完成 TLS 握手与目标主机校验。

    边界:
        本 DTO 只表达 TCP/TLS 可达性，不携带 HTTP URL、路径或字符串 CIDR，不创建客户端、不解析
        DNS，也不要求每个 provider/adapter 都贡献网络探测目标。注册实现必须通过
        :class:`ExternalDependencyReadinessObligation` 明确声明是否承担网络探测义务，不能用空集合同时表达
        “没有外部依赖”和“遗漏探测目标”两种含义。
    """

    host: str
    port: int
    allowed_ip_networks: tuple[IPv4Network | IPv6Network, ...]
    use_tls: bool

    def __post_init__(self) -> None:
        """拒绝含糊端口、未解析网段、可变集合和传输类型漂移。"""

        if (
            not isinstance(self.host, str)
            or not self.host
            or self.host != self.host.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in self.host)
        ):
            raise ValueError("readiness endpoint host 非法")
        if not isinstance(self.port, int) or isinstance(self.port, bool) or not 1 <= self.port <= 65535:
            raise ValueError("readiness endpoint port 必须明确且位于 1..65535")
        if (
            not isinstance(self.allowed_ip_networks, tuple)
            or any(not isinstance(item, IPv4Network | IPv6Network) for item in self.allowed_ip_networks)
            or len(set(self.allowed_ip_networks)) != len(self.allowed_ip_networks)
        ):
            raise ValueError("readiness IP 网段必须是不可变的已解析去重集合")
        if any(item.prefixlen == 0 for item in self.allowed_ip_networks):
            raise ValueError("readiness IP 网段不得包含 /0")
        if not isinstance(self.use_tls, bool):
            raise ValueError("readiness use_tls 必须是布尔值")


__all__ = [
    "PROCESS_HEALTH_PATH",
    "STORAGE_READINESS_PATH",
    "READINESS_CHECK_REF_MAX_LENGTH",
    "READINESS_CHECKS_MAX_COUNT",
    "READINESS_LOCAL_CHECK_REF_MAX_LENGTH",
    "ExternalDependencyReadinessObligation",
    "NetworkReachabilitySpec",
    "validate_readiness_check_ref",
    "validate_readiness_projection",
]
