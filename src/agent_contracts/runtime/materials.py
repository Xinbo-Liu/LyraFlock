"""定义真实集成材料域、all-of 需求合并、准入状态与阻断错误，使应用和基础设施共享无 I/O 判定。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TypeGuard


class MaterialDomain(StrEnum):
    """当前运行时真实外部集成使用的材料域。

    枚举值:
        MODEL_SERVICE 表示日常问答模型 provider 的准入域。

    边界:
        该枚举不承载 RAG、审批、身份或工程规划状态；未装配的能力由其运行边界直接声明。
    """

    MODEL_SERVICE = "model_service"


def _is_material_domain_tuple(value: object) -> TypeGuard[tuple[MaterialDomain, ...]]:
    """验证未信任值是只含材料域枚举的 tuple，并允许调用方继续复用原对象。

    参数:
        value（object）表示材料依赖声明携带的未信任域集合。

    返回:
        TypeGuard[tuple[MaterialDomain, ...]]: 值为仅含 ``MaterialDomain`` 的元组时为真。
    """

    return isinstance(value, tuple) and all(isinstance(item, MaterialDomain) for item in value)


def validate_material_domain_tuple(
    value: object,
    field_name: str,
    *,
    allow_empty: bool,
) -> tuple[MaterialDomain, ...]:
    """校验并返回 canonical 的材料域 all-of 元组。

    参数:
        value（object）表示待校验的不可变材料域集合。
        field_name（str）表示错误消息使用的中立字段引用，不得包含运行值。
        allow_empty（bool）表示当前调用边界是否允许没有真实集成材料要求。

    返回:
        tuple[MaterialDomain, ...]: 类型正确、无重复并按枚举值稳定排序的原元组。

    异常:
        ValueError: 字段名非法，或值不是符合空值策略、类型、唯一性与稳定顺序要求的 tuple 时抛出。

    安全不变量:
        错误消息只包含调用方提供的字段引用，不回显材料内容、配置值或外部目标。
    """

    if not isinstance(field_name, str) or not field_name or field_name != field_name.strip():
        raise ValueError("材料域字段引用非法")
    if not _is_material_domain_tuple(value):
        raise ValueError(f"{field_name} 必须是 MaterialDomain tuple")
    domains = value
    if not allow_empty and not domains:
        raise ValueError(f"{field_name} 不得为空")
    if len(domains) != len(set(domains)):
        raise ValueError(f"{field_name} 不得包含重复材料域")
    if domains != tuple(sorted(domains, key=lambda domain: domain.value)):
        raise ValueError(f"{field_name} 必须按稳定枚举值排序")
    return domains


def merge_material_domain_requirements(
    *requirements: object,
) -> tuple[MaterialDomain, ...]:
    """合并多个真实集成路径的材料要求并生成 canonical 并集。

    参数:
        requirements（object）表示各 prepared plan 或注册契约声明的零个或多个未信任 all-of 集合；
            每项都必须通过 canonical 材料域元组校验。

    返回:
        tuple[MaterialDomain, ...]: 去重并按枚举值稳定排序的材料域并集；全部为空时返回空元组。

    异常:
        ValueError: 任一输入不是已排序、无重复的 MaterialDomain tuple 时抛出。
    """

    merged: set[MaterialDomain] = set()
    for index, requirement in enumerate(requirements):
        merged.update(
            validate_material_domain_tuple(
                requirement,
                f"material_requirements_{index}",
                allow_empty=True,
            )
        )
    return tuple(sorted(merged, key=lambda domain: domain.value))


class MaterialIntegrationStatus(StrEnum):
    """真实集成材料门禁状态。"""

    ALLOWED = "allowed"
    BLOCKED = "blocked"


class MaterialIntegrationReason(StrEnum):
    """真实集成门禁的稳定脱敏原因编码。"""

    ALLOWED = "MATERIAL_INTEGRATION_ALLOWED"
    DOMAIN_NOT_READY = "MATERIAL_DOMAIN_NOT_READY"


@dataclass(frozen=True, slots=True)
class MaterialIntegrationCheck:
    """一次 all-of 材料准入判定的不可变摘要。

    字段:
        status（MaterialIntegrationStatus）表示是否允许真实集成。
        reason_code（MaterialIntegrationReason）表示脱敏稳定原因。
        required_domains（tuple[MaterialDomain, ...]）表示完整必需材料域。
        blocked_domains（tuple[MaterialDomain, ...]）表示未通过的材料域，仅供内部组合与测试。
    """

    status: MaterialIntegrationStatus
    reason_code: MaterialIntegrationReason
    required_domains: tuple[MaterialDomain, ...]
    blocked_domains: tuple[MaterialDomain, ...]

    def __post_init__(self) -> None:
        """拒绝状态、原因和材料域集合彼此矛盾的判定摘要。

        异常:
            ValueError: 枚举类型错误、必需域为空或重复、阻断域越界，或者允许/阻断状态与原因不一致
                时抛出。
        """

        if not isinstance(self.status, MaterialIntegrationStatus):
            raise ValueError("材料判定状态必须是 MaterialIntegrationStatus")
        if not isinstance(self.reason_code, MaterialIntegrationReason):
            raise ValueError("材料判定原因必须是 MaterialIntegrationReason")
        if (
            not isinstance(self.required_domains, tuple)
            or not self.required_domains
            or any(not isinstance(domain, MaterialDomain) for domain in self.required_domains)
            or len(self.required_domains) != len(set(self.required_domains))
        ):
            raise ValueError("材料判定必需域必须是非空、无重复的 MaterialDomain tuple")
        if (
            not isinstance(self.blocked_domains, tuple)
            or any(not isinstance(domain, MaterialDomain) for domain in self.blocked_domains)
            or len(self.blocked_domains) != len(set(self.blocked_domains))
            or not set(self.blocked_domains).issubset(self.required_domains)
        ):
            raise ValueError("材料判定阻断域必须是必需域内无重复的 MaterialDomain tuple")
        if self.status is MaterialIntegrationStatus.ALLOWED:
            if self.reason_code is not MaterialIntegrationReason.ALLOWED or self.blocked_domains:
                raise ValueError("允许材料判定必须使用 ALLOWED 原因且没有阻断域")
        elif self.reason_code is MaterialIntegrationReason.ALLOWED or not self.blocked_domains:
            raise ValueError("阻断材料判定必须使用失败原因且至少包含一个阻断域")

    @property
    def allowed(self) -> bool:
        """判断 all-of 材料判定是否允许真实集成。

        返回:
            bool: ``status`` 为 ``ALLOWED`` 时返回 ``True``，其他状态返回 ``False``。
        """

        return self.status is MaterialIntegrationStatus.ALLOWED


class MaterialIntegrationBlockedError(RuntimeError):
    """真实集成被材料门禁阻断时使用的稳定脱敏契约异常。

    该异常只保存不可变判定摘要，文本只包含稳定原因编码。具体门禁实现、模型 provider 和
    Recognition adapter 因而无需互相依赖，也不得把材料正文、文件路径或外部端点写入异常。
    """

    def __init__(self, check: MaterialIntegrationCheck) -> None:
        """保存失败关闭判定并生成稳定异常文本。

        参数:
            check（MaterialIntegrationCheck）表示未通过的不可变材料检查摘要。

        异常:
            ValueError: 传入允许状态或没有阻断材料域的自相矛盾摘要时抛出。
        """

        if not isinstance(check, MaterialIntegrationCheck) or check.allowed:
            raise ValueError("材料阻断异常不得接收允许状态或空阻断域")
        self.check = check
        super().__init__(check.reason_code.value)
