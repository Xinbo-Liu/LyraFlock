"""定义消息上下文准备、任务交接与会话最终提交之间传递的不可变内部状态。

本模块只保存一次消息执行的内部 DTO，不调用 Store、工具、知识查询或模型。状态中的可信上下文由认证
入口投影，业务上下文构建核对会话并应用 Scope 上限后传入；状态保存该不可变快照，不重新投影认证身份。
"""

from dataclasses import dataclass
from datetime import datetime

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1, KnowledgeScopeV1
from app.application.conversation.contracts import StoredConversation
from app.application.conversation.message_options import MessageKnowledgeOptions
from app.application.tasks.models import TaskAttachmentInput
from app.application.tasks.policy import TASK_POLICY
from app.schemas.collaboration_message import CollaborationMessage
from app.schemas.context import TrustedContext
from app.schemas.conversation import (
    ConversationMessageCreate,
    MessageRole,
    NewTaskInteraction,
    WorkbenchMessageCreate,
)


@dataclass(frozen=True, slots=True)
class MessageFlowContext:
    """一次消息业务流共享的 owner、历史、上下文与幂等状态。

    字段:
        authorization_space_ref（str）表示从可信上下文派生且所有 Store 调用必须显式使用的 owner。
        conversation_id（str）表示当前 owner 已验证可见的会话引用。
        request（ConversationMessageCreate）表示已通过 Schema 校验的消息请求。
        trace_id（str）表示服务端请求关联标识。
        trusted_context（TrustedContext）表示本请求唯一解析的可信身份、组织与有效 Scope 对象。
        conversation（StoredConversation）表示 owner 限定读取的短窗会话快照。
        user_message_id（str）表示本次 execution 绑定并在接管时复用的唯一用户消息引用。
        accepted_at（datetime）表示原消息受理时间，重试继续使用原时间。
        idempotency_key_ref（str | None）表示已绑定消息主体分区的内部幂等键；为空时不完成幂等状态机。
        idempotency_request_hash（str | None）表示与幂等引用绑定的规范请求摘要。
        execution_ref（str）表示请求租约、幂等续权与 final commit 共用的执行引用。
        knowledge_options（MessageKnowledgeOptions | None）表示本条消息已解析的资料模式与范围。
        caller_deadline（KnowledgeCallerDeadlineV1 | None）表示本次知识调用共享的截止时间。
        knowledge_service_unavailable（bool）表示选定范围无法解析，任务受理入口据此拒绝执行。
    """

    authorization_space_ref: str
    conversation_id: str
    request: ConversationMessageCreate
    trace_id: str
    trusted_context: TrustedContext
    conversation: StoredConversation
    user_message_id: str
    accepted_at: datetime
    idempotency_key_ref: str | None
    idempotency_request_hash: str | None
    execution_ref: str
    knowledge_options: MessageKnowledgeOptions | None = None
    caller_deadline: KnowledgeCallerDeadlineV1 | None = None
    knowledge_service_unavailable: bool = False
    standalone_inputs: tuple[TaskAttachmentInput, ...] = ()
    allow_attachments: bool = True
    isolated_tasks: frozenset[str] = frozenset()

    @property
    def attachment_refs(self) -> list[str]:
        """允许读取附件时优先使用本次选择，只有普通新任务可以沿用近期附件。

        隔离任务、协作消息、补答、随上传提问和基于原任务编辑后发送均不自动沿用。
        """
        if not self.allow_attachments:
            return []
        if self.request.attachment_refs:
            return list(self.request.attachment_refs)
        if self.isolated_tasks or isinstance(self.request, CollaborationMessage):
            # 存在并行中的目标时，只接受本轮显式选择的附件。
            return []
        if not isinstance(self.request.interaction, NewTaskInteraction) or (
            isinstance(self.request, WorkbenchMessageCreate)
            and (self.request.upload_question is not None or self.request.interaction.origin_task_ref is not None)
        ):
            return []
        # 两条提交路径共用一个按时间截断的窗口。没有选件的输入也占位置，续轮不重置文件时间。
        events = [(message.created_at, tuple(file.attachment_ref for file in message.display.attachments)
                   if message.role is MessageRole.USER else ()) for message in self.conversation.messages]
        events.extend((item.created_at, item.attachment_refs) for item in reversed(self.standalone_inputs))
        latest = sorted(reversed(events), key=lambda event: event[0], reverse=True)
        for _, refs in latest[:TASK_POLICY.history_messages]:
            if refs:
                return list(refs)
        return []

    @property
    def knowledge_scope(self) -> KnowledgeScopeV1 | None:
        """只有未声明选件才沿用会话默认范围；显式选件未解析时不能读取另一空间。"""
        if self.knowledge_options is not None:
            return self.knowledge_options.scope
        return self.conversation.knowledge_scope if self.request.knowledge is None else None
