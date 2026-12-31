"""用解析器记录的单元格区间核验原行，模型只选地址。"""

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace

from pydantic import JsonValue

from agent_contracts.foundation.numeric import source_decimal_v1
from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1
from agent_contracts.knowledge.reauthorization import (
    KnowledgeAclPolicyIdentityV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
)
from agent_contracts.knowledge.table_reading import single_row_excerpts_v1
from agent_contracts.runtime.spreadsheet_coordinates import xlsx_cell_origin_v1
from agent_contracts.tasks.models import (
    ANSWER_DIRECT_QUOTES_MAX,
    SourceCitation,
    TaskAnswerDeclaration,
    TaskDirectQuote,
    TaskFinish,
    TaskObservation,
    TaskValidationIssue,
)
from agent_contracts.tasks.sources import DocumentSourceBinding, EvidenceSourceBinding
from app.application.answers.citations import identifier_tokens, quote_body
from app.application.answers.quantities import cell_dimensions, explicit_dimensions
from app.application.answers.quantity_units import COUNT_UNIT, UNIT
from app.application.answers.source_statements import evidence_statements


class TableSelectionError(ValueError):
    """向调用方定位不成立的行选择，不把来路不明的参数写回反馈。"""

    def __init__(self, code: str, index: int) -> None:
        super().__init__(code)
        self.index = index


@dataclass(frozen=True, slots=True)
class TableSelection:
    """每个对象单独确定所问列，再从同一原行选取对象格和对应的数据格。"""

    citation_id: str
    cells: tuple[str, ...]
    columns: tuple[str, ...] = field(default=(), metadata={
        "description": "逐项列出该对象要回答的表头地址，无表头时用本行数据格地址。比较项全部列出，排除项不列。"
    })


@dataclass(frozen=True, slots=True)
class ReadRow:
    """只保留原行中的地址和显示值。首行单元格只作同列参照。"""

    source: SourceCitation
    values: dict[str, str]
    headers: dict[int, str]
    excerpts: tuple[tuple[int, str], ...]

    def quotes(self, selection: TableSelection) -> tuple[TaskDirectQuote, ...]:
        """逐字取回原格及同列参考格，不根据内容相似度另选位置。"""
        cells = selection.cells
        if not cells or len(cells) != len(set(cells)) or any(c not in self.values for c in cells):
            raise ValueError("invalid_table_cell")
        quotes: list[TaskDirectQuote] = []
        for address in cells:
            pos = xlsx_cell_origin_v1(address)
            if not pos or pos[0] != self.source.row:
                raise ValueError("invalid_table_record")
            if header := self.headers.get(pos[1]):
                quotes.append(TaskDirectQuote(citation_id=selection.citation_id, text=header))
            quotes.append(TaskDirectQuote(citation_id=selection.citation_id, text=self.values[address]))
        return tuple(quotes)


def _read_row(source: SourceCitation, view: Mapping[str, JsonValue]) -> ReadRow | None:
    """只接受完整、非合并、可唯一定位的原始记录。坐标按解析器区间核对，不重新切分单元格文本。"""
    ranges = view.get("row_cells")
    if not (source.quote and source.sheet and source.row and not source.requires_context and not source.interpretation
            and isinstance(ranges, list) and not view.get("requires_context") and not view.get("omitted_characters")
            and view.get("included_characters", len(source.quote)) == len(source.quote)):
        return None
    spans = single_row_excerpts_v1(source.quote, source.sheet, source.row, ranges)
    if not spans:
        return None
    values: dict[str, str] = {}
    headers: dict[int, str] = {}
    excerpts = []
    for address, start, last in spans:
        pos = xlsx_cell_origin_v1(address)
        assert pos is not None
        literal = source.quote[start:last]
        excerpts.append((start, literal))
        if pos[0] == source.row:
            values[address] = literal
        elif pos[0] < source.row and pos[1] not in headers:
            headers[pos[1]] = literal
        else:
            return None
    return ReadRow(source, values, headers, tuple(excerpts)) if values else None


def _row_identities(
    item: TaskObservation, views: Mapping[str, dict[str, JsonValue]],
) -> dict[str, tuple[object, ...]]:
    """按原行组字节和材料授权比较检索与阅读。比较键不替代原引用、原权限绑定或当前重授权。"""
    keys: dict[str, tuple[object, ...]] = {}
    if item.tool_ref == "knowledge.search":
        targets = [(g, t.material_binding) for b in item.source_bindings if isinstance(b, EvidenceSourceBinding)
                   for g in (b.group(),) for t in g.targets if isinstance(t, KnowledgeHistoricalEvidenceBindingV1)]
        if len(targets) != len(item.citations):
            return keys
        for c, (group, record) in zip(item.citations, targets, strict=True):
            if (not c.sheet or not c.content_digest or c.space_ref != group.space_ref
                    or (c.source_ref, c.source_version_ref) != (record.source_ref, record.source_version_ref)):
                continue
            try:
                locator = dumps_canonical_json(loads_strict_json(c.locator))
            except ValueError:
                continue
            keys[c.citation_id] = (group.knowledge_scope.canonical_bytes(), group.knowledge_version_ref,
                                   group.access_revision, record, replace(c, citation_id="row", locator=locator))
        return keys
    if len(item.source_bindings) != 1 or not isinstance(binding := item.source_bindings[0], DocumentSourceBinding):
        return keys
    grant = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(binding.authority_json.encode())
    for c in item.citations:
        view = views.get(c.citation_id, {})
        frame, index = view.get("row_frame"), view.get("unit_index")
        if (not c.quote or not isinstance(frame, list) or len(frame) != 3 or type(index) is not int
                or not 0 <= index < len(grant.materials)):
            continue
        material = grant.materials[index]
        original = material.document_range
        first, last, digest = frame
        if (type(first) is not int or type(last) is not int or not isinstance(digest, str)
                or not 0 <= first < last <= original.content_size_bytes or c.space_ref != grant.space_ref
                or view.get("unit_ref") != material.material_ref or c.locator != original.locator_json
                or c.content_digest != original.content_digest or material.material_kind != "table"
                or (c.source_ref, c.source_version_ref) != (material.source_ref, material.source_version_ref)):
            continue
        parent = loads_strict_json(original.locator_json)
        assert isinstance(parent, dict)
        start = int(parent["byte_range"]["start_byte"])
        if (start + last > int(parent["byte_range"]["end_byte_exclusive"])
                or first == 0 and last == original.content_size_bytes and digest != original.content_digest):
            continue
        parent["byte_range"] = {"start_byte": str(start + first), "end_byte_exclusive": str(start + last)}
        # 只去掉完整行组间由阅读投影插入的分隔符，不裁切原格的空白。
        content = c.quote.removesuffix("\n\n") if last < original.content_size_bytes else c.quote
        record = KnowledgeHistoricalMaterialBindingV1(c.source_ref, c.source_version_ref, material.material_ref,
            KnowledgeAclPolicyIdentityV1(material.acl_policy_ref, material.acl_policy_version,
                                         material.acl_policy_digest))
        keys[c.citation_id] = (grant.scope_json.encode(), grant.knowledge_version_ref, grant.accepted_access_revision,
            record, replace(c, citation_id="row", quote=content, locator=dumps_canonical_json(parent),
                            content_digest=digest))
    return keys


def read_rows(observations: Iterable[TaskObservation]) -> dict[str, ReadRow | None]:
    """只用本轮成功的知识读取回执。缺区间、重复地址或版本冲突一律不能绑定。"""
    records: dict[str, ReadRow | None] = {}
    forwarded: set[str] = set()
    latest: dict[tuple[str | None, str, str, int | None], tuple[str, object]] = {}
    for item in observations:
        if item.status != "success" or not any(c.sheet for c in item.citations):
            continue
        if item.tool_ref not in {"knowledge.search", "knowledge.read"}:
            # 转交的引用保留表格身份，但没有本级可用的原行区间，也不作废本级有效读取。
            forwarded.update(c.citation_id for c in item.citations if c.sheet)
            continue
        units = item.data.get("units" if item.tool_ref == "knowledge.read" else "evidence_views")
        views: dict[str, dict[str, JsonValue]] = {}
        for view in units if isinstance(units, list) else ():
            if isinstance(view, dict) and isinstance(ref := view.get("citation_id"), str):
                views[ref] = {} if ref in views else view
        keys = _row_identities(item, views)
        for source in item.citations:
            if not source.sheet:
                continue
            ref = source.citation_id
            row = _read_row(source, views.get(ref, {}))
            if row is not None:
                key = source.space_ref, source.source_ref, source.sheet, source.row
                identity = keys.get(ref)
                # 缺失来源绑定不能证明两次读取相同。已有冲突不可被第三份回执覆盖。
                if identity is None:
                    row = None
                if key in latest:
                    old_ref, prior = latest[key]
                    previous = records[old_ref]
                    if previous is None or row is None or prior != identity or previous.excerpts != row.excerpts:
                        row = None
                    if old_ref != ref:
                        records[old_ref] = None
                latest[key] = ref, identity
            if records.setdefault(ref, row) != row:
                records[ref] = None
    for ref in forwarded:
        records.setdefault(ref, None)
    return records


def selected_cells(
    selections: tuple[TableSelection, ...], observed: Iterable[TaskObservation],
) -> tuple[TaskDirectQuote, ...]:
    """拒绝拼接异行、冒用表头或相同记录的重复声明。"""
    rows = read_rows(observed)
    seen: set[str] = set()
    quotes: list[TaskDirectQuote] = []
    for index, selection in enumerate(selections):
        row = rows.get(selection.citation_id)
        if not row or selection.citation_id in seen:
            raise TableSelectionError("invalid_table_selection", index)
        seen.add(selection.citation_id)
        try:
            quotes.extend(row.quotes(selection))
        except ValueError as exc:
            raise TableSelectionError("invalid_table_cell", index) from exc
        if len(quotes) > ANSWER_DIRECT_QUOTES_MAX:
            raise TableSelectionError("table_selection_too_long", index)
    return tuple(quotes)


def needs_table_review(
    selections: tuple[TableSelection, ...], previous: tuple[TableSelection, ...],
    observations: tuple[TaskObservation, ...],
) -> bool:
    """只让本次新增的部分摘录进入复核。整行、旧版无选列记录和普通引文都不能代替初选。"""
    rows = read_rows(observations)

    def partial(items: tuple[TableSelection, ...]) -> set[str]:
        return {item.citation_id for item in items
                if (row := rows.get(item.citation_id)) and row.values.keys() - set(item.cells)}

    return bool(partial(selections) - partial(tuple(item for item in previous if item.columns)))


_HEADER_UNIT = re.compile(r"[（(]\s*(" + UNIT + r")\s*[）)]$")


def _column_name(label: str) -> str:
    """只将明确的计量单位从字段名拆出，保留其他限定条件。"""
    unit = _HEADER_UNIT.search(label)
    if unit and (explicit_dimensions(unit[1]) or re.fullmatch(COUNT_UNIT, unit[1])):
        label = label[:unit.start()].strip() or label
    return label.casefold()


def _field_selection(
    fields: dict[str, str], answers: set[str], values: dict[str, str], matching: set[str],
    question: str, addressed: set[str],
) -> tuple[set[str], str]:
    """根据整行识别同名、同值的候选列，返回已选列中需要核对量纲的地址。"""
    if not answers:
        return set(), "当前只能核对对象，尚未定位答复字段。请确认要查的列。"
    labels: dict[str, set[str]] = defaultdict(set)
    readings: dict[str, set[str]] = defaultdict(set)
    question = question.replace("（", "(").replace("）", ")")
    names = {cell: header.partition(" · ")[2].strip().replace("（", "(").replace("）", ")")
             for cell, header in fields.items()}
    for cell, name in names.items():
        if name or cell not in matching:
            labels[_column_name(name)].add(cell)
        if cell not in matching:
            readings[values[cell]].add(cell)

    named: set[str] = set()
    competing: set[str] = set()
    for name, columns in labels.items():
        if not (selected := columns & answers):
            continue
        if len(columns) > 1:
            # 多个同名列可以按各自坐标比较。仅定位其中一列，不能消除其他已选列的歧义。
            if selected <= addressed:
                continue
            located = {c for c in columns if names[c] and names[c].casefold() in question}
            if len(located) != 1 or not selected <= located | addressed:
                competing.update(columns)
            named.update(located & selected)
        elif name and name in question:
            named.update(selected)
    targets = named | (addressed & answers)
    # 明示地址可能是排除项。只有既未选中任何所指数据列，也无对应列名时，才保留位置疑问。
    if not targets and addressed - matching:
        competing.update(answers | (addressed - matching))
    # 无表头也有真实坐标。判断候选列看整条原行，不能通过少选或多选制造唯一性。
    if any(not names[c] and c not in addressed for c in answers) and len(values.keys() - matching) > 1:
        competing.update(values.keys() - matching)
    for cell in answers:
        equal = readings[values[cell]]
        if len(equal) > 1 and not equal.intersection(targets):
            competing.update(equal)
    if not competing:
        return targets or answers, ""
    references = sorted({fields[cell].partition(" · ")[0] or cell for cell in competing})
    return targets or answers, "原行有多列无法区分。请确认所问字段对应的位置（" + "、".join(references[:8]) + "）。"


def _cell_questions(
    text: str, coordinates: set[str], records: list[ReadRow],
) -> dict[str, str]:
    """仅为独立分句中唯一、无歧义的数据格绑定原话。共问和未定位的约束仍按整问核对。"""
    if len(coordinates) < 2:
        return {}
    by_cell: dict[str, str] = {}
    for part in evidence_statements(text, split_semicolons=True):
        addresses = identifier_tokens(part.casefold()) & coordinates
        if len(addresses) != 1:
            return {}
        cell = addresses.pop().upper()
        if cell in by_cell:
            return {}
        by_cell[cell] = part
    seen: set[str] = set()
    for row in records:
        selected = row.values.keys() & by_cell.keys()
        if not selected or seen & selected or any(
            literal.partition(" · ")[2].strip().upper() in by_cell for literal in row.values.values()
        ):
            return {}
        seen.update(selected)
    return by_cell if seen == by_cell.keys() else {}


def _mentioned(value: str, question: str, codes: set[str]) -> bool:
    """按原格匹配用户原话，编号必须完整出现。"""
    return bool(value) and value in (codes if identifier_tokens(value) == {value} else question)


def _group_subjects(
    rows: Mapping[str, ReadRow | None], records: list[ReadRow], selections: tuple[TableSelection, ...],
    question: str, codes: set[str],
) -> set[str]:
    """同一区块多行均声明答复列、另选同列唯一标识且原问未点名对象或数据格时，采用这些标识格。"""
    if len(selections) < 2 or len(records) != len(selections) or any(not s.columns for s in selections):
        return set()

    def same_section(row: ReadRow) -> bool:
        # headers 保留表头的原始地址和文字。同表内的不同区块不能只凭列号合并。
        first, current = records[0].source, row.source
        return (first.space_ref == current.space_ref and first.source_ref == current.source_ref
                and first.source_version_ref == current.source_version_ref and first.sheet == current.sheet
                and records[0].headers == row.headers)

    if not all(same_section(r) for r in records) or len({r.source.row for r in records}) != len(records):
        return set()
    subjects: set[str] = set()
    column = None
    for selection in selections:
        answers = {pos[1] for c in selection.columns if (pos := xlsx_cell_origin_v1(c))}
        extra = {c: pos[1] for c in selection.cells if (pos := xlsx_cell_origin_v1(c)) and pos[1] not in answers}
        if len(extra) != 1:
            return set()
        address, index = extra.popitem()
        if column is not None and index != column:
            return set()
        column = index
        subjects.add(address)
    # 已读同表的对象不能因少选一行就丢失。只在已读范围内判断标识值是否唯一。
    values: set[str] = set()
    for row in rows.values():
        if not row or not same_section(row):
            continue
        for address, text in row.values.items():
            if address.casefold() in codes:
                return set()
            pos = xlsx_cell_origin_v1(address)
            if not pos:
                continue
            raw = text.partition(" · ")[2].strip()
            value = raw.casefold()
            measured = cell_dimensions(raw, row.headers.get(pos[1], ""))
            if _mentioned(value, question, codes) and not measured:
                return set()
            if address in subjects and (measured or source_decimal_v1(raw) is not None):
                return set()
            if pos[1] == column:
                if not value or value in values:
                    return set()
                values.add(value)
    return subjects


def review_table(
    decision: TaskAnswerDeclaration, rows: Mapping[str, ReadRow | None], statements: tuple[str, ...],
    calculated_refs: set[str], selections: tuple[TableSelection, ...] = (),
) -> tuple[TaskValidationIssue | None, str]:
    """智能体选择相关列。核验原行、显式约束和原格摘录，不用用户是否逐字复述表头判断语义。"""
    gap = ""
    original = "\n".join(statements)
    question = original.casefold()
    requested = explicit_dimensions(original)
    codes = identifier_tokens(question)
    object_codes = {key for key in codes if any(c.isalpha() for c in key)}
    if selections and tuple(s.citation_id for s in selections) != decision.citation_ids:
        raise ValueError("task_answer_selection_mismatch")
    # 同一问题可按坐标分别询问多行。仅识别本次引用原行中的真实地址，选列仍逐行核对。
    records = [record for ref in decision.citation_ids if (record := rows.get(ref))]
    coordinates = codes & {literal.partition(" · ")[0].casefold()
                           for record in records for _, literal in record.excerpts}
    separate = _cell_questions(original, coordinates, records) if len(statements) == 1 else {}
    grouped = set() if object_codes - coordinates else _group_subjects(rows, records, selections, question, codes)
    adopted: list[TaskDirectQuote] = []
    for index, ref in enumerate(decision.citation_ids):
        if ref not in rows:
            continue
        row = rows[ref]
        if not row:
            return TaskValidationIssue(code="table_context_required", field="citation_ids", index=index,
                message="本次读取缺少可唯一核验的完整行或包含合并区域。请补读原行或说明限制。"), ""
        quotes = tuple(q for q in decision.direct_quotes if q.citation_id == ref)
        if not quotes and ref in calculated_refs:
            continue  # 派生量另按原回执中的输入、值和量纲核验。
        addresses = {text: addr for addr, text in row.values.items()}
        cells = tuple(addresses[q.text] for q in quotes if q.text in addresses)
        if (not cells or len(cells) != len(set(cells)) or selections and selections[index].cells != cells
                or row.quotes(TableSelection(ref, cells)) != quotes):
            return TaskValidationIssue(code="table_record_required", field="direct_quotes", index=index,
                message="请按原行选取对象格和数据格。每个地址须属于对应 citation_id，不可把不同记录拼在一起。"), ""
        # 用户可能在核对已知数值。声明为读数的格子不能同时充当对象标识。
        fields = {addr: row.headers.get(pos[1], "") for addr in row.values if (pos := xlsx_cell_origin_v1(addr))}
        scope = selections[index].columns if selections else ()
        projected = {header.partition(" · ")[0] or cell: cell for cell, header in fields.items()}
        required = {projected[column] for column in scope if column in projected}
        keys = {addr: text.partition(" · ")[2].strip().casefold() for addr, text in row.values.items()}
        matching = {addr for addr, value in keys.items() if addr not in required
                    if addr in grouped or _mentioned(value, question, codes)}
        # 原格值恰为坐标形态时仍按对象编号核对。
        positions = coordinates - set(keys.values())
        identifiers = object_codes - positions
        subjects = {c for c in matching if (not identifiers or keys[c] in identifiers)
                    and not cell_dimensions(row.values[c].partition(" · ")[2], fields[c])}
        selected_subjects = subjects.intersection(cells)
        if not selected_subjects:
            hint = "请核对同一条记录的对象和答案。"
            if subjects:
                hint = "请核对本行与原问一致的地址 " + "、".join(sorted(subjects)[:8]) + "，确认后重新选格。"
            return TaskValidationIssue(code="table_subject_mismatch", field="direct_quotes", index=index,
                message="所选原行缺少与问题对应的对象格。" + hint), ""
        # 未选中的同值格仍须参与歧义检查，不能因为读数出现在问题里就排除它。
        matching.intersection_update(cells)
        answers = set(cells) - matching
        addressed = {cell for cell, header in fields.items() if cell.casefold() in positions
                     or header.partition(" · ")[0].casefold() in positions}
        if scope:
            if len(required) != len(scope) or required != answers:
                return TaskValidationIssue(code="table_field_mismatch", field="direct_quotes", index=index,
                    message="所问列与本行数据格不一致。请逐项核对 columns 的表头与 cells 的同列原格。"), ""
        elif not addressed.issubset(cells):
            # 没有逐行声明的历史摘录仍须覆盖问题中明示的原格地址。
            return TaskValidationIssue(code="table_field_mismatch", field="direct_quotes", index=index,
                message="所选记录未覆盖问题明示的地址。请核对本行数据格和同列参照的位置。"), ""
        targets, uncertainty = _field_selection(fields, answers, keys, matching, question, addressed)
        local = bool(answers) and answers <= separate.keys()
        dimensions: set[str] = set()
        for cell in cells:
            header = fields[cell]
            measured = cell_dimensions(row.values[cell].partition(" · ")[2], header)
            suffix = _HEADER_UNIT.search(header)
            declared = explicit_dimensions(suffix[1]) if suffix else set()
            if measured and declared and not measured <= declared:
                return TaskValidationIssue(code="table_unit_mismatch", field="direct_quotes", index=index,
                    message="原格与表头标明的单位不一致。请核对原始记录，不能借用其他列的单位。"), ""
            if cell in targets:
                if cell in separate:
                    part = separate[cell]
                    objects = identifier_tokens(part.casefold()) & identifiers
                    if objects and not any(keys[c] in objects for c in selected_subjects):
                        return TaskValidationIssue(code="table_subject_mismatch", field="direct_quotes", index=index,
                            message="同一分句的对象编号和数据格不属于同一条记录。请核对原行。"), ""
                    if not explicit_dimensions(part) <= measured:
                        return TaskValidationIssue(code="table_unit_mismatch", field="direct_quotes", index=index,
                            message="明示地址的读数及同列参照缺少该句的计量单位。"), ""
                dimensions.update(measured)
        if not local and not requested <= dimensions:
            return TaskValidationIssue(code="table_unit_mismatch", field="direct_quotes", index=index,
                message="所选读数或其同列参照缺少对应的计量单位。请核对所问字段。"), ""
        gap = gap or uncertainty
        adopted.extend(quotes)
    if adopted and isinstance(decision, TaskFinish) and decision.answer != quote_body(adopted):
        return TaskValidationIssue(code="table_statement_unbound", field="answer",
                                   message="表格事实须保持核对后的原格、原行和对应脚注。"), ""
    return None, gap
