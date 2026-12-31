"""绑定领域工具处理器，编译任务目录，并按资料模式、授权范围和资源配置投影模型可用操作。"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace

from pydantic import JsonValue

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import PluginToolContribution
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import TaskCallTool, TaskObservation
from app.application.agents.policy import agent_policy
from app.application.plugins.authorization import permits_tool_operation
from app.application.plugins.manager import PluginManager
from app.application.plugins.presentation import plugin_capability_items
from app.application.plugins.snapshots import RoundPluginCatalog, decode_round_catalog
from app.application.tasks.control_tool_specs import EXPAND_TOOLS, TASK_CONTROL_SPECS
from app.application.tasks.errors import TaskConflict, TaskDependencyUnavailable
from app.application.tasks.materials import AttachmentSelection, KnowledgeSelection
from app.application.tasks.models import TaskOrigin, task_identity_field
from app.application.tasks.ports import TaskToolAccess, TaskToolContext, TaskToolPort
from app.application.tasks.runtime_catalog import AGENT_TOOL_SPECS
from app.application.tools.catalog import CompiledToolCatalog


def _same_execution_contract(active: ToolSpec, frozen: ToolSpec) -> bool:
    """模型可沿用原轮说明，执行身份、参数、权限和恢复策略必须逐项相同。"""
    return active == frozen or replace(active, description=frozen.description) == frozen


class TaskToolBindings:
    """显式绑定业务处理器；内建控制与业务工具共享目录编译和调用策略。"""

    def __init__(self, tools: Iterable[TaskToolPort], *,
                 available_operations: Mapping[str, tuple[str, ...]] | None = None,
                 plugins: PluginManager | None = None,
                 plugin_tool_factory: Callable[[PluginToolContribution], TaskToolPort] | None = None,
                 contributions: tuple[PluginToolContribution, ...] = (),
                 plugin_names: tuple[tuple[str, str], ...] = (),
                 active_plugins: PluginManager | None = None,
                 _round_task_controls: tuple[ToolSpec, ...] | None = None) -> None:
        """只接收组合根提供的实现，拒绝重名、控制覆盖和不存在的操作配置。"""
        self._tools: dict[str, TaskToolPort] = {}
        definitions: list[ToolSpec] = []
        self._task_controls = TASK_CONTROL_SPECS if _round_task_controls is None else _round_task_controls
        controls = (*AGENT_TOOL_SPECS, *self._task_controls)
        reserved = {spec.tool_ref for spec in controls}
        for tool in tools:
            spec = tool.definition
            if not spec.read_only or spec.tool_ref in reserved:
                raise ValueError("业务绑定不得覆盖控制工具或注册外部写入")
            if spec.tool_ref in self._tools:
                raise ValueError("工具身份重复：" + spec.tool_ref)
            self._tools[spec.tool_ref] = tool
            definitions.append(spec)
        self._definitions = tuple(definitions)
        self._catalog = CompiledToolCatalog((*controls, *definitions))
        self._plugins, self._plugin_tool_factory = plugins, plugin_tool_factory
        self._active_plugins = plugins if plugins is not None else active_plugins
        self._plugin_contributions = contributions
        self._plugin_names = plugin_names
        self._contribution_by_ref = {item.spec.tool_ref: item for item in contributions}
        self._current_bindings: TaskToolBindings | None = None
        if (plugins is None) != (plugin_tool_factory is None):
            raise ValueError("插件目录与任务桥接工厂必须同时提供")
        self._available = dict(available_operations or {})
        for reference, operations in self._available.items():
            if reference not in self._tools or type(operations) is not tuple:
                raise ValueError("操作配置没有对应业务绑定")
            declared = {operation.operation_id for operation in self._catalog.get(reference).operations}
            if len(set(operations)) != len(operations) or set(operations) - declared:
                raise ValueError("操作配置包含未知或重复引用")

    @property
    def task_controls(self) -> tuple[ToolSpec, ...]:
        """已受理轮次实际登记的控制工具。"""
        return self._task_controls

    @property
    def definitions(self) -> tuple[ToolSpec, ...]:
        """提供已绑定领域工具的规范定义；上下文可见范围另行投影。"""
        return self.current_bindings()._definitions

    @property
    def catalog(self) -> CompiledToolCatalog:
        """实例管理读取当前目录，原轮执行使用 for_round 冻结后的独立目录。"""
        return self.current_bindings()._catalog

    def current_bindings(self) -> "TaskToolBindings":
        """取得一次同步采样的工具绑定；同一可见插件目录复用编译结果。"""
        if self._plugins is None or self._plugin_tool_factory is None:
            return self
        contributions = tuple(item for item in self._plugins.snapshot() if item.model_callable)
        names = self._plugins.display_names(item.plugin_id for item in contributions)
        if (self._current_bindings is None or contributions != self._plugin_contributions
                or names != self._plugin_names):
            current = TaskToolBindings((*self._tools.values(),
                *(self._plugin_tool_factory(item) for item in contributions)), available_operations=self._available,
                contributions=contributions, plugin_names=names, active_plugins=self._plugins)
            self._plugin_contributions, self._current_bindings = contributions, current
            self._plugin_names = names
        return self._current_bindings

    def agent_tool_refs(self) -> set[str]:
        """编辑器列出宿主已装配的内部操作，插件仅经使用者可见的插件目录提供。"""
        current = self.current_bindings()
        return {item.tool_ref for item in current._definitions
                if item.tool_ref not in current._contribution_by_ref}

    def admit_mcp_selection(self, metadata: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """新任务冻结实际工具上限；只读本地目录，不探测远端或把服务选择作为权限。"""
        selected = metadata.get("mcp_plugin_ids", [])
        if (not isinstance(selected, list) or any(not isinstance(item, str) for item in selected)
                or len(set(selected)) != len(selected)):
            raise TaskConflict("task_mcp_selection_invalid")
        selected_ids = sorted(item for item in selected if isinstance(item, str))
        current = self.current_bindings()
        candidates = tuple(item for item in current._plugin_contributions
                           if item.selection_required and item.plugin_id != "lyra_web" and item.plugin_id in selected)
        proposed: dict[str, JsonValue] = {**metadata, "mcp_plugin_ids": [item for item in selected_ids],
                                        "mcp_tool_refs": [item.spec.tool_ref for item in candidates]}
        visible = {spec.tool_ref for spec in current.definitions_for(proposed)}
        if "web_selection_v1" in metadata and (selected or "web.search" not in visible):
            raise TaskConflict("web_selection_unavailable")
        policy = agent_policy(proposed)
        if policy is not None:
            policy.require_capabilities({spec.tool_ref for spec in current._definitions}, visible)
        permitted = tuple(item for item in candidates if item.spec.tool_ref in visible)
        if set(selected) != {item.plugin_id for item in permitted}:
            raise TaskConflict("task_mcp_selection_unavailable")
        proposed["mcp_tool_refs"] = [
            item.spec.tool_ref for item in sorted(permitted, key=lambda item: item.spec.tool_ref)
        ]
        return proposed

    def capture(self, metadata: dict[str, JsonValue], *, original_catalog: str | None = None,
                added_attachments: bool = False) -> str:
        """新轮采用当前控制声明；业务工具沿原上限保留匹配实现，插件沿用原绑定。"""
        if original_catalog is not None:
            original = decode_round_catalog(original_catalog)
            controls = (*AGENT_TOOL_SPECS, *self._task_controls)
            control_refs = {spec.tool_ref for spec in controls}
            plugin_refs = {item.spec.tool_ref for item in original.plugins}
            specs = (*controls, *(spec for spec in original.tools if spec.tool_ref not in control_refs
                and (spec.tool_ref in plugin_refs or (spec.tool_ref in self._tools
                    and _same_execution_contract(self._tools[spec.tool_ref].definition, spec)))))
            if added_attachments and not any(spec.tool_ref == "attachment.read" for spec in specs):
                specs = (*specs, *self.definitions_for(metadata, tool_ref="attachment.read"))
            return (original_catalog if specs == original.tools
                    else RoundPluginCatalog(specs, original.plugins, original.plugin_names).encode())
        current = self.current_bindings()
        visible = {spec.tool_ref for spec in current.definitions_for(metadata)}
        selected = metadata.get("mcp_plugin_ids", [])
        available = {item.plugin_id for item in current._plugin_contributions
                     if item.selection_required and item.spec.tool_ref in visible}
        if isinstance(selected, list) and not set(selected) <= available:
            raise TaskConflict("task_mcp_selection_unavailable")
        specs = tuple(spec for spec in current.catalog.specs
                      if spec.tool_ref in visible or spec.tool_ref not in current._tools)
        plugins = tuple(item for item in current._plugin_contributions if item.spec.tool_ref in visible)
        selected_ids = {item.plugin_id for item in plugins}
        names = tuple(item for item in current._plugin_names if item[0] in selected_ids)
        return RoundPluginCatalog(specs, plugins, names).encode()

    def for_round(self, document: str | None) -> "TaskToolBindings":
        """恢复原轮合同，资源可借用新实例，但合同变化不得隐式执行新定义。"""
        if document is None:
            if self._plugins is not None:
                raise ValueError("round_plugin_catalog_missing")
            return self
        snapshot = decode_round_catalog(document)
        if any(not item.model_callable for item in snapshot.plugins):
            raise ValueError("round_plugin_not_model_callable")
        plugin_refs = {item.spec.tool_ref for item in snapshot.plugins}
        controls = {spec.tool_ref for spec in (*AGENT_TOOL_SPECS, *self._task_controls)}
        frozen = {spec.tool_ref: spec for spec in snapshot.tools if spec.tool_ref in controls}
        round_controls = tuple(frozen[spec.tool_ref] for spec in self._task_controls if spec.tool_ref in frozen)
        required = {spec.tool_ref for spec in self._task_controls if spec.tool_ref != EXPAND_TOOLS.tool_ref}
        # 原轮先核对内建控制合同，随后只为通过核验的插件快照创建执行桥接。
        if (
            any(frozen.get(spec.tool_ref) != spec for spec in AGENT_TOOL_SPECS)
            or not required <= frozen.keys()
            or any(not _same_execution_contract(self._catalog.get(spec.tool_ref), spec) for spec in round_controls)
        ):
            raise TaskDependencyUnavailable("round_control_contract_changed")
        if snapshot.plugins:
            if self._plugins is None or self._plugin_tool_factory is None:
                raise ValueError("round_plugin_bridge_missing")
            for contribution in snapshot.plugins:
                if contribution.spec.parameter_validation.mode == "static":
                    self._plugins.require_static_contract(contribution)
        tools: list[TaskToolPort] = []
        for spec in snapshot.tools:
            if spec.tool_ref not in controls and spec.tool_ref not in plugin_refs:
                active = self._tools.get(spec.tool_ref)
                if active is None or not _same_execution_contract(active.definition, spec):
                    raise RuntimeError("round_tool_catalog_invalid")
                tools.append(_FrozenTaskTool(spec, active))
        if self._plugin_tool_factory is not None:
            tools.extend(self._plugin_tool_factory(item) for item in snapshot.plugins)
        return TaskToolBindings(tools, contributions=snapshot.plugins, plugin_names=snapshot.plugin_names,
            active_plugins=self._active_plugins,
            _round_task_controls=round_controls,
            available_operations={
            reference: operations for reference, operations in self._available.items()
            if any(tool.definition.tool_ref == reference for tool in tools)})

    def available_operations(self, tool_ref: str) -> tuple[str, ...]:
        """返回本实例的资源配置范围，不混入请求身份或模型授权范围。"""
        configured = self._available.get(tool_ref)
        if configured is not None:
            return configured
        return tuple(op.operation_id for op in self.catalog.get(tool_ref).operations)

    def capability_groups(self, specs: tuple[ToolSpec, ...]) -> list[JsonValue]:
        """按已过滤的原轮业务工具分组；插件归属由贡献确定，代码 owner 不作为服务身份。"""
        current = self.current_bindings()
        names = dict(current._plugin_names)
        grouped: dict[str | None, list[JsonValue]] = {}
        for spec in specs:
            contribution = current._contribution_by_ref.get(spec.tool_ref)
            identity = None if contribution is None else contribution.plugin_id
            grouped.setdefault(identity, []).append(spec.tool_ref)
        return [{"kind": "workbench" if identity is None else "plugin", "plugin_id": identity,
                 "display_name": "工作台内建能力" if identity is None else names.get(identity, identity),
                 "tools": refs} for identity, refs in grouped.items()]

    def selectable_services(self, metadata: dict[str, JsonValue], *, current: TaskToolAccess) -> list[JsonValue]:
        """仅说明当前获权、可选而未选的服务；不创建处理器或扩大原轮可调用目录。"""
        selected = metadata.get("mcp_plugin_ids", [])
        if not isinstance(selected, list) or "web_selection_v1" in metadata:
            return []
        active = (self._plugin_contributions if self._active_plugins is None else self._active_plugins.snapshot())
        permissions = {operation.authorization_ref for item in active for operation in item.spec.operations}
        names = dict(self._plugin_names if self._active_plugins is None else
                     self._active_plugins.display_names(item.plugin_id for item in active))
        grouped: dict[str, list[JsonValue]] = {}
        policy = agent_policy(metadata)
        for contribution in active:
            spec = contribution.spec
            if policy is not None and not policy.allows_tool(spec.tool_ref, contribution.plugin_id):
                continue
            if (contribution.plugin_id == "lyra_web" or not contribution.model_callable
                    or not contribution.selection_required
                    or contribution.plugin_id in selected or not spec.lifecycle_allows_calls
                    or not set(contribution.required_authorization_refs) <= permissions):
                continue
            configured = self._available.get(spec.tool_ref)
            permitted = tuple(operation for operation in spec.operations
                if (configured is None or operation.operation_id in configured)
                and permits_tool_operation(spec,
                    {} if spec.selector is None else {spec.selector: operation.operation_id}, metadata,
                    current_tool_refs=tuple(current.tool_refs), current_scope_refs=tuple(current.scope_refs),
                    required_authorization_refs=contribution.required_authorization_refs))
            if not permitted:
                continue
            capabilities = grouped.setdefault(contribution.plugin_id, [])
            for item in plugin_capability_items(contribution, operations=permitted):
                description: JsonValue = {"title": item.title, "summary": item.summary}
                if description not in capabilities:
                    capabilities.append(description)
        return [{"plugin_id": identity, "display_name": names.get(identity, identity), "capabilities": capabilities}
                for identity, capabilities in grouped.items()]

    def definitions_for(self, metadata: dict[str, JsonValue], *,
                        current: TaskToolAccess | None = None, delegated: bool = False,
                        tool_ref: str | None = None, excluded_operations: frozenset[tuple[str, str]] = frozenset(),
                        ) -> tuple[ToolSpec, ...]:
        """按操作交集投影原规格；派发与重试只需复验被调用的业务工具。"""
        if self._plugins is not None:
            return self.current_bindings().definitions_for(metadata, current=current,
                delegated=delegated, tool_ref=tool_ref, excluded_operations=excluded_operations)
        selection = KnowledgeSelection.read(metadata)
        has_knowledge = selection.enabled and selection.space_ref is not None
        identity = TaskOrigin.read(metadata).identity
        allowed_refs = identity.get("tool_refs") if isinstance(identity, dict) else None
        allowed_scopes = identity.get("scope_refs") if isinstance(identity, dict) else None
        active = None if self._active_plugins is None else self._active_plugins.snapshot()
        active_tools = None if active is None else {item.spec.tool_ref for item in active}
        active_permissions = None if active is None else {
            operation.authorization_ref for item in active for operation in item.spec.operations}
        result: list[ToolSpec] = []
        candidates = self._definitions if tool_ref is None else (
            (self._catalog.get(tool_ref),) if tool_ref in self._tools else ())
        policy = agent_policy(metadata)
        for spec in candidates:
            if spec.tool_ref == "attachment.read" and not AttachmentSelection.read(metadata).directory:
                continue
            contribution = self._contribution_by_ref.get(spec.tool_ref)
            mcp_id = contribution.plugin_id if contribution is not None and contribution.selection_required else None
            if policy is not None and not policy.allows_tool(spec.tool_ref, mcp_id):
                continue
            if contribution is not None:
                selected_refs = metadata.get("mcp_tool_refs", [])
                if contribution.plugin_id == "lyra_web":
                    web = metadata.get("web_selection_v1")
                    if delegated or not isinstance(web, dict) or web.get("mode") not in ("review", "auto"):
                        continue
                    epoch = identity.get("permission_epoch") if identity else None
                    if (not isinstance(epoch, str) or not epoch
                            or current is not None and current.permission_epoch != epoch):
                        continue
                    if web["mode"] == "auto" and (
                        not isinstance(allowed_scopes, list) or "workbench.web.auto" not in allowed_scopes
                        or current is not None and "workbench.web.auto" not in current.scope_refs
                        or policy is not None and policy.web_access != "auto"
                    ):
                        continue
                    selected_refs = ["web.search"]
                if contribution.selection_required and (
                    not isinstance(selected_refs, list) or spec.tool_ref not in selected_refs
                    or active_tools is not None and spec.tool_ref not in active_tools
                    or active_permissions is not None
                    and not set(contribution.required_authorization_refs) <= active_permissions
                ):
                    continue
                if (not isinstance(allowed_refs, list) or any(
                    ref not in allowed_refs or current is not None and ref not in current.tool_refs
                    for ref in contribution.required_authorization_refs
                )):
                    continue
            if not spec.lifecycle_allows_calls:
                continue
            configured = self._available.get(spec.tool_ref)
            operations = tuple(operation for operation in spec.operations
                if (spec.tool_ref, operation.operation_id) not in excluded_operations
                and (configured is None or operation.operation_id in configured)
                and (operation.authorization != "knowledge" or has_knowledge)
                and (not delegated or operation.delegatable)
                and (not operation.required_scopes or (isinstance(allowed_scopes, list)
                     and set(operation.required_scopes).issubset(allowed_scopes)
                     and (current is None or current.scope_refs.issuperset(operation.required_scopes))))
                and (operation.authorization_ref is None or (
                    isinstance(allowed_refs, list) and operation.authorization_ref in allowed_refs
                    and (current is None or operation.authorization_ref in current.tool_refs))))
            if not operations:
                continue
            if spec.selector is not None and operations != spec.operations:
                parameters = spec.parameters
                properties = parameters["properties"]
                assert isinstance(properties, dict)
                selected = properties[spec.selector]
                assert isinstance(selected, dict)
                selected["enum"] = [operation.operation_id for operation in operations]
                spec = replace(spec, parameters_json=dumps_canonical_json(parameters), operations=operations)
            result.append(spec)
        return tuple(result)

    async def execute(self, call: TaskCallTool, context: TaskToolContext, *,
                      metadata: dict[str, JsonValue], current: TaskToolAccess,
                      delegated: bool = False) -> TaskObservation:
        """调用前以当次授权复核具体操作，包括安全重试；领域校验和返回身份仍独立核对。"""
        tool = self._tools.get(call.tool_ref)
        if tool is None:
            return TaskObservation(tool_ref=call.tool_ref, status="rejected", text="所选能力未登记。")
        spec = self.catalog.get(call.tool_ref)
        available = self._available.get(call.tool_ref)
        if available is not None and spec.selector is not None and call.arguments.get(spec.selector) not in available:
            return TaskObservation(tool_ref=call.tool_ref, status="unavailable", text="当前能力所需资源不可用。")
        visible = next(iter(self.definitions_for(metadata, current=current,
                            delegated=delegated, tool_ref=call.tool_ref)), None)
        operation = spec.selected_operation(call.arguments)
        if visible is None and operation is not None and operation.authorization == "knowledge":
            return TaskObservation(tool_ref=call.tool_ref, status="rejected", text="当前任务没有开放资料范围。")
        if visible is None or operation not in visible.operations:
            return TaskObservation(tool_ref=call.tool_ref, status="rejected", text="所选操作当前不可调用。")
        # 派发只采用已核验操作的输入。历史、补答、回执和其他工具的原件不进入插件桥。
        if call.tool_ref in self._contribution_by_ref:
            refs = metadata.get("mcp_tool_refs", [])
            if context.web is not None and call.tool_ref == "web.search":
                refs = ["web.search"]
            context = replace(context, origin=TaskOrigin.read(metadata), observations=(), source_scope=(),
                              plugin_tools=tuple(ref for ref in refs if isinstance(ref, str))
                              if isinstance(refs, list) else ())
        elif operation.authorization == "knowledge":
            knowledge = KnowledgeSelection.read(metadata)
            context = replace(context, origin=TaskOrigin.read(metadata), knowledge_scope=knowledge.scope_document,
                              space_ref=knowledge.space_ref,
                              conversation_id=task_identity_field(metadata, "conversation_id"),
                              user_message_id=task_identity_field(metadata, "user_message_id"))
        else:
            context = replace(context, execution_identity=None)
            if call.tool_ref == "attachment.read":
                files = AttachmentSelection.read(metadata)
                context = replace(context, conversation_id=task_identity_field(metadata, "conversation_id"),
                                  attachments=files.confirmed(files.approved))
        result = await tool.execute(call.arguments, context)
        if result.tool_ref != call.tool_ref:
            raise ValueError("能力返回了其他工具的观察")
        return result


class _FrozenTaskTool:
    """内置工具跨进程恢复也核对原定义，不把代码升级当作原轮合同授权。"""

    def __init__(self, definition: ToolSpec, active: TaskToolPort) -> None:
        """保存已核对的原定义与受信实现，不持有额外运行资源。"""
        self.definition, self.active = definition, active

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        """只有同一合同可以继续执行；其他情况返回可定位拒绝。"""
        if not _same_execution_contract(self.active.definition, self.definition):
            return TaskObservation(tool_ref=self.definition.tool_ref, status="unavailable",
                                   text="能力定义已经变化，请在新的对话轮次重新调用。")
        return await self.active.execute(arguments, context)
