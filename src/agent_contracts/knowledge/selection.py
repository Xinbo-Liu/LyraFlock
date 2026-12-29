"""精确消息空间解析的中立结果；仅返回范围或读取原因，不含目录、正文和权限结论。"""

from dataclasses import dataclass

from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from agent_contracts.knowledge.query_result import KnowledgeResultReason


@dataclass(frozen=True, slots=True)
class KnowledgeScopeResolutionV1:
    """一次按指定空间和当前组织解析的结果，不能把空间不存在解释成另一空间。"""

    scope: KnowledgeScopeV1 | None
    reason: KnowledgeResultReason | None = None

    def __post_init__(self) -> None:
        """成功和失败互斥；解析空间不表示已启用版本或资料允许读取。"""
        if (self.scope is None) == (self.reason is None):
            raise ValueError("知识空间解析结果不完整")
        if self.scope is not None and type(self.scope) is not KnowledgeScopeV1:
            raise ValueError("知识空间解析范围类型非法")
        if self.reason is not None and type(self.reason) is not KnowledgeResultReason:
            raise ValueError("知识空间解析原因类型非法")


@dataclass(frozen=True, slots=True)
class KnowledgeSpaceResolutionV1:
    """默认选择得到唯一空间；映射身份不等于活动资料版本或成员读取许可。"""

    scope: KnowledgeScopeV1 | None
    space_ref: str | None
    reason: KnowledgeResultReason | None = None

    def __post_init__(self) -> None:
        """成功必须包含完整空间及范围，失败只携带固定原因。"""
        KnowledgeScopeResolutionV1(self.scope, self.reason)
        if (self.scope is None) != (self.space_ref is None):
            raise ValueError("默认知识空间解析结果不完整")
        if self.space_ref is not None:
            require_uuidv7_v1(self.space_ref, field_name="space_ref")
