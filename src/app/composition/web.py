"""把真实激活状态与部署/持久修订相交，拒绝尚未完成切换的进程。"""

from agent_contracts.plugins.web import WEB_PLUGIN_ID, WEB_TOOL_REF, WebDeployment
from app.application.plugins.configuration_policy import PluginConfigurationInvalid, PluginConfigurationUnavailable
from app.application.plugins.manager import PluginUnavailable
from app.application.tasks.web import WebPolicy
from app.composition.plugins import ApplicationPluginRuntime


async def active_web_policy(runtime: ApplicationPluginRuntime) -> WebPolicy | None:
    """未部署时不额外读库。重载间隙、停用或配置不匹配均不展示新许可。"""
    manager = runtime.manager
    if not any(item.plugin_id == WEB_PLUGIN_ID for item in manager.snapshot()):
        return None
    try:
        row = await runtime.configuration_service.current(WEB_PLUGIN_ID)
        configuration = runtime.runtime_configuration(row)
        revision = configuration.revision
        if (configuration.enabled and (WEB_PLUGIN_ID, revision, revision) in manager.configuration_revisions()
                and any(item.plugin_id == WEB_PLUGIN_ID and item.spec.tool_ref == WEB_TOOL_REF
                        and item.binding_identity == revision for item in manager.snapshot())):
            return WebPolicy(row.revision, revision, WebDeployment.from_json(configuration.configuration_json))
    except (PluginConfigurationUnavailable, PluginConfigurationInvalid, PluginUnavailable):
        return None
    return None
