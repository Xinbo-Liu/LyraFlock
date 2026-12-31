"""定义跨 adapter 共享的安全上游失败原因闭集。

本模块只保存不含目标、地址、正文或异常消息的稳定原因码。安全 HTTP 客户端、模型 provider、
Recognition adapter 与观测投影共同消费这一真源，避免各层复制同义枚举后发生漂移。
"""

from enum import StrEnum
from hashlib import sha256

FROZEN_JSON_CONTENT_TYPE = "application/json; charset=utf-8"


def frozen_json_digest(url: str, body: bytes) -> str:
    """把固定方法、完整地址、媒体类型和原始字节共同绑定到一次发送登记。"""
    return sha256(f"POST\n{url}\n{FROZEN_JSON_CONTENT_TYPE}\n".encode() + body).hexdigest()


class SafeUpstreamErrorReason(StrEnum):
    """上游网络与 JSON 边界允许传播的脱敏失败原因。"""

    INVALID_POLICY = "invalid_policy"
    INVALID_URL = "invalid_url"
    TARGET_NOT_ALLOWED = "target_not_allowed"
    DNS_RESOLUTION_FAILED = "dns_resolution_failed"
    DNS_ADDRESS_DENIED = "dns_address_denied"
    CLIENT_ORIGIN_MISMATCH = "client_origin_mismatch"
    REQUEST_TOO_LARGE = "request_too_large"
    REQUEST_JSON_INVALID = "request_json_invalid"
    REDIRECT_DENIED = "redirect_denied"
    RESPONSE_TOO_LARGE = "response_too_large"
    RESPONSE_CONTENT_TYPE_INVALID = "response_content_type_invalid"
    RESPONSE_ENCODING_INVALID = "response_encoding_invalid"
    RESPONSE_JSON_INVALID = "response_json_invalid"
    RESPONSE_JSON_NOT_OBJECT = "response_json_not_object"
    UPSTREAM_HTTP_ERROR = "upstream_http_error"
    NETWORK_ERROR = "network_error"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    CLIENT_CLOSED = "client_closed"
