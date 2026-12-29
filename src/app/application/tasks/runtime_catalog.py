"""把平台的授权目录投影为执行器可调度的操作。授权与参数校验仍由平台负责。"""

from dataclasses import replace

from agent_contracts.runtime import tool_catalog as host
from agent_runtime import tool_catalog as runtime
from agent_runtime.tool_specs import AGENT_TOOL_SPECS as RUNTIME_CONTROLS

# 调度器按持久执行身份复用委派。宿主另外记录每种内部控制的授权与执行方式。
_CONTROL_POLICY = {
    "agent.delegate": host.ToolOperation("execute", effect="runtime_control", recovery="safe_retry", execution="spawn"),
    "agent.read": host.ToolOperation("execute", effect="runtime_control", recovery="safe_retry", authorization="child"),
    "agent.wait": host.ToolOperation(
        "execute", effect="runtime_control", recovery="safe_retry", authorization="child", execution="wait",
    ),
    "agent.read_context": host.ToolOperation(
        "execute", effect="runtime_control", recovery="safe_retry", authorization="context", execution="inline",
    ),
}
AGENT_TOOL_SPECS = tuple(
    host.ToolSpec(
        tool_ref=spec.tool_ref, owner="agent_runtime.tool_specs", category="agent_control",
        description=spec.description, parameters_json=spec.parameters_json, result_contract="runtime_result",
        operations=(_CONTROL_POLICY[spec.tool_ref],),
    ) for spec in RUNTIME_CONTROLS
)


def runtime_spec(spec: host.ToolSpec) -> runtime.ToolSpec:
    """只传递执行器可解释的调度字段，保持原参数和已经收窄的操作范围。"""
    return runtime.ToolSpec(
        tool_ref=spec.tool_ref, description=spec.description, owner=spec.owner, category=spec.category,
        parameters_json=spec.parameters_json, selector=spec.selector, lifecycle=spec.lifecycle,
        operations=tuple(runtime.ToolOperation(
            item.operation_id, effect=item.effect, recovery=item.recovery, delegatable=item.delegatable,
            required_scopes=item.required_scopes, resources=item.resources, risk=item.risk,
        ) for item in spec.operations),
    )


class RuntimeCatalog:
    """绑定原轮的完整目录，调度范围以每次授权后提供的操作子集为准。"""

    def __init__(self, catalog: host.ToolCatalogPort) -> None:
        self._host = catalog
        controls = {item.tool_ref: item for item in RUNTIME_CONTROLS}
        self._by_ref = {spec.tool_ref: controls.get(spec.tool_ref) or runtime_spec(spec) for spec in catalog.specs}

    def project(self, spec: host.ToolSpec) -> runtime.ToolSpec:
        """复用已编译规格，仅在授权缩小了操作集合时重新投影。"""
        if self._host.get(spec.tool_ref) is spec:
            return self.get(spec.tool_ref)
        return runtime_spec(spec)

    @property
    def specs(self) -> tuple[runtime.ToolSpec, ...]:
        """调度器用此目录核对每个处理器绑定。"""
        return tuple(self._by_ref.values())

    def get(self, tool_ref: str) -> runtime.ToolSpec:
        """读取已编译的调度合同。"""
        return self._by_ref[tool_ref]

    def host_spec(self, item: runtime.ToolSpec) -> host.ToolSpec:
        """将调度器选中的操作投回业务合同，不扩大可见的枚举范围。"""
        original = self._host.get(item.tool_ref)
        if self.get(item.tool_ref) == item:
            return original
        allowed = {op.operation_id for op in item.operations}
        return replace(original, parameters_json=item.parameters_json,
                       operations=tuple(op for op in original.operations if op.operation_id in allowed))

    async def argument_issues(self, tool_ref: str, arguments_json: str) -> tuple[runtime.ToolArgumentIssue, ...]:
        """复用平台 Schema 和插件约束，转换结构化错误且不泄露参数。"""
        try:
            issues = await self._host.argument_issues(tool_ref, arguments_json)
        except host.ToolCatalogError as exc:
            raise runtime.ToolCatalogError(exc.reference, exc.code, str(exc)) from exc
        return tuple(runtime.ToolArgumentIssue(
            issue.path, issue.rule, issue.actual_type, issue.expected_types, issue.bounds,
        ) for issue in issues)
