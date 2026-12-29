"""执行器注入的持久化、业务工具、授权和答案端口。核心不导入具体业务。"""

from typing import Protocol

from agent_runtime.context import ModelRequestContext
from agent_runtime.native_model import ModelMessage, ToolCall
from agent_runtime.state import RuntimeEvent, RuntimeJob, RuntimeSnapshot, ToolResult
from agent_runtime.tool_catalog import (
    ToolArgumentIssue,
    ToolBinding,
    ToolCatalogError,
    ToolCatalogPort,
    ToolSpec,
)


class RuntimeJournalPort(Protocol):
    """快照和事件同事务核租约及版本。失权通过 RuntimeExecutionInterrupted 派生异常中止根执行。"""

    async def save(self, snapshot: RuntimeSnapshot, event: RuntimeEvent) -> None:
        """确认快照和事件已提交。异常会中止本轮执行，恢复前须重新读取可信状态。"""


class RuntimeToolsPort(Protocol):
    """工具所有者提供描述、实现和真实重试能力。失权、依赖不可用或截止耗尽以中立中断交给根所有者。"""

    def definitions(self, job: RuntimeJob) -> tuple[ToolSpec, ...]:
        """按稳定顺序返回当前任务获准的已登记工具或其操作子集。引擎另行提供编排工具。"""

    def request_context(self, job: RuntimeJob, definitions: tuple[ToolSpec, ...]) -> ModelRequestContext:
        """用本次已选规格构造请求上下文，工具列表为空时仍可提供当次事实。"""

    @property
    def catalog(self) -> ToolCatalogPort:
        """返回执行使用的已编译完整目录。工具定义须与全部处理器绑定对应。"""

    @property
    def bindings(self) -> tuple[ToolBinding[RuntimeJob, ToolCall, ToolResult], ...]:
        """绑定本任务的业务及任务控制处理器，不含核心编排处理器。"""

    def invalid_arguments(self, job: RuntimeJob, call: ToolCall,
                          issues: tuple[ToolArgumentIssue, ...]) -> ToolResult:
        """用所属领域的反馈合同表达参数错误，不回显受保护参数。"""

    def unavailable_call(self, job: RuntimeJob, call: ToolCall) -> ToolResult:
        """登记未获准的调用选择为拒绝，不公开隐藏的参数合同。"""

    def catalog_unavailable(self, job: RuntimeJob, call: ToolCall, error: ToolCatalogError) -> ToolResult:
        """用所属领域的不可用结果表达合同执行失败，不要求模型修改业务输入。"""

    async def finalize(self, job: RuntimeJob, message: ModelMessage) -> ToolResult:
        """返回终态和收据，或给出非空的修订反馈供模型继续作答。"""

    async def receive_content(self, job: RuntimeJob, text: str) -> None:
        """接收模型生成中的普通正文分片，业务端口按任务及声明状态决定是否核权、缓冲和发布。"""

    def child_messages(self, goal: str, role: str) -> tuple[ModelMessage, ...]:
        """为独立子目标建立明确上下文，不复制父任务隐藏状态。"""


class RuntimeAuthorizationPort(Protocol):
    """每次模型读取、工具执行和结果交付均重新授权。"""

    async def check(self, job: RuntimeJob) -> None:
        """拒绝、核验依赖不可用或截止耗尽时抛出 RuntimeExecutionInterrupted 派生异常。"""
