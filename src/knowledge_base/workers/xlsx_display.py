"""根据工作簿样式和纪年还原可核对的单元格显示。未解释的样式保留底层值和格式。"""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext

_BUILTIN = {
    0: "General", 1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00", 9: "0%", 10: "0.00%",
    14: "m/d/yy", 15: "d-mmm-yy", 16: "d-mmm", 17: "mmm-yy",
    18: "h:mm AM/PM", 19: "h:mm:ss AM/PM", 20: "h:mm", 21: "h:mm:ss", 22: "m/d/yy h:mm", 49: "@",
    37: "#,##0;(#,##0)", 38: "#,##0;[Red](#,##0)", 39: "#,##0.00;(#,##0.00)", 40: "#,##0.00;[Red](#,##0.00)",
}
_DATE_TOKEN = re.compile(r'y+|m+|d+|h+|s+|AM/PM|"[^"]*"|\\.|[ /:.\-年月日时分秒]', re.I)
_LITERAL = r'(?:"[^"]*"|\\.|[ $¥￥€£()+\-])*'
_DECIMAL = re.compile(rf'(?P<prefix>{_LITERAL})(?P<group>#,##)?(?P<whole>0+)(?:\.(?P<fraction>0*#*))?'
                      rf'(?P<percent>%?)(?P<suffix>{_LITERAL})')
_FORMAT_TOKENS = re.compile(r'"[^"]*"|\\.|[^";\\]+|;')
_COLOR = re.compile(r'^\[(?:Black|Blue|Cyan|Green|Magenta|Red|White|Yellow|Color\d+)\]', re.I)


@dataclass(frozen=True, slots=True)
class CellDisplay:
    """区分单元格显示文本与可用于计算的精确值，并标明显示是否已核实。"""

    text: str
    verbatim: bool = True
    numeric_value: str | None = None
    unit: str = ""


def _literal_text(part: str) -> str:
    return re.sub(r'"([^"]*)"|\\(.)', lambda m: m[1] if m[1] is not None else m[2], part)


def _format_sections(code: str) -> list[str]:
    tokens = _FORMAT_TOKENS.findall(code)
    if "".join(tokens) != code:
        return []
    sections = [""]
    for token in tokens:
        if token == ";":
            sections.append("")
        else:
            sections[-1] += token
    return sections if len(sections) <= 4 else []


def _calendar_text(number: Decimal, code: str, date1904: bool) -> str | None:
    tokens = _DATE_TOKEN.findall(code)
    fields = {token.lower() for token in tokens if token[0].lower() in "ymdhs"}
    # 连续同字母是一个格式字段。星期和月份名称依赖区域设置，保留为未核实显示。
    if "".join(tokens) != code or not fields or fields - {"yy", "yyyy", "m", "mm", "d", "dd", "h", "hh", "s", "ss"}:
        return None
    if not 0 <= number <= 2_958_465:
        return None
    days = int(number)
    has_time = bool(fields & {"h", "hh", "s", "ss"})
    seconds = int(((number - days) * 86400).to_integral_value(rounding=ROUND_HALF_UP)) if has_time else 0
    days += seconds // 86400
    hour, minutes = divmod(seconds // 60 % 1440, 60)
    if not date1904 and days in (0, 60):
        year, month, day = (1900, 1, 0) if days == 0 else (1900, 2, 29)
    else:
        base = date(1904, 1, 1) if date1904 else date(1899, 12, 31)
        try:
            actual = base + timedelta(days=days - int(not date1904 and days > 60))
        except OverflowError:
            return None
        year, month, day = actual.year, actual.month, actual.day
    values = {"y": year, "d": day, "h": hour, "s": seconds % 60}
    if any(token.upper() == "AM/PM" for token in tokens):
        values["h"] = hour % 12 or 12
    result: list[str] = []
    last_field = ""
    for index, token in enumerate(tokens):
        lower = token.lower()
        if token.startswith(('"', '\\')):
            result.append(token.strip('"') if token.startswith('"') else token[1:])
        elif lower == "am/pm":
            result.append("AM" if hour < 12 else "PM")
        elif lower[0] in "ymdhs":
            field = lower[0]
            next_field = next((t[0].lower() for t in tokens[index + 1:] if t[0].lower() in "ymdhs"), "")
            value = (minutes if last_field == "h" or next_field == "s" else month) if field == "m" else values[field]
            result.append(str(value % 100 if lower == "yy" else value).zfill(len(token)))
            last_field = field
        else:
            result.append(token)
    return "".join(result)


def _number_text(number: Decimal, code: str, *, has_literal: bool, negative_section: bool) -> CellDisplay | None:
    pattern = _DECIMAL.fullmatch(code)
    if pattern is None:
        return None
    whole, fraction = pattern["whole"], pattern["fraction"] or ""
    if len(whole) + len(fraction) >= 100:
        return None
    with localcontext() as context:
        context.prec = max(32, len(number.as_tuple().digits), number.adjusted() + len(fraction) + 5) + 4
        scaled = number * (100 if pattern["percent"] else 1)
        rounded = scaled.quantize(Decimal(1).scaleb(-len(fraction)), rounding=ROUND_HALF_UP)
        digits, _, decimals = format(abs(rounded), "f").partition(".")
        digits = digits.zfill(len(whole))
        if pattern["group"]:
            digits = format(int(digits), ",")
        decimals = decimals.rstrip("0").ljust(fraction.count("0"), "0")
        shown = ("-" if rounded < 0 and not negative_section else "") + _literal_text(pattern["prefix"])
        shown += digits + ("." + decimals if decimals else "") + pattern["percent"] + _literal_text(pattern["suffix"])
        # 算术沿用单元格精度，百分比按显示单位换算，补零编号和公式缓存不生成数值事实。
        fact = format(scaled, "f") if has_literal and len(whole) == 1 else None
        return CellDisplay(shown, numeric_value=fact, unit=pattern["percent"])


def display_cell(text: str, *, cell_type: str, literal: str | None, number_format: str, date1904: bool) -> CellDisplay:
    """按单元格类型选择显示分段。只有实际数值字面量可产生计算来源。"""
    unknown = CellDisplay(f"底层值 {text}（格式 {number_format[:255]}，显示文本未核实）", verbatim=False)
    if len(number_format) > 255:
        return unknown
    code = number_format
    if code.startswith("builtin:") and code[8:].isdigit():
        code = _BUILTIN.get(int(code[8:]), code)
    sections = _format_sections(code)
    if not sections:
        return unknown
    if cell_type == "b":
        return CellDisplay(text.upper())
    if cell_type == "d":
        try:
            timestamp = datetime.fromisoformat(text)
        except ValueError:
            return unknown
        if timestamp.tzinfo is not None:
            return unknown
        day = timestamp.date()
        days = (day - (date(1904, 1, 1) if date1904 else date(1899, 12, 31))).days
        seconds = timestamp.hour * 3600 + timestamp.minute * 60 + timestamp.second
        serial = Decimal(days + int(not date1904 and day >= date(1900, 3, 1)))
        serial += (Decimal(seconds) + Decimal(timestamp.microsecond).scaleb(-6)) / 86400
        shown = _calendar_text(serial, sections[0], date1904)
        return CellDisplay(shown) if shown is not None else unknown
    if cell_type != "n" or not text:
        text_section = sections[3] if len(sections) == 4 else sections[0] if len(sections) == 1 and "@" in code else "@"
        if not text_section:
            return CellDisplay("")
        mask = re.fullmatch(rf'({_LITERAL})@({_LITERAL})', text_section)
        return CellDisplay(_literal_text(mask[1]) + text + _literal_text(mask[2])) if mask else unknown
    if code.casefold() == "general" or code == "@":
        return CellDisplay(text, numeric_value=literal if code != "@" else None)
    number = Decimal(text)
    # 含条件的自定义格式不能按正负号盲选分段。
    if any(re.search(r'\[[<>=]', section) for section in sections):
        return unknown
    negative_section = number < 0 and len(sections) >= 2
    index = 1 if negative_section else 2 if number == 0 and len(sections) >= 3 else 0
    code = _COLOR.sub("", sections[index])
    if not code:
        return CellDisplay("")
    rendered_date = _calendar_text(number, code, date1904)
    if rendered_date is not None:
        return CellDisplay(rendered_date)
    return _number_text(number, code, has_literal=literal is not None, negative_section=negative_section) or unknown
