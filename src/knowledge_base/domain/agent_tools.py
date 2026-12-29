"""知识工具的单窗资料容量，由知识域拥有；它不限制模型的回答或重查步骤。"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class KnowledgeToolPolicy:
    """一次读取按原文字符形成窗口，存储单元的内部批次不决定模型轮次。"""

    observation_excerpt_characters: int = 16000


KNOWLEDGE_TOOL_POLICY = KnowledgeToolPolicy()
