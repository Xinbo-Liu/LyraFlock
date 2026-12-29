"""数值原文的有界十进制读取；不识别业务实体、单位、日期含义或换算数值。"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal

from agent_contracts.foundation.numeric import source_decimal_v1
from agent_contracts.knowledge.primitives import KnowledgeContractError

_NUMERIC_SIGNS = "+-−﹣－﹢＋"
_EXPONENT_BEFORE_VALUE = re.compile(r"[0-9]\s*[eE]\s*[" + re.escape(_NUMERIC_SIGNS) + r"]?\s*\Z")
_VALUE_CONTINUATION = re.compile(r"(?:\d|[.,]\d|\s*[eE]\s*[" + re.escape(_NUMERIC_SIGNS) + r"]?\s*\d)")


def decimal_text_span_v1(raw: bytes, start: int, end: int) -> Decimal:
    """读取实际正文完整数值，复用原格式词法并拒绝截断、邻接拼接和空白指数。

    本函数只校验原区间和值，不核实体、单位、期间或完整业务语义。
    """
    if not 0 <= start < end <= len(raw):
        raise KnowledgeContractError("numeric_text_span_invalid")
    try:
        prefix = raw[:start].decode("utf-8", errors="strict")
        suffix = raw[end:].decode("utf-8", errors="strict")
        text = raw[start:end].decode("utf-8", errors="strict")
    except UnicodeError:
        raise KnowledgeContractError("numeric_text_span_invalid") from None
    # 只在边界判断中跨过不可见格式字符；原正文与数值区间均保持逐字不变。
    prefix = "".join(char for char in prefix if unicodedata.category(char) not in {"Cf", "Mn", "Me"})
    suffix = "".join(char for char in suffix if unicodedata.category(char) not in {"Cf", "Mn", "Me"})
    preceding, preceding_nonspace = prefix[-1:], prefix.rstrip()[-1:]
    if (
        (preceding and (preceding.isdecimal() or preceding in ".," + _NUMERIC_SIGNS))
        or (preceding_nonspace and preceding_nonspace in _NUMERIC_SIGNS)
        or _EXPONENT_BEFORE_VALUE.search(prefix) is not None
        or _VALUE_CONTINUATION.match(suffix) is not None
    ):
        raise KnowledgeContractError("numeric_text_partial_value")
    # 输出正文允许单位紧邻数值；来源提取排除字母编号的边界不适用于已定位的输出区间。
    canonical = source_decimal_v1(text)
    if canonical is None:
        raise KnowledgeContractError("numeric_text_value_invalid")
    return Decimal(canonical)
