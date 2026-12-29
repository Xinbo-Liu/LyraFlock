"""正式客户端和工作台共用的消息资料选择，不接收组织、受众或授权事实。"""

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from agent_contracts.knowledge.primitives import require_uuidv7_v1
from agent_contracts.knowledge.query_request import MAX_SELECTED_SOURCE_REFS_V1
from app.domain.message_knowledge import MessageKnowledgeMode
from app.schemas.common import StrictSchema

MessageKnowledgeReference = Annotated[
    str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
]


def attachment_knowledge_selection(
    selection: "ConversationMessageKnowledge | None", refs: list[str]
) -> "ConversationMessageKnowledge | None":
    """会话附件只有在明确选择资料范围时才联用文件库。"""
    if refs and (selection is None or (selection.mode == MessageKnowledgeMode.AUTO and selection.space_ref is None)):
        return ConversationMessageKnowledge(mode=MessageKnowledgeMode.DISABLED)
    return selection


class WorkbenchUploadSelection(StrictSchema):
    """本次提问选中的原上传操作，每份来源及其版本均由服务器从字节回执绑定。"""

    target: Literal["one", "all"]
    operation_refs: list[MessageKnowledgeReference] = Field(min_length=1, max_length=MAX_SELECTED_SOURCE_REFS_V1)

    @model_validator(mode="after")
    def freeze_selection(self) -> Self:
        """集合顺序不改变重传身份；指定单份时必须恰好给出一个原操作。"""
        if self.target == "one" and len(self.operation_refs) != 1:
            raise ValueError("问这一份需要指定一个原上传操作")
        if len(set(self.operation_refs)) != len(self.operation_refs):
            raise ValueError("不能重复选择同一上传操作")
        self.operation_refs.sort()
        return self


class ConversationMessageKnowledge(StrictSchema):
    """原请求中的稳定空间和来源集合，重传不能重新选择当前活动资料。"""

    mode: MessageKnowledgeMode = Field(default=MessageKnowledgeMode.AUTO, description="本条消息资料使用方式")
    space_ref: MessageKnowledgeReference | None = Field(default=None, description="所选知识空间引用")
    source_refs: list[MessageKnowledgeReference] = Field(
        default_factory=list, max_length=MAX_SELECTED_SOURCE_REFS_V1, description="所选来源引用，界面排列不改变请求身份"
    )

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        """关闭资料不能隐含选择；文件集合规范排序但不自动补空间、来源或受众。"""
        if self.mode is MessageKnowledgeMode.DISABLED and (self.space_ref is not None or self.source_refs):
            raise ValueError("关闭文件库时不能携带资料选择")
        if (self.mode is MessageKnowledgeMode.REQUIRED or self.source_refs) and self.space_ref is None:
            raise ValueError("请先选择知识空间")
        if self.space_ref is not None:
            require_uuidv7_v1(self.space_ref, field_name="space_ref")
        for ref in self.source_refs:
            require_uuidv7_v1(ref, field_name="source_ref")
        if len(set(self.source_refs)) != len(self.source_refs):
            raise ValueError("不能重复选择同一文件")
        self.source_refs.sort()
        return self
