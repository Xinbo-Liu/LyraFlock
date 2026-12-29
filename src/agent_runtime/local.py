"""显式选用的本地适配器。只处理可信输入，无持久化和访问控制保障。"""

import json
from collections.abc import Callable

from agent_runtime.catalog import FlatToolCatalog
from agent_runtime.context import ModelRequestContext
from agent_runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_runtime.state import JobStatus, RuntimeEvent, RuntimeJob, RuntimeSnapshot, ToolResult
from agent_runtime.tool_catalog import ToolArgumentIssue, ToolBinding, ToolCatalogError, ToolSpec
from agent_runtime.tool_specs import AGENT_TOOL_SPECS


class ScriptedModel:
    """用纯函数替代模型服务，输入为引擎实际构造的请求。"""

    def __init__(self, produce: Callable[[ModelRequest], ModelTurn]) -> None:
        self.produce = produce

    def validate_request(self, request: ModelRequest) -> None:
        """本地脚本没有额外的模型容量限制。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        return self.produce(request)


class MemoryJournal:
    """只保留最新快照，进程退出后丢失。"""

    latest: RuntimeSnapshot | None = None

    async def save(self, snapshot: RuntimeSnapshot, event: RuntimeEvent) -> None:
        self.latest = snapshot


class AllowAllAccess:
    """无条件放行。仅适合本地可信输入，不对受保护资源实施访问控制。"""

    async def check(self, job: RuntimeJob) -> None:
        """允许当前任务继续。"""


class LocalTools:
    """注册本地工具并接收最终文本。新增工具时实现 execute。"""

    def __init__(self, *specs: ToolSpec) -> None:
        self.specs = specs
        self.catalog = FlatToolCatalog((*AGENT_TOOL_SPECS, *specs))
        self.bindings = tuple(ToolBinding(spec.tool_ref, self.execute) for spec in specs)

    def definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
        return self.specs

    def request_context(self, job: RuntimeJob, definitions: tuple[ToolSpec, ...]) -> ModelRequestContext:
        return ModelRequestContext()

    async def execute(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        raise NotImplementedError(call.tool_ref)

    def invalid_arguments(self, job: RuntimeJob, call: ToolCall, issues: tuple[ToolArgumentIssue, ...]) -> ToolResult:
        return ToolResult("Invalid arguments", rejected=True)

    def unavailable_call(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        return ToolResult("Tool unavailable", rejected=True)

    def catalog_unavailable(self, job: RuntimeJob, call: ToolCall, error: ToolCatalogError) -> ToolResult:
        return ToolResult("Catalog unavailable", rejected=True)

    async def receive_content(self, job: RuntimeJob, text: str) -> None:
        """只交付完整回答，忽略流式片段。"""

    async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
        answer = message.content_text
        return ToolResult(answer, outcome=JobStatus.COMPLETED, outcome_json=json.dumps({"answer": answer}))

    def child_messages(self, goal: str, role: str) -> tuple[ModelMessage, ...]:
        return (ModelMessage(role=MessageRole.USER, content_text=goal),)
