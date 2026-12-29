"""知识 HTTP 传输的固定预算；运行客户端和运维投影共享，不包含连接或文件能力。"""

from typing import Final

KNOWLEDGE_HTTP_TIMEOUTS_V1: Final[tuple[tuple[str, float], ...]] = (
    ("connect", 3.0), ("pool", 1.0), ("write", 5.0), ("read", 30.0),
)
KNOWLEDGE_HTTP_MAXIMUM_CALL_SECONDS_V1: Final[float] = 30.0
KNOWLEDGE_QUERY_INITIAL_TIMEOUT_SECONDS_V1: Final[float] = 1.0
