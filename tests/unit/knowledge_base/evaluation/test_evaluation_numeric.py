"""证明正文写错数值时不能凭正确候选计分，元组上下文也必须完整一致。"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import (
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    Clamped,
    Context,
    DefaultContext,
    Inexact,
    Overflow,
    Rounded,
    Subnormal,
    Underflow,
    localcontext,
)
from fractions import Fraction

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.evaluation.numeric import (
    EvaluationNumericTupleV1,
    NumericValueTextSpanV1,
    complete_numeric_tuple_matches_v1,
)


def _tuple(**changes: object) -> EvaluationNumericTupleV1:
    """以独立完整标准元组模拟正文值与上下文的单项变化。

    参数:
        changes（object）表示本测试明确改变的业务字段。

    返回:
        EvaluationNumericTupleV1: 规范化后的精确标准或观测元组。
    """
    value: Mapping[str, object] = {
        "entity_ref": "AU", "metric_ref": "cost", "value_decimal": "12",
        "unit_ref": "dollars", "scale": "1000000", "currency": "AUD",
        "period_or_as_of": "2024-06-30", "qualifier": None, "tolerance_policy": "exact",
        "evidence_atom_refs": ["01940000-0000-7000-8000-000000000001"], **changes,
    }
    return EvaluationNumericTupleV1(value)


@pytest.mark.parametrize(("answer", "claim", "expected"), [
    ("成本12百万澳元", "12百万澳元", True),
    ("成本999百万澳元", "999百万澳元", False),
    ("成本12百万澳元", "999百万澳元", False),
    ("成本999百万澳元", "12百万澳元", False),
])
def test_actual_answer_and_claim_values_are_checked_despite_correct_selected_tuple(
    answer: str, claim: str, expected: bool,
) -> None:
    """候选虽然正确，回答或声明任一写成999都必须失败。"""
    answer_end = answer.encode("utf-8").index("百万".encode())
    claim_end = claim.encode("utf-8").index("百万".encode())
    assert complete_numeric_tuple_matches_v1(
        _tuple(), _tuple(), answer_text=answer, answer_value_span=NumericValueTextSpanV1(6, answer_end),
        claim_text=claim, claim_value_span=NumericValueTextSpanV1(0, claim_end),
    ) is expected


@pytest.mark.parametrize(("field", "value"), [
    ("entity_ref", "NSW"), ("metric_ref", "revenue"), ("unit_ref", "people"),
    ("scale", "1"), ("currency", "USD"), ("period_or_as_of", "2023-06-30"),
    ("qualifier", {"population": "adults"}),
    ("evidence_atom_refs", ["01940000-0000-7000-8000-000000000002"]),
])
def test_matching_text_value_does_not_cover_wrong_business_context(field: str, value: object) -> None:
    """数值相同不能掩盖实体、单位、币种、期间或证据事实错误。"""
    assert not complete_numeric_tuple_matches_v1(
        _tuple(), _tuple(**{field: value}), answer_text="12", answer_value_span=NumericValueTextSpanV1(0, 2),
        claim_text="12", claim_value_span=NumericValueTextSpanV1(0, 2),
    )


def test_unstated_context_is_explicit_and_invented_context_cannot_pass() -> None:
    """资料未说明的期间、单位或对象可以明确为空；回答补造这些信息仍判为不一致。"""
    expected = _tuple(entity_ref=None, metric_ref=None, unit_ref=None, period_or_as_of=None, currency=None)
    answer_span = NumericValueTextSpanV1(0, 2)
    claim_span = NumericValueTextSpanV1(0, 2)
    assert complete_numeric_tuple_matches_v1(
        expected,
        expected,
        answer_text="12",
        answer_value_span=answer_span,
        claim_text="12",
        claim_value_span=claim_span,
    )
    assert not complete_numeric_tuple_matches_v1(
        expected,
        _tuple(),
        answer_text="12",
        answer_value_span=answer_span,
        claim_text="12",
        claim_value_span=claim_span,
    )


@pytest.mark.parametrize("value", [12.0, "12.0", "1.2e1", "-0", "NaN"])
def test_noncanonical_gold_numbers_are_rejected(value: object) -> None:
    """标准答案不接受浮点、指数表示、负零或非规范尾零。"""
    with pytest.raises(KnowledgeContractError, match="decimal_invalid"):
        _tuple(value_decimal=value)


def test_value_spans_preserve_unicode_boundaries_and_do_not_strip_dates_or_units() -> None:
    """区间必须是原UTF-8数值，不能剔除日期与单位后再判成功。"""
    with pytest.raises(KnowledgeContractError, match="span_invalid"):
        NumericValueTextSpanV1(1, 5).read_decimal("成本12")
    with pytest.raises(KnowledgeContractError, match="value_invalid"):
        NumericValueTextSpanV1(0, 10).read_decimal("2024-06-30")
    with pytest.raises(KnowledgeContractError, match="value_invalid"):
        NumericValueTextSpanV1(0, 5).read_decimal("12元")
    with pytest.raises(KnowledgeContractError, match="tolerance_unsupported"):
        _tuple(tolerance_policy="approximate")


@pytest.mark.parametrize(("actual", "accepted"), [("12.00001", True), ("12.0001", False)])
def test_decimal_tolerance_is_frozen_in_expected_and_observed_tuple(actual: str, accepted: bool) -> None:
    """只采用原冻结绝对容差，观测侧放宽阈值仍失败。"""
    policy = {"kind": "absolute_decimal", "maximum_absolute_error": "0.00001"}
    assert complete_numeric_tuple_matches_v1(
        _tuple(tolerance_policy=policy), _tuple(value_decimal=actual, tolerance_policy=policy),
        answer_text=actual, answer_value_span=NumericValueTextSpanV1(0, len(actual)),
        claim_text=actual, claim_value_span=NumericValueTextSpanV1(0, len(actual)),
    ) is accepted
    assert not complete_numeric_tuple_matches_v1(
        _tuple(tolerance_policy=policy),
        _tuple(value_decimal=actual, tolerance_policy={"kind": "absolute_decimal", "maximum_absolute_error": "1"}),
        answer_text=actual, answer_value_span=NumericValueTextSpanV1(0, len(actual)),
        claim_text=actual, claim_value_span=NumericValueTextSpanV1(0, len(actual)),
    )


@pytest.mark.parametrize(("text", "start", "end"), [
    ("120", 0, 2), ("-12", 1, 3), ("1,200", 2, 5), ("12e3", 0, 2),
    ("12e3", 3, 4), ("12E3", 3, 4), ("12 e 3", 5, 6), ("12 E + 3", 7, 8),
    ("12 e 3", 0, 2), ("12 E - 3", 0, 2),
    ("\N{MINUS SIGN}12", 3, 5), ("\N{FULLWIDTH HYPHEN-MINUS}12", 3, 5),
    ("\N{SMALL HYPHEN-MINUS} 12", 4, 6), ("\N{FULLWIDTH PLUS SIGN}12", 3, 5),
    ("１２3", 6, 7), ("12３", 0, 2),
])
def test_numeric_span_cannot_select_part_of_a_larger_value(text: str, start: int, end: int) -> None:
    """不能截取整数、Unicode 符号或含空白指数的局部数字，所有位置仍按原 UTF-8 字节。"""
    with pytest.raises(KnowledgeContractError, match="partial_value"):
        NumericValueTextSpanV1(start, end).read_decimal(text)


def _numeric_tuple(value: str, tolerance: str, *, unit: str = "unit") -> EvaluationNumericTupleV1:
    """构造真实冻结合同对象，不替换数值解析、正文验证或规范 JSON。"""
    policy: object = (
        "exact" if tolerance == "exact"
        else {"kind": "absolute_decimal", "maximum_absolute_error": tolerance}
    )
    return EvaluationNumericTupleV1({
        "entity_ref": "entity", "metric_ref": "metric", "value_decimal": value,
        "unit_ref": unit, "scale": "1", "currency": None, "period_or_as_of": None,
        "qualifier": None, "tolerance_policy": policy,
        "evidence_atom_refs": ["0194c888-8000-7000-8000-000000000001"],
    })


def _matches(
    expected: str, observed: str, tolerance: str, *, answer: str | None = None,
    claim: str | None = None, observed_unit: str = "unit",
) -> bool:
    """让两个实际文本区间与独立观测元组分别经过生产评分入口。"""
    answer = observed if answer is None else answer
    claim = observed if claim is None else claim
    return complete_numeric_tuple_matches_v1(
        _numeric_tuple(expected, tolerance), _numeric_tuple(observed, tolerance, unit=observed_unit),
        answer_text=answer, answer_value_span=NumericValueTextSpanV1(0, len(answer.encode("utf-8"))),
        claim_text=claim, claim_value_span=NumericValueTextSpanV1(0, len(claim.encode("utf-8"))),
    )


def _context_state(context: Context) -> tuple[object, ...]:
    """保存调用方精度、指数范围、舍入、标记与 traps，检查被调用方无外部副作用。"""
    return (
        context.prec, context.Emin, context.Emax, context.rounding, context.capitals,
        context.clamp, dict(context.flags), dict(context.traps),
    )


@pytest.mark.parametrize("context_mode", ("ordinary", "bounded_traps", "bounded_no_traps", "bounded_half_even"))
@pytest.mark.parametrize(
    ("expected", "observed", "tolerance"),
    (
        pytest.param("0", "1000", "1000", id="large-inclusive-tolerance"),
        pytest.param("0", "1000", "999", id="large-outside-tolerance"),
        pytest.param("0", "-1000", "1000", id="negative-inclusive-tolerance"),
        pytest.param("0", "0.0001", "0.0001", id="small-inclusive-tolerance"),
        pytest.param("0", "0.0001", "0", id="small-outside-tolerance"),
        pytest.param("9" * 128, "9" * 128, "exact", id="maximum-exact-match"),
        pytest.param("9" * 128, "9" * 127 + "8", "exact", id="maximum-exact-mismatch"),
        pytest.param("9" * 128, "0." + "0" * 125 + "1", "9" * 128, id="mixed-magnitudes-inside"),
        pytest.param("-" + "9" * 127, "0." + "0" * 125 + "1", "9" * 127, id="mixed-magnitudes-outside"),
    ),
)
def test_numeric_score_is_independent_of_decimal_context(
    context_mode: str, expected: str, observed: str, tolerance: str,
) -> None:
    """正常和收窄的调用环境均与精确有理数参照一致，包括128字符大小数相减。"""
    maximum = Fraction(0) if tolerance == "exact" else Fraction(tolerance)
    reference = abs(Fraction(observed) - Fraction(expected)) <= maximum
    with localcontext() as context:
        if context_mode != "ordinary":
            context.prec, context.Emin, context.Emax = 3, 0, 2
            context.rounding = ROUND_HALF_EVEN if context_mode == "bounded_half_even" else ROUND_DOWN
            context.clamp = 1
            for signal in (Overflow, Underflow, Subnormal, Clamped, Inexact, Rounded):
                context.traps[signal] = context_mode == "bounded_traps"
        before = _context_state(context)
        assert _matches(expected, observed, tolerance) is reference
        assert _context_state(context) == before


@pytest.mark.parametrize("field", ("answer", "claim", "observed"))
def test_numeric_score_still_checks_each_independent_value(field: str) -> None:
    """固定运算上下文不能绕过回答、主张或观测元组的任何一个越界值。"""
    values = {"answer": "1000", "claim": "1000", "observed": "1000"}
    values[field] = "1001"
    assert not _matches("0", values["observed"], "1000", answer=values["answer"], claim=values["claim"])


def test_numeric_score_still_requires_complete_business_context() -> None:
    """正文与数值均匹配时，不同单位仍不能获得正确分。"""
    assert not _matches("1000", "1000", "exact", observed_unit="different-unit")


def test_numeric_score_is_independent_of_default_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认模板被修改后，新建评分上下文仍完整自持策略，且不改写该模板。"""
    with localcontext():
        monkeypatch.setattr(DefaultContext, "prec", 3)
        monkeypatch.setattr(DefaultContext, "Emin", 0)
        monkeypatch.setattr(DefaultContext, "Emax", 2)
        monkeypatch.setattr(DefaultContext, "rounding", ROUND_DOWN)
        monkeypatch.setattr(DefaultContext, "clamp", 1)
        for signal in (Overflow, Subnormal, Clamped, Inexact, Rounded):
            monkeypatch.setitem(DefaultContext.traps, signal, True)
            monkeypatch.setitem(DefaultContext.flags, signal, True)
        before = _context_state(DefaultContext)
        assert _matches("0", "1000", "1000")
        assert _matches("0", "0.0001", "0.0001")
        assert _context_state(DefaultContext) == before
