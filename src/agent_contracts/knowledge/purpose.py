"""知识用途身份与受信产品支持范围；用途有效不表示资料已经授权。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from agent_contracts.knowledge.primitives import KnowledgeContractError

_USE_CONTEXT = re.compile(r"[a-z][a-z0-9_]{0,63}")


def require_knowledge_use_context_v1(value: object) -> str:
    """用途使用至多 64 位的小写 ASCII 标识，拒绝隐式修剪或大小写转换。"""
    if type(value) is not str or _USE_CONTEXT.fullmatch(value) is None:
        raise KnowledgeContractError("knowledge_use_context_invalid")
    return value


@dataclass(frozen=True, slots=True)
class KnowledgeUsePolicyV1:
    """组合根固定的产品用途规则；请求、资料清单和持久范围不能替换此策略。"""

    default_use_context: str
    supported_use_contexts: frozenset[str]

    def __post_init__(self) -> None:
        """默认用途必须属于非空、不可变的支持集合。"""
        require_knowledge_use_context_v1(self.default_use_context)
        if type(self.supported_use_contexts) is not frozenset or not self.supported_use_contexts:
            raise KnowledgeContractError("knowledge_use_policy_invalid")
        for value in self.supported_use_contexts:
            require_knowledge_use_context_v1(value)
        if self.default_use_context not in self.supported_use_contexts:
            raise KnowledgeContractError("knowledge_use_policy_default_unsupported")

    def allows(self, use_context: str) -> bool:
        """只判断本产品是否支持用途；空间、权利和当前访问条件由实际读取边界核验。"""
        return use_context in self.supported_use_contexts


# 新建实例使用单一受信用途。资料来源、授权范围、有效期和当前成员资格仍分别核验。
GENERAL_USE_CONTEXT: Final = "general_assistance"
GENERAL_KNOWLEDGE_POLICY_V1: Final = KnowledgeUsePolicyV1(
    default_use_context=GENERAL_USE_CONTEXT,
    supported_use_contexts=frozenset({GENERAL_USE_CONTEXT}),
)
