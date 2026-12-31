"""协作受理和规划派发共用的会话、智能体及来源授权。"""

from dataclasses import dataclass
from uuid import uuid4

from app.application.agents.directory import AgentError
from app.application.agents.policy import bind_agent
from app.application.collaboration.inputs import check_source
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.service import ConversationService
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_owner
from app.application.tasks.errors import TaskDependencyUnavailable
from app.application.tasks.service import TaskService
from app.schemas.agents import AgentChoice, AgentIdentity
from app.schemas.collaboration import CollaborationNode, CollaborationStep
from app.schemas.context import TrustedContext
from app.schemas.conversation import WorkbenchMessageCreate


class CollaborationStepError(AgentError):
    """记录失败位置。角色引用仅用于匹配用户指定的参与者，不传给客户端。"""

    def __init__(self, error: AgentError, step_number: int, agent: AgentChoice) -> None:
        """序号按提交的完整步骤列表计算，保留原拒绝原因及状态码。"""
        super().__init__(error.reason, error.status)
        self.step_number = step_number
        self.agent = agent


@dataclass(frozen=True, slots=True)
class CollaborationAccess:
    """同一工作台内，规划提案和手动分工共享访问校验。"""

    conversations: ConversationService
    tasks: TaskService
    authorization: TaskKnowledgeAuthorization

    async def context(self, trusted: TrustedContext, conversation: str) -> TrustedContext:
        """会话裁剪发生在目录、文件及任何引用查找之前。"""
        if trusted.identity_source != "workbench":
            raise AgentError("collaboration_unavailable", 403)
        return await self.conversations.prepare_message_execution(conversation, trusted_context=trusted)

    async def validate_steps(
        self, context: TrustedContext, conversation: str, mode: str, steps: list[CollaborationStep],
        *, affected: set[str] | None = None,
    ) -> list[CollaborationNode]:
        """按计划顺序核验分工。重试或调整时只复核受影响的步骤，位置仍按完整计划计数。"""
        nodes = []
        for number, step in enumerate(steps, 1):
            if affected is not None and step.key not in affected:
                continue
            try:
                agent = await self._validate_step(context, conversation, mode, step)
            except AgentError as error:
                raise CollaborationStepError(error, number, step.agent) from error
            nodes.append(CollaborationNode(key=step.key, agent=agent))
        return nodes

    async def _validate_step(self, context: TrustedContext, conversation: str,
                             mode: str, step: CollaborationStep) -> AgentIdentity:
        """检查执行入口和允许协作模式，资料与模型的实际使用受已有入口二次约束。"""
        request = WorkbenchMessageCreate(
            message_text=step.goal, agent=step.agent, attachment_refs=step.attachment_refs, knowledge=step.knowledge,
            model_profile=step.model_profile, mcp=step.mcp, idempotency_key_ref="validate_" + uuid4().hex,
        )
        policy = await bind_agent(self.conversations.agent_directory, context, request)
        if policy is None or policy.collaboration == "off" or mode == "auto" and policy.collaboration != "auto":
            raise AgentError("collaboration_agent_denied", 403)
        policy.restrict_knowledge(step.knowledge)
        if "knowledge" in policy.capabilities and self.authorization.runtime is None:
            raise AgentError("agent_knowledge_unavailable", 503)
        for ref in step.attachment_refs:
            try:
                file = await self.conversations.attachments.get(context, conversation, ref)
            except ConversationServiceError as error:
                raise AgentError("collaboration_attachment_unavailable", 403) from error
            if file.state not in {"ready", "attached"}:
                raise AgentError("collaboration_attachment_unavailable", 409)
        try:
            for source in step.sources:
                await check_source(self.tasks, task_owner(context), conversation, source)
        except TaskDependencyUnavailable as error:
            raise AgentError("collaboration_source_unavailable", 503) from error
        return policy.identity
