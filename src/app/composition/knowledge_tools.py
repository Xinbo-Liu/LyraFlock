"""组合根连接知识域工具实现与应用执行身份适配器。"""

from agent_contracts.knowledge.tooling import KnowledgeToolRuntime
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.tasks.knowledge_access import TaskKnowledgeSnapshotPort
from app.application.tasks.knowledge_adapter import KnowledgeTaskAdapter
from app.application.tasks.ports import TaskToolPort
from knowledge_base.application.agent_tools.tools import KnowledgeAgentTool, KnowledgeToolKind


def build_knowledge_task_tool(
    kind: KnowledgeToolKind, runtime: KnowledgeConversationRuntime, authorization: TaskKnowledgeSnapshotPort
) -> KnowledgeTaskAdapter:
    """只在装配边界构造知识实现，应用任务与知识实现均不反向导入组合根。"""
    tool = KnowledgeAgentTool(
        kind,
        KnowledgeToolRuntime(
            query=runtime.query,
            analysis=runtime.analysis,
            clock=runtime.clock,
            new_uuidv7=runtime.new_uuidv7,
        ),
    )
    return KnowledgeTaskAdapter(tool, authorization)


def build_knowledge_task_tools(
    runtime: KnowledgeConversationRuntime | None, authorization: TaskKnowledgeSnapshotPort
) -> tuple[TaskToolPort, ...]:
    """有实际知识依赖才登记目录、检索和阅读三个只读能力。"""
    if runtime is None:
        return ()
    kinds: tuple[KnowledgeToolKind, ...] = ("catalog", "search", "read")
    return tuple(build_knowledge_task_tool(kind, runtime, authorization) for kind in kinds)
