"""安全上游的纯传输预算；客户端和配置投影共用，不提供网络或连接池能力。"""

from typing import Final

CONNECT_TIMEOUT_SECONDS: Final[float] = 3.0
POOL_TIMEOUT_SECONDS: Final[float] = 1.0
WRITE_TIMEOUT_SECONDS: Final[float] = 5.0
READ_TIMEOUT_SECONDS: Final[float] = 30.0


def json_transport_timeouts(*, read_seconds: float = READ_TIMEOUT_SECONDS) -> tuple[tuple[str, float], ...]:
    """投影共用阶段预算；长时间单响应调用显式提供读取上限，普通调用默认值不变。"""
    return (("connect", CONNECT_TIMEOUT_SECONDS), ("pool", POOL_TIMEOUT_SECONDS),
            ("write", WRITE_TIMEOUT_SECONDS), ("read", read_seconds))


def sdk_transport_timeouts(seconds: float, *, allow_idle_stream: bool = False) -> tuple[tuple[str, float | None], ...]:
    """SDK 空闲流只豁免 read 阶段；调用方继续拥有握手和请求总截止时间。"""
    return (("connect", min(5.0, seconds)), ("pool", seconds), ("write", seconds),
            ("read", None if allow_idle_stream else seconds))
