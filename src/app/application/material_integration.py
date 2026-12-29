"""按冻结材料登记判定所需集成域是否全部准入，供资源打开及调用边界使用。

本模块把材料登记快照转换为无框架、无环境读取的不可变门禁。稳定 DTO、枚举与异常
来自 ``agent_contracts.runtime.materials``；本模块只实现基于当前材料登记的纯 all-of 判定，不读取文件、环境、
网络或具体 adapter 配置。
"""

from __future__ import annotations

from agent_contracts.runtime.materials import (
    MaterialDomain as MaterialDomain,
)
from agent_contracts.runtime.materials import (
    MaterialIntegrationBlockedError as MaterialIntegrationBlockedError,
)
from agent_contracts.runtime.materials import (
    MaterialIntegrationCheck as MaterialIntegrationCheck,
)
from agent_contracts.runtime.materials import (
    MaterialIntegrationReason as MaterialIntegrationReason,
)
from agent_contracts.runtime.materials import (
    MaterialIntegrationStatus as MaterialIntegrationStatus,
)
from app.schemas.material_readiness import MaterialReadinessRegistry

__all__ = (
    "MaterialDomain",
    "MaterialIntegrationBlockedError",
    "MaterialIntegrationCheck",
    "MaterialIntegrationGate",
    "MaterialIntegrationReason",
    "MaterialIntegrationStatus",
)


class MaterialIntegrationGate:
    """基于启动期材料登记快照的不可变真实集成门禁。

    ``MaterialReadinessRegistry`` 保证已登记材料域唯一。门禁只复制域和准入布尔值，避免调用方持有
    阻断原因或策略文件来源；所需域未登记、重复或未准入时一律阻断，无关域不参与本次判定。
    """

    def __init__(self, registry: MaterialReadinessRegistry) -> None:
        """从已校验材料登记构造不可变快照。

        参数:
            registry（MaterialReadinessRegistry）表示组合根读取并通过 Schema 校验的材料准入登记。
        """

        entries: dict[MaterialDomain, list[bool]] = {}
        for item in registry.items:
            entries.setdefault(item.domain, []).append(item.real_integration_allowed)
        self._entries = tuple(
            (domain, tuple(values))
            for domain, values in sorted(entries.items(), key=lambda entry: entry[0].value)
        )

    def check(self, *required_domains: object) -> MaterialIntegrationCheck:
        """按 all-of 语义检查真实集成所需材料域。

        参数:
            required_domains（object）表示当前真实调用提交的未信任材料域；校验后必须全部为 MaterialDomain。

        返回:
            MaterialIntegrationCheck: 允许状态或不泄露证据细节的失败关闭结果。

        异常:
            ValueError: 未声明材料域或同一材料域重复传入时抛出。
        """

        if not required_domains:
            raise ValueError("材料门禁至少需要一个材料域")
        if any(not isinstance(domain, MaterialDomain) for domain in required_domains):
            raise ValueError("材料门禁只接受 MaterialDomain")
        domains = tuple(domain for domain in required_domains if isinstance(domain, MaterialDomain))
        if len(domains) != len(set(domains)):
            raise ValueError("材料门禁的必需材料域不得重复")
        entries = dict(self._entries)
        not_ready = tuple(
            domain
            for domain in domains
            if domain not in entries or len(entries[domain]) != 1 or not entries[domain][0]
        )
        if not_ready:
            return self._blocked_check(
                domains,
                not_ready,
                MaterialIntegrationReason.DOMAIN_NOT_READY,
            )
        return MaterialIntegrationCheck(
            status=MaterialIntegrationStatus.ALLOWED,
            reason_code=MaterialIntegrationReason.ALLOWED,
            required_domains=domains,
            blocked_domains=(),
        )

    def require(self, *required_domains: MaterialDomain) -> None:
        """要求所有指定材料域允许真实集成。

        参数:
            required_domains（MaterialDomain）表示当前实际调用依赖的全部材料域。

        返回:
            None: 所有材料域通过准入时不产出额外数据。

        异常:
            MaterialIntegrationBlockedError: 任一材料域缺失、重复登记或未准入时抛出脱敏异常。
            ValueError: 调用方未声明材料域、传入错误类型或重复声明时抛出。
        """

        check = self.check(*required_domains)
        if not check.allowed:
            raise MaterialIntegrationBlockedError(check)

    @staticmethod
    def _blocked_check(
        required_domains: tuple[MaterialDomain, ...],
        blocked_domains: tuple[MaterialDomain, ...],
        reason_code: MaterialIntegrationReason,
    ) -> MaterialIntegrationCheck:
        """构造失败关闭检查结果。

        参数:
            required_domains（tuple[MaterialDomain, ...]）表示本次检查的完整 all-of 材料域。
            blocked_domains（tuple[MaterialDomain, ...]）表示当前未通过的材料域。
            reason_code（MaterialIntegrationReason）表示不包含证据细节的稳定失败原因。

        返回:
            MaterialIntegrationCheck: 可供装配、调用时门禁和 readiness 复用的阻断结果。
        """

        return MaterialIntegrationCheck(
            status=MaterialIntegrationStatus.BLOCKED,
            reason_code=reason_code,
            required_domains=required_domains,
            blocked_domains=blocked_domains,
        )
