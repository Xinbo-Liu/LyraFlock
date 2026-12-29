"""跨来源共用的精确十进制词法和 UTF-8 原文位置；不推断单位或业务含义。"""

import re
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation

# 仅表达可逐字定位的十进制写法。日期和编号是否属于业务数值由上下文判断，不在这里猜测。
SOURCE_DECIMAL_PATTERN_V1 = r"[+\-−]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?(?:[eE][+\-]?[0-9]+)?"

# 提取和字节回读共用完整 token 边界；Unicode 十进制数字与不支持的符号不能被截掉后冒充独立值。
SOURCE_DECIMAL_TOKEN_PATTERN_V1 = re.compile(
    r"(?<![A-Za-z\d_.,+\-−﹣－﹢＋])(" + SOURCE_DECIMAL_PATTERN_V1 + r")(?![A-Za-z\d_]|[.,]\d)"
)
# 右边界的 [.,]\d 需要两个原文码点，分页提取与字节回读都保留这段上下文。
_TOKEN_LOOKAHEAD = 2

def source_decimal_v1(text: str) -> str | None:
    """保留实际有限值的全部精度；过长原文、指数或不支持的表达式不生成候选。

    原文位置由调用方保留。本函数只规范数值表示，不推断百分比、币种、期间或公式结果。
    """
    if (not isinstance(text, str) or not 1 <= len(text) <= 128
            or re.fullmatch(SOURCE_DECIMAL_PATTERN_V1, text) is None):
        return None
    try:
        value = Decimal(text.replace(",", "").replace("−", "-"))
    except InvalidOperation:
        return None
    exponent = value.as_tuple().exponent
    if not value.is_finite() or type(exponent) is not int or abs(exponent) > 128:
        return None
    canonical = format(value, "f")
    if "." in canonical:
        canonical = canonical.rstrip("0").rstrip(".")
    return None if len(canonical) > 128 else "0" if value == 0 else canonical


def source_decimal_at_v1(raw: bytes, start: int, end: int) -> str | None:
    """只读取候选及前一码点、后两码点，用提取端同一规则核对完整数值边界。

    相邻 UTF-8 码点严格解码，不能按单字节判断多字节数字或忽略损坏字节。
    邻接窗口最多十二字节，不为每个数值重复解码整段正文。
    """
    if not 0 <= start < end <= len(raw) or end - start > 384:
        return None
    # 从已声明的端点定位邻接码点；扫描步数受 UTF-8 四字节上限约束。
    before_start = start
    if before_start:
        before_start -= 1
        while before_start > 0 and raw[before_start] & 0xC0 == 0x80:
            before_start -= 1
            if start - before_start > 4:
                return None
    after_end = end
    for _ in range(_TOKEN_LOOKAHEAD):
        if after_end == len(raw):
            break
        scalar_start = after_end
        after_end += 1
        while after_end < len(raw) and raw[after_end] & 0xC0 == 0x80:
            after_end += 1
            if after_end - scalar_start > 4:
                return None
    try:
        before = raw[before_start:start].decode("utf-8")
        text = raw[start:end].decode("utf-8")
        after = raw[end:after_end].decode("utf-8")
    except UnicodeError:
        return None
    match = SOURCE_DECIMAL_TOKEN_PATTERN_V1.match(before + text + after, len(before))
    if match is None or match.end(1) != len(before) + len(text):
        return None
    return source_decimal_v1(text)


def text_number_positions(text: str, *, start: int = 0, end: int | None = None) -> Iterator[tuple[int, int, str]]:
    """在原文上识别字符切片内的完整数值，返回相对切片起点的 UTF-8 字节区间。"""
    start, end, _ = slice(start, end).indices(len(text))
    previous_scalar, previous_byte = start, 0
    for match in SOURCE_DECIMAL_TOKEN_PATTERN_V1.finditer(text, start, end + _TOKEN_LOOKAHEAD):
        if match.end(1) > end:
            break
        value = source_decimal_v1(match[1])
        if value is None:
            continue
        byte_start = previous_byte + len(text[previous_scalar:match.start(1)].encode("utf-8"))
        byte_end = byte_start + len(match[1].encode("utf-8"))
        previous_scalar, previous_byte = match.end(1), byte_end
        yield byte_start, byte_end, value
