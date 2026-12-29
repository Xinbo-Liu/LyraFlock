"""从统一错误注册表构造可跨 API、应用与存储传播的脱敏会话错误，不携带主体或底层异常。

本模块只定义可跨 API、应用服务与存储适配器传播的脱敏错误，不读取环境、不访问存储，
也不把主体、路径或底层异常拼入公开详情。会话公共导出边界统一导出 ``ConversationServiceError``；
具体错误构造函数由本模块唯一维护，避免在调用层复制公开错误语义。
"""

from collections.abc import Iterator
from contextlib import contextmanager

from app.application.error_registry import error_spec
from app.application.model_configuration.service import (
    ModelConfigurationConflict,
    ModelConfigurationInvalid,
    ModelConfigurationUnavailable,
    ModelNotConfigured,
)
from app.application.plugins.configuration_policy import PluginConfigurationUnavailable
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskConflict,
    TaskDependencyUnavailable,
    TaskNotFound,
    TaskToolsRequired,
)
from app.schemas.response import ErrorCode


class ConversationServiceError(Exception):
    """会话用例可以安全映射为 HTTP 响应体的错误。

    属性:
        code（ErrorCode）表示稳定公开错误码。
        status_code（int）表示由错误注册表冻结的 HTTP 状态码。
        message（str）表示由错误注册表冻结的公开摘要。
        details（dict[str, str] | None）表示稳定字段级原因。
        headers（dict[str, str] | None）表示允许透传的公开响应头。
        business_audit_recorded（bool）表示应用用例是否已原子记录当前业务拒绝，供统一 HTTP 门禁去重。
    """

    def __init__(
        self,
        code: ErrorCode,
        details: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        *,
        business_audit_recorded: bool = False,
    ) -> None:
        """保存统一错误字段。

        参数:
            code（ErrorCode）表示稳定公开错误码。
            details（dict[str, str] | None）表示可选稳定字段级原因，不得包含敏感原文。
            headers（dict[str, str] | None）表示可选公开响应头，例如 ``Retry-After``。
            business_audit_recorded（bool）表示应用层是否已经完成当前拒绝审计；仅在审计提交成功后为真。
        """

        spec = error_spec(code)
        super().__init__(spec.public_message)
        self.code = code
        self.status_code = spec.http_status
        self.message = spec.public_message
        self.details = details
        self.headers = headers
        self.business_audit_recorded = business_audit_recorded


@contextmanager
def translate_task_errors() -> Iterator[None]:
    """在会话采用任务结果的边界统一翻译领域失败，原异常只作为内部原因保留。"""
    try:
        yield
    except TaskAuthorizationDenied as error:
        raise ConversationServiceError(ErrorCode.PERMISSION_DENIED) from error
    except TaskDependencyUnavailable as error:
        raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY) from error
    except TaskNotFound as error:
        raise ConversationServiceError(ErrorCode.TASK_NOT_FOUND) from error
    except ModelNotConfigured as error:
        raise ConversationServiceError(ErrorCode.MODEL_NOT_CONFIGURED) from error
    except TaskToolsRequired as error:
        raise ConversationServiceError(ErrorCode.MODEL_TOOLS_REQUIRED) from error
    except TaskConflict as error:
        raise ConversationServiceError(ErrorCode.TASK_CONFLICT) from error
    except ModelConfigurationConflict as error:
        raise ConversationServiceError(ErrorCode.MODEL_CONFIGURATION_CONFLICT) from error
    except (ModelConfigurationUnavailable, PluginConfigurationUnavailable) as error:
        raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY) from error
    except ModelConfigurationInvalid as error:
        raise ConversationServiceError(ErrorCode.REQUEST_FIELD_INVALID) from error


def conversation_not_found_error() -> ConversationServiceError:
    """构造不存在、已删除或不属于当前 owner 的统一错误。

    返回:
        ConversationServiceError: 不泄露对象真实存在状态的 404 错误。
    """

    return ConversationServiceError(ErrorCode.CONVERSATION_NOT_FOUND)


def message_execution_commit_error() -> ConversationServiceError:
    """构造幂等最终提交或用户消息绑定 CAS 失败错误。

    返回:
        ConversationServiceError: 原执行失去绑定或采用资格；是否可重试由耐久阶段决定，未知外呼只核原操作。
    """

    return ConversationServiceError(ErrorCode.REQUEST_LEASE_LOST)


def storage_capacity_exceeded_error() -> ConversationServiceError:
    """构造不暴露容量、路径或底层水位原因的存储阻写错误。

    返回:
        ConversationServiceError: HTTP 507 与 ``STORAGE_CAPACITY_EXCEEDED`` 错误。
    """

    return ConversationServiceError(ErrorCode.STORAGE_CAPACITY_EXCEEDED)


def conversation_limit_reached_error() -> ConversationServiceError:
    """构造不区分消息内部计数的单会话硬上限错误。

    返回:
        ConversationServiceError: HTTP 409 与 ``CONVERSATION_LIMIT_REACHED`` 错误。
    """

    return ConversationServiceError(ErrorCode.CONVERSATION_LIMIT_REACHED)
