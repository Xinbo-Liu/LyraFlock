"""插件操作权限的宿主裁决；只比较原轮上限与当前可信范围，不查询业务服务或启停状态。"""

from collections.abc import Mapping

from agent_contracts.runtime.tool_catalog import ToolSpec


def permits_tool_operation(spec: ToolSpec, arguments: Mapping[str, object], metadata: Mapping[str, object], *,
                           current_tool_refs: tuple[str, ...], current_scope_refs: tuple[str, ...],
                           required_authorization_refs: tuple[str, ...] = ()) -> bool:
    """原轮和当前身份都需满足 Scope 与工具叶引用；缺失身份一律拒绝。"""
    operation = spec.selected_operation(arguments)
    identity = metadata.get("identity_ref")
    if operation is None or not isinstance(identity, dict):
        return False
    original_tools, original_scopes = identity.get("tool_refs"), identity.get("scope_refs")
    if not isinstance(original_tools, list) or not isinstance(original_scopes, list):
        return False
    if any(ref not in original_tools or ref not in current_tool_refs for ref in required_authorization_refs):
        return False
    if any(scope not in original_scopes or scope not in current_scope_refs for scope in operation.required_scopes):
        return False
    reference = operation.authorization_ref
    return reference is None or (reference in original_tools and reference in current_tool_refs)
