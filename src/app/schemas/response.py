"""定义工作台会话和任务接口的 HTTP JSON 成功与错误响应结构。

外部错误限制为稳定代码、脱敏摘要和有界字段详情。

这些接口的成功响应包含业务数据，错误响应只暴露脱敏摘要；其他工作台管理接口遵循各自的响应合同。
"""

from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, field_validator

from agent_contracts.errors import ErrorCode as ErrorCode
from app.schemas.common import (
    StrictSchema,
    WireDateTime,
    now_utc,
    validate_public_error_detail_key,
    validate_public_text_no_environment_ref,
    validate_safe_reference_text,
)


def _require_utc_timestamp(value: datetime) -> datetime:
    """要求响应时间为零偏移，并统一为 UTC 时区对象。"""

    if value.tzinfo is UTC:
        return value
    offset = value.utcoffset()
    if offset is None:
        raise ValueError("timestamp 必须包含 UTC 时区")
    if offset:
        raise ValueError("timestamp 必须使用 UTC 零偏移")
    return value.astimezone(UTC)


_ResponseTraceId = Annotated[
    str,
    Field(min_length=1, max_length=256),
    AfterValidator(partial(validate_safe_reference_text, field_name="trace_id")),
]
_ResponseTimestamp = Annotated[WireDateTime, AfterValidator(_require_utc_timestamp)]


class ErrorObject(StrictSchema):
    """统一错误对象。

    字段:
        code（ErrorCode）表示标准错误码。
        message（str）表示面向调用方的脱敏错误摘要。
        details（dict[str, str] | None）表示可公开的字段级错误详情，不包含 token、连接串或内部栈。
    """

    code: ErrorCode = Field(description="标准错误码")
    message: str = Field(min_length=1, max_length=500, description="脱敏错误摘要")
    details: dict[str, str] | None = Field(default=None, description="可公开字段级错误详情")

    @field_validator("message")
    @classmethod
    def _validate_message(cls, value: str) -> str:
        """校验公开错误摘要。

        参数:
            value（str）表示准备返回给调用方的错误摘要文本。

        返回:
            str: 不包含环境引用、路径、URL 或连接串形态的错误摘要文本。
        """

        return validate_public_text_no_environment_ref(value, "message")

    @field_validator("details")
    @classmethod
    def _validate_details(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        """校验公开错误详情。

        参数:
            value（dict[str, str] | None）表示字段名到错误摘要的公开详情映射。

        返回:
            dict[str, str] | None: 空值保持为 `None`；非空映射在字段名和值均脱敏后原样返回。

        异常:
            ValueError: 字段名为空、命中内部/敏感字段或详情包含环境引用形态时抛出。
        """

        if value is None:
            return None
        if not 1 <= len(value) <= 16:
            raise ValueError("details 必须包含 1～16 个字段")
        for key, detail_value in value.items():
            validate_public_error_detail_key(key)
            if not 1 <= len(detail_value) <= 256:
                raise ValueError("details 字段值必须是 1～256 字符")
            validate_public_text_no_environment_ref(detail_value, "details.value")
        return value


class ResponseEnvelope[DataT: StrictSchema](StrictSchema):
    """统一 HTTP JSON 成功响应体。

    字段:
        success（Literal[True]）表示成功响应固定为真。
        trace_id（str）表示本次响应使用的格式已验证的关联标识。
        data（DataT）表示成功响应必需的业务数据对象。
        error（None）表示成功响应不包含错误对象。
        timestamp（datetime）表示服务端生成响应的 UTC 时间。
    """

    success: Literal[True] = Field(description="成功标志")
    trace_id: _ResponseTraceId = Field(description="格式已验证的请求关联标识")
    data: DataT = Field(description="成功响应数据")
    error: None = Field(description="成功响应不包含错误对象")
    timestamp: _ResponseTimestamp = Field(description="响应生成时间")

class ErrorEnvelope(StrictSchema):
    """统一 HTTP JSON 错误响应体。

    字段:
        success（Literal[False]）表示错误响应固定为失败。
        trace_id（str）表示本次错误响应使用的格式已验证的关联标识。
        data（None）表示错误响应不包含业务数据。
        error（ErrorObject）表示标准错误对象。
        timestamp（datetime）表示服务端生成响应的 UTC 时间。
    """

    success: Literal[False] = Field(description="成功标志，错误响应固定为 false")
    trace_id: _ResponseTraceId = Field(description="格式已验证的请求关联标识")
    data: None = Field(description="错误响应不包含业务数据")
    error: ErrorObject = Field(description="失败响应错误对象")
    timestamp: _ResponseTimestamp = Field(description="响应生成时间")


def success_envelope[DataT: StrictSchema](trace_id: str, data: DataT) -> ResponseEnvelope[DataT]:
    """构造成功响应体。

    参数:
        trace_id（str）表示本次成功响应使用的格式已验证的关联标识。
        data（DataT）表示成功响应的业务数据对象。

    返回:
        ResponseEnvelope[DataT]: `success=true`、`data` 为业务对象、`error=null`，并包含关联引用与 UTC 时间的响应对象。
    """

    envelope: ResponseEnvelope[DataT] = ResponseEnvelope(
        success=True,
        trace_id=trace_id,
        data=data,
        error=None,
        timestamp=now_utc(),
    )
    return envelope


def failure_envelope(trace_id: str, error: ErrorObject) -> ErrorEnvelope:
    """构造失败响应体。

    参数:
        trace_id（str）表示本次失败响应使用的格式已验证的关联标识。
        error（ErrorObject）表示标准错误对象。

    返回:
        ErrorEnvelope: `success=false`、`data=null`、`error` 为标准错误对象，并包含关联引用与 UTC 时间的响应对象。
    """

    envelope = ErrorEnvelope(
        success=False,
        trace_id=trace_id,
        data=None,
        error=error,
        timestamp=now_utc(),
    )
    return envelope
