"""保存工具的用户说明，并将插件声明的公开操作投影为宿主能力项。"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from agent_contracts.plugins.models import PluginToolContribution, document_digest
from agent_contracts.runtime.tool_catalog import ToolOperation, ToolSpec

if TYPE_CHECKING:
    from app.schemas.capabilities import CapabilityItem
    from app.schemas.context import TrustedContext


@dataclass(frozen=True, slots=True)
class UserToolDefinition:
    """用户目录中的工具说明与入口，执行合同由 spec 提供。"""

    spec: ToolSpec
    title: str
    summary: str
    plugin_id: str | None = None
    entrypoint: Literal["chat", "ocr"] = "chat"
    model_callable: bool = True


def visible_operations(
    spec: ToolSpec, trusted: "TrustedContext", *, required_authorization_refs: tuple[str, ...] = (),
    administrator: bool = False,
) -> tuple[ToolOperation, ...]:
    """成员须同时具备工具依赖、操作授权与 Scope，管理员目录展示全部声明。"""
    if administrator:
        return spec.operations
    if any(ref not in trusted.visible_tool_refs for ref in required_authorization_refs):
        return ()
    return tuple(operation for operation in spec.operations
                 if all(scope in trusted.effective_scope.scope_refs for scope in operation.required_scopes)
                 and (operation.authorization_ref is None or operation.authorization_ref in trusted.visible_tool_refs))


def plugin_capability_items(
    contribution: PluginToolContribution, *, operations: tuple[ToolOperation, ...] | None = None,
) -> tuple["CapabilityItem", ...]:
    """为选定操作生成公开说明。插件发布时省略操作筛选，校验全部展示文本。"""
    from app.schemas.capabilities import CapabilityCategory, CapabilityItem, CapabilityStatus

    spec = contribution.spec
    if operations == ():
        return ()
    presentations = contribution.operation_presentations
    if not presentations:
        # 未声明展示元数据的受信插件仍可被调用，不能从不受信的远端说明推断公开内容。
        identity = document_digest({"plugin_id": contribution.plugin_id, "tool_ref": spec.tool_ref})[:32]
        return (CapabilityItem(capability_id="cap_" + identity, category=CapabilityCategory.BUSINESS,
            plugin_id=contribution.plugin_id, kind="tool", title="业务工具",
            summary="可在当前对话中调用的已授权业务工具，完整结果支持按需读取。",
            status=CapabilityStatus.AVAILABLE, entrypoint="message_api"),)
    items = []
    selected = None if operations is None else {op.operation_id for op in operations}
    for presentation in presentations:
        if selected is not None and presentation.operation_id not in selected:
            continue
        identity = document_digest({"plugin_id": contribution.plugin_id, "tool_ref": spec.tool_ref,
                                    "operation_id": presentation.operation_id})[:32]
        item = CapabilityItem(capability_id="cap_" + identity, category=CapabilityCategory.BUSINESS,
            plugin_id=contribution.plugin_id, kind="tool", title=presentation.title, summary=presentation.summary,
            example_messages=list(presentation.example_messages), status=CapabilityStatus.AVAILABLE,
            entrypoint="message_api")
        items.append(item)
    return tuple(items)
