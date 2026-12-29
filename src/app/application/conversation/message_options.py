"""会话用例解析后的本次资料范围；不参与入站身份核验或幂等请求身份。"""

from dataclasses import dataclass

from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from app.domain.message_knowledge import MessageKnowledgeMode


@dataclass(frozen=True, slots=True)
class MessageKnowledgeOptions:
    """已解析的不可变资料选择；当前授权由知识服务在每次读取和提交时核对。"""

    mode: MessageKnowledgeMode
    scope: KnowledgeScopeV1 | None = None
    space_ref: str | None = None
    source_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """拒绝不完整范围、重复文件和关闭资料时仍携带的隐含选择。"""
        if type(self.mode) is not MessageKnowledgeMode or type(self.source_refs) is not tuple:
            raise ValueError("消息资料选择类型非法")
        if self.scope is not None and type(self.scope) is not KnowledgeScopeV1:
            raise ValueError("消息知识范围类型非法")
        if (self.scope is None) != (self.space_ref is None):
            raise ValueError("消息资料选择必须同时指定范围和空间")
        if self.mode is MessageKnowledgeMode.DISABLED and (self.scope is not None or self.source_refs):
            raise ValueError("关闭文件库的消息不得保留资料选择")
        if (self.mode is MessageKnowledgeMode.REQUIRED or self.source_refs) and self.scope is None:
            raise ValueError("明确资料请求必须先选择空间")
        if self.space_ref is not None:
            require_uuidv7_v1(self.space_ref, field_name="space_ref")
        for ref in self.source_refs:
            require_uuidv7_v1(ref, field_name="source_ref")
        if len(set(self.source_refs)) != len(self.source_refs):
            raise ValueError("消息资料选择不能包含重复来源")
        object.__setattr__(self, "source_refs", tuple(sorted(self.source_refs)))
