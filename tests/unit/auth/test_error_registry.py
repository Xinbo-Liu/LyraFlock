"""用工作台自身的枚举、错误封套和状态码约束公开错误。"""

from dataclasses import FrozenInstanceError

import pytest

from app.application.error_registry import ERROR_REGISTRY, RetrySemantics, error_spec
from app.schemas.response import ErrorCode, ErrorObject


def test_registry_covers_every_error_exactly_once() -> None:
    """每个错误都有不含私有细节的固定消息和重试建议。"""
    assert set(ERROR_REGISTRY) == set(ErrorCode)
    for code, registered in ERROR_REGISTRY.items():
        assert error_spec(code) is registered
        assert registered.code is code
        assert 400 <= registered.http_status < 600
        assert isinstance(registered.retry, RetrySemantics)
        assert registered.public_message.strip()
        assert not {"password", "token", "secret", "stack"}.intersection(registered.public_message.lower().split())
        error = ErrorObject(code=code, message=registered.public_message)
        assert error.model_dump(mode="json")["code"] == code.value
        with pytest.raises(FrozenInstanceError):
            type(registered).__setattr__(registered, "http_status", 200)


@pytest.mark.parametrize(("code", "status"), (
    (ErrorCode.CONVERSATION_NOT_FOUND, 404), (ErrorCode.SCOPE_DENIED, 403), (ErrorCode.RATE_LIMITED, 429),
    (ErrorCode.SERVICE_NOT_READY, 503), (ErrorCode.INTERNAL_ERROR, 500),
    (ErrorCode.SSE_CURSOR_INVALID, 400), (ErrorCode.SSE_CURSOR_EXPIRED, 410),
))
def test_rejected_requests_keep_their_http_status(code: ErrorCode, status: int) -> None:
    """区分不可见、拒绝、限流、不可用及需要重新开始的游标。"""
    assert error_spec(code).http_status == status
