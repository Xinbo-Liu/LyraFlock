"""RRF 规范文本只取决于精确分值，不继承调用方十进制上下文或默认上下文的可变状态。"""

from __future__ import annotations

from decimal import ROUND_UP, DecimalException, DefaultContext, Inexact, Rounded, localcontext
from fractions import Fraction

import pytest

from knowledge_base.application.query.retrieval import rrf_decimal_v1


@pytest.mark.parametrize(
    "value,expected",
    [
        (Fraction(0), "0"),
        (Fraction(1, 100), "0.01"),
        (Fraction(1, 61), "0.01639344262295081967213114754098361"),
        (Fraction(2, 61), "0.03278688524590163934426229508196721"),
        (Fraction(1, 61) + Fraction(1, 110), "0.0254843517138599105812220566318927"),
    ],
)
def test_rrf_format_has_fixed_precision(value: Fraction, expected: str) -> None:
    """零值、有限小数及两路真实排名分值遵循同一34位half-even展示规则。"""
    assert rrf_decimal_v1(value) == expected


@pytest.mark.parametrize("signal", [Inexact, Rounded])
def test_ambient_rounding_traps_do_not_reject_valid_rrf(signal: type[DecimalException]) -> None:
    """循环小数按合同舍入，不继承上层金融运算要求精确结果的异常策略。"""
    with localcontext() as ambient:
        ambient.traps[signal] = True
        assert rrf_decimal_v1(Fraction(1, 61)) == "0.01639344262295081967213114754098361"


def test_ambient_exponent_range_does_not_change_canonical_score() -> None:
    """调用方较窄的指数范围不能把规范分值变成低精度次正规数。"""
    with localcontext() as ambient:
        ambient.prec = 3
        ambient.rounding = ROUND_UP
        ambient.Emin = -1
        ambient.Emax = 1
        ambient.clamp = 1
        assert rrf_decimal_v1(Fraction(1, 61)) == "0.01639344262295081967213114754098361"


def test_mutated_default_context_cannot_change_rrf(monkeypatch: pytest.MonkeyPatch) -> None:
    """新建 Context 也不能隐式继承可变 DefaultContext 的未指定字段。"""
    monkeypatch.setattr(DefaultContext, "prec", 2)
    monkeypatch.setattr(DefaultContext, "Emin", -1)
    monkeypatch.setattr(DefaultContext, "Emax", 1)
    monkeypatch.setattr(DefaultContext, "clamp", 1)
    monkeypatch.setitem(DefaultContext.traps, Inexact, True)
    monkeypatch.setitem(DefaultContext.traps, Rounded, True)
    assert rrf_decimal_v1(Fraction(1, 61)) == "0.01639344262295081967213114754098361"


def test_formatter_does_not_mutate_caller_flags_or_settings() -> None:
    """计算使用私有 Context，不改变调用者正在观察的精度、异常标志或 trap 状态。"""
    with localcontext() as ambient:
        ambient.prec = 7
        ambient.clear_flags()
        before_flags = dict(ambient.flags)
        before_traps = dict(ambient.traps)
        rrf_decimal_v1(Fraction(1, 61))
        assert ambient.prec == 7
        assert dict(ambient.flags) == before_flags
        assert dict(ambient.traps) == before_traps
