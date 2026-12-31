"""协作受理和规划派发共用的会话、智能体及来源授权。"""

from dataclasses import dataclass
from uuid import uuid4

from app.application.agents.directory import AgentError
from app.application.agents.policy import AgentPolicy, bind_agent
from app.application.collaboration.inputs import check_source, source_entry
from app.application.collaboration.models import GroupRecord
from app.application.conversation.contracts import AsyncConversationQueryPort
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.knowledge_selection import resolve_knowledge_selection
from app.application.conversation.service import ConversationService
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_owner
from app.application.tasks.errors import TaskDependencyUnavailable
from app.application.tasks.service import TaskService
from app.schemas.agents import AgentIdentity
from app.schemas.collaboration import CollaborationDraft, CollaborationStep
from app.schemas.context import TrustedContext
from app.schemas.conversation import WorkbenchMessageCreate
from app.schemas.message_knowledge import attachment_knowledge_selection


@dataclass(frozen=True, slots=True)
class CollaborationAccess:
    """同一工作台内，规划提案和手动分工共享访问校验。"""

    conversations: ConversationService
    tasks: TaskService
    authorization: TaskKnowledgeAuthorization
    queries: AsyncConversationQueryPort

    async def context(self, trusted: TrustedContext, conversation: str) -> TrustedContext:
        """会话裁剪发生在目录、文件及任何引用查找之前。"""
        if trusted.identity_source != "workbench":
            raise AgentError("collaboration_unavailable", 403)
        return await self.conversations.prepare_message_execution(conversation, trusted_context=trusted)

    async def validate_step(self, context: TrustedContext, conversation: str,
                            mode: str, step: CollaborationStep) -> AgentIdentity:
        """组记录只保存校验后的角色身份，不保存策略或凭据。"""
        return (await self._step_policy(context, conversation, mode, step)).identity

    async def _step_policy(self, context: TrustedContext, conversation: str,
                           mode: str, step: CollaborationStep) -> AgentPolicy:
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
        return policy

    async def drafts(self, context: TrustedContext, record: GroupRecord) -> list[CollaborationDraft]:
        """只读投影确实受阻的汇总。按接收步骤独立核权，不越过前驱读取其他分支。"""
        view = record.view
        if view.state not in {"waiting", "partial"} or view.interruption or record.stopping:
            return []
        targets = [node for node in view.nodes if record.is_delivery(node.key)
                   and (node.state == "blocked" or record.limited_delivery(node))]
        if not targets:
            return []
        stored = await self.queries.get_conversation_context(
            authorization_space_ref=context.authorization_space_ref,
            conversation_id=view.conversation_id, history_limit=0,
        )
        if stored is None:
            return []
        owner = task_owner(context)
        drafts = []
        for target in targets:
            step = record.step(target.key)
            missing = record.missing_inputs(target.key)
            if not record.requires_missing(missing):
                continue
            try:
                policy = await self._step_policy(context, view.conversation_id, view.plan.mode, step)
                selection = attachment_knowledge_selection(
                    policy.restrict_knowledge(step.knowledge), step.attachment_refs,
                )
                options = await resolve_knowledge_selection(
                    self.authorization.runtime, selection, context=context,
                    preferred_scope=stored.conversation.knowledge_scope, deadline=None,
                )
            except (AgentError, TaskDependencyUnavailable):
                continue
            sources: dict[str, str] = {}
            attachments = policy.allows_tool("attachment.read")
            for key in step.needs:
                missing.add(key)
                version = record.node(key).result_version()
                if version is None:
                    continue
                try:
                    run = await check_source(self.tasks, owner, view.conversation_id, version)
                    entry = await source_entry(self.tasks, owner, version, options, policy,
                                               scope=options.scope, allow_attachments=attachments)
                except (AgentError, TaskDependencyUnavailable):
                    continue
                if (run.result and not run.result.partial_reason and entry.updated_at == run.updated_at
                        and entry.text.strip() and entry.text == run.result.text):
                    sources[key] = entry.text
                    missing.remove(key)
            if sources:
                drafts.append(CollaborationDraft(key=target.key, sources=sources, missing=sorted(missing)))
        return drafts
