"""固定状态等受限字段的环境引用校验，正文安全由应用策略统一拥有。"""

from app.policies.assistant_output import (
    PublicAssistantOutputError,
    PublicAssistantOutputViolation,
    validate_public_assistant_content_security,
)
from app.schemas.common import validate_public_text_no_environment_ref


def validate_public_assistant_output_text(value: str, field_name: str) -> str:
    """校验固定状态等受限文本，同时拒绝环境引用与内部内容泄露。

    参数:
        value（str）表示需要同时满足内容安全与环境引用约束的公开文本。
        field_name（str）表示当前字段名，用于形成明确校验错误。

    返回:
        str: 原始受限文本；函数只做安全校验，不裁剪正文内部空白。

    异常:
        PublicAssistantOutputError: 文本为空、包含内部泄露形态、凭据值形态或环境引用时抛出。
    """

    validate_public_assistant_content_security(value, field_name)
    try:
        validate_public_text_no_environment_ref(value, field_name)
    except ValueError as exc:
        raise PublicAssistantOutputError(
            field_name,
            PublicAssistantOutputViolation.ENVIRONMENT_REF,
            "不得包含 URL、IP、host:port、系统路径、代码路径、配置路径或连接串",
        ) from exc
    return value
