"""从当前插件目录投影成员可见能力与可选就绪状态，不暴露连接目标、配置或秘密。"""

from datetime import UTC, datetime

from app.application.capabilities import CapabilityContribution
from app.application.plugins.manager import PluginManager
from app.application.plugins.presentation import plugin_capability_items, visible_operations
from app.schemas.capabilities import CapabilityItem
from app.schemas.context import TrustedContext
from app.schemas.conversation import DisplayCard
from app.schemas.health import ReadinessCheck, ReadinessCheckStatus, ReadinessData, ReadinessStatus


class PluginCapabilityProvider:
    """能力查询时读取活动快照，停用与刷新无需重建整个能力服务。"""

    def __init__(self, manager: PluginManager) -> None:
        """只持有非秘密管理视图，不接触插件运行资源。"""
        self.manager = manager

    def __call__(self, trusted: TrustedContext) -> CapabilityContribution:
        """仅展示当前身份可调用的操作；领域说明仍由工具合同提供给模型。"""
        items: list[CapabilityItem] = []
        for contribution in self.manager.snapshot():
            if not contribution.model_callable:
                continue
            visible = visible_operations(contribution.spec, trusted,
                                         required_authorization_refs=contribution.required_authorization_refs)
            items.extend(plugin_capability_items(contribution, operations=visible))
        cards = () if not items else (DisplayCard(card_ref="cap_card_business_tools", title="业务工具",
            text=f"当前有 {len(items)} 项已授权业务工具，具体说明与示例见能力目录。"),)
        return CapabilityContribution(items=tuple(items), display_cards=cards,
            summary_parts=() if not items else ("已授权业务工具的具体说明与示例见能力目录。",))


class PluginReadiness:
    """插件不可用属于可选依赖降级，核心对话仍保持独立就绪判断。"""

    check_refs = ("plugins",)

    def __init__(self, manager: PluginManager) -> None:
        """注入只读状态查询端口，不触发上游业务请求。"""
        self.manager = manager

    async def check_readiness(self) -> ReadinessData:
        """返回聚合状态，不公开插件配置、连接目标或错误正文。"""
        degraded = any(item["state"] not in {"ready", "disabled"} or item["health_code"] is not None
                       for item in self.manager.status())
        return ReadinessData(status=ReadinessStatus.DEGRADED if degraded else ReadinessStatus.READY,
            checked_at=datetime.now(UTC), checks=(ReadinessCheck(check_ref="plugins", required=False,
                status=ReadinessCheckStatus.DEGRADED if degraded else ReadinessCheckStatus.READY,
                reason_code="PLUGIN_UNAVAILABLE" if degraded else "PLUGIN_READY"),))
