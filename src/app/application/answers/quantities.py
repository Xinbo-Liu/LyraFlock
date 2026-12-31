"""把交付正文中的数量断言与同一来源、同一口径的已读事实或计算结果比较。"""

import re
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
from itertools import chain, groupby
from pathlib import PurePath

from agent_contracts.foundation.numeric import SOURCE_DECIMAL_PATTERN_V1, source_decimal_v1, text_number_positions
from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json
from agent_contracts.tasks.models import (
    CalculationRecord,
    SourceCitation,
    TaskDirectQuote,
    TaskObservation,
    TaskValidationIssue,
)
from app.application.answers.citations import (
    CITED_ORIGIN,
    AnswerCitation,
    answer_block_lines,
    answer_code_ranges,
    answer_heading_ranges,
    quote_positions,
)
from app.application.answers.instructions import (
    CONDITIONAL,
    CONTRAST,
    user_instructions,
)
from app.application.answers.quantity_captions import repeats_source_field, source_caption
from app.application.answers.quantity_units import (
    COUNT_UNIT,
    CURRENCY,
    MEASUREMENT_UNITS,
    UNIT,
    declared_units,
    display_units_for,
    quantity,
    unit_basis,
)
from app.application.answers.settings import PERIOD, period_name

_DIGITS = "零一二三四五六七八九十"
_QUANTITY = re.compile(r"(?<![A-Za-z0-9_.])(" + SOURCE_DECIMAL_PATTERN_V1 + r")\s*(" + UNIT + r")|"
                       r"(?<![\d.])([" + _DIGITS + r"0-9])成([一二三四五六七八九1-9])?"
                       r"(?=$|[\s\W]|的|以上|以下|左右|上下)")
# 仅由原件自身的结构边界拆分主体。无边界时，保留完整原名作为字段的一部分。
_ENTITY = re.compile(r"([\u3400-\u9fffA-Za-z0-9·_-]{1,64}?)(?=\s*[（(]?(?<!\d)(?:19|20)\d{2}\s*年)")
_ENTITY_INTRO = re.compile(r"^(?:关于|对于|针对|(?:已(?:经)?)?(?:找|查|搜|检索|读)到)")
_COMPARISON = re.compile(r"同比|[较比](?:上年|去年)(?:同期)?|环比|较上(?:季|月|期)")
_DIRECTIONS = (dict.fromkeys(["下降", "下滑", "下跌", "减少", "降低", "回落", "收缩", "降幅"], -1)
               | dict.fromkeys(["上升", "上涨", "增加", "增长", "提高", "提升", "增幅"], 1) | {"持平": 0})
_TREND = re.compile("(?:" + "|".join(_DIRECTIONS) + ")(?![额率量])")
_RELATIVE_CHANGE = re.compile(r"\s*[,，]\s*(?:" + _COMPARISON.pattern + r")\s*(?:" + _TREND.pattern + r")?\s*")
_REPORT = re.compile(r"(?:披露|载明|显示|表明|记载|记录|列示|提供|实现|录得|报告称|据称|指出|确认|"
                     r"核实|核查|核对|核验|查阅|摘录)(?:了|到)?")
_SOURCE_NOUN = r"(?:[\u3400-\u9fff]报(?!告|表)|报告|报表|公告|附件|资料|材料|原件|原文|文献|台账|实测结果|实测数据)"
_INTRODUCES = re.compile(r"[:：]\s*$|(?:如下|以下|下列|下表)[^。！？；\n]*[。！]?\s*$")
_DOCUMENT = re.compile(rf"(?:(?P<intro>根据|依据|据|{CITED_ORIGIN})\s*)?《(?P<name>[^《》\n]+)》"
                       r"(?(intro)|(?=\s*(?:中)?\s*(?:" + _REPORT.pattern + r"|称)))")
_MEASURED_ORIGIN = re.compile(
    r"^(?:\s*(?:目前|当前|现场|已(?:经)?|经(?:过)?)?\s*)实测(?!计划|方案|目标|要求|标准)"
)
_SOURCE_ASSERTION = re.compile(_DOCUMENT.pattern
                               + rf"|(?:根据|依据|据|{CITED_ORIGIN})(?:这份|该|所读|已读)?{_SOURCE_NOUN}"
                               rf"|{_SOURCE_NOUN}(?:中|已|分别|明确|所|只|仅)*\s*(?:{_REPORT.pattern}|称|注明)"
                               r"|(?:已(?:经)?|经)(?:核实|核查|核对|核验|查证)(?:部分|的)?"
                               rf"|{_MEASURED_ORIGIN.pattern}"
                               r"|^(?:(?!建议|计划|预计|假设|如果|请|若|拟|未|不)[\w·]){1,64}实测(?!计划|方案|目标|要求|标准)")
_AFTER_VALUE = re.compile(r"[\s，,（(]*" + _DOCUMENT.pattern + r"(?=\s*(?:[。；;！!？?）)]|$))")
_VERB = re.compile(r"(?:(?:更新|调整|更正|改)(?:为|成)\s*$|(?:所)?产生的|分别|实际上?|共计|总计|总共|"
                   r"均为|都是|均是|达到|达|为|是|"
                   r"有(?=\s*$)|约|计$|的|在|人民币|"
                   r"另一个|另一份|另一|该|上述|本次|根据|依据|按照|资料|原[文句]|摘要|口径|报表|结果|"
                   r"则|其中|已|结论|变化幅度|按)")
_EQUIVALENT = r"(?:也?就是说|也?即|亦即|相当于|等于|折合)(?:为)?"
_COORDINATOR = re.compile(r"\s*[（(]?\s*(?:和|与|及|以及|、|" + _EQUIVALENT + r")\s*")
_CONVERSION = re.compile(r"\s*[，,]?\s*[（(]?\s*" + _EQUIVALENT + r"\s*")
_NEGATED = re.compile(r"(?:并?非|并?不是|不(?:为|等于))\s*(?:" + _TREND.pattern + r"\s*)?$")
_DENIED = re.compile(r"\s*(?:(?:[，,]\s*)?(?:这[一项个]?|的)?(?:说法|表述|结论|数字|数值))?"
                     r"(?:是|并)?(?:不实|有误|错误|不正确|不成立)")
_USER = re.compile(r"(?:按(?:照)?|根据|据)?(?:用户|[你您我])(?:所)?(?:给的|(?:提供|给出|告知|填报)(?:的|了)?)")
_REQUEST = re.compile(r"是否|(?:请|帮我)(?:核实|查证|查阅|查|核对|确认|判断|验证)")
_UNCERTAIN = re.compile(r"^(?:尚?无法|不能|未能)(?:核实|确定|确认|推断|断言)|"
                        r"(?:未(?:曾)?(?:披露|提供|报告|确认|核实)|无法(?:确定|核实|确认))[^，,；;。]*$")
_CALCULATION = re.compile(r"(?:经(?:过)?|通过)?(?:计算|测算|换算|折算|推算)"
                          r"(?:所得|得到|得出|可得|得|后|结果|(?=\s*(?:[为是:：]|$)))|算得")
_ARITHMETIC = re.compile(r"相差|差额|差值|(?:共|合|总)计|加总|(?:翻倍|加倍|减半)后?")
_DERIVED = re.compile(_CALCULATION.pattern + "|" + _ARITHMETIC.pattern)
_CLAUSE = re.compile(r"(?:[^，,。！？!?；;\n]|(?<=\d),(?=\d))+[，,。！？!?；;\n]?|[，,。！？!?；;\n]")
_QUOTED_SPEECH = re.compile(r'“[^”\n]*”|「[^」\n]*」|"[^"\n]*"')
_QUOTE_OPEN = {"”": "“", "」": "「", '"': '"'}
_YES_NO = re.compile(r"是否|能否|可否")
_ASK_INTRO = re.compile(r"请问|请确认")
_ASKING = re.compile(r"^\s*(?:" + _ASK_INTRO.pattern + r"|[你您]能)|" + _YES_NO.pattern + r"|[吗么]\s*[？?]$")
_SECTION = re.compile(r"[^\r\n]+")
_NUMBERED_LINE = re.compile(r"[ \t>+*-]*[0-9]{1,9}[.)](?:[ \t]|$)")
_OUTLINE_ITEM = re.compile(r"(?<![^\r\n])(?P<indent>[ \t]*)(?P<parent>(?:[0-9]{1,9}\.)+)"
                           r"(?P<ordinal>[0-9]{1,9})[ \t]+[^\r\n]+")
_SECTION_NUMBER = re.compile(r"(?P<em>\*{1,3}|_{1,3}|)(?P<index>[0-9]+(?:(?:\.[0-9]+)+[.)、]?|[.)、]))"
                             r"(?P=em)[^\S\r\n]+(?=\S)")
_TABLE_SEPARATOR = re.compile(r"^\|?[\s:\-|]+\|?$")
_MARKUP = re.compile(r"[*_`~]")
_EMPHASIS = re.compile(r"(?P<marker>\*{1,3}|_{1,3})(?![*_])(?P<body>\S.*?)(?P=marker)")
_MARKUP_OR_TITLE = re.compile(r"《[^《》\n]+》|" + _MARKUP.pattern)
_LABEL = re.compile(r"[\u3400-\u9fffA-Za-z0-9]+")
_NAMED_FORM = re.compile(r"(?<![\w·])(?P<field>[\w·]+)(?P<annotation>[（(]\s*(?:以下)?简称\s*"
                         r"[“「‘\"']?(?P<short>[\w·]+)[”」’\"']?\s*[）)])")
_HEADING = re.compile(r"^[ \t>#*+\-]*(?:【(?P<bracket>[^【】\r\n]+)】|(?P<colon>[^:：\r\n]+)[:：])\s*")
# 仅识别报告的表达形式和无范围的记录动作。栏目中的其他修饰词仍须在原件中对应。
_REPORT_SECTION = re.compile(
    r"(?:(?:运行|巡查|检查|复查|复核|观察|观测|监测|测量|" + _REPORT.pattern + r")(?:的)?)?"
    r"(?:摘要|概览|小结|总结|结论|回答|说明)"
)


@dataclass(frozen=True, slots=True)
class _Scope:
    """保持相邻数量和指标变化的归属；未出现的维度不由日期或名称猜测。"""

    label: str = ""
    entity: str = ""
    period: str = ""
    comparison: str = ""
    documents: tuple[str, ...] = ()
    qualified_label: str = ""
    heading: tuple[str, ...] = ()
    original: str = ""
    document_heading: str = field(default="", compare=False)


@dataclass(frozen=True, slots=True)
class _PassageContext:
    """段落继承的指标口径与资料归属。普通标题只提供口径。"""

    scope: _Scope = _Scope()
    source_attributed: bool = False


@dataclass(frozen=True, slots=True)
class _Fact:
    offset: int
    end: int
    scope: _Scope
    unit: str
    value: Fraction
    direction: int | None
    source_label: str = ""
    derived: bool = False
    negated: bool = False
    user_attributed: bool = False
    source_attributed: bool = False
    display_unit: str = ""
    equivalent_to: tuple[str, Fraction] | None = None
    alternate_labels: frozenset[str] = frozenset()
    prefix: str = field(default="", compare=False, repr=False)
    enclosing_scope: _Scope = field(default=_Scope(), compare=False, repr=False)
    table_heading: str = ""

    @property
    def measure(self) -> tuple[str, Fraction]:
        """以量纲与有向数量分组；下降类方向词反转数值符号，其余保留原符号。"""
        return self.unit, -self.value if self.direction == -1 else self.value

    @property
    def change_direction(self) -> int | None:
        """明确变化的零值表示持平；仅比较维度中的符号能补充未写出的方向。"""
        if self.direction is None and not self.scope.comparison:
            return None
        if not self.value:
            return 0
        return self.direction if self.direction is not None else (1 if self.value > 0 else -1)

    @property
    def arithmetic_result(self) -> bool:
        """仅有运算名称的派生值由计算收据核实，另行命名的指标和原件还须核对出处。"""
        return (self.derived and not self.scope.documents
                and (not self.scope.label or _ARITHMETIC.fullmatch(self.scope.label) is not None))

    def names(self, field: str) -> bool:
        return field == self.scope.label or field in self.alternate_labels


def _scope(prefix: str, previous: _Scope) -> tuple[_Scope, int | None]:
    """从量词前的实际资料读取机构、期间、口径、比较对象和指标文字。"""
    documents = previous.documents
    if "《" in prefix and (titles := tuple(_DOCUMENT.finditer(prefix))):
        documents = (titles[-1]["name"],)
        prefix = _DOCUMENT.sub("", prefix)
    prefix = CONTRAST.sub("", prefix)
    if (author := _USER.search(prefix)) and _COORDINATOR.fullmatch(prefix[:author.start()]):
        prefix = prefix[author.end():]
    else:
        prefix = _USER.sub("", prefix)
    if _COORDINATOR.fullmatch(prefix):
        return previous, None
    periods = tuple(PERIOD.finditer(prefix))
    entities = tuple(_ENTITY.finditer(_CALCULATION.sub("", prefix))) if periods else ()
    entity = _ENTITY_INTRO.sub("", _REPORT.split(entities[-1][1])[-1]) if entities else previous.entity
    period = previous.period
    if periods:
        period = period_name(periods[-1])
    relations = _COMPARISON.findall(prefix)
    trend = _TREND.findall(prefix)
    comparison = ("同比" if "年" in relations[-1] or relations[-1] == "同比" else "环比") if relations else ""
    direction = _DIRECTIONS[trend[-1]] if trend else None
    label = _CALCULATION.sub("", _NEGATED.sub("", _MEASURED_ORIGIN.sub("", prefix)))
    for pattern in (_ENTITY, PERIOD, _COMPARISON, _TREND):
        label = pattern.sub(" ", label)
    label = _REPORT.split(label)[-1]
    # “读数：12 MW”的字段写在冒号前，陈述型标题后的实际字段写在冒号后。
    label = re.split(r"[:：]", label.strip().rstrip("：:").rstrip())[-1]
    label = re.sub(r"^其(?!他|余)", "", "".join(_LABEL.findall(_VERB.sub("", label))))
    # 后句只写口径时，原文可用完整字段名消除歧义；独立命名的字段仍以自身名称核验。
    qualified = previous.label + label if label and previous.label and "口径" in prefix and not (
        periods or entities) else ""
    scope = _Scope(label if label or _DERIVED.search(prefix) else previous.label,
                   entity, period, comparison, documents, qualified if label else previous.qualified_label,
                   previous.heading, previous.original, previous.document_heading)
    return scope, direction


def _heading_scope(title: str, previous: _PassageContext, *, document_title: bool = False) -> _PassageContext:
    """分别继承标题给出的指标口径和明确声明的资料归属。"""
    if not document_title and (caption := source_caption(title)):
        scope = previous.scope
        if (caption.filename or caption.format or caption.topic) and title not in scope.heading:
            scope = replace(scope, heading=(*scope.heading, title))
        return _PassageContext(scope, source_attributed=True)
    scope = _scope(title, previous.scope)[0]
    assertion = _SOURCE_ASSERTION.search(title)
    if assertion:
        title = re.sub(r"(?:如下|以下|下列|下表)?[\s:：]*$", "", _SOURCE_ASSERTION.sub("", title))
    qualifier = _heading_qualifier(title)
    if document_title and not assertion:
        # 文件名独立声明。若原件也用它限定指标，可参与匹配，已提取的主体、期间仍保留。
        scope = replace(scope, label="", qualified_label="", document_heading=qualifier)
    elif assertion and assertion[0].startswith("原件"):
        scope = replace(scope, label="", qualified_label="", original=qualifier)
    else:
        scope = replace(scope, label="", qualified_label="",
                        heading=(*scope.heading, qualifier)
                        if qualifier and qualifier not in scope.heading else scope.heading)
    return _PassageContext(scope, source_attributed=previous.source_attributed or assertion is not None)


def _heading_qualifier(text: str) -> str:
    """只省去已由独立字段完整代表的主体和期间，其余限定保留数量及关系符号。"""
    text = text.strip()
    if (emphasis := _EMPHASIS.fullmatch(text)) and not emphasis["body"][-1].isspace():
        text = emphasis["body"]
    # 单个字段不能代表标题中的多个主体或期间，复合限定须完整保留。
    if all(len(pattern.findall(text)) <= 1 for pattern in (PERIOD, _ENTITY)):
        remaining = PERIOD.sub("", _ENTITY.sub("", text))
        if remaining != text and re.fullmatch(r"(?:\s|[,，]|\(\s*\)|（\s*）)*", remaining):
            return ""
        text = remaining
    return text.strip()


def _introduced_source(text: str, previous: _PassageContext) -> _PassageContext | None:
    """取引出后文的末句所指原件；只有通用出处时仍保留举证义务。"""
    if _INTRODUCES.search(text):
        heading = re.split(r"[。！？!?；;]", text.rstrip("。！! \t"))[-1]
        if _SOURCE_ASSERTION.search(heading):
            return _heading_scope(heading, previous)
    return None


def _source_reference(text: str) -> _Scope | None:
    """明确查阅原件的前文保留其未命名限定，后续数字仍受同一归属约束。"""
    text = text.strip()
    if _ENTITY_INTRO.match(text) and (noun := re.search(_SOURCE_NOUN, text)):
        title = _ENTITY_INTRO.sub("", text[:noun.start()])
        scope = _scope(title, _Scope())[0]
        qualifier = _heading_qualifier(title)
        if noun[0] == "原件":
            return replace(scope, label="", qualified_label="", original=qualifier)
        return replace(scope, label="", qualified_label="", heading=(qualifier,) if qualifier else ())
    return None


def _section_number(title: str) -> re.Match[str] | None:
    """识别标题开头的层级编号，同时保留单列或带单位符号的数量。"""
    number = _SECTION_NUMBER.match(title)
    end = len(title)
    if number is None and (emphasis := _EMPHASIS.fullmatch(title)):
        start, end = emphasis.span("body")
        number = _SECTION_NUMBER.match(title, start, end)
    if number:
        plain = _MARKUP.sub(" ", title)
        if not (value := _QUANTITY.match(plain, number.start("index"), end)):
            return number
        unit = value[2]
        tail = plain[value.end():end]
        # 单位须成词或引出陈述。“人员”“批量”开头的量词字仍属于标题。
        unit_word = not unit.isascii() or unit in MEASUREMENT_UNITS
        if (not tail.strip() or not unit[0].isalnum() or "/" in unit or "／" in unit or _VERB.match(tail.lstrip())
                or (unit_word and not tail[:1].isalnum())):
            return None
    return number


def _plain_outline_numbers(text: str) -> dict[int, int]:
    """相邻同级条目的编号属于目录。独立的小数和连续列出的实测数量保留原义。"""
    ends: dict[int, int] = {}
    siblings: list[re.Match[str]] = []
    for item in chain(_OUTLINE_ITEM.finditer(text), (None,)):
        if siblings:
            last = siblings[-1]
            adjacent = (item is not None and item.start() - last.end() <= 2
                        and text[last.end():item.start()] in {"\n", "\r", "\r\n"}
                        and item["indent"] == last["indent"] and item["parent"] == last["parent"]
                        and int(item["ordinal"]) == int(last["ordinal"]) + 1)
            if not adjacent:
                if len(siblings) > 1 and any(
                    not _QUANTITY.match(text, row.start("parent"), row.end()) for row in siblings
                ):
                    for row in siblings:
                        start = row.start("parent")
                        if number := _section_number(text[start:row.end()]):
                            ends[start] = start + number.end()
                siblings.clear()
        if item is not None:
            siblings.append(item)
    return ends


@dataclass(frozen=True, slots=True)
class _Fragment:
    offset: int
    text: str
    context: _PassageContext
    table_label: str = ""
    inferred_unit: str = ""


def _fragments(text: str, document_title: str | None) -> Iterator[_Fragment]:
    """表格继承列头和行标签；其余正文保留所属标题与相邻子句的口径。"""
    headers: list[str] = []
    root = context = _PassageContext()
    introduced: _PassageContext | None = None
    blocks: dict[int, tuple[int, int]] | None = None
    outline: dict[int, int] | None = None
    source_end = previous_end = 0
    headings = iter(answer_heading_ranges(text, document_title=document_title))
    heading = next(headings, None)
    active: list[tuple[int, _PassageContext]] = []
    for line in _SECTION.finditer(text):
        raw = line.group().strip()
        if not raw:
            continue
        while active and line.start() >= active[-1][0]:
            active.pop()
        while heading and line.start() >= heading.body_start:
            if line.start() < heading.scope_end:
                parent = active[-1][1] if active else root
                active.append((heading.scope_end, _heading_scope(heading.title, parent,
                                                                document_title=heading.document_title)))
            heading = next(headings, None)
        if blocks is None and (introduced is not None or _NUMBERED_LINE.match(line.group())):
            blocks = answer_block_lines(text)
        start, end = (blocks or {}).get(line.start(), (line.start(), 0))
        # 行首列表、引用与标题标记是排版；标题正文中的同形数量符号仍属于限定。
        marker = re.match(r"[ \t]*(?:(?:>[ \t]+|[-+*][ \t]+)[ \t]*)*(?:#{1,6}[ \t]+)?",
                          text[start:line.end()])
        start += marker.end() if marker else 0
        if heading and line.start() == heading.start and (number := _section_number(heading.title)):
            position = text.find(heading.title.partition("\n")[0], heading.start, line.end())
            if position >= 0:
                start = position + number.end()
                heading = replace(heading, title=heading.title[:number.start()] + heading.title[number.end():])
        elif _OUTLINE_ITEM.match(text, line.start(), line.end()):
            if outline is None:
                outline = _plain_outline_numbers(text)
            start = outline.get(start, start)
        fragment = text[start:line.end()]
        if emphasis := _EMPHASIS.fullmatch(fragment.rstrip()):
            start += emphasis.start("body")
            fragment = emphasis["body"]
        raw = fragment.strip()
        if introduced is not None:
            context, source_end, introduced = introduced, end, None
        if line.start() >= source_end:
            context = active[-1][1] if active else root
        if headers and text[previous_end:line.start()] not in {"\r", "\n", "\r\n"}:
            headers = []
        previous_end = line.end()
        if not raw.startswith("|") or not raw.endswith("|"):
            headers = []
            yield _Fragment(start, fragment, context)
            introduced = _introduced_source(raw, context)
            if introduced is None and not CONDITIONAL.match(raw) and (label := _HEADING.fullmatch(
                _MARKUP.sub(" ", raw)
            )):
                title = _MARKUP.sub("", label["bracket"] or label["colon"]).strip()
                introduced = _heading_scope(title, context)
            continue
        if _TABLE_SEPARATOR.fullmatch(raw):
            continue
        cells = raw[1:-1].split("|")
        if not headers:
            headers = [cell.strip() for cell in cells]
            continue
        row_labels = []
        for raw_cell, header in zip(cells, headers, strict=False):
            cell = raw_cell.strip()
            if re.fullmatch(r"(?:19|20)\d{2}", cell) and "年" in header:
                row_labels.append(cell + "年")
            elif not _QUANTITY.search(cell) and not re.fullmatch(r"[+\-−\d.,\s]+", cell):
                row_labels.append(cell)
        position = line.start() + line.group().index("|") + 1
        for raw_cell, header in zip(cells, headers, strict=False):
            cell = raw_cell.strip()
            unit = re.search(UNIT, header)
            inferred_unit = unit[0] if unit and source_decimal_v1(cell) is not None else ""
            if _QUANTITY.search(cell + inferred_unit):
                column = re.sub(r"[（(]\s*" + UNIT + r"\s*[）)]", "", header)
                if column in {"值", "数值", "内容"} and row_labels:
                    column = ""
                yield _Fragment(position + raw_cell.index(cell), cell, context,
                                " ".join((*row_labels, column)).strip(), inferred_unit)
            position += len(raw_cell) + 1


def _facts(text: str, *, user_input: bool = False, source_label: str = "",
           document_title: str | None = None) -> Iterator[_Fact]:
    """关联邻接的限定与数值；只跳过明确以假设开始的分句，句号后恢复核实际断言。"""
    if user_input:
        # 单独的带引号数值由外层陈述决定指标和语气。整句引文与代码沿用指令边界。
        text = _QUOTED_SPEECH.sub(lambda q: q[0][1:-1] if _QUANTITY.fullmatch(q[0][1:-1].strip()) else q[0], text)
        text = "。".join(user_instructions(text, split_clauses=False))
    # 同名标题不代表同一范围；只合并连续继承同一个范围对象的片段。
    for (_, context), fragments in groupby(_fragments(text, document_title), key=lambda p: (id(p.context), p.context)):
        facts = _fragment_facts(fragments, user_input, source_label)
        if not context.scope.heading:
            yield from facts
            continue
        yield from _omit_reported_headings(tuple(facts), context.scope.heading)


def _fragment_facts(
    fragments: Iterable[_Fragment], user_input: bool, source_label: str,
) -> Iterator[_Fact]:
    """行内标题只用同行事实核对，不能借其他行的指标消去局部限定。"""
    for fragment in fragments:
        offset, raw, context = fragment.offset, fragment.text, fragment.context
        label = fragment.table_label
        if fragment.inferred_unit:
            # 单元格的单位在表头，断言的字符区间只覆盖原单元格中的数字。
            for fact in _scoped_line_facts(raw + fragment.inferred_unit, offset, user_input, source_label,
                                           context, label):
                yield replace(fact, end=offset + len(raw))
            continue
        headings: list[tuple[int, int, str]] = []
        begin = 0
        plain = _MARKUP.sub(" ", raw)
        while not CONDITIONAL.match(raw[begin:]) and (heading := _HEADING.match(plain[begin:])):
            start, end = heading.span("bracket" if heading["bracket"] else "colon")
            title = _MARKUP.sub("", raw[begin + start:begin + end]).strip()
            headings.append((begin, begin + heading.end(), title))
            begin += heading.end()
        if not headings:
            yield from _scoped_line_facts(raw, offset, user_input, source_label, context, label)
            continue
        facts = tuple(_line_facts(raw[begin:], offset + begin, user_input, source_label, context, label))
        if facts and not any(fact.scope.label for fact in facts):
            # “读数：12 MW”的最后一项仍是字段名，不当作单独标题丢弃。
            begin, _, _ = headings.pop()
        for start, end, title in headings:
            if _QUANTITY.search(raw[start:end]):
                yield from _scoped_line_facts(raw[start:end], offset + start, user_input, source_label, context)
            stated = _introduced_source(raw[start:end], context)
            if stated is None and _ENTITY_INTRO.match(title) and re.search(_SOURCE_NOUN, title):
                reference = _scope(title, context.scope)[0]
                first_value = _QUANTITY.search(raw[begin:])
                if (reference.label and first_value and reference.label in raw[begin:begin + first_value.start()]
                        and (referenced := _source_reference(title))):
                    stated = _PassageContext(referenced, source_attributed=True)
            context = stated or _heading_scope(title, context)
        yield from _scoped_line_facts(raw[begin:], offset + begin, user_input, source_label, context, label)


def _scoped_line_facts(
    raw: str, offset: int, user_input: bool, source_label: str, context: _PassageContext, table_label: str = "",
) -> Iterator[_Fact]:
    """只有确为本段已陈述指标名的标题可以省去，其他标题逐层保留。"""
    facts = tuple(_line_facts(raw, offset, user_input, source_label, context, table_label))
    yield from _omit_reported_headings(facts, {title for fact in facts for title in fact.scope.heading})


def _omit_reported_headings(facts: tuple[_Fact, ...], titles: Iterable[str]) -> Iterator[_Fact]:
    """独立具名的数量可省略纯展示题头；指标题头需由本范围中的事实逐项证实。"""
    reported = {title for title in titles if _names_reported_metrics(title, facts)}
    for fact in facts:
        headings = tuple(title for title in fact.scope.heading
                         if not (fact.scope.label and _REPORT_SECTION.fullmatch(title))
                         and not (title in reported and any(_metric_heading_matches(title, (fact,)))))
        yield replace(fact, scope=replace(fact.scope, heading=headings)) if headings != fact.scope.heading else fact


def _user_origin(text: str, previous: bool) -> bool:
    if author := _USER.search(text):
        return "我" not in author[0] and _REPORT.search(text, author.end()) is None
    return previous and _REPORT.search(text) is None


_COUNT = re.compile(COUNT_UNIT)
_ITEM_SUFFIX = re.compile(r"\s*([\u3400-\u9fffA-Za-z·]{1,32})\s*[。；，,;！!？?]?\s*")


def literal_quantities(text: str) -> Iterator[tuple[int, int, str, str]]:
    """从可引用原文提取显式十进制数量和单位，保留原写法的量级与字符位置。

    只采纳校验器认可的陈述。表头推断、编号片段、否定、假设、非数值标记不作为计算输入。
    """
    for fact in _facts(text):
        # 计算操作数仍保守排除带条件提示的原话，不把待核陈述变成已知输入。
        if fact.negated or fact.user_attributed or CONDITIONAL.match(fact.prefix):
            continue
        begin, end = fact.offset, fact.end
        match = _QUANTITY.match(text, begin)
        if (match is None or not match[1] or match.end() != end
                or (begin and text[begin - 1] in "+-−﹣－﹢＋")
                or (begin >= 2 and text[begin - 1] in ",，" and text[begin - 2].isdigit())):
            continue
        unit = match[2]
        if len(unit) > 32 or (unit.isascii() and unit.isalpha() and unit not in MEASUREMENT_UNITS):
            continue
        number = source_decimal_v1(match[1])
        if number is not None and quantity(number, unit) == (fact.unit, fact.value):
            yield begin, end, number, unit


def _count_scope(scope: _Scope, unit: str | None, tail: str) -> _Scope:
    """只调整计数短语的位置，保留数量两侧原有的主体、动作和对象。"""
    if not unit or not _COUNT.fullmatch(unit) or not scope.label:
        return scope
    noun = _ITEM_SUFFIX.fullmatch(tail)
    if not noun:
        return scope
    # 仅在数词直接支配完整后置成分时省去动态助词。任何实词变化仍须重新核对原文。
    return replace(scope, label=scope.label.removesuffix("了") + noun[1])


def _line_facts(
    raw: str, offset: int, user_input: bool, source_label: str, context: _PassageContext, table_label: str = "",
) -> Iterator[_Fact]:
    """按原字符位置归属本行数量；未核实的题头仍与完整陈述一同核对。"""
    previous = context.scope
    table_attributed = bool(table_label and _SOURCE_ASSERTION.search(table_label))
    sourced = context.source_attributed or table_attributed
    prior: _Fact | None = None
    conditional = False
    user_attributed = False
    original = raw
    raw = (_MARKUP_OR_TITLE.sub(lambda m: m[0] if len(m[0]) > 1 else " ", raw) if "《" in raw
           else _MARKUP.sub(" ", raw))
    for clause in _CLAUSE.finditer(raw):
        content = clause[0]
        opening = CONDITIONAL.match(content)
        # 单字也可能是主体名称的首字。只有与后件配对时才让它豁免整段数值。
        if opening and opening[0].endswith("若") and not raw[clause.end():].lstrip().startswith("则"):
            opening = None
        conditional = bool(opening or (conditional and not CONTRAST.match(content)))
        last = 0
        for item in _QUANTITY.finditer(content):
            prefix = content[last:item.start()]
            if table_label and prior is None and not last:
                prefix = table_label + " " + prefix
            user_attributed = _user_origin(prefix, user_attributed)
            sourced = sourced or bool(_SOURCE_ASSERTION.search(prefix))
            scope, direction = _scope(prefix, previous)
            if prefix.strip():
                scope = _count_scope(scope, item[2], content[item.end():])
            if "《" in raw and (tail := _AFTER_VALUE.match(raw, clause.start() + item.end())) and tail["intro"]:
                scope = replace(scope, documents=(*scope.documents, tail["name"]))
            measure: tuple[str, Fraction] | None
            if item[3]:
                tenths, rest = (_DIGITS.find(c) if c in _DIGITS else int(c) for c in (item[3], item[4] or "0"))
                measure = ("%", Fraction(tenths * 10 + rest))
            else:
                measure = quantity(item[1], item[2])
            if (measure and not conditional and not _UNCERTAIN.search(prefix.strip())
                    and not (user_input and _REQUEST.search(content))):
                position = offset + clause.start() + item.start()
                conversion = prior and _CONVERSION.fullmatch(raw, prior.end - offset, position - offset)
                prior = _Fact(position, offset + clause.start() + item.end(), scope, *measure, direction,
                              source_label=source_label, derived=_DERIVED.search(prefix) is not None,
                              negated=bool(_NEGATED.search(prefix) or _DENIED.match(raw, clause.start() + item.end())),
                              user_attributed=user_attributed, source_attributed=sourced, display_unit=item[2] or "%",
                              equivalent_to=prior.measure if prior and conversion else None, prefix=prefix,
                              enclosing_scope=context.scope)
                yield prior
            previous, last = scope, item.end()
        sourced = sourced or bool(_SOURCE_ASSERTION.search(content[last:]))
        user_attributed = _user_origin(content[last:], user_attributed)
        if not last and ("《" in content or PERIOD.search(content)):
            updated, _ = _scope(content, previous)
            previous = replace(previous, entity=updated.entity, period=updated.period, documents=updated.documents)
        if reference := _source_reference(original[clause.start():clause.end()]):
            previous = replace(previous, heading=(*previous.heading, *(title for title in reference.heading
                                if title not in previous.heading)))
        if content.endswith(("。", "！", "？", "!", "?", ";", "；")):
            conditional = False
            user_attributed = False
            following = (None if last else _introduced_source(content, context)) or context
            sourced = following.source_attributed or table_attributed
            if previous.documents != following.scope.documents:
                previous = replace(previous, documents=following.scope.documents)


def _tabular_labels(text: str, labels: set[str]) -> dict[int, tuple[str, str]]:
    """对有明确表头的单指标制表符表格，按原始数值位置绑定行名和列名。

    OCR 表格使用制表符保存单元格。列名只能限定同一张表内该行的单个数量，
    不创建额外数值，也不向本段其他行传播字段别名。
    """
    if "\t" not in text:
        return {}
    result: dict[int, tuple[str, str]] = {}
    header: list[str] = []
    offset = 0
    at_boundary = True
    for raw in text.splitlines(keepends=True):
        start = offset
        offset += len(raw)
        row = raw.rstrip("\r\n")
        cells = [cell.strip() for cell in row.split("\t")]
        boundary, at_boundary = at_boundary, not row.strip()
        if not header:
            if (boundary and len(cells) in {2, 3} and (len(cells) == 2 or cells[2] == "单位")
                    and all(re.fullmatch(r"[^\W\d_]{1,24}", value) for value in cells[:2])
                    and cells[0] != cells[1]):
                header = cells
            continue
        if len(cells) != len(header) or not all(cells):
            header = []
            continue
        label, _, rest = row.partition("\t")
        if (not re.fullmatch(r"[\w·-]{1,64}", cells[0]) or _QUANTITY.search(label)
                or not _QUANTITY.fullmatch(rest.strip())
                or len(header) == 3 and (source_decimal_v1(cells[1]) is None or not re.fullmatch(UNIT, cells[2]))):
            header = []
            continue
        row_scope, _ = _scope(label, _Scope())
        combined, _ = _scope(cells[0] + " " + header[1], _Scope())
        if (row_scope.label == cells[0] and combined.label == cells[0] + header[1]
                and combined.label not in labels):
            position = start + len(label) + 1 + len(rest) - len(rest.lstrip())
            title = header[0] + header[1]
            result[position] = combined.label, "" if title in labels else title
    return result


def _named_facts(original: str, *, source_label: str = "", user_input: bool = False) -> list[_Fact]:
    """先读整份引文的用词，再按数值查找。文内出现的另一写法保留其本地含义。"""
    declared: dict[str, set[str]] = defaultdict(set)

    def read_name(match: re.Match[str]) -> str:
        field = match["field"]
        declared[match["short"]].add(_scope(field, _Scope())[0].label)
        return field + " " * len(match["annotation"])

    text = _NAMED_FORM.sub(read_name, original) if "简称" in original else original
    items = list(_facts(text, source_label=source_label, user_input=user_input))
    labels = {fact.scope.label for fact in items}
    owners: dict[str, set[str]] = defaultdict(set)
    for short, names in declared.items():
        if len(names) == 1 and (full := next(iter(names))):
            if full in labels:
                owners[short].add(full)
            if short in labels:
                owners[full].add(short)
    spellings: dict[str, set[str]] = defaultdict(set)
    for alternate, fields in owners.items():
        if alternate not in labels and len(fields) == 1:
            spellings[next(iter(fields))].add(alternate)
    qualified = _tabular_labels(text, labels)
    for index, fact in enumerate(items):
        forms = spellings.get(fact.scope.label, set())
        table_heading = ""
        if pair := qualified.get(fact.offset):
            row_name, table_heading = pair
            forms = forms | {row_name}
        if forms:
            items[index] = replace(fact, alternate_labels=frozenset(forms), table_heading=table_heading)
    return items


def _comparable(claim: _Fact, source: _Fact) -> bool:
    """完整数量的量纲、值类型及已声明维度须可比。"""
    # 增减数量与指标本身分别核验；同比、环比的有符号数值仍可与方向词表达同一变化。
    claim_change = bool(claim.scope.comparison) or claim.direction is not None
    source_change = bool(source.scope.comparison) or source.direction is not None
    return (claim.unit == source.unit and claim_change == source_change
            and not _scope_mismatch(claim.scope, source))


def _heading_mismatch(claim: _Scope, source: _Fact) -> str:
    required = source.scope.heading
    if claim.heading == required:
        return ""
    # 仅消去由本条来源证明的引介；原件自带的范围和外层未核实的标题仍逐层比较。
    headings = []
    for title in claim.heading:
        # 原件名称可由记录内的完整主体和标题并写，必须二者逐字相同，不能截去主体。
        binding = _source_reference(title)
        if (binding and binding.original and source.scope.entity and source.scope.original
                and binding.original == source.scope.entity + source.scope.original
                and not binding.entity and not binding.period):
            continue
        if title in required or (caption := source_caption(title)) is None:
            headings.append(title)
        elif mismatch := caption.mismatch(source.source_label, source.prefix, source.scope.entity):
            return mismatch
    if tuple(headings) == required or claim.document_heading and (claim.document_heading, *headings) == required:
        return ""
    # 只接受本行原名和本表两列连写的末级标题，且上层限定须与原文完全相符。
    if (source.table_heading and headings and headings[-1] == source.table_heading
            and claim.label and claim.label == source.scope.label):
        outer = tuple(headings[:-1])
        if outer == required or claim.document_heading and (claim.document_heading, *outer) == required:
            return ""
    return "标题限定"


def _scope_mismatch(a: _Scope, source: _Fact) -> str:
    """报告首个未获支持的归属维度，未限定候选仍由分歧检查裁决。"""
    b, source_label = source.scope, source.source_label
    if a.documents and not {source_label, PurePath(source_label).stem}.issuperset(a.documents):
        return "来源名称"
    if a.original and a.original != b.original:
        return "原件限定"
    if mismatch := _heading_mismatch(a, source):
        return mismatch
    for dimension, claimed, observed in (("主体", a.entity, b.entity), ("期间", a.period, b.period),
                                         ("比较口径", a.comparison, b.comparison)):
        if claimed and claimed != observed:
            return dimension
    if a.label and not (source.names(a.label) or a.qualified_label and source.names(a.qualified_label)):
        return "指标"
    return ""


def _source_facts(
    citations: Iterable[SourceCitation], observations: Iterable[TaskObservation] = (),
    cells: Mapping[str, tuple[tuple[int, str], ...]] | None = None,
) -> dict[str, list[_Fact]]:
    """从已消歧的引文提取数量；若原文未表达量纲，只接纳同一成功观察明确给出的单位。"""
    sources: dict[str, list[_Fact]] = {}
    for citation in citations:
        if citation.requires_context or (not citation.quote and citation.interpretation):
            continue
        citation_ref = citation.citation_id
        # 表格按解析器记录的原格取值。保留原文坐标，展示分隔符不能成为事实的上级标题。
        segments = cells[citation_ref] if cells and citation_ref in cells else ((0, citation.quote or ""),)
        sources[citation_ref] = [replace(fact, offset=fact.offset + start, end=fact.end + start) if start else fact
                        for start, literal in segments
                        for fact in _named_facts(literal, source_label=citation.source_label or "")]
    missing = {ref for ref, facts in sources.items() if not facts}
    if not missing:
        return sources
    for observation in observations:
        facts = observation.data.get("numeric_facts")
        if observation.status != "success" or not isinstance(facts, list):
            continue
        eligible = missing.intersection(c.citation_id for c in observation.citations)
        if not eligible:
            continue
        for item in facts:
            if not isinstance(item, dict):
                continue
            ref, value, unit = item.get("citation_id"), item.get("value"), item.get("unit")
            if (isinstance(ref, str) and ref in eligible and isinstance(value, str) and isinstance(unit, str)
                    and unit and (declared := quantity(value, unit))):
                sources[ref].append(_Fact(0, 0, _Scope(), *declared, None))
    return sources


def _bound_claims(
    text: str, markers: tuple[AnswerCitation, ...], direct_quotes: tuple[TaskDirectQuote, ...],
    document_title: str | None = None,
) -> Iterator[tuple[_Fact, tuple[str, ...]]]:
    """段内断言共用脚注。明确的出处或紧贴脚注的已声明引文界定其起点。"""
    def ranges_with_scope() -> Iterator[tuple[int, int, tuple[str, ...], int]]:
        for (start, end), group in groupby(markers, key=lambda m: m.passage):
            adjacent = start
            for clause in _CLAUSE.finditer(text, start, end):
                if _SOURCE_ASSERTION.search(clause[0]):
                    adjacent = clause.start()
            refs = tuple(m.reference for m in group)
            if direct_quotes:
                tail = text[start:end].rstrip(" \t\r\n。.!！?？").replace("\u00a0", " ")
                if opener := _QUOTE_OPEN.get(tail[-1:]):
                    for quote in direct_quotes:
                        literal = quote.text.replace("\u00a0", " ")
                        if quote.citation_id in refs and tail.endswith(opener + literal + tail[-1]):
                            adjacent = max(adjacent, start + len(tail) - len(literal) - 2)
            yield start, end, refs, adjacent

    ranges = ranges_with_scope()
    current = next(ranges, None)
    for claim in _facts(text, document_title=document_title):
        while current is not None and current[1] <= claim.offset:
            current = next(ranges, None)
        if current and current[0] <= claim.offset:
            if claim.offset >= current[3]:
                claim = replace(claim, source_attributed=True)
            yield claim, current[2]
        else:
            yield claim, ()


def _unsupported(index: int, message: str, *, code: str = "quantity_unsupported") -> TaskValidationIssue:
    return TaskValidationIssue(code=code, field="answer", index=index, message=message)


def _author_context(
    text: str, markers: tuple[AnswerCitation, ...], direct_quotes: tuple[TaskDirectQuote, ...],
    document_title: str | None = None,
) -> dict[int, _Fact]:
    """代码里的示例不声明出处。保留数值和原位置，由代码外的陈述及脚注决定是否举证。"""
    chars = None
    for start, end in answer_code_ranges(text):
        if chars is None:
            chars = list(text)
        chars[start:end] = re.sub(r"[^\r\n]", " ", text[start:end])
        for match in _QUANTITY.finditer(text, start, end):
            chars[match.start():match.end()] = match[0]
    return {} if chars is None else {f.offset: f for f, _ in _bound_claims("".join(chars), markers, direct_quotes,
                                                                           document_title)}


def _quote_attribution(
    lead: str, facts: tuple[_Fact, ...], fields: set[str] | None = None,
) -> tuple[_Scope, int | None]:
    line = lead.rsplit("\n", 1)[-1].strip(' \t“「"')
    if source_caption(line):
        return _heading_scope(line, _PassageContext()).scope, None
    prefix = re.split(r"[，,。；;！？!?\n]", lead)[-1].strip(' \t“「"')
    if prefix.endswith((":", "：")) and _names_reported_metrics(prefix[:-1], facts):
        return _Scope(), None
    scope, direction = _scope(prefix, _Scope())
    # 自带指标的逐字引文可由自由措辞引出。外层点名的指标、原件、主体和期间仍须相符。
    names_value = prefix.endswith(("为", "是", "：", ":")) and "".join(_LABEL.findall(prefix[:-1])) == scope.label
    if fields is not None and scope.label not in fields and not names_value and not _SOURCE_ASSERTION.search(prefix):
        return replace(scope, label="", qualified_label=""), direction
    return scope, direction


def _quoted_facts(
    text: str, markers: tuple[AnswerCitation, ...], citations: Mapping[str, SourceCitation],
    sources: dict[str, list[_Fact]], direct_quotes: tuple[TaskDirectQuote, ...], fields: set[str],
) -> dict[int, tuple[str, _Fact, _Scope | None, int | None]]:
    """以脚注定位整段原文或已声明的逐字摘录；摘录的数量沿来源内的实际位置解释。"""
    result: dict[int, tuple[str, _Fact, _Scope | None, int | None]] = {}
    normalized = text.replace("\u00a0", " ")
    for (start, end), group in groupby(markers, key=lambda m: m.passage):
        refs = tuple(dict.fromkeys(m.reference for m in group))
        excerpts = {c.quote: ref for ref in refs if (c := citations.get(ref)) and c.quote and ref in sources}
        for quote in _QUOTED_SPEECH.finditer(text, start, end):
            if ref := excerpts.get(quote[0][1:-1]):
                whole = sources[ref]
                lead = text[start:quote.start()]
                attribution, direction = _quote_attribution(lead, tuple(whole)) if "《" in lead else (None, None)
                result.update((quote.start() + 1 + f.offset, (ref, f, attribution, direction)) for f in whole)
        for quote_item in direct_quotes:
            ref = quote_item.citation_id
            if ref not in refs or (citation := citations.get(ref)) is None or not citation.quote:
                continue
            original, literal = citation.quote.replace("\u00a0", " "), quote_item.text.replace("\u00a0", " ")
            at = original.find(literal)
            if at < 0 or original.rfind(literal) != at:
                continue
            facts = tuple(f for f in sources.get(ref, ()) if at <= f.offset and f.end <= at + len(literal))
            if not facts:
                continue
            literal_scopes = {fact.offset: fact.scope for fact in _facts(literal)}
            for position in quote_positions(normalized, literal, (start, end)):
                opener = _QUOTE_OPEN.get(normalized[position + len(literal):position + len(literal) + 1])
                enclosed = position > 0 and opener == normalized[position - 1]
                named = enclosed and any(f.scope.label and (local := literal_scopes.get(f.offset - at))
                                         and local.label == f.scope.label for f in facts)
                attribution, direction = _quote_attribution(
                    normalized[start:position], facts, fields if named else None)
                for fact in facts:
                    local = literal_scopes.get(fact.offset - at)
                    scoped = replace(attribution, heading=attribution.heading or (local.heading if local else ()))
                    result[position + fact.offset - at] = ref, fact, scoped, direction
    return result


def _operand_labels(
    claims: tuple[tuple[_Fact, tuple[str, ...]], ...], by_value: Mapping[tuple[str, Fraction], dict[str, list[_Fact]]],
    groups: set[frozenset[str]],
) -> dict[int, str]:
    """同一计算的各个来源只省略完全相同的字段后缀时，用原文补全各自的指标。"""
    candidates: dict[tuple[frozenset[str], str, str], list[tuple[int, str, str]]] = defaultdict(list)
    for index, (claim, refs) in enumerate(claims):
        group, name = frozenset(refs), claim.scope.label
        if group not in groups or not name or claim.derived:
            continue
        for ref, facts in by_value.get(claim.measure, {}).items():
            if ref in group:
                for fact in facts:
                    full = fact.scope.label
                    if full != name and full.startswith(name):
                        candidates[group, claim.unit, full[len(name):]].append((index, ref, full))
    accepted: dict[int, set[str]] = defaultdict(set)
    for (group, _, _), entries in candidates.items():
        if (len(entries) == len(group) == len({index for index, _, _ in entries})
                and {ref for _, ref, _ in entries} == group):
            for index, _, full in entries:
                accepted[index].add(full)
    return {index: next(iter(names)) for index, names in accepted.items() if len(names) == 1}


def _user_supports(claim: _Fact, user_facts: tuple[_Fact, ...]) -> bool:
    """同一口径按受理顺序采用用户最近给出的取值、极性与变化方向。"""
    latest = next((item for item in reversed(user_facts) if (not claim.scope.label or item.scope.label)
                   and _comparable(claim, item)), None)
    return bool(latest and latest.measure == claim.measure and latest.negated == claim.negated
                and latest.change_direction == claim.change_direction)


def _statement_issues(
    claims: tuple[tuple[_Fact, tuple[str, ...]], ...], sources: dict[str, list[_Fact]],
    calculations: tuple[CalculationRecord, ...], *, require_label: bool = False,
    user_facts: tuple[_Fact, ...] = (),
) -> Iterator[TaskValidationIssue]:
    """逐项核对实际值与所在正文的引文组；单个或多个片段中的不同口径共同核对。"""
    computed = [(frozenset(record.citation_ids), quantity(record.value, record.unit)) for record in calculations]
    by_value: dict[tuple[str, Fraction], dict[str, list[_Fact]]] = defaultdict(lambda: defaultdict(list))
    for reference, facts in sources.items():
        for fact in facts:
            by_value[fact.measure][reference].append(fact)
    groups = {refs for refs, value in computed if value and len(refs) > 1}
    operands = _operand_labels(claims, by_value, groups) if groups else {}
    if operands:
        claims = tuple((replace(claim, scope=replace(claim.scope, label=full)), refs)
                       if (full := operands.get(index)) else (claim, refs)
                       for index, (claim, refs) in enumerate(claims))
    reported: dict[tuple[str, Fraction], list[tuple[_Fact, tuple[str, ...]]]] = defaultdict(list)
    for claim, refs in claims:
        if not claim.user_attributed and not (computed and claim.arithmetic_result):
            reported[claim.measure].append((claim, refs))
    for index, (claim, bound_refs) in enumerate(claims):
        refs = bound_refs
        if claim.equivalent_to is not None and claim.equivalent_to != claim.measure:
            yield _unsupported(index, "前后两个数量被表述为等值，单位换算后的实际数值须一致。")
            continue
        if claim.user_attributed:
            if _user_supports(claim, user_facts):
                continue
            yield _unsupported(index, "此处标为用户提供的数量，请核对本次用户实际陈述的指标、取值、单位及变化方向。")
            continue
        if claim.derived and computed:
            if claim.negated or not any(
                    quantity == claim.measure and bound.issubset(refs)
                    and (claim.change_direction is None or claim.change_direction == (
                        1 if quantity[1] > 0 else -1 if quantity[1] < 0 else 0))
                    for bound, quantity in computed if quantity is not None):
                yield _unsupported(index, "正文派生数量与计算记录不一致，请核对计算结果的数值、单位及方向。")
                continue
            if claim.arithmetic_result:
                continue
        same_value = by_value.get(claim.measure, {})
        supported = any(claim.negated == item.negated and _comparable(claim, item)
                        and (not require_label or (claim.scope.label and item.scope.label
                             and claim.scope.comparison == item.scope.comparison))
                        and claim.change_direction == item.change_direction
                        for ref in refs for item in same_value.get(ref, ()))
        if claim.negated or supported:
            matches = [(ref, item) for ref in refs for item in sources.get(ref, ())
                       if _comparable(claim, item)]
            if claim.negated and not supported:
                affirmed = [item for _, item in matches if not item.negated]
                supported = bool(affirmed) and all(item.measure != claim.measure for item in affirmed)
            # 肯定陈述须覆盖可比取值；相反极性只在同一有向数量上构成冲突。
            if supported and any(not any(ref in other_refs and other.negated == item.negated
                    and _comparable(other, item) and other.change_direction == item.change_direction
                    for other, other_refs in reported[item.measure]) for ref, item in matches
                    if (not claim.negated and not item.negated) or (
                        claim.negated != item.negated and item.measure == claim.measure
                        and item.change_direction == claim.change_direction)):
                yield _unsupported(index, "所引资料的数量陈述存在分歧，请按来源分别列示或限定口径。")
                continue
        if not supported:
            if not bound_refs:
                yield _unsupported(index, "本数量断言缺少同段行内脚注。请在完整陈述末尾标注支持它的原片段；"
                                           "另一段的脚注或其他来源的同值不能代替本句依据。",
                                    code="quantity_citation_missing")
                continue
            bound = [item for ref in refs for item in sources.get(ref, ())]
            if any(_heading_mismatch(claim.scope, item) and _comparable(
                replace(claim, scope=replace(claim.scope, heading=item.scope.heading)), item) for item in bound):
                yield _unsupported(index, "本句的标题限定与所引原段不同，尚不能证明该标题只作展示。"
                                           "请保留原限定。来源名称相同不能证明可以省略口径。",
                                    code="quantity_heading_mismatch")
                continue
            if any(_comparable(claim, item) for item in bound):
                yield _unsupported(index, "所引原段的同一指标已有可比较数量，但数值、单位换算或方向不符。"
                                           "请按该段原值修正，派生数量须有相应计算依据。",
                                    code="quantity_value_mismatch")
                continue
            if any(same_value.get(ref) for ref in refs):
                dimension = next((reason for ref in refs for item in same_value.get(ref, ())
                                  if (reason := _scope_mismatch(claim.scope, item))), "变化方向")
                yield _unsupported(index, f"所引原段虽然有同值，但{dimension}未能对应。"
                                           "请核对该数值在原段中对应的主体、动作、字段与范围。",
                                    code="quantity_scope_mismatch")
                continue
            yield _unsupported(index, "本句脚注所指片段未提供对应指标的数量依据。"
                                       "请改引支持本句的原段，或先读取该段后重新声明依据。",
                                code="quantity_evidence_missing")


_MEASURE_PART = re.compile(r"[，。；;！？!?\n、]|,(?!\d)")
_NUMERAL = "零一二三四五六七八九十两百千万亿点"
_WRITTEN = re.compile(
    rf"(?<![{_NUMERAL}])([零一二三四五六七八九十两半][{_NUMERAL}]{{0,31}})\s*({UNIT}|天)",
)
_CURRENCY_MARK = r"(?:[¥￥$£€]|\b(?:USD|CNY|RMB|EUR|GBP))"
_DENOMINATED = re.compile(
    rf"(?<![\w./+-]){_CURRENCY_MARK}\s*\d+(?:[,.]\d+)*|"
    r"\b\d+(?:[,.]\d+)*\s*(?:USD|CNY|RMB|EUR|GBP)\b", re.IGNORECASE,
)

_UNIT_END = re.compile(r"(?<![A-Za-z0-9_])(" + UNIT + r")(?=\s*(?:$|[？?!！。；;，,、）)\]】]))")


def explicit_dimensions(text: str) -> set[str]:
    """核对原句明写的计量单位。字母编号、计数对象或属性名不推导量纲。"""
    return {unit_basis(m[1])[0] for m in _UNIT_END.finditer(text)
            if m[1] in MEASUREMENT_UNITS or re.fullmatch(CURRENCY, m[1]) or m[1] == "%"}


def cell_dimensions(value: str, header: str) -> set[str]:
    """核验一个原格的读数。仅当原格是纯数值时，才采用同列明示的单位。"""
    value = value.strip()
    if source_decimal_v1(value) is not None:
        return explicit_dimensions(header)
    if (match := _QUANTITY.fullmatch(value) or _WRITTEN.fullmatch(value)) and match[1]:
        return {unit_basis(match[2])[0]}
    return set()


def _literal_measures(text: str) -> Iterator[tuple[str, str, Fraction | str]]:
    """取读数的原字段及等值量纲。无无损换算合同的明确记法只接受原写法。"""
    for fact in _facts(text):
        if (fact.negated or fact.user_attributed
                or re.search(r"[a-zA-Z0-9][_.+/-]$", text[max(0, fact.offset - 2):fact.offset])):
            continue
        yield fact.scope.label, *fact.measure
    for clause in _MEASURE_PART.split(text):
        for pattern in (_WRITTEN, _DENOMINATED):
            start = 0
            for match in pattern.finditer(clause):
                label = _scope(clause[start:match.start()], _Scope())[0].label
                unit = unit_basis(match[2])[0] if pattern is _WRITTEN else ""
                yield label, unit, match[0]
                start = match.end()


def bound_dimensions(
    statement: str, original: str, *, question: str, subject: str, field_name: str = "",
) -> set[str] | None:
    """从同一原句的真实读数反查原问和陈述。保留完整限定，不从问句推断字段或答案。

    只把有证据的读数计入单位覆盖。行、主体、期间、数量归属和计算仍由正文核验逐一复核。
    """
    def label(text: str) -> str:
        return "".join(_LABEL.findall(text)).replace("的", "").casefold()

    available = set(_literal_measures(original))
    context, owner, selected = map(label, (question, subject, field_name))
    units: set[str] = set()
    for reading in _literal_measures(statement):
        name, unit, _ = reading
        if reading not in available:
            return None
        attribute = label(name).removeprefix(owner)
        # 同值的不同字段不能相互担保。字段只允许按原文整体回指，不截取或补写。
        if selected and selected != attribute:
            return None
        if attribute and attribute not in context:
            return None
        units.add(unit)
    if units:
        # 可无损换算的读数不能给相邻的无依据断言背书。非读数部分保留原句及原限定。
        original_clauses = {clause.strip() for clause in _MEASURE_PART.split(original)}
        converted = {(src.measure, src.scope.label) for source in original_clauses for src in _facts(source)
                     if not source[src.end:].strip(" .")}
        for segment in _MEASURE_PART.split(statement):
            clause = segment.strip(' “”。"「」『』')
            if not clause or clause in original_clauses:
                continue
            readings = tuple(_facts(clause))
            if not readings or clause[readings[-1].end:].strip(" ."):
                return None
            if any((fact.measure, fact.scope.label) not in converted for fact in readings):
                return None
    return units


def may_contain_quantity(text: str) -> bool:
    """数量与单位可分别带 Markdown 样式，表格也可在列头声明单位。"""
    return "|" in text or _QUANTITY.search(_MARKUP.sub(" ", text)) is not None


def _names_reported_metrics(heading: str, facts: tuple[_Fact, ...]) -> bool:
    matched = _metric_heading_matches(heading, facts)
    return bool(matched) and all(matched)


def _metric_heading_matches(heading: str, facts: tuple[_Fact, ...]) -> tuple[bool, ...]:
    """逐项记录标题是否对应给定事实的指标名或比较口径。"""
    title = heading.removeprefix("已核实的").removeprefix("已核实")
    return tuple(any(term == fact.scope.label
               or (bool(fact.scope.comparison) and term.removesuffix("变化") == fact.scope.comparison)
               for fact in facts) for term in re.split(r"[、及和与]", title) if term)


def _mask_asked_values(text: str) -> str:
    """按引号外的语气划分提问。只遮住待确认的内容，前置断言与原脚注保持原位。"""
    outer = _QUOTED_SPEECH.sub(lambda m: " " * len(m[0]), text)
    parts = list(text)
    for question in _CLAUSE.finditer(outer):
        clause = question[0]
        if not clause.endswith(("?", "？")) or not _ASKING.search(clause):
            continue
        start = question.start()
        report = _REPORT.search(clause)
        if report:
            query = _ASK_INTRO.search(clause, report.end()) or _YES_NO.search(clause, report.end())
            if query and _QUANTITY.search(text, start + report.end(), start + query.start()):
                start += query.start()
        parts[start:question.end()] = " " * (question.end() - start)
    return "".join(parts)


_REFERENCE_CODE = re.compile(
    r"(?<![A-Za-z0-9_-])(?P<namespace>[A-Za-z][A-Za-z0-9_]{1,31})-"
    r"[A-Za-z0-9]{2,64}(?:-[A-Za-z0-9]{1,64}){0,3}(?![A-Za-z0-9_-])"
)


def _bound_result_codes(
    text: str, markers: tuple[AnswerCitation, ...], citations: Mapping[str, SourceCitation],
    user_statements: tuple[str, ...],
) -> str | TaskValidationIssue:
    """同段回执中的完整标识按字面核验，防止把其中的数字、指数和后缀解释成计量值。"""
    if not markers or "-" not in text:
        return text
    snapshots: dict[str, set[str]] = {}
    for ref, source in citations.items():
        if (source.source_ref.startswith("result_") and source.source_version_ref.startswith("snapshot_")
                and source.quote and not source.requires_context):
            codes = {m[0] for m in _REFERENCE_CODE.finditer(source.quote)}
            if codes:
                snapshots[ref] = codes
    if not snapshots:
        return text
    given = {m[0] for s in user_statements for m in _REFERENCE_CODE.finditer(s)}
    masked = list(text)
    for (start, end), group in groupby(markers, key=lambda m: m.passage):
        codes = {code for m in group for code in snapshots.get(m.reference, ())}
        if not codes:
            continue
        prefixes = {code.partition("-")[0].casefold() for code in codes}
        for match in _REFERENCE_CODE.finditer(text, start, end):
            if match[0] in codes:
                masked[match.start():match.end()] = " " * len(match[0])
            elif match["namespace"].casefold() in prefixes and match[0] not in given:
                return TaskValidationIssue(
                    code="result_identifier_mismatch", field="answer",
                    message="本段的查询标识与所引回执不一致。请按原回执核对完整标识，保留大小写和前导零。",
                )
    return "".join(masked)


def _mask_markers(text: str, markers: tuple[AnswerCitation, ...]) -> str:
    parts = list(text)
    for marker in markers:
        parts[marker.start:marker.end] = " " * (marker.end - marker.start)
    return "".join(parts)


def supported_quantity_statement(text: str, citations: tuple[SourceCitation, ...]) -> bool:
    """逐项核对本句数量。数值后另有定性判断时，整个句子的出处仍待核实。"""
    measured = tuple(_facts(text))
    if not measured or _MARKUP.sub("", text[measured[-1].end:]).strip(" \t\r\n。.,，;；!！）)"):
        return False
    refs = tuple(c.citation_id for c in citations)
    claims = tuple((fact, refs) for fact in measured)
    return next(_statement_issues(claims, _source_facts(citations), (), require_label=True), None) is None


def checked_quote_display(
    text: str, user_statements: tuple[str, ...], *, display_units: Mapping[str, str] | None = None,
) -> str:
    """将原句中的数量换为明确约定的等值单位。没有精确换算时保留原句供直接引用。"""
    units = display_units if display_units is not None else display_units_for(user_statements)
    if not units:
        return ""
    parts: list[str] = []
    end = 0
    for fact in _facts(text):
        if not (unit := units.get(fact.unit)) or unit == fact.display_unit:
            continue
        if fact.offset < end or not _QUANTITY.fullmatch(text[fact.offset:fact.end]):
            return ""
        value = fact.value / unit_basis(unit)[1]
        with localcontext() as context:
            context.prec = max(len(str(abs(value.numerator))), len(str(value.denominator))) + 130
            converted = Decimal(value.numerator) / Decimal(value.denominator)
        if Fraction(converted) != value:
            return ""
        rendered = format(converted, "f")
        parts.extend((text[end:fact.offset], rendered + unit))
        end = fact.end
    return "".join((*parts, text[end:])) if parts else ""


def _pending_quantity_notes(text: str, facts: Sequence[_Fact], amounts: Sequence[_Fact],
                            line_offset: int) -> Iterator[str]:
    """用户指定的未核指标定位到原值。金额区间可能共用末尾的单位，按原行披露。"""
    if not (facts or amounts):
        return
    starts = [0, *(match.end() for match in re.finditer(r"\r\n?|\n", text))]
    limit = 12
    if facts:
        locations = []
        for fact in facts[:limit]:
            literal = " ".join(text[fact.offset:fact.end].split())
            locations.append(f"第 {bisect_right(starts, fact.offset) + line_offset} 行「{literal[:48]}」")
        display = "、".join(locations)
        if len(facts) > len(locations):
            display += f" 等共 {len(facts)} 项"
        yield f"待核实的数值见{display}。"
    if amounts:
        lines = sorted({bisect_right(starts, fact.offset) + line_offset for fact in amounts})
        display = "、".join(map(str, lines[:limit])) + (" 等" if len(lines) > limit else "")
        yield f"正文第 {display} 行含本轮未核实的金额。"


# 可按原稿位置改列原文的资料口径问题；其余问题仍须由作者修订。
def _unsupported_after_calculation(
    statement: str, observations: Sequence[TaskObservation], user_statements: tuple[str, ...],
    citations: Iterable[SourceCitation], calculations: tuple[CalculationRecord, ...],
) -> bool:
    """末次计算失败后，题面、已采纳原文和有效回执之外的新数字不应当成计算结果。"""
    last = next((o for o in reversed(observations) if o.tool_ref == "calculator.compute"), None)
    if last is None or last.status == "success":
        return False

    def values(text: str) -> set[str]:
        return {number for _, _, number in text_number_positions(text)}

    missing = values(statement)
    for original in user_statements:
        missing.difference_update(values(original))
    for source in citations:
        if source.quote and not source.requires_context:
            missing.difference_update(values(source.quote))
    for observation in observations:
        if observation.status == "success" and observation.tool_ref == "calendar.query":
            day = observation.data.get("date")
            if isinstance(day, str):
                missing.difference_update(values(day.replace("-", " ")))
    for record in calculations:
        missing.difference_update(values(record.value))
    return bool(missing)


_EQUATION_NUMBER = r"(" + SOURCE_DECIMAL_PATTERN_V1 + r")[ \t]*([^\d\s+\-−*×÷=＝。；;：:]{0,32})"
_EQUATION = re.compile(
    r"[ \t]*(?:(?:计算)?(?:算式|公式|过程|计算式|计算)(?:为|是)?[ \t]*[：:]?[ \t]*)?"
    + _EQUATION_NUMBER + r"[ \t]*([+\-−*×/÷])[ \t]*" + _EQUATION_NUMBER
    + r"[ \t]*[=＝][ \t]*" + _EQUATION_NUMBER + r"[ \t]*[。.！!;；]?[ \t]*")
_OPERATIONS = {"+": "add", "-": "subtract", "−": "subtract", "×": "multiply", "*": "multiply",
               "/": "divide", "÷": "divide"}


def _verified_equations(
    statement: str, markers: tuple[AnswerCitation, ...], observations: Sequence[TaskObservation],
    calculations: tuple[CalculationRecord, ...],
) -> str:
    """逐行核对无其他主张的二元算式，按原偏移留白；有指标的句子仍参与范围核验。"""
    if not calculations or not ("=" in statement or "＝" in statement):
        return statement
    keys: dict[tuple[str | None, ...], set[frozenset[str]]] = defaultdict(set)
    for item in observations:
        operands = item.data.get("operands")
        operation = item.data.get("operation")
        if (item.tool_ref != "calculator.compute" or item.status != "success" or not isinstance(operation, str)
                or not isinstance(operands, list) or len(operands) != 2):
            continue
        lhs, rhs = operands
        if not isinstance(lhs, dict) or not isinstance(rhs, dict):
            continue
        left, right = lhs.get("value", lhs.get("constant")), rhs.get("value", rhs.get("constant"))
        first, second = lhs.get("unit", ""), rhs.get("unit", "")
        if (not isinstance(left, str) or not isinstance(right, str) or not isinstance(first, str)
                or not isinstance(second, str)):
            continue
        for record in item.calculations:
            if (record not in calculations or not record.citation_ids
                    or item.data.get("calculation_ref") != record.calculation_ref):
                continue
            identity = (source_decimal_v1(left), first, operation, source_decimal_v1(right), second,
                        source_decimal_v1(record.value), record.unit)
            if None not in identity:
                keys[identity].add(frozenset(record.citation_ids))
    if not keys:
        return statement
    lines = statement.splitlines(keepends=True)
    offset = 0
    for index, line in enumerate(lines):
        value = line.rstrip("\r\n")
        if len(value) <= 768 and (match := _EQUATION.fullmatch(value)) is not None:
            key = (source_decimal_v1(match[1]), match[2], _OPERATIONS[match[3]], source_decimal_v1(match[4]),
                   match[5], source_decimal_v1(match[6]), match[7])
            start, end = offset + match.start(1), offset + match.end(7)
            refs = {m.reference for m in markers if m.passage[0] <= start and end <= m.passage[1]}
            if any(required <= refs for required in keys.get(key, ())):
                lines[index] = " " * len(value) + line[len(value):]
        offset += len(line)
    return "".join(lines)


def quantity_issue(
    text: str, markers: tuple[AnswerCitation, ...], observations: Sequence[TaskObservation],
    calculations: tuple[CalculationRecord, ...], *, user_statements: tuple[str, ...] = (), clarification: bool = False,
    citations: Mapping[str, SourceCitation], direct_quotes: tuple[TaskDirectQuote, ...] = (),
    display_units: Mapping[str, str] | None = None, requested_fields: Iterable[str] = (),
    document_title: str | None = None, disclosures: list[str] | None = None, line_offset: int = 0,
    previous_inputs: tuple[str, ...] | None = None,
    cells: Mapping[str, tuple[tuple[int, str], ...]] | None = None,
) -> TaskValidationIssue | None:
    """核对正式候选的实际数量断言；普通定性答复无需遍历原件或额外派发模型。"""
    bound = _bound_result_codes(_mask_markers(text, markers), markers, citations, user_statements)
    if isinstance(bound, TaskValidationIssue):
        return bound
    statement = bound
    if clarification and ("?" in statement or "？" in statement):
        # 向用户确认的候选值不属于已核结论。逐字留位，后续陈述仍按原脚注区间检查。
        statement = _mask_asked_values(statement)
    if _unsupported_after_calculation(statement, observations, user_statements,
                                      (citations[m.reference] for m in markers if m.reference in citations),
                                      calculations):
        return TaskValidationIssue(code="calculation_result_unverified", field="answer",
            message="末次计算未成功，正文仍有无依据的数字。请修正参数并调用 calculator.compute，"
                    "取得回执后再给出结果。无法完成时仅说明限制。")
    if not may_contain_quantity(text):
        return None
    statement = _verified_equations(statement, markers, observations, calculations)
    claims = tuple(_bound_claims(statement, markers, direct_quotes, document_title))
    if not claims:
        return None

    def located(issue: TaskValidationIssue, *, quoted_fact: tuple[str, _Fact] | None = None,
                dimension: str = "") -> TaskValidationIssue:
        """公开当前位置，私有身份保留断言口径和来源；改排版或另猜数值不刷新纠错次数。"""
        if issue.index is None:
            return issue
        claim, refs = claims[issue.index]
        prefix = text[:claim.offset]
        line = len(re.findall(r"\r\n?|\n", prefix)) + 1
        column = claim.offset - max(prefix.rfind("\r"), prefix.rfind("\n"))
        heading_note = ""
        if (claim.scope.heading and (dimension == "标题限定" or issue.code in {
                "quantity_scope_mismatch", "quantity_heading_mismatch"})):
            parents = [str(len(re.findall(r"\r\n?|\n", text[:h.start])) + 1)
                       for h in answer_heading_ranges(text, document_title=document_title)
                       if h.body_start <= claim.offset < h.scope_end
                       and _heading_qualifier(h.title) in claim.scope.heading]
            if parents:
                heading_note = "本段继承第 " + "、".join(parents) + " 行的标题。可将数量原句移到这些标题之前。"
        if quoted_fact is not None:
            reference, claim = quoted_fact
            refs = (reference,)
        sources = sorted({dumps_canonical_json({name: value for name, value in asdict(citations[ref]).items()
            if name not in {"citation_id", "requires_context"}}) for ref in refs if ref in citations})
        scope_fields = asdict(claim.scope)
        del scope_fields["document_heading"]
        identity_fields: dict[str, object] = {
            "scope": scope_fields, "unit": claim.unit, "direction": claim.direction,
            "derived": claim.derived, "negated": claim.negated, "user_attributed": claim.user_attributed,
            "sources": sources, "code": issue.code,
        }
        if quoted_fact:
            identity_fields["quote_occurrence"] = (claim.offset, dimension)
        identity = sha256(canonical_json_bytes(identity_fields)).hexdigest()
        return replace(issue, source_identity=identity, line_number=line,
            message=f"第 {issue.index + 1} 个数量位于正文第 {line} 行第 {column} 字符。{issue.message}{heading_note}")

    refs_used = {marker.reference for marker in markers}
    selected = ((citations[ref] for ref in refs_used if ref in citations)
                if all(refs for _, refs in claims) else citations.values())
    sources = _source_facts(selected, observations, cells)
    requested = display_units if display_units is not None else display_units_for(user_statements)
    units = dict(requested)
    conflicting = ""
    for display in declared_units(text[:claims[0][0].offset]):
        expected = units.setdefault(unit_basis(display)[0], display)
        if display != expected:
            conflicting = expected
    targets = set(requested_fields)
    named = set(targets)
    fields: set[str] = set()
    unplaced_fields: set[str] = set()
    linked_fields: dict[str, set[str]] = defaultdict(set)
    for fact, refs in claims:
        if fact.source_attributed:
            for ref in refs:
                linked_fields[ref].update((fact.scope.label, fact.scope.qualified_label))
    current_request = user_statements[-1] if user_statements else ""
    # 检查实际采用的原文和明确声明的字段，不从用户措辞推断核查项目。
    for ref, facts in sources.items():
        labels = {name for f in facts for name in (f.scope.label, *f.alternate_labels) if name}
        if refs_used or document_title is None:
            named.update(label for label in labels if label in current_request)
        if ref in refs_used or clarification or not current_request:
            fields.update(labels)
            # 精确到来源及指标，同一原件里的另一项数字不能替当前指标取得引证。
            unplaced_fields.update(labels - linked_fields[ref])
    has_quotations = direct_quotes or units or ("《" in statement and _QUOTED_SPEECH.search(statement))
    quote_issue: TaskValidationIssue | None = None
    quoted = (_quoted_facts(statement, markers, citations, sources, direct_quotes, named | fields)
              if has_quotations else {})
    if quoted:
        # 唯有引文外按约定列过的同一事实可沿用原件指标；引文不能替正文补展示单位。
        reported: dict[tuple[tuple[str, ...], tuple[str, Fraction], bool], list[_Fact]] = defaultdict(list)
        for fact, refs in claims:
            if fact.offset not in quoted and (fact.unit not in units or fact.display_unit == units[fact.unit]):
                reported[(refs, fact.measure, fact.negated)].append(fact)
        adjusted = []
        for index, (fact, refs) in enumerate(claims):
            entry = quoted.get(fact.offset)
            if entry is None:
                adjusted.append((fact, refs))
                continue
            ref, original, attribution, direction = entry
            if (original.scope.label and original.unit == fact.unit and original.value == fact.value
                    and original.negated == fact.negated):
                matches = reported[(refs, original.measure, original.negated)]
                if attribution is not None:
                    if fact.scope.heading:
                        attribution = replace(attribution, heading=fact.scope.heading)
                    # 引号内的原始主语不能覆盖外层标题另行指定的主体、期间或原件。
                    outer = fact.enclosing_scope
                    enclosing = _Scope(entity=outer.entity, period=outer.period, documents=outer.documents,
                                       original=outer.original, heading=attribution.heading)
                    mismatch = _scope_mismatch(attribution, original) or _scope_mismatch(enclosing, original)
                    if not mismatch and direction is not None and (original.change_direction is None
                            or original.value != 0 and direction != original.change_direction):
                        mismatch = "变化方向"
                    if mismatch and quote_issue is None:
                        quote_issue = located(_unsupported(index, f"引文前的{mismatch}与该数量所在原句不相符。"
                            "请核对引介和上级标题，或将已声明的完整原句独立成段并就近标注原脚注。"
                            "另写的数量转述也须有本段依据。", code="quantity_quote_attribution"),
                            quoted_fact=(ref, original), dimension=mismatch)
                    scope = next((r.scope for r in matches if r.scope.label and _comparable(r, original)),
                                 original.scope)
                    fact = replace(fact, scope=replace(scope, documents=attribution.documents),
                                   direction=original.direction)
                elif original.scope.documents:
                    # 原句中的转引保留其措辞；本段外层脚注才是实际查阅的出处。
                    fact = replace(fact, scope=replace(fact.scope, documents=(original.source_label,)))
                elif any(r.scope == original.scope for r in matches):
                    fact = replace(fact, scope=original.scope)
            adjusted.append((fact, refs))
        claims = tuple(adjusted)
    calculated_units = {measure[0] for record in calculations if (measure := quantity(record.value, record.unit))}
    authored = _author_context(statement, markers, direct_quotes, document_title)
    # 附件中出现过的数值若在别处换了指标，也须指明该处依据，不能因另一段已有同值而放行。
    attached_values = {f.measure for item in observations if item.tool_ref == "attachment.read"
                       and any(c.citation_id in refs_used for c in item.citations)
                       for c in item.citations for f in sources.get(c.citation_id, ())}
    # 引文仅证明其自身。引文外的读数不能凭相同单位或数值分享它的脚注。
    quoted_units = {f.unit for quote in direct_quotes for f in sources.get(quote.citation_id, ())}
    asserted = _mask_asked_values(statement) if ("?" in statement or "？" in statement) else statement
    selected_indices = []
    for i, (original, refs) in enumerate(claims):
        fact = authored.get(original.offset, original)
        passage_fields = fields if refs else unplaced_fields
        if (fact.user_attributed or fact.source_attributed or fact.scope.documents or fact.measure in attached_values
                or (targets and (fact.scope.entity or fact.scope.period or fact.scope.original))
                or (not refs and fact.unit in quoted_units and not asserted[fact.offset].isspace())
                or original.scope.label in named or original.scope.qualified_label in named
                or fact.scope.label in passage_fields or fact.scope.qualified_label in passage_fields
                or (fact.arithmetic_result and fact.unit in calculated_units)):
            selected_indices.append(i)
    implicit = tuple(sources) if clarification and not markers and len(sources) == 1 else ()
    sourced_claims = tuple((claims[i][0], claims[i][1] or implicit) for i in selected_indices)
    amounts: set[int] = set()
    if disclosures is not None and previous_inputs is not None:
        amounts = {i for i, (f, refs) in enumerate(claims)
                   if not refs and re.fullmatch(CURRENCY, f.unit.partition("/")[0])}
        amounts.difference_update(selected_indices)
        if amounts:
            amounts = {i for i in amounts if not asserted[claims[i][0].offset].isspace()}
    inputs = (*previous_inputs, *user_statements) if previous_inputs else user_statements
    user_facts = (tuple(f for item in inputs if may_contain_quantity(item) for f in _named_facts(item, user_input=True))
                  if amounts or any(c.user_attributed for c, _ in claims) else ())
    errors = _statement_issues(sourced_claims, sources, calculations, user_facts=user_facts)
    issue = next(errors, None)
    if issue is not None:
        if issue.index is None:
            return issue
        index = selected_indices[issue.index]
        if quote_issue is None or quote_issue.index is None or index < quote_issue.index:
            claim, refs = claims[index]
            if issue.code == "quantity_citation_missing" and quoted:
                # 只定位缺脚注的断言，不给它补绑引用。同值异字段或多处候选仍须独立纠错。
                candidates = {(ref, original.offset): original for ref, original, _, _ in quoted.values()
                              if original.value == claim.value
                              and (not claim.scope.entity or claim.scope.entity == original.scope.entity)
                              and (not claim.scope.period or claim.scope.period == original.scope.period)
                              and ((claim.scope.label and original.names(claim.scope.label))
                                   or repeats_source_field(claim.prefix, original.prefix))}
                if len(candidates) == 1:
                    (ref, _), original = next(iter(candidates.items()))
                    copy = original.names(claim.scope.label) and original.display_unit == claim.display_unit
                    return located(replace(issue, index=index), quoted_fact=(ref, original),
                                   dimension="原句缺脚注" if copy else "转述缺脚注")
            if issue.code == "quantity_evidence_missing" and any(
                ref in refs for ref, *_ in quoted.values()
            ):
                issue = replace(issue, message="本段已有与来源逐字相符的引文，但转述的指标、数值或单位未能与原句对应。"
                                "请核对转述，或直接逐项列出已声明的原句并在各句后标注原脚注，可沿用当前依据修订。")
            return located(replace(issue, index=index))
    if quote_issue is not None:
        return quote_issue
    if disclosures is not None and (targets or amounts):
        # 按实际断言的位置披露待核项；代码示例、已核验的资料和用户自己的金额无需再提示。
        requested_labels = tuple(label for field in targets if (label := _scope(field, _Scope())[0].label))
        unbound = {i for i, (fact, _) in enumerate(claims) if requested_labels and fact.scope.label
                   and (fact.scope.label.endswith(requested_labels)
                        or any(label.endswith(fact.scope.label) for label in requested_labels))}
        unbound.difference_update(selected_indices)
        amounts.difference_update(unbound)
        if amounts and user_facts:
            given_values = {fact.measure for fact in user_facts}
            amounts = {i for i in amounts if claims[i][0].measure not in given_values
                       or not _user_supports(claims[i][0], user_facts)}
        if unbound or amounts:
            code = iter(answer_code_ranges(statement))
            span = next(code, None)
            for index, (fact, _) in enumerate(claims):
                while span and span[1] <= fact.offset:
                    span = next(code, None)
                if span and span[0] <= fact.offset:
                    unbound.discard(index)
                    amounts.discard(index)
        disclosures.extend(_pending_quantity_notes(text, [claims[i][0] for i in sorted(unbound)],
                                                   [claims[i][0] for i in sorted(amounts)], line_offset))
    if not units:
        return None
    if conflicting:
        return located(_unsupported(0, f"同一量纲的展示单位声明冲突，请统一为{conflicting}并核对逐项数值。"))
    shown = {(fact.scope, refs, fact.value) for fact, refs in claims if fact.display_unit == units.get(fact.unit)}
    for index, (fact, refs) in enumerate(claims):
        if (unit := units.get(fact.unit)) and ((fact.scope, refs, fact.value) not in shown
                or (fact.unit in requested and sources and not refs and not fact.user_attributed)):
            return located(_unsupported(index,
                f"请在同一主体、期间和指标后用{unit}报告等值数值，将来源脚注放在该句末尾。"
                "若另附逐字引文，保留其原值和对应脚注。"))
    return None
