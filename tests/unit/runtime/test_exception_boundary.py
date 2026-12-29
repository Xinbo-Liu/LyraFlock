"""第三方异常捕获边界的控制流与脱敏回归测试。"""

from __future__ import annotations

import asyncio

import pytest

from agent_contracts.foundation.exceptions import (
    BoundaryControlFlowGroup,
    BoundaryFailureCapture,
    preserve_boundary_control_flow,
)


def test_failure_capture_maps_ordinary_error_and_retains_source_exception() -> None:
    """普通实现异常形成固定域内失败，并供边界以原异常为 cause。"""

    capture = BoundaryFailureCapture(lambda _error: RuntimeError("STABLE_FAILURE"))

    with capture:
        raise RuntimeError("sensitive implementation detail")

    capture.raise_control_flow()
    failure = capture.failure
    assert failure is not None
    assert isinstance(capture.source_exception, RuntimeError)
    assert str(capture.source_exception) == "sensitive implementation detail"
    with pytest.raises(RuntimeError, match="STABLE_FAILURE") as raised:
        raise failure from capture.source_exception
    assert raised.value.__cause__ is capture.source_exception


def test_failure_capture_preserves_cancelled_error_identity() -> None:
    """直接取消必须保持原对象传播，不能被普通失败归一逻辑吞掉。"""

    cancellation = asyncio.CancelledError()
    capture = BoundaryFailureCapture(
        lambda _error: RuntimeError("SANITIZED_FAILURE")
    )
    with capture:
        raise cancellation
    with pytest.raises(asyncio.CancelledError) as raised:
        capture.raise_control_flow()
    assert raised.value is cancellation
    assert raised.value.__context__ is None
    assert raised.value.__cause__ is None


def test_failure_capture_detaches_existing_control_flow_context() -> None:
    """控制流叶子即使由敏感实现异常触发，也必须保留身份但移除既有异常链。"""

    def cancellation_with_sensitive_context() -> asyncio.CancelledError:
        """构造带既有敏感异常上下文的取消叶子。"""

        try:
            raise RuntimeError("sensitive implementation detail")
        except RuntimeError:
            try:
                raise asyncio.CancelledError()
            except asyncio.CancelledError as caught:
                return caught

    cancellation = cancellation_with_sensitive_context()
    assert cancellation.__context__ is not None

    capture = BoundaryFailureCapture(
        lambda _error: RuntimeError("SANITIZED_FAILURE")
    )
    with capture:
        raise cancellation
    with pytest.raises(asyncio.CancelledError) as raised:
        capture.raise_control_flow()

    assert raised.value is cancellation
    assert raised.value.__context__ is None
    assert raised.value.__cause__ is None


def test_failure_capture_filters_mixed_group_to_control_flow_leaves() -> None:
    """混合异常组只传播控制流叶子，并丢弃第三方分组消息和普通失败。"""

    cancellation = asyncio.CancelledError()
    interruption = KeyboardInterrupt()
    implementation_failure = RuntimeError("sensitive implementation detail")
    mixed_group = BaseExceptionGroup(
        "sensitive group detail",
        [implementation_failure, cancellation, interruption],
    )

    capture = BoundaryFailureCapture(
        lambda _error: RuntimeError("SANITIZED_FAILURE")
    )
    with capture:
        raise mixed_group
    with pytest.raises(BaseExceptionGroup) as raised:
        capture.raise_control_flow()

    assert raised.value.args[0] == "BOUNDARY_CONTROL_FLOW"
    assert raised.value.exceptions == (cancellation, interruption)
    assert raised.value.__context__ is None
    assert raised.value.__cause__ is None
    assert "sensitive group detail" not in repr(raised.value)


def test_direct_control_flow_projection_uses_registered_group_and_detaches_context() -> None:
    """生命周期与 provider 薄适配必须复用中央提取和递归脱链语义。"""

    cancellation = asyncio.CancelledError()
    try:
        raise OSError("sensitive provider location")
    except OSError:
        try:
            raise cancellation
        except asyncio.CancelledError as caught:
            mixed = BaseExceptionGroup(
                "sensitive provider group",
                [RuntimeError("sensitive response"), caught, SystemExit(2)],
            )

    preserved = preserve_boundary_control_flow(
        mixed,
        group=BoundaryControlFlowGroup.MODEL_PROVIDER,
    )

    assert isinstance(preserved, BaseExceptionGroup)
    assert preserved.args[0] == "MODEL_PROVIDER_CONTROL_FLOW"
    assert preserved.exceptions[0] is cancellation
    assert isinstance(preserved.exceptions[1], SystemExit)
    assert preserved.__context__ is None
    assert all(child.__context__ is None and child.__cause__ is None for child in preserved.exceptions)
    assert "sensitive" not in repr(preserved)
