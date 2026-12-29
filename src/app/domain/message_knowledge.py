"""单条消息的资料使用方式；选择限定资料范围，不决定业务意图或授予权限。"""

from enum import StrEnum


class MessageKnowledgeMode(StrEnum):
    """自动查证、明确资料用途或关闭文件库的请求枚举。"""

    AUTO = "auto"
    REQUIRED = "required"
    DISABLED = "disabled"
