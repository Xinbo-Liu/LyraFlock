"""通过首装、实际管理服务和成员目录验证网页插件的启停及静态读权。"""

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from agent_contracts.plugins.models import PluginDeploymentBinding
from agent_contracts.plugins.web import WEB_IMPLEMENTATION_REF, WEB_PLUGIN_ID, WEB_SCOPE, WEB_TOOL_REF
from agent_runtime.state import RuntimeLimits
from app.application.plugins.authorization import permits_tool_operation
from app.application.plugins.configuration_policy import PluginConfigurationInvalid
from app.application.plugins.directory import PluginDirectoryService
from app.application.tasks.tools import TaskToolBindings
from app.composition.plugins import ApplicationPluginRuntime
from app.composition.tool_catalog import build_authorization_catalog, installed_user_tools
from app.infrastructure.plugins.configuration import atomic_plugin_deployment
from app.infrastructure.plugins.mcp.configuration import MCP_IMPLEMENTATION_REF
from app.schemas.plugin_configuration import PluginActivationConfiguration
from app.schemas.time_calibration import TIME_CALIBRATION_PLUGIN_ID, TimeCalibrationConfiguration
from internal_plugins.lyra_web.provider import web_tool_spec
from scripts.operations.storage_generation.plugin_initialization import initial_plugin_policies
from tests.identity_access_test_support import build_test_trusted_context
from tests.plugin_test_support import MemoryPluginPolicies

_BINDING = PluginDeploymentBinding(
    WEB_PLUGIN_ID, WEB_IMPLEMENTATION_REF,
    json.dumps({"allowed_ip_cidrs": [".".join(("93", "184", "216", "34/32"))]}),
    json.dumps({"api_key": "web-search"}),
)


def test_initial_web_activation_disabled_with_or_without_deployment() -> None:
    """策略与空库一并安装，提前注册不读取凭据，也不把无效声明作为合法能力安装。"""
    for declarations in ((), (_BINDING,)):
        row = initial_plugin_policies(declarations)[WEB_PLUGIN_ID]
        assert json.loads(row) == {"kind": "activation", "enabled": False}
    with pytest.raises(ValueError):
        initial_plugin_policies((replace(_BINDING, implementation_ref="unknown"),))
    with pytest.raises(ValueError):
        initial_plugin_policies((replace(_BINDING, configuration_json="{}"),))


@pytest.mark.parametrize("deployed", [True, False])
def test_web_directory_and_management_share_activation_without_changing_historical_permission(
    tmp_path: Path, deployed: bool,
) -> None:
    """只用部署文件中的凭据槽。成员不能改连接，自主权限也不能替代基本检索权限。"""
    async def scenario() -> None:
        path = tmp_path / "plugins.json"
        record = {
            "plugin_id": WEB_PLUGIN_ID, "implementation_ref": WEB_IMPLEMENTATION_REF,
            "configuration": json.loads(_BINDING.configuration_json),
            "credential_refs": json.loads(_BINDING.credential_refs_json),
        }
        atomic_plugin_deployment(path, {"schema": 2, "plugins": [record] if deployed else []})
        catalog = build_authorization_catalog()
        initial = catalog.snapshot()
        assert WEB_TOOL_REF in initial.visible_tools(frozenset({WEB_SCOPE}))
        assert WEB_TOOL_REF not in initial.visible_tools(frozenset({"workbench.web.auto"}))
        application = ApplicationPluginRuntime(
            str(path), tmp_path, catalog, storage_generation="generation_test", runtime_limits=RuntimeLimits(),
        )
        memory = MemoryPluginPolicies({
            TIME_CALIBRATION_PLUGIN_ID: TimeCalibrationConfiguration(),
            WEB_PLUGIN_ID: PluginActivationConfiguration(enabled=False),
        })
        application.bind_policy_store(memory)
        application.control_root.mkdir(mode=0o700, parents=True)
        await application.prepare_configuration()
        service, manager = application.configuration_service, application.manager
        await manager.start((_BINDING.runtime_configuration(enabled=False),) if deployed else ())
        try:
            directory = PluginDirectoryService(
                installed_user_tools(), TaskToolBindings(()), manager, service,
                integration_kinds={MCP_IMPLEMENTATION_REF: "mcp"},
            )
            trusted = build_test_trusted_context(scope_refs=(WEB_SCOPE,), visible_tool_refs=(WEB_TOOL_REF,))
            admin = (await directory.catalog(trusted, administrator=True)).items
            item, = [i for i in admin if i.plugin_id == WEB_PLUGIN_ID]
            assert item.usage == "model" and item.integration_kind == "native" and not item.enabled
            assert item.configurable == deployed and item.configured == deployed
            assert item.state == ("disabled" if deployed else "unconfigured")
            assert not manager.snapshot()
            enabled = PluginActivationConfiguration(enabled=True)
            if not deployed:
                with pytest.raises(PluginConfigurationInvalid):
                    await service.update(WEB_PLUGIN_ID, enabled, expected_revision=1, modified_by="fixture")
                assert (await service.current(WEB_PLUGIN_ID)).revision == 1
                return
            secret = path.parent / "secrets" / "web-search"
            secret.parent.mkdir(mode=0o700)
            secret.touch(mode=0o600, exist_ok=False)
            if os.name == "nt":
                from app.filesystem.windows_acl import protect_windows_private_file

                protect_windows_private_file(secret)
            secret.write_text("web-activation-fixture", encoding="utf-8")
            saved = await service.update(WEB_PLUGIN_ID, enabled, expected_revision=1, modified_by="fixture",
                                         operation_id="web_enable")
            assert saved.application_status == "submitted"
            assert (await manager.wait("web_enable")).state == "completed"
            contribution, = manager.snapshot()
            assert contribution.spec == web_tool_spec() and contribution.selection_required
            member = (await directory.catalog(trusted, administrator=False)).items
            shown, = [i for i in member if i.plugin_id == WEB_PLUGIN_ID]
            assert shown.state == "ready" and shown.configuration_applied and not shown.configurable
            assert shown.operations and shown.integration_kind == "native"
            denied = build_test_trusted_context(scope_refs=("ai.conversations.write",))
            hidden = (await directory.catalog(denied, administrator=False)).items
            assert not any(i.plugin_id == WEB_PLUGIN_ID for i in hidden)
            await service.update(WEB_PLUGIN_ID, PluginActivationConfiguration(enabled=False),
                                 expected_revision=saved.revision, modified_by="fixture", operation_id="web_disable")
            assert (await manager.wait("web_disable")).state == "completed"
            assert not manager.snapshot() and initial == catalog.snapshot()
            original = {"identity_ref": {"tool_refs": [WEB_TOOL_REF], "scope_refs": [WEB_SCOPE]}}
            for scopes in ((WEB_SCOPE,), ()):
                visible = catalog.snapshot().visible_tools(frozenset(scopes))
                assert permits_tool_operation(contribution.spec, {}, original,
                                              current_scope_refs=scopes, current_tool_refs=visible) == bool(scopes)
        finally:
            await manager.aclose()

    asyncio.run(scenario())
