"""平台工具授权目录。操作声明仅用于筛选，账号权限独立于插件配置。"""

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from agent_contracts.foundation.references import is_wire_digest_reference, is_wire_safe_reference
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.release_identity import TOOL_CATALOG_VERSION
from agent_contracts.runtime.tool_catalog import ToolSpec


@dataclass(frozen=True, slots=True)
class AuthorizationCatalogSnapshot:
    """将工具引用和各项必要权限冻结在同一份目录快照中。"""

    tool_catalog_version: str
    tool_catalog_hash: str
    supported_tool_refs: tuple[str, ...]
    required_scope_refs: tuple[str, ...] = ()
    bindings: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def __post_init__(self) -> None:
        """拒绝不规范引用、摘要和可变集合，保持同一版本的权限声明稳定。"""
        if not is_wire_safe_reference(self.tool_catalog_version, maximum=128):
            raise ValueError("authorization_catalog_version_invalid")
        if not is_wire_digest_reference(self.tool_catalog_hash):
            raise ValueError("authorization_catalog_hash_invalid")
        for values in (self.supported_tool_refs, self.required_scope_refs):
            if (not isinstance(values, tuple) or len(values) > 256
                    or any(not is_wire_safe_reference(item, maximum=256) for item in values)
                    or values != tuple(sorted(set(values)))):
                raise ValueError("authorization_catalog_references_invalid")
        if not isinstance(self.bindings, tuple) or tuple(ref for ref, _ in self.bindings) != self.supported_tool_refs:
            raise ValueError("authorization_catalog_bindings_invalid")
        if any(not isinstance(scopes, tuple) or not scopes or not set(scopes) <= set(self.required_scope_refs)
               for _, scopes in self.bindings):
            raise ValueError("authorization_catalog_bindings_invalid")

    def visible_tools(self, granted: frozenset[str]) -> tuple[str, ...]:
        """仅投影当前主体已经具备全部必要权限的工具，不把工具需求授予主体。"""
        return tuple(ref for ref, required in self.bindings if granted.issuperset(required))


type AuthorizationCatalogProvider = Callable[[], AuthorizationCatalogSnapshot]


class AuthorizationCatalogState:
    """实例共享的配置支持目录；所有贡献先校验再原子替换，不读取插件资源。"""

    def __init__(self, base_specs: tuple[ToolSpec, ...] = (), *,
                 base_plugin_specs: Mapping[str, tuple[ToolSpec, ...]] | None = None) -> None:
        """固定内置业务授权引用及其插件归属；插件配置分别拥有各自映射。"""
        self._base: dict[str, tuple[str, ...]] = {}
        self._base_plugin_refs: dict[str, set[str]] = {}
        for owner_id in base_plugin_specs or {}:
            if not is_wire_safe_reference(owner_id, maximum=96):
                raise ValueError("authorization_catalog_plugin_invalid")
        owned_specs = ((plugin_id, spec) for plugin_id, specs in (base_plugin_specs or {}).items() for spec in specs)
        for plugin_id, spec in (*((None, spec) for spec in base_specs), *owned_specs):
            for operation in spec.operations:
                if operation.authorization_ref is not None:
                    scopes = tuple(sorted(operation.required_scopes))
                    if not scopes or (operation.authorization_ref in self._base
                                      and self._base[operation.authorization_ref] != scopes):
                        raise ValueError("authorization_catalog_scope_conflict")
                    self._base[operation.authorization_ref] = scopes
                    if plugin_id is not None:
                        self._base_plugin_refs.setdefault(plugin_id, set()).add(operation.authorization_ref)
        self._plugins: dict[str, dict[str, tuple[str, ...]]] = {}
        self._snapshot = self._build(self._plugins)

    def snapshot(self) -> AuthorizationCatalogSnapshot:
        """同步读取一个不可变对象，配置更新不会修改已取得的快照。"""
        return self._snapshot

    @property
    def base_permission_refs(self) -> tuple[str, ...]:
        """返回组合根初始登记的业务授权集；配置增加支持引用不意味着本地账户获得授权。"""
        return tuple(sorted(self._base))

    def replace_plugin_permissions(self, plugin_id: str, permissions: Mapping[str, tuple[str, ...]]) -> None:
        """只采用宿主纯校验后的本地权限映射，禁用配置仍保留其支持引用。"""
        if not is_wire_safe_reference(plugin_id, maximum=96):
            raise ValueError("authorization_catalog_plugin_invalid")
        checked: dict[str, tuple[str, ...]] = {}
        for reference, scopes in permissions.items():
            if (not is_wire_safe_reference(reference, maximum=256) or not isinstance(scopes, tuple) or not scopes
                    or len(scopes) != len(set(scopes))
                    or any(not is_wire_safe_reference(scope, maximum=256) for scope in scopes)):
                raise ValueError("authorization_catalog_permission_invalid")
            checked[reference] = tuple(sorted(set(scopes)))
        proposed = {**self._plugins, plugin_id: checked}
        snapshot = self._build(proposed)
        self._plugins, self._snapshot = proposed, snapshot

    def require_plugin_permissions(self, plugin_id: str, spec: ToolSpec) -> None:
        """操作必须匹配宿主登记给该插件的内置或配置权限，声明本身不授予权限。"""
        local = self._plugins.get(plugin_id, {})
        for operation in spec.operations:
            reference = operation.authorization_ref
            registered = local.get(reference) if reference is not None else None
            if (registered is None and reference is not None
                    and reference in self._base_plugin_refs.get(plugin_id, set())):
                registered = self._base.get(reference)
            if (operation.authorization != "scoped" or not operation.required_scopes
                    or registered != tuple(sorted(operation.required_scopes))):
                raise ValueError("authorization_catalog_plugin_operation_unregistered")

    def _build(self, plugins: Mapping[str, Mapping[str, tuple[str, ...]]]) -> AuthorizationCatalogSnapshot:
        """摘要仅覆盖排序引用与所需 Scope；不包含目标、展示文案或运行状态。"""
        combined = dict(self._base)
        for permissions in plugins.values():
            for reference, scopes in permissions.items():
                if reference in combined and combined[reference] != scopes:
                    raise ValueError("authorization_catalog_scope_conflict")
                combined[reference] = scopes
        entries = [{"authorization_ref": reference, "required_scopes": sorted(combined[reference])}
                   for reference in sorted(combined)]
        canonical = dumps_canonical_json({"version": TOOL_CATALOG_VERSION, "permissions": entries})
        return AuthorizationCatalogSnapshot(tool_catalog_version=TOOL_CATALOG_VERSION,
            tool_catalog_hash=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            supported_tool_refs=tuple(sorted(combined)),
            required_scope_refs=tuple(sorted({scope for scopes in combined.values() for scope in scopes})),
            bindings=tuple(sorted(combined.items())))
