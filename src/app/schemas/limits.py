"""定义用户消息、会话分页和消息频率上限，按任务答案合同限制公开回答的展示长度。"""

from dataclasses import dataclass
from typing import Final

from agent_contracts.tasks.models import PUBLIC_ANSWER_TEXT_MAX_CHARS as PUBLIC_ANSWER_TEXT_MAX_CHARS

USER_MESSAGE_TEXT_MAX_CHARS: Final[int] = 4_000
PUBLIC_ANSWER_LENGTH_LIMIT_NOTICE: Final[str] = "\n\n回答达到单次展示保护上限，已展示可返回内容。"
CONVERSATION_LIST_DEFAULT_LIMIT: Final[int] = 50
CONVERSATION_LIST_MAX_LIMIT: Final[int] = 100
CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT: Final[int] = 100
CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT: Final[int] = 200
MESSAGE_RATE_WINDOW_SECONDS: Final[int] = 60
DEFAULT_MESSAGE_ACCOUNT_RATE_LIMIT_PER_MINUTE: Final[int] = 60
DEFAULT_MESSAGE_CONVERSATION_RATE_LIMIT_PER_MINUTE: Final[int] = 20
DEFAULT_MESSAGE_GLOBAL_CONCURRENCY_LIMIT: Final[int] = 4
DEFAULT_MESSAGE_CONVERSATION_CONCURRENCY_LIMIT: Final[int] = 1
DEFAULT_MESSAGE_CONCURRENCY_LEASE_SECONDS: Final[int] = 120


@dataclass(frozen=True)
class PublicAnswerLimitResult:
    """公开回答长度治理结果。

    字段:
        text（str）表示可进入公开响应、SSE 或历史恢复的回答文本。
        length_limited（bool）表示原始文本是否触发单次展示保护上限。
    """

    text: str
    length_limited: bool


def enforce_public_answer_text_limit(
    value: str,
    *,
    max_chars: int = PUBLIC_ANSWER_TEXT_MAX_CHARS,
) -> PublicAnswerLimitResult:
    """对公开回答文本执行单次展示长度保护。

    参数:
        value（str）表示模型或工具整理后的候选公开回答文本。
        max_chars（int）表示单次公开展示允许的最大字符数，默认使用项目公开回答保护上限。

    返回:
        PublicAnswerLimitResult: 未超限时保留原文本并标记 `length_limited=False`；超限时裁剪到
        可展示上限内、追加公开提示并标记 `length_limited=True`。

    异常:
        ValueError: `max_chars` 小于或等于保护提示长度时抛出，避免生成空正文或超过声明上限的提示。
    """

    if max_chars <= len(PUBLIC_ANSWER_LENGTH_LIMIT_NOTICE):
        raise ValueError("max_chars 必须大于公开回答长度保护提示长度")
    if len(value) <= max_chars:
        return PublicAnswerLimitResult(text=value, length_limited=False)
    body_limit = max_chars - len(PUBLIC_ANSWER_LENGTH_LIMIT_NOTICE)
    limited_text = value[:body_limit].rstrip() + PUBLIC_ANSWER_LENGTH_LIMIT_NOTICE
    return PublicAnswerLimitResult(text=limited_text, length_limited=True)
