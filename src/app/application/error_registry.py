"""将本地应用错误映射到公开摘要、HTTP 状态及重试语义。"""

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from app.schemas.response import ErrorCode


class RetrySemantics(StrEnum):
    """服务端区分不可重试和允许条件重试的错误。"""

    AFTER_CORRECTION = "after_correction"
    BOUNDED_BACKOFF = "bounded_backoff"
    IDEMPOTENT_ONCE = "idempotent_once"
    NEVER = "never"
    REAUTHENTICATE = "reauthenticate"
    REFRESH_ONCE = "refresh_once"
    RETRY_AFTER = "retry_after"
    SAME_IDEMPOTENCY_KEY = "same_idempotency_key"


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    """记录可安全写入响应及审计的错误描述。"""

    code: ErrorCode
    http_status: int
    retry: RetrySemantics
    public_message: str


_SPECS: Final[tuple[ErrorSpec, ...]] = (
    ErrorSpec(ErrorCode.AUTH_SERVICE_UNAVAILABLE, 503, RetrySemantics.BOUNDED_BACKOFF, "认证服务暂不可用"),
    ErrorSpec(ErrorCode.AUTH_SESSION_MISSING, 401, RetrySemantics.REAUTHENTICATE, "登录会话缺失"),
    ErrorSpec(ErrorCode.AUTH_SESSION_INVALID, 401, RetrySemantics.REAUTHENTICATE, "登录会话无效"),
    ErrorSpec(ErrorCode.AUTH_SESSION_EXPIRED, 401, RetrySemantics.REAUTHENTICATE, "登录会话已过期"),
    ErrorSpec(ErrorCode.AUTH_SESSION_REVOKED, 401, RetrySemantics.REAUTHENTICATE, "登录会话已撤销"),
    ErrorSpec(ErrorCode.AUTH_SESSION_BINDING_MISMATCH, 401, RetrySemantics.NEVER, "登录会话绑定不匹配"),
    ErrorSpec(ErrorCode.REQUEST_BODY_INVALID, 400, RetrySemantics.AFTER_CORRECTION, "请求体不符合契约"),
    ErrorSpec(ErrorCode.REQUEST_BODY_TOO_LARGE, 413, RetrySemantics.AFTER_CORRECTION, "请求体超过允许上限"),
    ErrorSpec(ErrorCode.REQUEST_FIELD_INVALID, 400, RetrySemantics.AFTER_CORRECTION, "请求字段不符合契约"),
    ErrorSpec(ErrorCode.METHOD_NOT_ALLOWED, 405, RetrySemantics.NEVER, "请求方法不受支持"),
    ErrorSpec(ErrorCode.UNSUPPORTED_MEDIA_TYPE, 415, RetrySemantics.AFTER_CORRECTION, "请求媒体类型不受支持"),
    ErrorSpec(ErrorCode.REQUEST_TIMEOUT, 504, RetrySemantics.SAME_IDEMPOTENCY_KEY, "请求处理超时"),
    ErrorSpec(ErrorCode.REQUEST_IDEMPOTENCY_CONFLICT, 409, RetrySemantics.NEVER, "原幂等引用与请求不一致"),
    ErrorSpec(ErrorCode.IDEMPOTENCY_CONFLICT, 409, RetrySemantics.NEVER, "原幂等键与内容不一致"),
    ErrorSpec(ErrorCode.IDEMPOTENCY_IN_PROGRESS, 409, RetrySemantics.RETRY_AFTER, "原消息请求仍在处理中"),
    ErrorSpec(ErrorCode.TASK_NOT_FOUND, 404, RetrySemantics.NEVER, "任务不存在或不可访问"),
    ErrorSpec(ErrorCode.TASK_CONFLICT, 409, RetrySemantics.AFTER_CORRECTION, "任务状态已变化，请读取当前状态后操作"),
    ErrorSpec(ErrorCode.MODEL_NOT_CONFIGURED, 409, RetrySemantics.AFTER_CORRECTION,
              "尚未设置默认聊天模型，请联系平台管理员"),
    ErrorSpec(ErrorCode.MODEL_TOOLS_REQUIRED, 409, RetrySemantics.AFTER_CORRECTION,
              "当前模型仅支持文本对话，请移除附件、指定资料或外部服务，或切换到支持工具调用的模型"),
    ErrorSpec(
        ErrorCode.MODEL_CONFIGURATION_CONFLICT,
        409,
        RetrySemantics.AFTER_CORRECTION,
        "模型配置已更新或所选档位已停用，请刷新后重新选择",
    ),
    ErrorSpec(ErrorCode.REQUEST_LEASE_LOST, 409, RetrySemantics.SAME_IDEMPOTENCY_KEY, "消息执行租约已失效"),
    ErrorSpec(ErrorCode.PERMISSION_DENIED, 403, RetrySemantics.NEVER, "当前操作无权限"),
    ErrorSpec(ErrorCode.PERMISSION_EPOCH_CHANGED, 409, RetrySemantics.REAUTHENTICATE, "权限版本已变化"),
    ErrorSpec(ErrorCode.SCOPE_DENIED, 403, RetrySemantics.NEVER, "当前账号缺少所需权限"),
    ErrorSpec(ErrorCode.CONVERSATION_NOT_FOUND, 404, RetrySemantics.REFRESH_ONCE, "会话不存在或不可访问"),
    ErrorSpec(ErrorCode.CONVERSATION_INVALID, 400, RetrySemantics.AFTER_CORRECTION, "会话请求不符合契约"),
    ErrorSpec(ErrorCode.CONVERSATION_DELETED, 404, RetrySemantics.NEVER, "会话不存在或不可访问"),
    ErrorSpec(ErrorCode.CONVERSATION_LIMIT_REACHED, 409, RetrySemantics.AFTER_CORRECTION, "会话容量达到上限"),
    ErrorSpec(ErrorCode.SSE_CURSOR_INVALID, 400, RetrySemantics.AFTER_CORRECTION, "事件游标无效"),
    ErrorSpec(ErrorCode.SSE_CURSOR_EXPIRED, 410, RetrySemantics.REFRESH_ONCE, "事件游标已超过保留窗口"),
    ErrorSpec(ErrorCode.RATE_LIMITED, 429, RetrySemantics.RETRY_AFTER, "请求超过频率或并发限制"),
    ErrorSpec(ErrorCode.STORAGE_CAPACITY_EXCEEDED, 507, RetrySemantics.NEVER, "受控存储容量不足"),
    ErrorSpec(ErrorCode.SERVICE_NOT_READY, 503, RetrySemantics.BOUNDED_BACKOFF, "服务依赖尚未就绪"),
    ErrorSpec(ErrorCode.INTERNAL_ERROR, 500, RetrySemantics.IDEMPOTENT_ONCE, "请求处理失败"),
)

ERROR_REGISTRY: Final = MappingProxyType({spec.code: spec for spec in _SPECS})
if len(_SPECS) != len(ERROR_REGISTRY) or set(ERROR_REGISTRY) != set(ErrorCode):
    raise RuntimeError("应用错误码映射存在缺失或重复项")


def error_spec(code: ErrorCode) -> ErrorSpec:
    """查找应用错误的稳定公开描述。

    参数:
        code（ErrorCode）表示工作台或执行器产生的错误码。

    返回:
        ErrorSpec: 对应的公开描述与重试策略。

    异常:
        KeyError: 调用端传入未登记的错误码。
    """
    return ERROR_REGISTRY[code]
