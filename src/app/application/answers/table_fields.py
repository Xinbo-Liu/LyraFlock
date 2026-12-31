"""按原行、用户分句和字段出现位置核验选列范围与单位。"""

import re
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from agent_contracts.tasks.models import TaskValidationIssue
from app.application.answers.citations import identifier_tokens
from app.application.answers.instructions import CONDITIONAL, USER_CLAUSE, USER_QUOTATION, paragraphs_before_examples
from app.application.answers.quantities import cell_dimensions, explicit_dimensions
from app.application.answers.quantity_units import COUNT_UNIT, UNIT

_HEADER_UNIT = re.compile(r"[（(]\s*(" + UNIT + r")\s*[）)]$")
_EXCLUDE = re.compile(r"(?<![不非])(?:不要|不需要|不用|无需|不必|请勿|排除|去掉|不含|不包括|不看|不查|不列)"
                      r"(?:再|另外)?(?:看|查|列出|显示|展示|提供|返回|给出|报告|包含|附上)?\s*$")
_ONLY = re.compile(r"(?<![不非])(?:只|仅)(?:需要?|要|看|查|列出|显示|展示|提供|返回|给出|报告|保留)\s*$")
_OPTIONAL = re.compile(r"(?:可选|选填|可以附带|可附上|可附|如有|必要时)\s*$")
_JOIN = re.compile(r"\s*(?:、|和|及|与|以及|或)\s*")


def _label(text: str) -> str:
    return text.strip().replace("（", "(").replace("）", ")")


def _column_name(label: str) -> str:
    """只将明确的计量单位从字段名拆出，保留其他限定条件。"""
    unit = _HEADER_UNIT.search(label)
    if unit and (explicit_dimensions(unit[1]) or re.fullmatch(COUNT_UNIT, unit[1])):
        label = label[:unit.start()].strip() or label
    return label.casefold()


@dataclass(frozen=True, slots=True)
class FieldRow:
    """每个原格对应本行地址、原值以及可用的同列参照地址和原文。"""

    values: dict[str, str]
    headers: dict[str, tuple[str, str]]
    selected: set[str]
    index: int | None

    def subjects(self, text: str, codes: set[str], tokens: set[str]) -> set[str]:
        """编号整体匹配。明示格地址不能把中文对象名排除在外。"""
        if codes:
            return {cell for cell, original in self.values.items() if original.strip().casefold() in codes}
        return {cell for cell, original in self.values.items()
                if (value := original.strip().casefold())
                and (value in tokens if identifier_tokens(value) == {value} else value in text)}


@dataclass(slots=True)
class _Request:
    # 一次命中可以有多处同名候选。选中任意候选只证明原格，不能据此消除歧义。
    required: list[set[str]] = field(default_factory=list)
    excluded: set[str] = field(default_factory=set)
    optional: set[str] = field(default_factory=set)
    dimensions: set[str] = field(default_factory=set)
    only: bool = False
    conflict: bool = False


def _clauses(statements: tuple[str, ...], labels: set[str]) -> Iterator[tuple[int, str]]:
    """保留问句与单独加引号的列名，略过引用的指令和示例。"""
    def unquote(m: re.Match[str]) -> str:
        literal = m[0][1:-1]
        return literal if literal.casefold() in labels else " "

    for turn, statement in enumerate(statements):
        for paragraph in paragraphs_before_examples(USER_QUOTATION.sub(unquote, _label(statement))):
            for clause, _ in USER_CLAUSE.findall(paragraph):
                if not clause.lstrip().startswith(">"):
                    yield turn, clause


def has_column_limit(statements: tuple[str, ...], cells: Sequence[tuple[str, str]]) -> bool:
    """仅用已读原名或地址判断是否需要补读，不根据不完整的一行分配列。"""
    labels = {v.casefold() for address, value in cells for v in (address, _label(value), _column_name(_label(value)))
              if v}
    return any(not CONDITIONAL.match(clause) and any(label in clause.casefold() for label in labels)
               for _, clause in _clauses(statements, labels))


def _request(
    clauses: list[tuple[int, str]], labels: dict[str, set[str]], addresses: dict[str, str],
) -> _Request:
    """同一处命中取最长原名。在另一处独立出现的短名仍可被要求或排除。"""
    result = _Request()
    names = sorted((name for name in labels.keys() | addresses.keys() if name), key=len, reverse=True)
    if not names:
        return result
    pattern = re.compile("|".join(map(re.escape, names)))
    last_turn = -1
    for turn, clause in clauses:
        text = clause.casefold()
        tokens = identifier_tokens(text)
        hits = [(m, {addresses[m[0]]} if m[0] in addresses else labels[m[0]]) for m in pattern.finditer(text)
                if m[0] not in addresses or m[0] in tokens]
        mode = ""
        previous = 0
        omitted = list(clause)
        i = 0
        while i < len(hits):
            match, columns = hits[i]
            prefix = text[previous:match.start()]
            end = match.end()
            # 只合并相邻的坐标与列名。“B7 和高度”仍表示两个独立要求。
            if i + 1 < len(hits):
                other, options = hits[i + 1]
                between = text[end:other.start()].strip()
                if ((match[0] in addresses) != (other[0] in addresses) and between in {"", "的", "(", "列", "即"}):
                    columns = columns & options
                    result.conflict |= not columns
                    end = other.end()
                    i += 1
            tail = text[end:].strip()
            if not _JOIN.fullmatch(prefix):
                mode = ""
            if CONDITIONAL.match(text) or _OPTIONAL.search(prefix) or tail in {"可选", "选填", "可不填"}:
                mode = "optional"
            elif _EXCLUDE.search(prefix) or _EXCLUDE.fullmatch(tail.removesuffix("了")):
                mode = "exclude"
            elif _ONLY.search(prefix):
                if turn > last_turn and last_turn >= 0:
                    result.required.clear()
                    result.dimensions.clear()
                result.only = True
            if mode:
                omitted[match.start():end] = " " * (end - match.start())
            if mode == "exclude":
                result.excluded.update(columns)
                result.required = [group for group in result.required if not group <= columns]
            elif mode == "optional":
                result.optional.update(columns)
            else:
                result.excluded.difference_update(columns)
                result.required.append(columns)
            previous = end
            last_turn = turn
            i += 1
        if not CONDITIONAL.match(text):
            result.dimensions.update(explicit_dimensions("".join(omitted)))
    return result


def _review_row(
    row: FieldRow, clauses: list[tuple[int, str]], subjects: set[str], *, attachment: bool, prose: str,
) -> tuple[TaskValidationIssue | None, str]:
    """核对实际采用的原格。普通附带列不替代所问列，也不自动成为排除项。"""
    def reject(code: str, message: str) -> tuple[TaskValidationIssue, str]:
        return TaskValidationIssue(code=code, field="citation_ids" if attachment else "direct_quotes",
                                   index=row.index, message=message), ""

    headers = {cell: _label(title) for cell, (_, title) in row.headers.items()}
    labels: dict[str, set[str]] = defaultdict(set)
    groups: dict[str, set[str]] = defaultdict(set)
    addresses: dict[str, str] = {}
    readings: dict[str, set[str]] = defaultdict(set)
    values = {value.strip().casefold() for value in row.values.values()}
    for cell, title in headers.items():
        name = _column_name(title)
        if name or cell not in subjects:
            groups[name].add(cell)
            labels[name].add(cell)
            labels[title.casefold()].add(cell)
        for addr in (cell, row.headers[cell][0]):
            if addr and addr.casefold() not in values:
                addresses[addr.casefold()] = cell
        if cell not in subjects:
            readings[row.values[cell].strip().casefold()].add(cell)

    request = _request(clauses, labels, addresses)
    selected = row.selected
    answers = selected - subjects
    if attachment and not (request.required or request.excluded):
        return None, ""
    if request.conflict:
        return reject("table_field_mismatch", "所问地址与列名不一致，请确认要查的列。")
    if selected & request.excluded:
        return reject("table_field_mismatch", "所选记录包含用户明确排除的列。请移除该列并保留所问字段。")
    named = {cell for group in request.required for cell in group}
    if request.only and answers - named - request.optional:
        return reject("table_field_mismatch", "用户限定了答复范围，请只保留对象格及指定字段，移除其余列。")
    if any(not group.intersection(selected) for group in request.required):
        return reject("table_field_mismatch", "所选记录未覆盖问题明示的列。请核对原列、表格和限定条件。")
    if prose:
        # 自写正文或补充说明不能借其他列的脚注附回排除值。相同值本身无法证明串列。
        excluded = request.excluded.copy()
        if request.only:
            excluded.update(row.values.keys() - subjects - named - request.optional)
        allowed = {row.values[cell].strip() for cell in selected}
        for value in {row.values[c].strip() for c in excluded} - allowed:
            if value and re.search(r"(?<![a-zA-Z0-9_.])" + re.escape(value) + r"(?![a-zA-Z0-9_.])", prose):
                return TaskValidationIssue(code="table_field_mismatch", field="answer",
                                           message="正文包含排除列的原值。请核对所问列及其原格出处。"), ""
    if not answers:
        return None, "当前只能核对对象，尚未定位答复字段。请确认要查的列。"

    dimensions: set[str] = set()
    for cell in selected:
        header = headers[cell]
        measured = cell_dimensions(row.values[cell], header)
        suffix = _HEADER_UNIT.search(header)
        declared = explicit_dimensions(suffix[1]) if suffix else set()
        if measured and declared and not measured <= declared:
            return reject("table_unit_mismatch", "原格与表头标明的单位不一致。请核对原始记录，不能借用其他列的单位。")
        if cell in named or not named and cell not in subjects:
            dimensions.update(measured)
    if not request.dimensions <= dimensions:
        return reject("table_unit_mismatch", "所选读数或其同列参照缺少对应的计量单位。请核对所问字段。")

    competing: set[str] = set()
    for group in groups.values():
        candidates = group - request.excluded
        if (len(candidates) > 1 and answers & candidates
                and not any(len(item) == 1 and item <= candidates for item in request.required)):
            competing.update(candidates)
    alternatives = row.values.keys() - subjects - request.excluded
    if any(not headers[c] and c not in named for c in answers) and len(alternatives) > 1:
        competing.update(alternatives)
    for equal in readings.values():
        if len(equal - request.excluded) > 1 and equal & answers and not equal & named:
            competing.update(equal - request.excluded)
    if not competing:
        return None, ""
    references = sorted({row.headers[cell][0] or cell for cell in competing})
    return None, "原行有多列无法区分。请确认所问字段对应的位置（" + "、".join(references[:8]) + "）。"


def review_fields(
    records: Sequence[FieldRow], statements: tuple[str, ...], *, attachment: bool = False, prose: str = "",
) -> tuple[TaskValidationIssue | None, str]:
    """同表同版逐对象分句。仅用已经读到的对象区分指令，不推断其他行的身份。"""
    labels = {item.casefold() for row in records for cell, (address, title) in row.headers.items()
              for item in (cell, address, _label(title), _column_name(_label(title)), row.values[cell])}
    clauses = list(_clauses(statements, labels))
    text = "\n".join(clause for _, clause in clauses).casefold()
    coordinates = {item.casefold() for row in records for cell, (header, _) in row.headers.items()
                   for item in (cell, header)}
    tokens = identifier_tokens(text)
    codes = {word for word in tokens - coordinates if any(c.isalpha() for c in word)}
    matches = [row.subjects(text, codes, tokens) for row in records]
    objects = [{row.values[cell].strip().casefold() for cell in cells}
               for row, cells in zip(records, matches, strict=True)]
    all_objects = {value for items in objects for value in items}
    adopted = {v for row, items in zip(records, objects, strict=True) if row.selected for v in items}
    gap = ""
    for row, subjects, own in zip(records, matches, objects, strict=True):
        if row.index is None:
            continue
        if ((not attachment and not subjects.intersection(row.selected))
                or attachment and (codes or all_objects) and not own
                or len(all_objects) > 1 and all_objects - adopted):
            hint = "请核对同一条记录的对象和答案。"
            if subjects and not subjects.intersection(row.selected):
                hint = "请核对本行与原问一致的地址 " + "、".join(sorted(subjects)[:8]) + "，确认后重新选格。"
            return TaskValidationIssue(code="table_subject_mismatch",
                field="citation_ids" if attachment else "direct_quotes", index=row.index,
                message="所选原行缺少与问题对应的对象格。" + hint), ""
        scoped = []
        active: set[str] = set()
        for turn, clause in clauses:
            lower = clause.casefold()
            mentioned = all_objects & identifier_tokens(lower) if codes else {v for v in all_objects if v in lower}
            active = mentioned or active
            if not active or own & active:
                other = identifier_tokens(lower) & coordinates
                if len(active) == 1 and other and not other.intersection(
                    addr.casefold() for cell, (header, _) in row.headers.items() for addr in (cell, header)
                ):
                    return TaskValidationIssue(code="table_field_mismatch", field="citation_ids", index=row.index,
                        message="所问地址与对象不在同一条记录。请确认对象和原格地址。"), ""
                scoped.append((turn, clause))
        issue, uncertainty = _review_row(row, scoped, subjects, attachment=attachment, prose=prose)
        if issue:
            return issue, ""
        gap = gap or uncertainty
    return None, gap
