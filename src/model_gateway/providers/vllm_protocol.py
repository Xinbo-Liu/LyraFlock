"""vLLM 模板协议由部署显式选择，聊天与视觉复用同一套参数编译。"""

from enum import StrEnum

from agent_contracts.runtime.model_configuration import (
    ALL_GENERATION_CAPABILITIES,
    GenerationCapabilities,
    ReasoningMode,
)


class TemplateProfile(StrEnum):
    """普通模板、二值思考开关及显式支持强度与续推的扩展模板。"""

    STANDARD = "standard"
    THINKING = "thinking"
    QWEN = "qwen"

    @property
    def capabilities(self) -> GenerationCapabilities:
        """按协议投影管理页可用的档位，不通过模型名猜测。"""
        if self is TemplateProfile.QWEN:
            return ALL_GENERATION_CAPABILITIES
        if self is TemplateProfile.THINKING:
            return GenerationCapabilities((ReasoningMode.OFF, ReasoningMode.MEDIUM))
        return GenerationCapabilities()

    def options(self, *, thinking: bool, preserve_thinking: bool = False,
                reasoning_effort: str | None = None) -> dict[str, object]:
        """只构造所选模板支持的字段，普通模板完全省略扩展参数。"""
        if self is TemplateProfile.QWEN:
            return qwen_template_options(thinking=thinking, preserve_thinking=preserve_thinking,
                                         reasoning_effort=reasoning_effort)
        if preserve_thinking or (thinking and self is TemplateProfile.STANDARD):
            raise ValueError("当前模板不支持所选思考参数")
        if self is TemplateProfile.THINKING:
            return {"enable_thinking": thinking}
        return {}



def qwen_template_options(
    *, thinking: bool, preserve_thinking: bool = False, reasoning_effort: str | None = None
) -> dict[str, object]:
    """关闭思考时不发送强度；二值视觉模式不宣称存在未经支持的强度档位。"""
    value: dict[str, object] = {"enable_thinking": thinking, "preserve_thinking": preserve_thinking}
    if thinking and reasoning_effort is not None:
        value["reasoning_effort"] = reasoning_effort
    return value
