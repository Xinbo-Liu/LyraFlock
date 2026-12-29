"""消息选择冻结实际工具上限，权限依赖和历史合同不能被目录更新绕过。"""

import json
from dataclasses import dataclass, replace

import pytest
from pydantic import JsonValue, ValidationError

from agent_contracts.plugins.models import PluginToolContribution
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import TaskObservation
from app.application.conversation.idempotency import message_idempotency_request_hash
from app.application.plugins.authorization import permits_tool_operation
from app.application.plugins.snapshots import RoundPluginCatalog, decode_round_catalog
from app.application.tasks.errors import TaskConflict
from app.application.tasks.ports import TaskToolAccess, TaskToolContext
from app.application.tasks.tools import TaskToolBindings
from app.schemas.conversation import ConversationMessageCreate
from app.schemas.message_mcp import ConversationMessageMcp
from tests.plugin_test_support import Runtime, configuration


@dataclass(frozen=True)
class _Tool:
    """目录投影测试不应派发业务调用。"""

    definition: ToolSpec

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        """一旦选择或快照阶段发生执行，直接暴露边界错误。"""
        raise AssertionError("选择工具不能发起调用")


def _contribution(reference: str = "sample.query", *, dependencies: tuple[str, ...] = ()) -> PluginToolContribution:
    """使用真实工具声明合同构造两个可独立授权的操作。"""
    original = Runtime(configuration()).contributions[0]
    operation = replace(original.spec.operations[0], authorization_ref=reference)
    return replace(original, selection_required=True, required_authorization_refs=dependencies,
                   spec=replace(original.spec, tool_ref=reference, operations=(operation,)))


def _bindings(*items: PluginToolContribution) -> TaskToolBindings:
    """绑定声明和处理器，不创建网络资源。"""
    return TaskToolBindings(tuple(_Tool(item.spec) for item in items), contributions=items)


def _metadata(*refs: str, selected: bool = True) -> dict[str, JsonValue]:
    """选择与授权是两个独立输入，不能从一个推导另一个。"""
    return {"identity_ref": {"tool_refs": list(refs), "scope_refs": ["ai.conversations.write"]},
            "mcp_plugin_ids": ["sample"] if selected else []}


def test_message_service_set_preserves_old_empty_request_identity() -> None:
    """服务顺序不影响重试，空选择保持旧摘要，换服务必须改变身份。"""
    plain = ConversationMessageCreate(message_text="查询")
    empty = ConversationMessageCreate(message_text="查询", mcp=ConversationMessageMcp())
    selected = ConversationMessageCreate(message_text="查询", mcp=ConversationMessageMcp(plugin_ids=["b", "a"]))
    reordered = selected.model_copy(update={"mcp": ConversationMessageMcp(plugin_ids=["a", "b"])})
    assert message_idempotency_request_hash(plain) == message_idempotency_request_hash(empty)
    assert message_idempotency_request_hash(selected) == message_idempotency_request_hash(reordered)
    assert message_idempotency_request_hash(plain) != message_idempotency_request_hash(selected)
    with pytest.raises(ValidationError):
        ConversationMessageMcp(plugin_ids=["a", "a"])


def test_selection_is_required_and_frozen_before_catalog_expansion() -> None:
    """原任务只看到受理时实际工具，后续加入工具不能借已有服务选择扩权。"""
    first, second = _contribution(), _contribution("sample.other")
    original = _bindings(first)
    unselected = original.admit_mcp_selection(_metadata("sample.query", selected=False))
    assert original.definitions_for(unselected) == ()
    selected = original.admit_mcp_selection(_metadata("sample.query", "sample.other"))
    assert selected["mcp_tool_refs"] == ["sample.query"]
    snapshot = decode_round_catalog(original.capture(selected))
    assert snapshot.plugins == (first,)
    assert [spec.tool_ref for spec in _bindings(first, second).definitions_for(selected)] == ["sample.query"]


@pytest.mark.parametrize("change", ("expanded", "rebound", "disabled"))
def test_continuation_preserves_original_plugin_contract_despite_current_configuration(change: str) -> None:
    """新轮采用当前控制声明，插件扩展、换绑或停用均不能替换原执行合同。"""
    first = _contribution()
    original = _bindings(first)
    selected = original.admit_mcp_selection(_metadata("sample.query", "sample.other"))
    snapshot = decode_round_catalog(original.capture(selected))
    snapshot = replace(snapshot, tools=tuple(
        replace(spec, contract_version=spec.contract_version + 1) if spec.tool_ref == "task.prepare_answer" else spec
        for spec in snapshot.tools))
    document = snapshot.encode()
    current = (_bindings(first, _contribution("sample.other")) if change == "expanded" else
               _bindings(replace(first, binding_identity='{"replacement":true}')) if change == "rebound" else
               _bindings())
    continued = decode_round_catalog(current.capture(selected, original_catalog=document))
    assert continued.plugins == snapshot.plugins and continued.plugin_names == snapshot.plugin_names
    assert continued.tool(first.spec.tool_ref) == first.spec
    assert "sample.other" not in {spec.tool_ref for spec in continued.tools}
    assert continued.tool("task.prepare_answer") == current.catalog.get("task.prepare_answer")


@pytest.mark.parametrize("refs", [(), ("unrelated.read",)])
def test_selected_service_without_authorized_tools_is_rejected(refs: tuple[str, ...]) -> None:
    """不可用或无权的选择不静默退化为普通聊天。"""
    with pytest.raises(TaskConflict, match="task_mcp_selection_unavailable"):
        _bindings(_contribution()).admit_mcp_selection(_metadata(*refs))


def test_dependency_is_checked_against_original_and_current_permissions() -> None:
    """兜底授权不能替代主工具授权；撤销依赖后当前调用和原结果访问均不可采用。"""
    main = _contribution()
    fallback = _contribution("sample.fallback", dependencies=("sample.query",))
    bindings = _bindings(main, fallback)
    with pytest.raises(TaskConflict, match="task_mcp_selection_unavailable"):
        bindings.admit_mcp_selection(_metadata("sample.fallback"))
    permitted = bindings.admit_mcp_selection(_metadata("sample.query", "sample.fallback"))
    assert len(bindings.definitions_for(permitted)) == 2
    assert not permits_tool_operation(fallback.spec, {}, permitted,
        current_tool_refs=("sample.fallback",), current_scope_refs=("ai.conversations.write",),
        required_authorization_refs=fallback.required_authorization_refs)


@pytest.mark.parametrize("denied", ("original_tool", "current_tool", "original_scope", "current_scope", "dependency"))
def test_unselected_service_disclosure_requires_original_and_current_access(denied: str) -> None:
    """未选服务的公开说明同样受原始授权、当次授权和实际依赖约束。"""
    main = _contribution(dependencies=("sample.dependency",))
    dependency = replace(_contribution("sample.dependency"), model_callable=False, selection_required=False)
    bindings = _bindings(main, dependency)
    metadata = _metadata("sample.query", "sample.dependency", selected=False)
    current = TaskToolAccess(frozenset({"sample.query", "sample.dependency"}), frozenset({"ai.conversations.write"}))
    assert len(bindings.selectable_services(metadata, current=current)) == 1
    if denied.startswith("original"):
        metadata["identity_ref"] = {"tool_refs": [] if denied == "original_tool" else list(current.tool_refs),
                                    "scope_refs": [] if denied == "original_scope" else list(current.scope_refs)}
    elif denied == "current_tool":
        current = replace(current, tool_refs=frozenset())
    elif denied == "current_scope":
        current = replace(current, scope_refs=frozenset())
    else:
        bindings = _bindings(main)
    assert bindings.selectable_services(metadata, current=current) == []
    assert main.spec.tool_ref not in {spec.tool_ref for spec in bindings.definitions_for(metadata, current=current)}


def test_round_snapshot_requires_explicit_selection_requirement() -> None:
    """选择声明须随原轮合同完整保存，缺失不能默认恢复成不需选择。"""
    contribution = _contribution()
    document = json.loads(RoundPluginCatalog((contribution.spec,), (contribution,)).encode())
    document["plugins"][0].pop("selection_required")
    with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
        decode_round_catalog(json.dumps(document))
