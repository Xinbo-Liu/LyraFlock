"""统一响应体单元测试。"""

from datetime import UTC

import pytest
from pydantic import ValidationError

from agent_contracts.release_identity import APPLICATION_VERSION
from app.schemas.health import HealthData, HealthStatus
from app.schemas.response import (
    ErrorCode,
    ErrorEnvelope,
    ErrorObject,
    ResponseEnvelope,
    failure_envelope,
    success_envelope,
)


def test_success_envelope_contains_data_only() -> None:
    """成功响应由 data 承载业务数据、error 为 None，生成时间采用 UTC。"""

    data = HealthData(service="lyraflock", version=APPLICATION_VERSION, status=HealthStatus.OK)
    envelope = success_envelope(trace_id="trc_unit", data=data)

    assert envelope.success is True
    assert envelope.data == data
    assert envelope.error is None
    assert envelope.timestamp.tzinfo is UTC


def test_failure_envelope_contains_error_only() -> None:
    """失败响应的 data 为 None，error 承载标准错误对象。"""

    error = ErrorObject(code=ErrorCode.SCOPE_DENIED, message="权限不足")
    envelope = failure_envelope(trace_id="trc_unit", error=error)

    assert envelope.success is False
    assert envelope.data is None
    assert envelope.error == error
    assert isinstance(envelope, ErrorEnvelope)


def test_error_object_rejects_sensitive_or_environment_details() -> None:
    """错误对象必须从 Schema 层拒绝内部、敏感字段和环境形态详情。"""

    for rejected_key in (
        "api_token",
        "ａｐｉ＿ｔｏｋｅｎ",
        "to\u200bken",
        "raw_prompt",
        "wrapper[0].raw_prompt",
    ):
        with pytest.raises(ValidationError):
            ErrorObject(code=ErrorCode.INTERNAL_ERROR, message="内部错误", details={rejected_key: "hidden"})
    with pytest.raises(ValidationError):
        ErrorObject(
            code=ErrorCode.INTERNAL_ERROR,
            message="内部错误",
            details={"field": "http://detail.invalid"},
        )
    with pytest.raises(ValidationError):
        ErrorObject(code=ErrorCode.INTERNAL_ERROR, message="http://message.invalid")


def test_success_envelope_rejects_error_overlap() -> None:
    """成功响应不得同时包含错误对象。"""

    data = HealthData(service="lyraflock", version=APPLICATION_VERSION, status=HealthStatus.OK)
    error = ErrorObject(code=ErrorCode.INTERNAL_ERROR, message="内部错误")

    with pytest.raises(ValidationError):
        ResponseEnvelope[HealthData].model_validate(
            {
                "success": True,
                "trace_id": "trc_unit",
                "data": data.model_dump(mode="json"),
                "error": error.model_dump(mode="json"),
                "timestamp": "2026-07-22T00:00:00Z",
            }
        )


def test_failure_envelope_rejects_data_overlap() -> None:
    """失败响应不得同时包含业务数据。"""

    data = HealthData(service="lyraflock", version=APPLICATION_VERSION, status=HealthStatus.OK)

    with pytest.raises(ValidationError):
        ErrorEnvelope.model_validate(
            {
                "success": False,
                "trace_id": "trc_unit",
                "data": data.model_dump(mode="json"),
                "error": {"code": ErrorCode.INTERNAL_ERROR, "message": "内部错误"},
                "timestamp": "2026-07-22T00:00:00Z",
            }
        )


def test_error_envelope_rejects_success_or_data() -> None:
    """错误响应体必须从 Schema 层固定为失败且不包含业务数据。"""

    error = ErrorObject(code=ErrorCode.INTERNAL_ERROR, message="内部错误")

    with pytest.raises(ValidationError):
        ErrorEnvelope.model_validate({"success": True, "trace_id": "trc_unit", "error": error})
    with pytest.raises(ValidationError):
        ErrorEnvelope.model_validate({"success": False, "trace_id": "trc_unit", "data": {}, "error": error})


@pytest.mark.parametrize(
    ("trace_id", "timestamp"),
    (
        ("trace id", "2026-07-13T00:00:00Z"),
        ("trc_unit", "2026-07-13T00:00:00"),
        ("trc_unit", "2026-07-13T08:00:00+08:00"),
    ),
)
def test_response_envelope_rejects_unsafe_trace_or_non_utc_timestamp(trace_id: str, timestamp: str) -> None:
    """共享响应体 DTO 必须拒绝含空白的链路引用、naive 时间和非 UTC 偏移。

    参数:
        trace_id（str）表示待校验的公开链路引用。
        timestamp（str）表示待校验的响应生成时间文本。
    """

    data = HealthData(service="lyraflock", version=APPLICATION_VERSION, status=HealthStatus.OK)

    with pytest.raises(ValidationError):
        ResponseEnvelope[HealthData].model_validate(
            {
                "success": True,
                "trace_id": trace_id,
                "data": data.model_dump(mode="json"),
                "error": None,
                "timestamp": timestamp,
            }
        )
