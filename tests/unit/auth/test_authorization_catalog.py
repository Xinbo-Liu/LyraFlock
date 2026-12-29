"""验证配置授权目录稳定性、原子更新与权限映射闭合。"""

from dataclasses import replace
from typing import cast

import pytest

from agent_contracts.runtime.tool_catalog import ToolOperation, define_tool
from app.application.auth.catalog import AuthorizationCatalogSnapshot, AuthorizationCatalogState
from app.composition.tool_catalog import build_authorization_catalog
from tests.general_plugin_support import sample_tool_spec


def test_catalog_is_configuration_derived_order_independent_and_restart_stable() -> None:
    """配置是否启用不参与支持目录；相同配置重建得到同一引用和摘要。"""
    first, restarted = build_authorization_catalog(), build_authorization_catalog()
    original = first.snapshot()
    assert original.supported_tool_refs
    first.replace_plugin_permissions("mcp", {"custom.z": ("scope.z",), "custom.a": ("scope.a",)})
    restarted.replace_plugin_permissions("mcp", {"custom.a": ("scope.a",), "custom.z": ("scope.z",)})
    assert first.snapshot() == restarted.snapshot()
    assert set(first.snapshot().supported_tool_refs) == {*original.supported_tool_refs, "custom.a", "custom.z"}
    assert "custom.a" not in original.supported_tool_refs and "custom.z" not in original.supported_tool_refs
    first.replace_plugin_permissions("mcp", {})
    assert first.snapshot() == original


def test_catalog_scope_bindings_change_hash_and_invalid_update_is_not_adopted() -> None:
    """相同引用的 Scope 约束变化更新摘要；非法配置不能留下半份支持集合。"""
    state = AuthorizationCatalogState()
    assert state.snapshot().supported_tool_refs == ()
    state.replace_plugin_permissions("mcp", {"tool.custom": ("scope.a",)})
    old = state.snapshot()
    state.replace_plugin_permissions("mcp", {"tool.custom": ("scope.b",)})
    current = state.snapshot()
    assert old.supported_tool_refs == current.supported_tool_refs
    assert old.tool_catalog_hash != current.tool_catalog_hash
    with pytest.raises(ValueError):
        state.replace_plugin_permissions("mcp", {"valid.ref": (), "invalid/ref": ()})
    assert state.snapshot() is current
    with pytest.raises(ValueError):
        state.replace_plugin_permissions("oversized", {f"tool.{number}": () for number in range(257)})
    assert state.snapshot() is current


def test_shared_authorization_reference_requires_identical_scope_meaning() -> None:
    """复用既有业务授权只复用相同 Scope；冲突配置不扩大支持目录或覆盖原绑定。"""
    state = build_authorization_catalog()
    state.replace_plugin_permissions("records", {"records.read": ("ai.conversations.write",)})
    before = state.snapshot()
    state.replace_plugin_permissions("mcp", {"records.read": ("ai.conversations.write",)})
    assert state.snapshot() == before
    for scopes in ((), ("scope.extra",), ("ai.conversations.write", "scope.extra")):
        with pytest.raises(ValueError, match="authorization_catalog_(scope_conflict|permission_invalid)"):
            state.replace_plugin_permissions("mcp", {"records.read": scopes})
        assert state.snapshot() == before
    state.replace_plugin_permissions("mcp", {"custom.read": ("scope.read",)})
    current = state.snapshot()
    with pytest.raises(ValueError, match="authorization_catalog_scope_conflict"):
        state.replace_plugin_permissions("another", {"custom.read": ("scope.other",)})
    assert state.snapshot() is current


def test_plugin_cannot_publish_unregistered_or_forged_operation_permissions() -> None:
    """操作引用和 Scope 必须来自宿主已审核目录，其他插件的私有映射不能被借用。"""
    state = build_authorization_catalog()
    spec = sample_tool_spec()
    state.replace_plugin_permissions("records", {
        "records.read": ("ai.conversations.write",), "records.list": ("ai.conversations.write",)})
    state.require_plugin_permissions("records", spec)
    with pytest.raises(ValueError, match="plugin_operation_unregistered"):
        state.require_plugin_permissions("another", spec)
    operation = spec.operations[0]
    forged_ref = replace(operation, authorization_ref="unauthorized.read")
    forged_scope = replace(operation, required_scopes=("other.scope",))
    for forged in (forged_ref, forged_scope):
        candidate = replace(spec, operations=(forged, *spec.operations[1:]))
        with pytest.raises(ValueError, match="plugin_operation_unregistered"):
            state.require_plugin_permissions("records", candidate)
    state.replace_plugin_permissions("first", {"private.read": ("scope.read",)})
    private_spec = define_tool(tool_ref="private.read", description="测试私有权限", owner="first", category="business",
        parameters={"type": "object"}, operations=(ToolOperation("read", authorization="scoped",
            authorization_ref="private.read", required_scopes=("scope.read",)),))
    state.require_plugin_permissions("first", private_spec)
    with pytest.raises(ValueError, match="plugin_operation_unregistered"):
        state.require_plugin_permissions("second", private_spec)


@pytest.mark.parametrize(("version", "digest", "references"), [
    ("", "a" * 64, ("tool.a",)),
    ("bad/catalog", "a" * 64, ("tool.a",)),
    ("toolcat_v3", "short", ("tool.a",)),
    ("toolcat_v3", "a" * 64, ("tool.b", "tool.a")),
    ("toolcat_v3", "a" * 64, ("tool.a", "tool.a")),
    ("toolcat_v3", "a" * 64, (object(),)),
    ("toolcat_v3", "a" * 64, ["tool.a"]),
])
def test_snapshot_rejects_noncanonical_catalog(version: str, digest: str, references: object) -> None:
    """版本、摘要和有序引用闭集在目录边界校验；拒绝重复、乱序、非法成员或可变容器。"""
    with pytest.raises(ValueError):
        # 负向类型测试：强行输入非文本成员或可变列表，验证快照构造器运行时拒绝非法引用集合。
        AuthorizationCatalogSnapshot(version, digest, cast(tuple[str, ...], references))
