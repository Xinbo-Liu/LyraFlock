"""定义会话创建时可选择的授权子集和知识受众。"""

from pydantic import Field

from agent_contracts.knowledge.context import KnowledgeAudienceKind
from app.schemas.common import StrictSchema
from app.schemas.context import RequestedScope


class ConversationCreateRequest(StrictSchema):
    """创建工作台会话，主体和组织由服务端会话确定。

    字段:
        requested_scope（RequestedScope | None）限制本会话的有效权限，超出当前授权时拒绝创建。
        knowledge_audience_kind（KnowledgeAudienceKind | None）指定默认受众，未提供时优先采用当前组织空间。
    """

    requested_scope: RequestedScope | None = Field(default=None, description="会话权限上限")
    knowledge_audience_kind: KnowledgeAudienceKind | None = Field(
        default=None, description="会话默认知识受众，关闭检索由消息选项明确指定"
    )
