"""数值评分同时核正文值与完整业务元组；正确 fact_id 不能替代实际文字中的数值。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)

from agent_contracts.knowledge.numeric import decimal_text_span_v1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_scalar_unicode_v1,
    require_uuidv7_v1,
)

_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?\Z")
_FIELDS = frozenset({
    "entity_ref", "metric_ref", "value_decimal", "unit_ref", "scale", "currency",
    "period_or_as_of", "qualifier", "tolerance_policy", "evidence_atom_refs",
})


@dataclass(frozen=True, slots=True, init=False, repr=False)
class EvaluationNumericTupleV1:
    """完整标准或正文观测元组；保存规范对象而不生成另一层身份摘要。"""

    _canonical: bytes

    def __init__(self, value: Mapping[str, object]) -> None:
        """冻结已知业务字段和显式未说明项，禁止浮点、空事实引用及未实现的容差策略。

        参数:
            value（Mapping[str, object]）表示从标准证据或实际文本独立提取的完整元组。
        """
        if set(value) != _FIELDS:
            raise KnowledgeContractError("evaluation_numeric_fields_invalid")
        for name in ("entity_ref", "metric_ref", "unit_ref"):
            if value[name] is not None and (not isinstance(value[name], str) or not value[name]):
                raise KnowledgeContractError("evaluation_numeric_context_missing")
        _decimal(value["value_decimal"])
        if _decimal(value["scale"]) <= 0:
            raise KnowledgeContractError("evaluation_numeric_scale_invalid")
        currency = value["currency"]
        if currency is not None and (not isinstance(currency, str) or re.fullmatch(r"[A-Z]{3}", currency) is None):
            raise KnowledgeContractError("evaluation_numeric_currency_invalid")
        period = value["period_or_as_of"]
        if period is not None and (not isinstance(period, str | Mapping) or not period):
            raise KnowledgeContractError("evaluation_numeric_period_missing")
        if value["qualifier"] is not None and not isinstance(value["qualifier"], Mapping):
            raise KnowledgeContractError("evaluation_numeric_qualifier_invalid")
        _tolerance(value["tolerance_policy"])
        refs = value["evidence_atom_refs"]
        if (
            not isinstance(refs, list | tuple) or not refs
            or any(not isinstance(ref, str) or not ref for ref in refs)
            or list(refs) != sorted(set(refs))
        ):
            raise KnowledgeContractError("evaluation_numeric_evidence_refs_invalid")
        for reference in refs:
            require_uuidv7_v1(reference, field_name="evaluation_numeric_evidence_atom_ref")
        object.__setattr__(self, "_canonical", canonical_json_bytes_v1(value))

    def to_object(self) -> Mapping[str, object]:
        """返回独立对象；调用方不能通过嵌套字典修改已冻结的元组。

        返回:
            Mapping[str, object]: 完整十字段规范元组。
        """
        return decode_canonical_json_object_v1(self._canonical, field_name="evaluation numeric tuple")


@dataclass(frozen=True, slots=True)
class NumericValueTextSpanV1:
    """独立正文观测中数值的 UTF-8 区间；不根据候选值搜索、剔除日期或挑选匹配数字。"""

    byte_start: int
    byte_end: int

    def __post_init__(self) -> None:
        """拒绝空、反向、布尔或超过固定模型输出限额的区间。"""
        if (
            type(self.byte_start) is not int or type(self.byte_end) is not int
            or not 0 <= self.byte_start < self.byte_end <= 262144
        ):
            raise KnowledgeContractError("evaluation_numeric_text_span_invalid")

    def read_decimal(self, text: str) -> Decimal:
        """直接解析原区间数值，既不回取候选，也不修剪额外正文。

        参数:
            text（str）表示本次实际 answer_text 或 claim_text，不能传入标准答案。

        返回:
            Decimal: 实际 UTF-8 码点边界内十进制值；越界或混入非数字文本时报错。
        """
        require_scalar_unicode_v1(text, field_name="evaluation numeric text")
        raw = text.encode("utf-8")
        if len(raw) > 262144 or self.byte_end > len(raw):
            raise KnowledgeContractError("evaluation_numeric_text_span_invalid")
        return decimal_text_span_v1(raw, self.byte_start, self.byte_end)



def complete_numeric_tuple_matches_v1(
    expected: EvaluationNumericTupleV1,
    observed: EvaluationNumericTupleV1,
    *,
    answer_text: str,
    answer_value_span: NumericValueTextSpanV1,
    claim_text: str,
    claim_value_span: NumericValueTextSpanV1,
) -> bool:
    """元组所有字段和两处真实正文值都一致才计一，任一不符计零。

    正文区间和上下文须由冻结评测器或独立人工观测提供。本函数验证该观测与原文本一致，
    不自行证明区间覆盖全部声明，也不证明实体、期间等人工语义标注正确；这两项仍须单列复核。

    参数:
        expected（EvaluationNumericTupleV1）表示独立标准证据形成的完整真值。
        observed（EvaluationNumericTupleV1）表示实际文字形成的完整元组，不能从选中的 NumericClaim.fact_id 复制。
        answer_text（str）表示本次原始回答文字。
        answer_value_span（NumericValueTextSpanV1）表示回答内该数值声明的原字节位置。
        claim_text（str）表示本次原始声明文字。
        claim_value_span（NumericValueTextSpanV1）表示声明内该数值的原字节位置。

    返回:
        bool: 完整元组与两个实际数值都匹配时为真；畸形观测抛错，不制造有效分母。
    """
    if type(expected) is not EvaluationNumericTupleV1 or type(observed) is not EvaluationNumericTupleV1:
        raise KnowledgeContractError("evaluation_numeric_tuple_invalid")
    if type(answer_value_span) is not NumericValueTextSpanV1 or type(claim_value_span) is not NumericValueTextSpanV1:
        raise KnowledgeContractError("evaluation_numeric_text_span_invalid")
    answer_value = answer_value_span.read_decimal(answer_text)
    claim_value = claim_value_span.read_decimal(claim_text)
    standard, actual = dict(expected.to_object()), dict(observed.to_object())
    expected_value, observed_value = _decimal(standard.pop("value_decimal")), _decimal(actual.pop("value_decimal"))
    tolerance = _tolerance(standard["tolerance_policy"])
    # 每个值至多128字符；260位覆盖最小小数与最大整数相减。全部运算策略由本次评分持有，
    # 不继承调用方或 DefaultContext 的指数范围、clamp、flags 与 traps，避免异常或错误评分。
    context = Context(
        prec=260,
        rounding=ROUND_HALF_EVEN,
        Emin=MIN_EMIN,
        Emax=MAX_EMAX,
        capitals=1,
        clamp=0,
        flags=[],
        traps=[InvalidOperation, DivisionByZero, Overflow],
    )
    with localcontext(context):
        return standard == actual and all(
            abs(value - expected_value) <= tolerance for value in (answer_value, claim_value, observed_value)
        )


def _decimal(value: object) -> Decimal:
    """只接受规范精确十进制文本，负零、指数和过长值均不可冒充标准元组。

    参数:
        value（object）表示标准元组的值或缩放文本。

    返回:
        Decimal: 不经过二进制浮点的精确数值。
    """
    if not isinstance(value, str) or len(value) > 128 or _DECIMAL.fullmatch(value) is None or value == "-0":
        raise KnowledgeContractError("evaluation_numeric_decimal_invalid")
    return Decimal(value)


def _tolerance(value: object) -> Decimal:
    """只消费样本摘要已冻结的精确或绝对十进制容差，不读取本次模型结果调整阈值。

    参数:
        value（object）表示完整容差策略，精确比较用 exact，尾差容差显式保存 kind 与 maximum_absolute_error。

    返回:
        Decimal: 非负绝对误差上限；未知策略或缺项一律拒绝。
    """
    if value == "exact":
        return Decimal(0)
    if (
        not isinstance(value, Mapping) or set(value) != {"kind", "maximum_absolute_error"}
        or value["kind"] != "absolute_decimal"
    ):
        raise KnowledgeContractError("evaluation_numeric_tolerance_unsupported")
    maximum = _decimal(value["maximum_absolute_error"])
    if maximum < 0:
        raise KnowledgeContractError("evaluation_numeric_tolerance_invalid")
    return maximum
