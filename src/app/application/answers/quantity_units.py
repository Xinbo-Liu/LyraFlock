"""数量的精确换算、计价分母和受理的展示单位约定。"""

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from fractions import Fraction

from pydantic import JsonValue

from agent_contracts.foundation.numeric import source_decimal_v1
from app.application.answers.instructions import user_instructions
from app.application.answers.settings import accepted_settings

# 单位与比较操作是数量语法。业务指标、机构名和各份材料的数值均取自当次原文。
_DENOMINATOR = r"(?:\s*[/／]\s*(?:(?!的|同比|环比|这一)[\w·²³^])+)?"
COUNT_UNIT = r"[亿万千百]?[件个台份套箱批次支辆张人组条]"
CURRENCY = r"[亿万千百]?(?:美元|港元|欧元|日元|元)"
# 量纲转换仅用于精确等值比对；行业指标和计数对象仍须来自对应原文。
MEASUREMENT_UNITS: dict[str, tuple[str, Fraction]] = {
    name: (base, factor) for base, factor, spellings in (
        ("米", Fraction(1), ("米", "m")), ("米", Fraction(1000), ("千米", "公里", "km")),
        ("米", Fraction(1, 100), ("厘米", "cm")), ("米", Fraction(1, 1000), ("毫米", "mm")),
        ("克", Fraction(1), ("克", "g")), ("克", Fraction(1000), ("千克", "公斤", "kg")),
        ("升", Fraction(1), ("升", "L")), ("升", Fraction(1, 1000), ("毫升", "mL")),
        ("秒", Fraction(1, 1000), ("毫秒", "ms")), ("秒", Fraction(1), ("秒", "s")),
        ("秒", Fraction(60), ("分钟", "min")), ("秒", Fraction(3600), ("小时", "个小时", "h")),
        ("月", Fraction(1), ("个月",)), ("工作日", Fraction(1), ("个工作日", "工作日")),
        ("自然日", Fraction(1), ("个自然日", "自然日")),
        ("摄氏度", Fraction(1), ("摄氏度", "℃", "°C")), ("华氏度", Fraction(1), ("华氏度", "℉", "°F")),
    ) for name in spellings
}
UNIT = (r"(?:个?百分点|[%％]|" + CURRENCY + "|"
         + "|".join(map(re.escape, sorted(MEASUREMENT_UNITS, key=len, reverse=True)))
         + "|" + COUNT_UNIT + r"|[A-Za-zµμ]{1,12})(?![A-Za-z0-9_µμ])" + _DENOMINATOR)
_DISPLAY_UNIT = re.compile(r"(?:^|[；;（(，,、])\s*(?:本文|本报告|本次|本表)?(?P<field>[\w·-]{0,10}?单位)\s*"
                           r"(?:[：:]|为|采用)\s*(?:人民币)?(" + UNIT + r")", re.M)
_SCALE = {"亿": 100_000_000, "万": 10_000, "千": 1000, "百": 100}
_RATE_UNITS = {"%": "%", "％": "%", "百分点": "百分点", "个百分点": "百分点"}


def quantity(number: str, unit: str) -> tuple[str, Fraction] | None:
    """共享十进制原值合同，以精确有理数统一量级，百分点和相对百分比各自保留。"""
    canonical = source_decimal_v1(number)
    if canonical is None:
        return None
    value = Fraction(canonical)
    if rate := _RATE_UNITS.get(unit):
        return rate, value
    unit = re.sub(r"\s*[/／]\s*", "/", unit)
    base, factor = unit_basis(unit)
    return base, value * factor


def unit_basis(unit: str) -> tuple[str, Fraction]:
    """返回带原计价分母的基本单位和相对换算系数。"""
    base, separator, denominator = unit.partition("/")
    if base in MEASUREMENT_UNITS:
        base, factor = MEASUREMENT_UNITS[base]
    else:
        factor = Fraction(_SCALE.get(base[:1], 1))
        if factor != 1:
            base = base[1:]
    return base + separator + denominator, factor


_UNIT_VALUE = re.compile(r"(?:人民币)?(" + UNIT + r")(列示|展示|计量|报告)?")
_DOCUMENT_SETTING = ("原报告", "原文", "原件", "原文件", "来源")


def display_units_for(statements: tuple[str, ...], history: JsonValue = None) -> dict[str, str]:
    """从已授权且被点名的历史字段与当前指令确定每个量纲唯一的展示单位。"""
    return display_units_from(accepted_settings(statements, history))


def display_units_from(settings: Iterable[tuple[str, str, str | None]]) -> dict[str, str]:
    """从同一份已受理设置解析各量纲的展示单位。"""
    fields: dict[tuple[str, str], str] = {}
    for scope, field, value in settings:
        if field.startswith(_DOCUMENT_SETTING):
            continue
        key = field.removesuffix("单位")
        referring = not scope or scope in {"本项目", "该项目"}
        if value is None or ((m := _UNIT_VALUE.fullmatch(value)) and (field.endswith("单位") or m[2])):
            if referring:
                fields = {item: unit for item, unit in fields.items() if item[1] != key}
            if value is None:
                fields.pop((scope, key), None)
            elif m:
                fields[scope, key] = m[1]
    choices: dict[str, set[str]] = defaultdict(set)
    for unit in fields.values():
        choices[unit_basis(unit)[0]].add(unit)
    return {basis: next(iter(options)) for basis, options in choices.items() if len(options) == 1}


def declared_units(intro: str) -> Iterator[str]:
    """读取数量前的正文单位声明。材料引述、代码和 Markdown 引用块不声明报告单位。"""
    lines = (line for line in intro.splitlines() if not line.lstrip().startswith(">"))
    for clause in user_instructions("\n".join(lines), split_clauses=False):
        for line in re.sub(r"[*_`~]", "", clause).splitlines():
            start = 0
            for match in _DISPLAY_UNIT.finditer(line):
                before = line[start:match.start()].strip()
                preamble = re.split("[，,]", before, maxsplit=1)[0]
                if not before or preamble.startswith(("按", "依")) and preamble.endswith(("约定", "口径")):
                    if match["field"].startswith(_DOCUMENT_SETTING):
                        continue
                    yield match[2]
                    start = match.end()
