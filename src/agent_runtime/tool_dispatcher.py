"""全部模型工具共用的登记、参数准入及派发。不解释领域权限或持久化数据。"""

from collections.abc import Awaitable, Callable, Iterable

from agent_runtime.errors import ModelResponseInvalid
from agent_runtime.native_model import ModelRequest, StructuredModelRequest, ToolCall, read_json_object
from agent_runtime.state import CallRecord, RuntimeJob, ToolResult
from agent_runtime.tool_catalog import (
    ToolArgumentIssue,
    ToolBinding,
    ToolCatalogError,
    ToolCatalogPort,
    ToolSpec,
    validate_tool_bindings,
)
from agent_runtime.tool_specs import AGENT_TOOL_SPECS


def plan_calls(job: RuntimeJob, request: ModelRequest, calls: tuple[ToolCall, ...],
               selected: tuple[ToolSpec, ...]) -> tuple[CallRecord, ...]:
    """冻结原轮允许的操作与重试资格。临时观测和折叠历史的编号均不可重复使用。"""
    if not calls:
        return ()
    if job.response_context_json is not None or isinstance(request, StructuredModelRequest):
        raise ModelResponseInvalid(ModelResponseInvalid.reason)
    references = {call.call_ref for call in calls}
    for messages in (job.messages, request.provider_messages()):
        if any(call.call_ref in references for message in messages for call in message.tool_calls):
            raise ModelResponseInvalid(ModelResponseInvalid.reason)

    specs = {spec.tool_ref: spec for spec in selected}
    records = []
    for call in calls:
        spec = specs.get(call.tool_ref)
        operation = spec.selected_operation(read_json_object(call.arguments_json)) if spec is not None else None
        records.append(CallRecord(call, operation_id=operation.operation_id if operation else None,
                                  retry_safe=operation is not None and operation.recovery == "safe_retry"))
    return tuple(records)


class ToolDispatcher:
    """使用宿主提供的编译目录和任务绑定，校验调用后派发。"""

    def __init__(self, catalog: ToolCatalogPort,
                 bindings: Iterable[ToolBinding[RuntimeJob, ToolCall, ToolResult]], *,
                 select: Callable[[RuntimeJob, CallRecord], Awaitable[ToolSpec | None]],
                 invalid_arguments: Callable[[RuntimeJob, ToolCall, tuple[ToolArgumentIssue, ...]], ToolResult],
                 unavailable_call: Callable[[RuntimeJob, ToolCall], ToolResult],
                 catalog_unavailable: Callable[[RuntimeJob, ToolCall, ToolCatalogError], ToolResult],
                 ) -> None:
        """目录与处理器必须完全对应，避免自动覆盖或隐式回退到未登记实现。"""
        self.catalog, self.invalid_arguments, self.catalog_unavailable = catalog, invalid_arguments, catalog_unavailable
        self.select, self.unavailable_call = select, unavailable_call
        bound = tuple(bindings)
        validate_tool_bindings((spec.tool_ref for spec in catalog.specs), (binding.tool_ref for binding in bound))
        self._bindings = {binding.tool_ref: binding for binding in bound}

    async def execute(self, job: RuntimeJob, record: CallRecord) -> ToolResult:
        """先核对原计划与当前授权，再验证参数。异步校验结束后再次核权。"""
        call = record.call
        selected = await self.select(job, record)
        binding = self._bindings.get(call.tool_ref)
        if binding is None or selected is None:
            return self.unavailable_call(job, call)
        spec = self.catalog.get(call.tool_ref)
        operation = spec.selected_operation(read_json_object(call.arguments_json))
        if operation is not None and (
            operation.operation_id != record.operation_id or operation not in selected.operations
        ):
            return self.unavailable_call(job, call)
        validation: ToolCatalogError | tuple[ToolArgumentIssue, ...]
        try:
            validation = await self.catalog.argument_issues(call.tool_ref, call.arguments_json)
        except ToolCatalogError as error:
            validation = error
        if await self.select(job, record) != selected:
            return self.unavailable_call(job, call)
        if isinstance(validation, ToolCatalogError):
            if spec in AGENT_TOOL_SPECS:
                return ToolResult("当前编排工具无法完成校验，请使用其他可用工具。", rejected=True)
            return self.catalog_unavailable(job, call, validation)
        if validation:
            return self.invalid_arguments(job, call, validation)
        if operation is None:
            return self.unavailable_call(job, call)
        return await binding.execute(job, call)
