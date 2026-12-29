"""将工具声明、当前绑定及授权投影为用户插件目录，不改变模型可调用集合。"""

from collections.abc import Mapping
from typing import Literal

from agent_contracts.plugins.models import PluginToolContribution
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationInvalid,
    PluginConfigurationUnavailable,
)
from app.application.plugins.manager import PluginManager
from app.application.plugins.presentation import UserToolDefinition, plugin_capability_items, visible_operations
from app.application.tasks.tools import TaskToolBindings
from app.schemas.capabilities import CapabilityItem
from app.schemas.context import TrustedContext
from app.schemas.mcp_configuration import McpPluginConfiguration
from app.schemas.plugin_directory import PluginDirectory, PluginDirectoryItem
from app.schemas.time_calibration import TIME_CALIBRATION_PLUGIN_ID
from internal_plugins.ocr.models import OcrRuntimeCatalog


class PluginDirectoryService:
    """同一注册表产生内部工具和业务工具视图；任务及 Agent 控制指令不对用户展示。"""

    def __init__(
        self,
        definitions: tuple[UserToolDefinition, ...],
        bindings: TaskToolBindings,
        manager: PluginManager | None,
        configuration: PluginConfigurationService,
        *,
        integration_kinds: Mapping[str, Literal["mcp"]] | None = None,
    ) -> None:
        """接收实际实例绑定，描述符不创建资源或读取部署秘密。"""
        self._definitions, self._bindings = definitions, bindings
        self._manager, self._configuration = manager, configuration
        self._integration_kinds = dict(integration_kinds or {})

    async def catalog(self, trusted: TrustedContext, *, administrator: bool) -> PluginDirectory:
        """读取当前策略及活动快照，普通用户仅取得授权后的非敏感说明。"""
        time = await self._configuration.resolve_time()
        items = [
            PluginDirectoryItem(
                plugin_id=TIME_CALIBRATION_PLUGIN_ID,
                title="时间校准器",
                category="internal",
                summary="每次模型请求前提供服务器当前时间、日期、时区和星期。",
                usage="context",
                state="ready" if time.configuration.enabled else "disabled",
                configured=True,
                enabled=time.configuration.enabled,
                configurable=administrator,
                configuration_revision=time.revision,
            )
        ]
        states = {} if self._manager is None else {str(item["plugin_id"]): item for item in self._manager.status()}
        policies = {identity: await self._configuration.current(identity) for identity in states}
        contributions = () if self._manager is None else self._manager.snapshot()
        active = {item.spec.tool_ref: item for item in contributions}
        visible_by_tool = {
            item.spec.tool_ref: visible_operations(item.spec, trusted, administrator=administrator,
                                                   required_authorization_refs=item.required_authorization_refs)
            for item in contributions
        }
        ocr = active.get("ocr.recognize")
        ocr_catalog = None if ocr is None else OcrRuntimeCatalog.model_validate_json(ocr.binding_identity)
        bound = {spec.tool_ref for spec in self._bindings.catalog.specs}
        described: set[str] = set()
        mcp_instances = {
            identity for identity, status in states.items()
            if self._integration_kinds.get(str(status["implementation_ref"])) == "mcp"
        }
        mcp_tools: dict[str, list[PluginToolContribution]] = {}

        def configuration_applied(plugin_id: str, state: str) -> bool:
            """实际资源身份必须对应当前策略，ready 本身不能证明最新修订已经应用。"""
            status, policy = states[plugin_id], policies[plugin_id]
            if status["management_pending"] or state != ("ready" if policy.configuration.enabled else "disabled"):
                return False
            try:
                revision = self._configuration.effective_revision(plugin_id, policy.configuration)
            except (PluginConfigurationInvalid, PluginConfigurationUnavailable):
                return False
            return revision is not None and revision == status[
                "active_revision" if policy.configuration.enabled else "desired_revision"
            ]

        def operations(tool_ref: str) -> tuple[CapabilityItem, ...]:
            """复用已校验的插件操作说明，并逐操作裁剪当前用户权限。"""
            contribution = active.get(tool_ref)
            if contribution is None or not contribution.model_callable:
                return ()
            return plugin_capability_items(contribution, operations=visible_by_tool[tool_ref])

        for definition in self._definitions:
            spec = definition.spec
            if not administrator:
                visible = visible_by_tool.get(spec.tool_ref)
                if visible is None:
                    visible = visible_operations(spec, trusted)
                if not visible:
                    continue
            status = states.get(definition.plugin_id or "")
            policy = policies.get(definition.plugin_id or "")
            configured = status is not None if definition.plugin_id else spec.tool_ref in bound
            state = (
                (str(status["state"]) if status is not None else "unconfigured")
                if definition.plugin_id
                else ("ready" if configured else "unconfigured")
            )
            display_state = state
            if definition.plugin_id == "ocr" and ocr_catalog is not None and state == "ready":
                availability = set(ocr_catalog.availability.values())
                if "ready" not in availability:
                    display_state = "failed" if len(availability) != 1 else next(iter(availability))
            items.append(
                PluginDirectoryItem(
                    plugin_id=definition.plugin_id,
                    tool_ref=spec.tool_ref,
                    title=definition.title,
                    summary=definition.summary,
                    category="business" if spec.category == "business" else "internal",
                    usage="model" if definition.model_callable else "user",
                    state=display_state,
                    configured=configured,
                    enabled=policy.configuration.enabled if policy is not None else configured,
                    configurable=administrator and policy is not None,
                    configuration_revision=None if policy is None else policy.revision,
                    configuration_applied=policy is None or configuration_applied(policy.plugin_id, state),
                    runtime_error=None
                    if status is None or not isinstance(status["error_code"], str)
                    else status["error_code"],
                    refresh_required=status is not None and status["refresh_required"] is True,
                    management_pending=status is not None and status["management_pending"] is True,
                    entrypoint=definition.entrypoint,
                    operations=operations(spec.tool_ref),
                )
            )
            described.add(spec.tool_ref)
        for contribution in active.values():
            if contribution.spec.tool_ref in described:
                continue
            visible = visible_by_tool[contribution.spec.tool_ref]
            if not visible:
                continue
            if contribution.plugin_id in mcp_instances:
                mcp_tools.setdefault(contribution.plugin_id, []).append(contribution)
                continue
            presentations = tuple(
                item
                for item in contribution.operation_presentations
                if any(op.operation_id == item.operation_id for op in visible)
            )
            items.append(
                PluginDirectoryItem(
                    plugin_id=contribution.plugin_id,
                    tool_ref=contribution.spec.tool_ref,
                    title=presentations[0].title if presentations else contribution.plugin_id,
                    summary=presentations[0].summary if presentations else "使用当前账户授权范围内的插件操作。",
                    category="business" if contribution.spec.category == "business" else "internal",
                    usage="model" if contribution.model_callable else "user",
                    state="ready",
                    configured=True,
                    enabled=True,
                    configurable=administrator,
                    entrypoint="chat" if contribution.model_callable else None,
                    configuration_revision=policies[contribution.plugin_id].revision,
                    configuration_applied=configuration_applied(contribution.plugin_id, "ready"),
                    operations=operations(contribution.spec.tool_ref),
                )
            )
        for plugin_id in sorted(mcp_instances):
            instance_tools = mcp_tools.get(plugin_id, [])
            if not administrator and not instance_tools:
                try:
                    admission = self._configuration.mcp_admission(plugin_id)
                except PluginConfigurationUnavailable:
                    # 准入声明不可用且没有成员可见工具时，不推断成员权限。
                    continue
                if not any(reference in trusted.visible_tool_refs
                           and all(scope in trusted.effective_scope.scope_refs for scope in permission.required_scopes)
                           for reference, permission in admission.permissions.items()):
                    continue
            status, policy = states[plugin_id], policies[plugin_id]
            mcp = policy.configuration if isinstance(policy.configuration, McpPluginConfiguration) else None
            configured = mcp is None or (mcp.connection is not None and bool(mcp.tools))
            items.append(
                PluginDirectoryItem(
                    plugin_id=plugin_id, title=plugin_id if mcp is None else mcp.display_name,
                    category="business", integration_kind="mcp",
                    summary="使用当前账户授权范围内的 MCP 工具。", usage="model",
                    state="unconfigured" if not configured and status["state"] == "disabled" else str(status["state"]),
                    configured=configured, enabled=policy.configuration.enabled,
                    configurable=administrator, published_tool_count=len(instance_tools),
                    configuration_revision=policy.revision if administrator else None,
                    configuration_applied=configuration_applied(plugin_id, str(status["state"])),
                    management_pending=administrator and status["management_pending"] is True,
                    runtime_error=status["error_code"]
                    if administrator and isinstance(status["error_code"], str) else None,
                    refresh_required=administrator and status["refresh_required"] is True,
                    entrypoint="chat" if instance_tools else None,
                    operations=tuple(item for contribution in instance_tools
                                     for item in operations(contribution.spec.tool_ref)),
                )
            )
        represented = {item.plugin_id for item in items}
        if administrator:
            for plugin_id, status in states.items():
                if plugin_id not in represented:
                    policy = policies[plugin_id]
                    items.append(
                        PluginDirectoryItem(
                            plugin_id=plugin_id,
                            title=plugin_id,
                            category="business",
                            summary="插件未就绪，操作目录将在运行资源可用后提供。",
                            usage="model",
                            state=str(status["state"]),
                            configured=True,
                            enabled=policy.configuration.enabled,
                            configurable=True,
                            configuration_revision=policy.revision,
                            configuration_applied=configuration_applied(plugin_id, str(status["state"])),
                            management_pending=status["management_pending"] is True,
                            runtime_error=status["error_code"] if isinstance(status["error_code"], str) else None,
                        )
                    )
        return PluginDirectory(items=tuple(items))
