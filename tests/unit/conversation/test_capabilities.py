"""基座与动态业务插件能力目录：状态、当前权限、脱敏输出和公开 HTTP 合同。"""

import asyncio
from dataclasses import replace
from typing import cast

import pytest
from pydantic import ValidationError

from agent_contracts.plugins.models import PluginConfiguration, PluginOperationPresentation
from app.application.capabilities import CapabilityCatalogService
from app.application.plugins.catalog import PluginCapabilityProvider
from app.application.plugins.manager import PluginManager
from app.composition.tool_catalog import build_authorization_catalog
from app.schemas.capabilities import CapabilityCatalogData, CapabilityCategory, CapabilityItem, CapabilityStatus
from app.schemas.context import TrustedContext
from tests.identity_access_test_support import build_test_trusted_context
from tests.json_test_support import json_list as _json_list
from tests.json_test_support import json_object as _json_object
from tests.plugin_test_support import Provider as SampleProvider
from tests.plugin_test_support import Runtime as SampleRuntime
from tests.plugin_test_support import configuration as sample_configuration


def _trusted_context(
    *, visible_tool_refs: tuple[str, ...] | None = None, scope_refs: tuple[str, ...] | None = None,
) -> TrustedContext:
    state = build_authorization_catalog()
    state.replace_plugin_permissions("sample", {"sample.query": ("ai.conversations.write",)})
    catalog = state.snapshot()
    return build_test_trusted_context(
        visible_tool_refs=catalog.supported_tool_refs if visible_tool_refs is None else visible_tool_refs,
        scope_refs=catalog.required_scope_refs if scope_refs is None else scope_refs)


async def _opened() -> tuple[PluginManager, SampleRuntime, CapabilityCatalogService]:
    """在真实管理器中登记合成工具，查询目录期间不触发调用。"""
    class CatalogProvider(SampleProvider):
        async def open(self, config: PluginConfiguration) -> SampleRuntime:
            runtime = await super().open(config)
            runtime.contributions = (replace(runtime.contributions[0], operation_presentations=(
                PluginOperationPresentation("execute", "资料查询", "查询已授权数据", ("查看我的工单",)),)),)
            return runtime

    provider = CatalogProvider()
    manager = PluginManager((provider,))
    await manager.start((sample_configuration(),))
    service = CapabilityCatalogService((PluginCapabilityProvider(manager),))
    return manager, provider.resources[0], service


def test_base_capabilities_do_not_expose_a_plugin_without_runtime() -> None:
    catalog = CapabilityCatalogService().get_catalog(_trusted_context())
    assert len(catalog.items) == 3
    assert all(item.plugin_id is None for item in catalog.items)
    assert {card.title for card in catalog.display.cards} == {"当前可用", "受限边界"}


def test_active_plugin_is_a_business_tool_and_catalog_queries_do_not_execute_it() -> None:
    async def scenario() -> None:
        manager, client, service = await _opened()
        try:
            catalog = service.get_catalog(_trusted_context())
            items = [item for item in catalog.items if item.plugin_id == "sample"]
            assert len(items) == 1 and items[0].title == "资料查询"
            assert len({item.capability_id for item in items}) == len(items)
            assert all(item.category is CapabilityCategory.BUSINESS and item.kind == "tool" for item in items)
            assert all(item.status is CapabilityStatus.AVAILABLE for item in items)
            assert any(item.example_messages for item in items)
            assert not client.called.is_set()
        finally:
            await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("refs,scopes,visible", [
    (("sample.query",),("ai.conversations.write",),True),
    ((),("ai.conversations.write",),False),
    (("sample.query",),(),False),
    (("sample.query",),("sample.other",),False),
])
def test_capability_requires_same_operation_ref_and_scope(
    refs: tuple[str, ...], scopes: tuple[str, ...], visible: bool,
) -> None:
    async def scenario() -> None:
        manager, client, service = await _opened()
        try:
            catalog = service.get_catalog(_trusted_context(visible_tool_refs=refs, scope_refs=scopes))
            items = [item for item in catalog.items if item.plugin_id == "sample"]
            assert bool(items) is visible
            if visible:
                assert len(items) == 1
                assert items[0].title == "资料查询"
            assert not client.called.is_set()
        finally:
            await manager.aclose()
    asyncio.run(scenario())


def test_disabling_plugin_updates_existing_capability_service() -> None:
    async def scenario() -> None:
        manager, client, service = await _opened()
        try:
            assert any(item.plugin_id for item in service.get_catalog(_trusted_context()).items)
            operation = manager.submit("disable", replace(sample_configuration(), enabled=False))
            assert (await manager.wait(operation.operation_id)).state == "completed"
            assert not any(item.plugin_id for item in service.get_catalog(_trusted_context()).items)
            assert client.closed and not client.called.is_set()
        finally:
            await manager.aclose()
    asyncio.run(scenario())


def test_failed_plugin_open_does_not_remove_base_capabilities() -> None:
    async def scenario() -> None:
        provider = SampleProvider()
        provider.fail_start = True
        manager = PluginManager((provider,))
        await manager.start((sample_configuration(),))
        try:
            service = CapabilityCatalogService((PluginCapabilityProvider(manager),))
            assert len(service.get_catalog(_trusted_context()).items) == 3
            assert manager.status()[0]["state"] == "failed"
        finally:
            await manager.aclose()
    asyncio.run(scenario())


def test_large_plugin_catalog_is_bounded_before_publication() -> None:
    """MCP 允许的 128 项可被展示；超过实例公开目录容量的插件失败隔离。"""
    class ManyTools(SampleProvider):
        def __init__(self, count: int) -> None:
            super().__init__()
            self.count = count

        async def open(self, config: PluginConfiguration) -> SampleRuntime:
            runtime = await super().open(config)
            original = runtime.contributions[0]
            runtime.contributions = tuple(replace(original,
                spec=replace(original.spec, tool_ref=f"sample.query_{index}"),
                required_authorization_refs=("sample.catalog",),
                operation_presentations=(PluginOperationPresentation("execute", f"查询 {index}", "查询已授权数据"),))
                for index in range(self.count))
            return runtime

    async def scenario() -> None:
        provider = ManyTools(128)
        manager = PluginManager((provider,))
        await manager.start((sample_configuration(),))
        try:
            catalog = CapabilityCatalogService((PluginCapabilityProvider(manager),))
            granted = _trusted_context(visible_tool_refs=("sample.query", "sample.catalog"),
                                       scope_refs=("ai.conversations.write",))
            data = catalog.get_catalog(granted)
            assert len([item for item in data.items if item.plugin_id == "sample"]) == 128
            assert len(data.items) == 131
            partial = granted.model_copy(update={"visible_tool_refs": ("sample.query",)})
            assert not any(item.plugin_id == "sample" for item in catalog.get_catalog(partial).items)
        finally:
            await manager.aclose()
        oversized = ManyTools(257)
        isolated = PluginManager((oversized,))
        await isolated.start((sample_configuration(),))
        assert isolated.status()[0]["error_code"] == "plugin_catalog_capacity_exceeded"
        assert isolated.snapshot() == () and oversized.resources[0].closed
        await isolated.aclose()
    asyncio.run(scenario())


def test_capability_payload_omits_endpoint_and_private_contract_details() -> None:
    async def scenario() -> None:
        manager, _, service = await _opened()
        try:
            payload = service.get_catalog(_trusted_context()).model_dump_json().lower()
            fragments = ("http://", "https://", "127.0.0.1", "credential", "binding_identity", "permission_snapshot")
            for fragment in fragments:
                assert fragment not in payload
        finally:
            await manager.aclose()
    asyncio.run(scenario())


def test_capability_catalog_rejects_missing_trusted_context() -> None:
    with pytest.raises(TypeError, match="TrustedContext"):
        # 负向类型测试：故意传入缺失身份，验证能力目录拒绝绕过可信上下文校验。
        CapabilityCatalogService().get_catalog(cast(TrustedContext, None))


@pytest.mark.parametrize("knowledge_available", (False, True))
def test_query_capability_tracks_query_runtime(knowledge_available: bool) -> None:
    service = CapabilityCatalogService(knowledge_available=knowledge_available)
    catalog = service.get_catalog(_trusted_context())
    material = next(item for item in catalog.items if item.capability_id == "cap_material_body_analysis")
    assert (material.status is CapabilityStatus.AVAILABLE) is knowledge_available
    assert bool(material.limitations) is not knowledge_available
    assert "cap_limit_approval_submit" in {item.limitation_id for item in catalog.limitations}
    if knowledge_available:
        assert "已启用版本" in material.summary


@pytest.mark.anyio
async def test_capabilities_api_accepts_injected_active_plugin_contribution() -> None:
    manager, client, service = await _opened()
    try:
        items = service.get_catalog(_trusted_context()).model_dump(mode="json")["items"]
        plugins = [item for item in items if item["plugin_id"] == "sample"]
        assert len(plugins) == 1 and all(item["category"] == "business" for item in plugins)
        assert all(item["kind"] == "tool" for item in plugins) and not client.called.is_set()
    finally:
        await manager.aclose()


@pytest.mark.parametrize("reference,accepted", [
    pytest.param("能力一", False, id="unicode"),
    pytest.param("r" * 257, False, id="too-long"),
    pytest.param("127.0.0.1", False, id="environment-reference"),
    pytest.param("r" * 256, True, id="max-length"),
])
def test_capability_safe_refs_follow_wire_constraints(reference: str, accepted: bool) -> None:
    """能力目录、限制项和阻断来源引用遵守同一字符、长度及公开安全约束。"""
    payload = {
        "catalog_ref": reference, "summary": "当前能力",
        "items": [{"capability_id": "cap_chat", "category": "chat", "title": "问答", "summary": "回答问题",
                   "status": "available", "entrypoint": "message_api"}],
        "limitations": [{"limitation_id": reference, "title": "限制说明", "reason": "当前不可用",
                         "user_guidance": "联系管理员核对", "blocked_by": [reference]}],
    }
    if accepted:
        catalog = CapabilityCatalogData.model_validate(payload)
        assert (catalog.catalog_ref, catalog.limitations[0].limitation_id, catalog.limitations[0].blocked_by) == (
            reference, reference, [reference])
    else:
        with pytest.raises(ValidationError) as caught:
            CapabilityCatalogData.model_validate(payload)
        assert {error["loc"] for error in caught.value.errors()} == {
            ("catalog_ref",), ("limitations", 0, "limitation_id"), ("limitations", 0, "blocked_by", 0),
        }


def test_capability_catalog_schema_rejects_dangling_limitation_refs() -> None:
    """能力目录 Schema 必须拒绝不存在的能力限制引用。"""

    catalog = CapabilityCatalogService().get_catalog(_trusted_context())
    broken_item = catalog.items[0].model_copy(
        update={
            "status": CapabilityStatus.LIMITED,
            "limitations": ["cap_limit_missing"],
        }
    )

    try:
        CapabilityCatalogData(
            catalog_ref=catalog.catalog_ref,
            summary=catalog.summary,
            items=[broken_item, *catalog.items[1:]],
            limitations=catalog.limitations,
            display=catalog.display,
        )
    except ValueError as exc:
        assert "能力限制引用必须存在于 limitations" in str(exc)
    else:
        raise AssertionError("能力目录必须拒绝悬挂限制引用")


def test_capability_item_schema_rejects_duplicate_limitation_refs() -> None:
    """能力项和能力目录 Schema 必须拒绝重复限制引用。"""

    catalog = CapabilityCatalogService().get_catalog(_trusted_context())
    limited_item = next(item for item in catalog.items if item.status is CapabilityStatus.LIMITED)
    limitation_ref = limited_item.limitations[0]
    duplicated_refs = [limitation_ref, limitation_ref]

    try:
        CapabilityItem(
            **{
                **limited_item.model_dump(mode="python"),
                "limitations": duplicated_refs,
            },
        )
    except ValueError as exc:
        assert "能力限制引用不得重复" in str(exc)
    else:
        raise AssertionError("能力项必须拒绝重复限制引用")

    broken_item = limited_item.model_copy(update={"limitations": duplicated_refs})
    try:
        CapabilityCatalogData(
            catalog_ref=catalog.catalog_ref,
            summary=catalog.summary,
            items=[broken_item, *[item for item in catalog.items if item is not limited_item]],
            limitations=catalog.limitations,
            display=catalog.display,
        )
    except ValueError as exc:
        assert "能力限制引用不得重复" in str(exc)
    else:
        raise AssertionError("能力目录必须拒绝嵌套重复限制引用")


def test_capabilities_include_display_cards() -> None:
    """工作台引导直接使用经过授权的能力投影。"""
    data = CapabilityCatalogService().get_catalog(_trusted_context()).model_dump(mode="json")
    assert data["catalog_ref"] == "capability_catalog_current"
    assert "当前可用能力" in data["summary"]
    assert len(_json_list(data["items"], "items")) == 3
    assert len(_json_list(data["limitations"], "limitations")) == 2
    assert all(
        _json_object(item, "items.item")["category"] != "business" for item in _json_list(data["items"], "items")
    )
    display = _json_object(data["display"], "display")
    cards = _json_list(display["cards"], "display.cards")
    assert len(cards) == 2
    assert _json_object(cards[0], "display.cards[0]")["title"] == "当前可用"

def test_capabilities_exclude_tools_when_read_scope_is_absent() -> None:
    """普通能力目录不会因客户端伪造字段而扩张。"""
    principal = _trusted_context(visible_tool_refs=(), scope_refs=("ai.capabilities.read",))
    assert all(item.plugin_id is None for item in CapabilityCatalogService().get_catalog(principal).items)
