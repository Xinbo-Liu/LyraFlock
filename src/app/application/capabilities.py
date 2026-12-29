"""合并基座能力、工具贡献和资料查询装配状态，生成公开查询与前端展示共用的能力目录。

本模块从基座能力、已注入的工具能力贡献、当前静态运行边界和现有前端展示 Schema 生成能力目录。
能力目录向公开查询入口提供当前能力与限制事实，不负责分类用户消息或选择任务执行路径。
工具侧通过 `CapabilityContributionProvider` 按当前可信身份提供公开能力项、受限边界和展示卡片。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from app.schemas.capabilities import (
    CapabilityCatalogData,
    CapabilityCategory,
    CapabilityItem,
    CapabilityLimitation,
    CapabilityStatus,
)
from app.schemas.context import TrustedContext
from app.schemas.conversation import ConversationMessageDisplay, DisplayCard

_CATALOG_REF: Final[str] = "capability_catalog_current"
_ENTRYPOINT_MESSAGE: Final[str] = "conversation_message"
_ENTRYPOINT_CAPABILITIES: Final[str] = "capabilities_api"
_BASE_TOP_LEVEL_CAPABILITY_IDS: Final[frozenset[str]] = frozenset(
    {
        "cap_chat_daily",
        "cap_material_body_analysis",
        "cap_system_usage",
    }
)


class CapabilityCatalogPort(Protocol):
    """公开能力查询使用的只读目录端口。

    职责:
        提供按可信权限裁剪的能力、限制与展示数据，不分类消息或执行任务。

    边界:
        不调用模型、工具 adapter 或外部系统；不返回模型配置、prompt、真实地址或内部策略引用。
        返回对象遵守公开能力目录 Schema。
    """

    def get_catalog(self, trusted_context: TrustedContext) -> CapabilityCatalogData:
        """按请求已验证的有效 Scope、可见工具与 token 目录绑定读取公开目录。"""


@dataclass(frozen=True)
class CapabilityContribution:
    """工具侧能力目录贡献。

    字段:
        items（tuple[CapabilityItem, ...]）表示工具对外声明的能力项。
        limitations（tuple[CapabilityLimitation, ...]）表示工具自身带来的公开受限边界。
        display_cards（tuple[DisplayCard, ...]）表示工具希望插入能力目录展示区的卡片。
        summary_parts（tuple[str, ...]）表示工具能力摘要句，调用方需确保每段是可公开文本。
        top_level_capability_ids（tuple[str, ...]）表示应进入“当前可用”聚合卡片的工具能力引用。
    """

    items: tuple[CapabilityItem, ...] = ()
    limitations: tuple[CapabilityLimitation, ...] = ()
    display_cards: tuple[DisplayCard, ...] = ()
    summary_parts: tuple[str, ...] = ()
    top_level_capability_ids: tuple[str, ...] = ()


type CapabilityContributionProvider = Callable[[TrustedContext], CapabilityContribution]


@dataclass(frozen=True)
class _LimitationSpec:
    """当前静态运行边界的公开限制规格。

    字段:
        limitation_id（str）表示公开限制引用。
        title（str）表示用户可见限制名称。
        blocked_by_ref（str）表示阻断该能力的稳定运行边界引用。
        reason（str）表示当前受限原因。
        user_guidance（str）表示用户下一步可补充的信息。
    """

    limitation_id: str
    title: str
    blocked_by_ref: str
    reason: str
    user_guidance: str


_STATIC_LIMITATION_SPECS: Final[tuple[_LimitationSpec, ...]] = (
    _LimitationSpec(
        limitation_id="cap_limit_approval_submit",
        title="审批和提交动作",
        blocked_by_ref="runtime_boundary_approval",
        reason="审批和提交动作未纳入当前开放能力。",
        user_guidance="当前只提供问答、能力说明和已注入的只读工具能力。",
    ),
)


class CapabilityCatalogService:
    """能力目录应用服务。

    职责:
        从基座能力、查询运行状态、工具侧能力贡献和展示 Schema 生成确定性能力目录。

    边界:
        不调用模型、工具 adapter 或外部系统；工具贡献按请求可信身份裁剪，资料查询是否可用由
        组合根注入其运行时装配状态。
    """

    def __init__(
        self,
        capability_contribution_providers: Sequence[CapabilityContributionProvider] | None = None,
        *,
        knowledge_available: bool = False,
    ) -> None:
        """初始化能力目录服务。

        参数:
            capability_contribution_providers（Sequence[CapabilityContributionProvider] | None）表示工具侧能力
                贡献 provider；为空时只生成项目基座能力目录。
            knowledge_available（bool）表示组合根已完成资料查询运行时装配，不表示任一空间已启用版本。
        """

        self._contribution_providers = tuple(capability_contribution_providers or ())
        self._knowledge_available = knowledge_available

    def get_catalog(self, trusted_context: TrustedContext) -> CapabilityCatalogData:
        """按当前可信权限读取确定性能力目录。

        参数:
            trusted_context（TrustedContext）表示 token 可见工具与当前请求有效 Scope 的唯一可信投影。

        返回:
            CapabilityCatalogData: 基础能力与请求级工具可见性交集生成的全新公开目录。

        异常:
            TypeError: 调用方未提供严格可信上下文时抛出；能力入口不得退回全量目录。
        """

        if not isinstance(trusted_context, TrustedContext):
            raise TypeError("能力目录必须接收 TrustedContext")
        contributions = tuple(provider(trusted_context) for provider in self._contribution_providers)
        return self._build_catalog(contributions)

    def _build_catalog(
        self,
        contributions: tuple[CapabilityContribution, ...],
    ) -> CapabilityCatalogData:
        """从本次请求已经裁剪的工具贡献构造能力目录数据。

        参数:
            contributions（tuple[CapabilityContribution, ...]）表示 provider 按当前 active tools、
                visible tools 与有效 Scope 生成的请求级工具贡献。

        返回:
            CapabilityCatalogData: 由基座能力、静态运行边界和工具能力贡献生成的公开目录。
        """

        limitations = [
            *_build_static_limitations(),
            *(
                []
                if self._knowledge_available
                else [
                    CapabilityLimitation(
                        limitation_id="cap_limit_real_rag",
                        title="资料查询服务未就绪",
                        reason="资料查询运行时尚未就绪，暂时无法按文件证据回答问题。",
                        user_guidance="可继续管理资料；管理员需检查查询服务的启动诊断并恢复服务。",
                        blocked_by=["runtime_boundary_rag"],
                    )
                ]
            ),
            *(limitation for contribution in contributions for limitation in contribution.limitations),
        ]
        top_level_capability_ids = {
            *_BASE_TOP_LEVEL_CAPABILITY_IDS,
            *(
                capability_id
                for contribution in contributions
                for capability_id in contribution.top_level_capability_ids
            ),
        }
        items = [
            _chat_capability_item(),
            *(item for contribution in contributions for item in contribution.items),
            _material_body_item(knowledge_available=self._knowledge_available),
            _system_usage_item(),
        ]
        return CapabilityCatalogData(
            catalog_ref=_CATALOG_REF,
            summary=_catalog_summary(
                items,
                limitations,
                top_level_capability_ids=top_level_capability_ids,
                contribution_summary_parts=[
                    part for contribution in contributions for part in contribution.summary_parts
                ],
                has_tool_contributions=any(contribution.items for contribution in contributions),
            ),
            items=items,
            limitations=limitations,
            display=_catalog_display(
                items,
                limitations,
                top_level_capability_ids=top_level_capability_ids,
                contribution_cards=[card for contribution in contributions for card in contribution.display_cards],
            ),
        )


def _chat_capability_item() -> CapabilityItem:
    """生成日常问答能力项。

    返回:
        CapabilityItem: 当前可用的普通会话问答能力目录项。
    """

    return CapabilityItem(
        capability_id="cap_chat_daily",
        category=CapabilityCategory.CHAT,
        kind="conversation",
        title="日常问答",
        summary="回答一般问题，结合可访问的资料和会话上下文完成任务。",
        status=CapabilityStatus.AVAILABLE,
        entrypoint=_ENTRYPOINT_MESSAGE,
    )


def _material_body_item(*, knowledge_available: bool) -> CapabilityItem:
    """按已装配查询能力说明资料问答；空间版本和当前访问权限在实际查询时核对。

    参数:
        knowledge_available（bool）表示查询运行时已由组合根装配。

    返回:
        CapabilityItem: 资料问答能力及其当前运行限制。
    """

    return CapabilityItem(
        capability_id="cap_material_body_analysis",
        category=CapabilityCategory.MATERIAL,
        kind="material",
        title="资料检索与问答",
        summary=(
            "根据所选空间已启用版本中的授权资料回答问题，并提供原文引用；尚未启用的版本不能用于问答。"
            if knowledge_available
            else "资料查询服务尚未就绪，暂时无法按文件证据回答问题。"
        ),
        status=CapabilityStatus.AVAILABLE if knowledge_available else CapabilityStatus.LIMITED,
        entrypoint=_ENTRYPOINT_MESSAGE,
        limitations=[] if knowledge_available else ["cap_limit_real_rag"],
        example_messages=["概括当前选中文件的要点，并标注每项结论的原文出处"] if knowledge_available else [],
    )


def _system_usage_item() -> CapabilityItem:
    """生成系统使用说明能力项。

    返回:
        CapabilityItem: 当前可用的系统使用说明能力目录项。
    """

    return CapabilityItem(
        capability_id="cap_system_usage",
        category=CapabilityCategory.SYSTEM,
        title="系统使用说明",
        summary="说明会话入口、能力清单、材料边界和已启用工具的展示卡片含义。",
        status=CapabilityStatus.AVAILABLE,
        entrypoint=_ENTRYPOINT_CAPABILITIES,
    )


def _build_static_limitations() -> list[CapabilityLimitation]:
    """生成不由真实集成材料策略控制的静态运行边界。

    返回:
        list[CapabilityLimitation]: 未开放的审批等动作限制。

    边界:
        这些动作不能通过模型或资料查询可用状态放行；``blocked_by`` 只暴露稳定运行边界引用。
    """

    return [
        CapabilityLimitation(
            limitation_id=spec.limitation_id,
            title=spec.title,
            reason=spec.reason,
            user_guidance=spec.user_guidance,
            blocked_by=[spec.blocked_by_ref],
        )
        for spec in _STATIC_LIMITATION_SPECS
    ]


def _catalog_summary(
    items: Sequence[CapabilityItem],
    limitations: Sequence[CapabilityLimitation],
    *,
    top_level_capability_ids: set[str],
    contribution_summary_parts: Sequence[str],
    has_tool_contributions: bool,
) -> str:
    """生成用户可见能力摘要。

    参数:
        items（Sequence[CapabilityItem]）表示当前能力目录项集合。
        limitations（Sequence[CapabilityLimitation]）表示当前受限边界集合。
        top_level_capability_ids（set[str]）表示需要纳入顶层可用能力摘要的能力引用。
        contribution_summary_parts（Sequence[str]）表示工具侧贡献的能力摘要句。
        has_tool_contributions（bool）表示本次目录是否注入了工具能力贡献。

    返回:
        str: 公开能力目录的展示摘要。
    """

    top_level_available_titles = [
        item.title
        for item in items
        if item.capability_id in top_level_capability_ids and item.status is CapabilityStatus.AVAILABLE
    ]
    available_sentence = (
        "当前可用能力包括" + "、".join(top_level_available_titles) + "。"
        if top_level_available_titles
        else "当前没有登记可用的基础能力。"
    )
    limited_titles = "、".join(item.title for item in limitations)
    limitation_sentence = f"当前受限边界包括{limited_titles}。" if limited_titles else "当前没有登记为受限的能力边界。"
    source_sentence = (
        "能力事实来自基座静态运行边界和已注入工具能力贡献。"
        if has_tool_contributions
        else "能力事实来自基座静态运行边界。"
    )
    return f"{available_sentence}{''.join(contribution_summary_parts)}{limitation_sentence}" f"{source_sentence}"


def _catalog_display(
    items: Sequence[CapabilityItem],
    limitations: Sequence[CapabilityLimitation],
    *,
    top_level_capability_ids: set[str],
    contribution_cards: Sequence[DisplayCard],
) -> ConversationMessageDisplay:
    """生成能力目录展示卡片。

    参数:
        items（Sequence[CapabilityItem]）表示当前能力目录项集合。
        limitations（Sequence[CapabilityLimitation]）表示当前受限边界集合。
        top_level_capability_ids（set[str]）表示需要纳入顶层可用能力卡片的能力引用。
        contribution_cards（Sequence[DisplayCard]）表示工具侧贡献的展示卡片。

    返回:
        ConversationMessageDisplay: 包含“当前可用”、工具贡献卡片和“受限边界”的展示模型。
    """

    available_items = [
        item
        for item in items
        if item.capability_id in top_level_capability_ids and item.status is CapabilityStatus.AVAILABLE
    ]
    return ConversationMessageDisplay(
        cards=[
            _available_card(available_items),
            *contribution_cards,
            _limitation_card(limitations),
        ]
    )


def _available_card(items: Sequence[CapabilityItem]) -> DisplayCard:
    """生成当前可用能力展示卡片。

    参数:
        items（Sequence[CapabilityItem]）表示当前可用能力项集合。

    返回:
        DisplayCard: 面向前端展示的当前可用能力卡片。
    """

    text = (
        "当前入口可处理" + "、".join(item.title for item in items) + "。" if items else "当前没有登记可用的基础能力。"
    )
    return DisplayCard(
        card_ref="cap_card_available",
        title="当前可用",
        text=text,
        rows=[
            {
                "能力": item.title,
                "类别": _category_label(item.category),
                "状态": capability_status_label(item.status),
            }
            for item in items
        ],
    )


def _limitation_card(limitations: Sequence[CapabilityLimitation]) -> DisplayCard:
    """生成受限边界展示卡片。

    参数:
        limitations（Sequence[CapabilityLimitation]）表示当前公开受限边界集合。

    返回:
        DisplayCard: 面向前端展示的受限边界卡片。
    """

    return DisplayCard(
        card_ref="cap_card_limitations",
        title="受限边界",
        text=_limitation_card_text(limitations),
        rows=[{"边界": item.title, "阻断来源": "、".join(item.blocked_by), "状态": "受限"} for item in limitations],
    )


def _limitation_card_text(limitations: Sequence[CapabilityLimitation]) -> str:
    """生成受限边界卡片正文。

    参数:
        limitations（Sequence[CapabilityLimitation]）表示当前公开受限边界集合。

    返回:
        str: 根据实际阻断来源生成的用户可见卡片正文。
    """

    if not limitations:
        return "当前没有登记受限边界。"
    blocked_sources = {source for limitation in limitations for source in limitation.blocked_by}
    has_tool_limit = "tool_catalog" in blocked_sources
    has_runtime_or_integration_limit = any(source != "tool_catalog" for source in blocked_sources)
    if has_tool_limit and has_runtime_or_integration_limit:
        return "以下能力受当前运行边界、真实集成准入或工具目录状态限制，回答会说明边界或引导补充材料。"
    if has_tool_limit:
        return "以下能力仍受工具目录状态限制，当前回答会说明边界或引导补充材料。"
    return "以下能力受当前运行边界或真实集成准入限制，回答会说明边界或引导补充材料。"


def _category_label(category: CapabilityCategory) -> str:
    """生成能力类别中文标签。

    参数:
        category（CapabilityCategory）表示能力类别枚举值。

    返回:
        str: 可直接展示的能力类别中文文本。
    """

    labels = {
        CapabilityCategory.CHAT: "问答",
        CapabilityCategory.BUSINESS: "业务",
        CapabilityCategory.MATERIAL: "材料",
        CapabilityCategory.SYSTEM: "系统",
    }
    return labels[category]


def capability_status_label(status: CapabilityStatus) -> str:
    """生成能力状态中文标签。

    参数:
        status（CapabilityStatus）表示能力状态枚举值。

    返回:
        str: 可直接展示的能力状态中文文本。
    """

    labels = {
        CapabilityStatus.AVAILABLE: "可用",
        CapabilityStatus.LIMITED: "受限",
    }
    return labels[status]
