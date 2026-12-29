"""固定分段的字符、令牌和 UTF-8 范围分别核对；字符范围不能借用另两种长度。"""

from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from knowledge_base.domain.foundation.content import ContentContractError, FixedProseSegmentV1

_TEXTS = ("ab", "中文", "éx", "e\u0301", "𠀋甲", "a\r\nb")


def _segment(text: str, start: int = 0) -> FixedProseSegmentV1:
    """使用相互独立的字符、token 与字节起点，不把三种坐标强行对齐。"""
    return FixedProseSegmentV1(
        ordinal=2,
        start_scalar=start,
        end_scalar=start + len(text),
        start_token=4,
        end_token_exclusive=5,
        start_byte=11,
        end_byte_exclusive=11 + len(text.encode("utf-8")),
        text=text,
        token_count=1,
    )


@pytest.mark.parametrize("text", _TEXTS)
@pytest.mark.parametrize("start", (0, 7, 1024))
def test_matching_scalar_span_preserves_original_text(text: str, start: int) -> None:
    """原 Unicode scalar 数决定字符范围，不规范化组合字符、换行或补充平面字符。"""
    segment = _segment(text, start)
    assert segment.text == text
    assert segment.end_scalar - segment.start_scalar == len(text)
    assert segment.end_byte_exclusive - segment.start_byte == len(text.encode("utf-8"))
    assert segment.token_count == 1


@pytest.mark.parametrize("text", _TEXTS)
@pytest.mark.parametrize("start", (0, 7, 1024))
@pytest.mark.parametrize("delta", (-1, 1))
def test_scalar_span_mismatch_is_rejected_even_with_correct_tokens_and_bytes(
    text: str, start: int, delta: int,
) -> None:
    """前后端点仍是合法非空区间时，也不能接受和完整正文长度矛盾的 scalar 身份。"""
    segment = _segment(text, start)
    with pytest.raises(ContentContractError, match="固定分段 Unicode scalar 范围与正文不一致"):
        replace(segment, end_scalar=segment.end_scalar + delta)


@pytest.mark.parametrize("text", ("中文", "𠀋甲", "e\u0301"))
def test_utf8_byte_length_cannot_substitute_for_scalar_length(text: str) -> None:
    """字节长度即使与另一字段相符，也不得作为字符区间长度。"""
    segment = _segment(text, 19)
    with pytest.raises(ContentContractError, match="固定分段 Unicode scalar 范围与正文不一致"):
        replace(segment, end_scalar=segment.start_scalar + len(text.encode("utf-8")))


def test_utf16_code_units_cannot_substitute_for_scalar_length() -> None:
    """补充平面字符在 UTF-16 中占两单元，在当前合同中仍是一个 scalar。"""
    text = "𠀋甲"
    segment = _segment(text)
    with pytest.raises(ContentContractError, match="固定分段 Unicode scalar 范围与正文不一致"):
        replace(segment, end_scalar=len(text.encode("utf-16-le")) // 2)


@pytest.mark.parametrize("field", ("start_scalar", "end_scalar"))
@pytest.mark.parametrize("value", (True, 1.0, "1"))
def test_scalar_coordinate_type_rejection_is_preserved(field: str, value: object) -> None:
    """坐标必须满足精确类型约束，非法值不能转换成整数。"""
    with pytest.raises(ContentContractError, match="固定分段范围无效"):
        # 故障注入替身：将非法运行时值送到严格坐标校验入口。
        coordinate = cast(int, value)
        if field == "start_scalar":
            replace(_segment("ab"), start_scalar=coordinate)
        else:
            replace(_segment("ab"), end_scalar=coordinate)


def test_byte_and_token_mismatches_remain_independently_rejected() -> None:
    """字符范围正确不能掩盖另两类范围错误，原错误分类保持不变。"""
    segment = _segment("中文")
    with pytest.raises(ContentContractError, match="UTF-8 字节范围"):
        replace(segment, end_byte_exclusive=segment.end_byte_exclusive + 1)
    with pytest.raises(ContentContractError, match="token 数与半开范围"):
        replace(segment, end_token_exclusive=segment.end_token_exclusive + 1)
