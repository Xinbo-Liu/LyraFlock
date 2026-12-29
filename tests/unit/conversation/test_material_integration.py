"""真实集成材料门禁单元测试。"""

import pytest

from app.application.material_integration import (
    MaterialIntegrationBlockedError,
    MaterialIntegrationGate,
    MaterialIntegrationReason,
    MaterialIntegrationStatus,
)
from app.schemas.material_readiness import (
    MaterialDomain,
    MaterialReadinessItem,
    MaterialReadinessRegistry,
)


def _item(domain: MaterialDomain, *, allowed: bool) -> MaterialReadinessItem:
    """构造材料登记测试条目。

    参数:
        domain（MaterialDomain）表示条目所属材料域。
        allowed（bool）表示是否完成真实集成准入。

    返回:
        MaterialReadinessItem: 准入决策与阻断原因一致的登记条目。
    """

    if allowed:
        return MaterialReadinessItem(
            domain=domain,
            real_integration_allowed=True,
        )
    return MaterialReadinessItem(
        domain=domain,
        real_integration_allowed=False,
        block_reason_code=f"{domain.value.upper()}_UNIT_BLOCKED",
    )


def _registry(*items: MaterialReadinessItem) -> MaterialReadinessRegistry:
    """构造材料登记测试快照。

    参数:
        items（MaterialReadinessItem）表示要放入快照的材料条目。

    返回:
        MaterialReadinessRegistry: 已登记材料域唯一的冻结快照。
    """

    return MaterialReadinessRegistry(items=items)


def test_material_gate_requires_every_domain_and_exports_stable_status() -> None:
    """材料门禁必须按 all-of 语义检查，并输出稳定状态和原因编码。"""

    gate = MaterialIntegrationGate(_registry(_item(MaterialDomain.MODEL_SERVICE, allowed=False)))
    check = gate.check(MaterialDomain.MODEL_SERVICE)

    assert check.status is MaterialIntegrationStatus.BLOCKED
    assert check.reason_code is MaterialIntegrationReason.DOMAIN_NOT_READY
    assert check.blocked_domains == (MaterialDomain.MODEL_SERVICE,)
    assert check.allowed is False
    with pytest.raises(MaterialIntegrationBlockedError, match="MATERIAL_DOMAIN_NOT_READY"):
        gate.require(MaterialDomain.MODEL_SERVICE)


def test_material_gate_checks_only_required_domains_and_blocks_missing_domains() -> None:
    """未登记的无关域不阻断已准入能力，缺少必需域仍不能真实外呼。"""

    gate = MaterialIntegrationGate(_registry(_item(MaterialDomain.MODEL_SERVICE, allowed=True)))
    assert gate.check(MaterialDomain.MODEL_SERVICE).allowed
    missing = MaterialIntegrationGate(_registry())
    with pytest.raises(MaterialIntegrationBlockedError, match="MATERIAL_DOMAIN_NOT_READY"):
        missing.require(MaterialDomain.MODEL_SERVICE)
    empty_gate = MaterialIntegrationGate(_registry())
    assert not empty_gate.check(MaterialDomain.MODEL_SERVICE).allowed


def test_material_gate_allows_only_uniquely_registered_ready_domains() -> None:
    """每个必需材料域唯一登记并明确准入时才允许真实外呼。"""

    gate = MaterialIntegrationGate(
        _registry(
            _item(MaterialDomain.MODEL_SERVICE, allowed=True),
        )
    )

    check = gate.check(MaterialDomain.MODEL_SERVICE)

    assert check.allowed
    assert check.status is MaterialIntegrationStatus.ALLOWED
    assert check.reason_code is MaterialIntegrationReason.ALLOWED
    gate.require(MaterialDomain.MODEL_SERVICE)


def test_material_gate_rejects_empty_or_duplicate_policy_declaration() -> None:
    """调用方未声明或重复声明材料域时必须显式报错。"""

    gate = MaterialIntegrationGate(
        _registry(
            _item(MaterialDomain.MODEL_SERVICE, allowed=True),
        )
    )

    with pytest.raises(ValueError, match="至少需要"):
        gate.check()
    with pytest.raises(ValueError, match="不得重复"):
        gate.check(MaterialDomain.MODEL_SERVICE, MaterialDomain.MODEL_SERVICE)
