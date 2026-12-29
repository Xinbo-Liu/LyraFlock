"""工作台会话的应用用例合同，不依赖 HTTP 适配器。"""

from collections.abc import Callable
from typing import Protocol

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from app.application.conversation.attachments import ConversationAttachments
from app.application.conversation.finalization import DurableMessageCommitReceipt
from app.application.conversation.idempotency import MessageExecutionSuccessOutcome
from app.application.conversation.message_execution import MessageExecutionServicePort
from app.application.model_configuration.service import ModelConfigurationService
from app.application.plugins.configuration import PluginConfigurationService
from app.application.plugins.directory import PluginDirectoryService
from app.application.tasks.user import TaskUserUseCases
from app.schemas.context import TrustedContext
from app.schemas.conversation import (
    ConversationCitationsData,
    ConversationCreateData,
    ConversationDeleteData,
    ConversationDetailData,
    ConversationListData,
    ConversationMessageCreate,
    ConversationMessageData,
)
from app.schemas.window import ConversationCreateRequest


class ConversationUseCasePort(MessageExecutionServicePort[TrustedContext], Protocol):
    """会话创建、查询、消息执行与任务读取的应用用例端口。

    职责:
        暴露会话创建、会话摘要读取、消息发送及幂等回放能力。

    边界:
        HTTP router 只依赖本端口，不装配具体会话存储、Agent Tool 运行时、业务插件、知识查询或模型实现。

    实现约束:
        具体实现由应用组合根注入，router 模块不得导入或构造服务实现类。
    """

    @property
    def attachments(self) -> ConversationAttachments: ...

    @property
    def model_configuration(self) -> ModelConfigurationService | None:
        """实例模型配置用例；未装配真实服务时为空。"""

    @property
    def plugin_configuration(self) -> PluginConfigurationService | None:
        """当前实例插件策略用例；未装配真实服务时为空。"""

    @property
    def plugin_directory(self) -> PluginDirectoryService | None:
        """用户工具展示目录，独立于模型可调用能力集合。"""

    @property
    def tasks(self) -> TaskUserUseCases:
        """取得当前工作台的任务用例。"""


    async def get_conversation_citations(self, conversation_id: str, message_id: str,
                                        *, trusted_context: TrustedContext) -> ConversationCitationsData:
        """只读取本次完整授权的原消息公开引用。

        参数:
            conversation_id（str）表示当前分区内的会话引用。
            message_id（str）表示路径内的原消息引用。
            trusted_context（TrustedContext）表示请求入口唯一认证主体。

        返回:
            ConversationCitationsData: 当前允许的原始任务来源引用数组。
        """


    async def create_conversation(
        self,
        request: ConversationCreateRequest,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationCreateData:
        """创建会话。

        参数:
            request（ConversationCreateRequest）表示业务会话创建请求。
            trusted_context（TrustedContext）表示从当前会话投影的来源绑定上下文。

        返回:
            ConversationCreateData: 会话引用、上下文快照和审计引用。
        """

    async def get_conversation(
        self,
        conversation_id: str,
        message_limit: int,
        before_message_id: str | None,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationDetailData:
        """读取会话详情。

        参数:
            conversation_id（str）表示目标会话引用。
            message_limit（int）表示最多返回的可恢复消息数量。
            before_message_id（str | None）表示读取该消息之前更早消息的游标。
            trusted_context（TrustedContext）表示当前会话的请求级授权空间快照。

        返回:
            ConversationDetailData: 会话上下文摘要和消息引用列表。
        """

    async def list_conversations(
        self,
        limit: int,
        before_conversation_id: str | None,
        *,
        trusted_context: TrustedContext,
        include_preview: bool = True,
    ) -> ConversationListData:
        """读取会话历史可读摘要列表。

        参数:
            limit（int）表示最多返回的会话摘要数量。
            before_conversation_id（str | None）表示读取该会话之前更早摘要的游标。
            trusted_context（TrustedContext）表示当前会话的请求级授权空间快照。
            include_preview（bool）表示是否包含实时授权的消息预览；关闭时仅交付安全导航信息。

        返回:
            ConversationListData: 按最近更新时间倒序排列的会话可读摘要。
        """

    async def delete_conversation(
        self,
        conversation_id: str,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationDeleteData:
        """软删除会话。

        参数:
            conversation_id（str）表示目标会话引用。
            trusted_context（TrustedContext）表示从当前会话投影的来源绑定上下文。

        返回:
            ConversationDeleteData: 删除结果；重复删除保持幂等成功。
        """

    async def send_message(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: TrustedContext,
        execution_ref: str,
        report_execution_outcome: Callable[[MessageExecutionSuccessOutcome], None] | None = None,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
    ) -> ConversationMessageData:
        """发送会话消息。

        参数:
            conversation_id（str）表示目标会话引用。
            request（ConversationMessageCreate）表示消息发送请求。
            trace_id（str）表示格式已验证的请求关联标识。
            trusted_context（TrustedContext）表示本请求只解析一次、供任务受理与回执提交复用的可信上下文。
            execution_ref（str）表示请求治理租约和幂等 CAS 共同绑定的非空唯一执行引用。
            report_execution_outcome（Callable[[MessageExecutionSuccessOutcome], None] | None）表示内部成功
                裁决回调；HTTP 层不读取或公开该值。
            commit_receipt（DurableMessageCommitReceipt | None）表示请求内 final transaction 收据；
                HTTP 层不读取或公开其中响应。
            caller_deadline（KnowledgeCallerDeadlineV1 | None）表示应用协调器固定的内部双时钟截止，不是请求字段。

        返回:
            ConversationMessageData: 助手消息引用、固定受理提示及原任务轮次关联；正式答案由任务接口读取。
        """
