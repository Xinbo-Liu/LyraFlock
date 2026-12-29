"""会话创建、消息与独立任务的知识范围解析；显式范围必须存在，普通聊天创建不读取空间。"""

from datetime import timedelta

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeCallerDeadlineV1, KnowledgeScopeV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.conversation.message_options import MessageKnowledgeOptions
from app.application.tasks.errors import TaskAuthorizationUnavailable
from app.domain.message_knowledge import MessageKnowledgeMode
from app.schemas.context import TrustedContext
from app.schemas.message_knowledge import ConversationMessageKnowledge


def _require_deadline(runtime: KnowledgeConversationRuntime, deadline: KnowledgeCallerDeadlineV1) -> None:
    """解析超时使用受理失败语义，不暴露底层异常或续长原截止。"""
    try:
        runtime.require_deadline(deadline)
    except KnowledgeContractError:
        raise TaskAuthorizationUnavailable("knowledge_selection_deadline_exhausted") from None


def _selection_deadline(runtime: KnowledgeConversationRuntime) -> KnowledgeCallerDeadlineV1:
    """没有上游截止的范围解析使用同一个短预算，不包含检索、内容或模型调用。"""
    now, boot = runtime.clock()
    return KnowledgeCallerDeadlineV1(now + timedelta(seconds=3), boot + 3_000_000_000)


async def resolve_conversation_knowledge_scope(
    runtime: KnowledgeConversationRuntime | None, audience: KnowledgeAudienceKind | None,
    *, context: TrustedContext,
) -> KnowledgeScopeV1 | None:
    """创建前确认指定范围唯一可用；普通聊天直接返回空值，不探测知识服务。"""
    if audience is None:
        return None
    if runtime is None:
        raise TaskAuthorizationUnavailable("knowledge_source_scope_unavailable")
    scope = KnowledgeScopeV1(
        audience_kind=audience,
        organization_context_ref=(
            context.org_context_ref if audience is KnowledgeAudienceKind.ORGANIZATION_PRIVATE else None
        ),
        use_context=runtime.use_policy.default_use_context,
    )
    deadline = _selection_deadline(runtime)
    _require_deadline(runtime, deadline)
    resolved = await runtime.query.resolve_default_scope(
        organization_context_ref=context.org_context_ref, preferred_scope=scope, deadline=deadline,
        effective_scope_refs=tuple(sorted(context.effective_scope.scope_refs)),
    )
    _require_deadline(runtime, deadline)
    # 创建只能绑定用户选择的范围，不能接受另一组织或公共空间的成功回退。
    if resolved.scope != scope:
        raise TaskAuthorizationUnavailable("knowledge_default_scope_unavailable")
    return scope


async def resolve_knowledge_selection(
    runtime: KnowledgeConversationRuntime | None, selection: ConversationMessageKnowledge | None,
    *, context: TrustedContext, preferred_scope: KnowledgeScopeV1 | None,
    deadline: KnowledgeCallerDeadlineV1 | None,
) -> MessageKnowledgeOptions:
    """精确选择不会回退；默认不存在时允许普通对话，服务故障不能伪装成关闭资料。"""
    mode = MessageKnowledgeMode.AUTO if selection is None else selection.mode
    if mode is MessageKnowledgeMode.DISABLED:
        return MessageKnowledgeOptions(mode)
    explicit_space = None if selection is None else selection.space_ref
    if runtime is None:
        if explicit_space is not None or preferred_scope is not None:
            raise TaskAuthorizationUnavailable("knowledge_source_scope_unavailable")
        return MessageKnowledgeOptions(mode)
    if deadline is None:
        deadline = _selection_deadline(runtime)
    _require_deadline(runtime, deadline)
    if explicit_space is not None:
        assert selection is not None
        result = await runtime.query.resolve_message_scope(
            space_ref=explicit_space, organization_context_ref=context.org_context_ref, deadline=deadline,
            effective_scope_refs=tuple(sorted(context.effective_scope.scope_refs)))
        _require_deadline(runtime, deadline)
        if result.scope is None:
            raise TaskAuthorizationUnavailable("knowledge_source_scope_unavailable")
        return MessageKnowledgeOptions(mode, result.scope, explicit_space, tuple(selection.source_refs))
    default = await runtime.query.resolve_default_scope(
        organization_context_ref=context.org_context_ref, preferred_scope=preferred_scope, deadline=deadline,
        effective_scope_refs=tuple(sorted(context.effective_scope.scope_refs)))
    _require_deadline(runtime, deadline)
    if default.scope is None:
        if preferred_scope is None and default.reason is KnowledgeResultReason.SPACE_UNCONFIGURED:
            return MessageKnowledgeOptions(mode)
        raise TaskAuthorizationUnavailable("knowledge_default_scope_unavailable")
    return MessageKnowledgeOptions(mode, default.scope, default.space_ref)
