"""实际插件目录证明绑定控制实例和动态权限，转换中的资源不能导出稳定证明。"""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.plugins.management import PLUGIN_MANAGEMENT_SCHEMA, PluginControlError
from agent_contracts.plugins.runtime_catalog import parse_plugin_runtime_catalog
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.plugins.manager import PluginManager
from app.infrastructure.plugins.configuration import PluginDeploymentStore
from app.infrastructure.plugins.control import PluginControlServer
from tests.plugin_test_support import Provider, authorized, call_context, configuration
from tests.unit.deployment.plugin_catalog_test_support import runtime_catalog


def test_runtime_catalog_retains_heterogeneous_tools_and_full_schema() -> None:
    """合成工单多操作合同和异构工具完整往返，支持权限与活动目录可以不同。"""
    expected = runtime_catalog()
    actual = parse_plugin_runtime_catalog(json.loads(json.dumps(expected.document())))
    assert actual == expected and actual.sha256 == expected.sha256
    assert {item.plugin_id for item in actual.contributions} == {"internal", "records"}
    assert len(actual.contributions) == 2 and len(actual.active_tool_refs) == 3
    presentations = actual.contributions[1].operation_presentations
    assert len(presentations) == 2 and presentations == expected.contributions[1].operation_presentations
    disabled = runtime_catalog(enabled=False)
    assert disabled.supported_tool_refs == actual.supported_tool_refs and disabled.active_tool_refs == ()


@pytest.mark.parametrize("change", ("schema_v3", "schema_v4", "missing_validation", "noncanonical_parameters"))
def test_runtime_catalog_requires_current_complete_contract(change: str) -> None:
    """目录只接受当前格式、完整参数策略及规范内容摘要。"""
    document: dict[str, Any] = runtime_catalog().document()
    if change.startswith("schema_"):
        document["schema"] = f"lyraflockPluginRuntimeCatalog/{change.removeprefix('schema_')}"
        reason = "schema_invalid"
    elif change == "missing_validation":
        del document["contributions"][0]["spec"]["parameter_validation"]["timeout_ms"]
        reason = "validation_fields_invalid"
    else:
        spec = document["contributions"][0]["spec"]
        spec["parameters_json"] = " " + spec["parameters_json"]
        reason = "document_mismatch"
    with pytest.raises(ValueError, match=reason):
        parse_plugin_runtime_catalog(document)


def test_runtime_catalog_freezes_selection_and_authorization_dependencies() -> None:
    """选择和权限依赖参与完整诊断证明及其摘要。"""
    original = runtime_catalog()
    contribution = replace(original.contributions[0], selection_required=True,
                           required_authorization_refs=(original.active_tool_refs[-1],))
    snapshot = replace(original, contributions=(contribution, *original.contributions[1:]))
    restored = parse_plugin_runtime_catalog(snapshot.document())
    assert restored == snapshot and restored.sha256 != original.sha256


def test_public_presentation_changes_invalidate_probe_without_changing_execution_identity() -> None:
    """诊断必须绑定实际能力展示；文案变化仍不改写在途工具的执行身份。"""
    snapshot = runtime_catalog()
    contribution = snapshot.contributions[1]
    changed = replace(contribution, operation_presentations=(
        replace(contribution.operation_presentations[0], title="已更新的业务说明"),
        *contribution.operation_presentations[1:],
    ))
    assert changed == contribution and changed.document() == contribution.document()
    current = replace(snapshot, contributions=(snapshot.contributions[0], changed))
    assert current.sha256 != snapshot.sha256


@pytest.mark.parametrize("change", ["missing", "duplicate_operation", "unknown_operation", "unknown_field"])
def test_runtime_catalog_rejects_unbound_public_presentations(change: str) -> None:
    """展示元数据字段闭合，操作集合必须与真实工具一致，不能接受不完整快照。"""
    document: dict[str, Any] = runtime_catalog().document()
    item = document["contributions"][1]
    if change == "missing":
        del item["operation_presentations"]
    elif change == "duplicate_operation":
        item["operation_presentations"][1] = item["operation_presentations"][0]
    elif change == "unknown_operation":
        item["operation_presentations"][0]["operation_id"] = "unregistered"
    else:
        item["operation_presentations"][0]["unknown"] = True
    with pytest.raises(ValueError):
        parse_plugin_runtime_catalog(document)


@pytest.mark.parametrize("change", ["unknown", "missing_scope_support", "missing_visibility",
                                    "missing_delegatable", "duplicate_tool", "extra_spec"])
def test_runtime_catalog_rejects_incomplete_or_ambiguous_contract(change: str) -> None:
    """sidecar 的字段闭集、所有权、授权闭包与工具身份均必须形成唯一合同。"""
    document: dict[str, Any] = runtime_catalog().document()
    if change == "unknown":
        document["endpoint"] = "forbidden"
    elif change == "missing_scope_support":
        document["supported_tool_refs"] = []
    elif change == "missing_visibility":
        del document["contributions"][0]["model_callable"]
    elif change == "missing_delegatable":
        del document["contributions"][0]["spec"]["operations"][0]["delegatable"]
    elif change == "duplicate_tool":
        document["contributions"].append(document["contributions"][0])
    else:
        document["contributions"][0]["spec"]["remote_hint"] = True
    with pytest.raises(ValueError):
        parse_plugin_runtime_catalog(document)


@pytest.mark.parametrize("field", ["category", "result_contract", "lifecycle", "effect", "authorization",
                                    "recovery", "execution", "risk"])
@pytest.mark.parametrize("invalid", ["unknown-policy", 1])
def test_runtime_catalog_checks_policy_types_before_constructing_tools(field: str, invalid: object) -> None:
    """中立工具合同校验策略闭集，未知文本和非文本都不能进入恢复后的定义。"""
    document: dict[str, Any] = runtime_catalog().document()
    spec = document["contributions"][0]["spec"]
    target = spec if field in {"category", "result_contract", "lifecycle"} else spec["operations"][0]
    target[field] = invalid
    with pytest.raises(ValueError):
        parse_plugin_runtime_catalog(document)


def test_control_catalog_freezes_real_manager_and_rejects_mid_drain(tmp_path: Path) -> None:
    """读取不打开上游；停用排空期间明确拒绝，不能把临时空目录作为稳定证据。"""
    async def scenario() -> None:
        gate = asyncio.Event()
        provider = Provider(gate=gate)
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        authorization = AuthorizationCatalogState((manager.snapshot()[0].spec,))
        server = PluginControlServer(manager, PluginDeploymentStore(tmp_path / "plugins.json"),
            runtime_root=tmp_path, instance_id="d" * 64, storage_generation="generation_fixture",
            authorization_catalog=authorization.snapshot)
        request = {"schema": PLUGIN_MANAGEMENT_SCHEMA,
            "instance_id": "d" * 64, "action": "catalog"}
        frozen = parse_plugin_runtime_catalog(await server.dispatch(request))
        assert len(frozen.contributions) == 1 and frozen.contributions[0].spec.tool_ref == "sample.query"
        assert len(provider.resources) == 1
        call = asyncio.create_task(manager.invoke(manager.snapshot()[0], "{}", call_context(), authorize=authorized))
        try:
            await provider.resources[0].called.wait()
            operation = manager.submit("disable", configuration())
            with pytest.raises(PluginControlError, match="plugin_catalog_changing"):
                await server.dispatch(request)
            gate.set()
            await call
            assert (await manager.wait(operation.operation_id)).state == "completed"
            after = parse_plugin_runtime_catalog(await server.dispatch(request))
            assert after.contributions == () and after.sha256 != frozen.sha256
        finally:
            gate.set()
            await asyncio.gather(call, return_exceptions=True)
            await manager.aclose()
    asyncio.run(scenario())
