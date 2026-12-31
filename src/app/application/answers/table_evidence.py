"""用解析器记录的单元格区间核验原行，模型只选地址。"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from pydantic import JsonValue

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1
from agent_contracts.knowledge.reauthorization import (
    KnowledgeAclPolicyIdentityV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
)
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
from app.application.answers.citations import quote_body
from app.application.answers.table_fields import FieldRow, review_fields


class TableSelectionError(ValueError):
    """向调用方定位不成立的行选择，不把来路不明的参数写回反馈。"""

    def __init__(self, code: str, index: int) -> None:
        super().__init__(code)
        self.index = index


@dataclass(frozen=True, slots=True)
class TableSelection:
    """同一条已读表格原行中的对象格和所需数据格，不填表头坐标。"""

    citation_id: str
    cells: tuple[str, ...]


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


def _read_row(source: SourceCitation, ranges: JsonValue) -> ReadRow | None:
    """只接受完整、非合并、可唯一定位的原始记录。坐标按解析器区间核对，不重新切分单元格文本。"""
    if not (source.quote and source.sheet and source.row and not source.requires_context and not source.interpretation
            and isinstance(ranges, list)):
        return None
    values: dict[str, str] = {}
    headers: dict[int, str] = {}
    previous = 0
    excerpts = []
    for cell in ranges:
        if not isinstance(cell, list) or len(cell) != 3:
            return None
        address, first, last = cell
        if (not isinstance(address, str) or not (pos := xlsx_cell_origin_v1(address))
                or type(first) is not int or type(last) is not int):
            return None
        start = first - len(address) - 3
        if (not previous <= start < first <= last <= len(source.quote)
                or source.quote[start:first] != f"{address} · "
                or start and source.quote[start - 1] != "\n"):
            return None
        previous = last
        if not source.quote[first:last].strip():
            continue
        literal = source.quote[start:last]
        excerpts.append((start, literal))
        if pos[0] == source.row:
            if address in values:
                return None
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
    latest: dict[tuple[str | None, str, str, int | None], tuple[str, object]] = {}
    for item in observations:
        if (item.status != "success" or item.tool_ref not in {"knowledge.search", "knowledge.read"}
                or not any(c.sheet for c in item.citations)):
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
            row = _read_row(source, views.get(ref, {}).get("row_cells"))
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


def review_table(
    decision: TaskAnswerDeclaration, rows: Mapping[str, ReadRow | None], statements: tuple[str, ...],
    calculated_refs: set[str],
) -> tuple[TaskValidationIssue | None, str]:
    """智能体选择相关列。核验原行、显式约束和原格摘录，不用用户是否逐字复述表头判断语义。"""
    gap = ""
    selected: dict[str, tuple[int, set[str]]] = {}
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
        if (not cells or len(cells) != len(set(cells))
                or row.quotes(TableSelection(ref, cells)) != quotes):
            return TaskValidationIssue(code="table_record_required", field="direct_quotes", index=index,
                message="请按原行选取对象格和数据格。每个地址须属于对应 citation_id，不可把不同记录拼在一起。"), ""
        selected[ref] = index, set(cells)
        adopted.extend(quotes)
    if selected:
        # 同一来源、修订和同一组参照格内核对多对象，不能借用别表的同名列或其他修订的对象格。
        tables: dict[tuple[object, ...], list[FieldRow]] = defaultdict(list)
        for ref, row in rows.items():
            if not row:
                continue
            source = row.source
            key = (source.space_ref, source.source_ref, source.source_version_ref, source.sheet,
                   tuple(sorted(row.headers.items())))
            values = {cell: value.partition(" · ")[2] for cell, value in row.values.items()}
            headers = {cell: (header.partition(" · ")[0], header.partition(" · ")[2])
                       for cell in values if (pos := xlsx_cell_origin_v1(cell))
                       for header in (row.headers.get(pos[1], ""),)}
            index_or_none, chosen = selected.get(ref, (None, set()))
            tables[key].append(FieldRow(values, headers, chosen, index_or_none))
        for records in tables.values():
            if not any(record.selected for record in records):
                continue
            issue, uncertainty = review_fields(records, statements, prose="\n".join(decision.limitations))
            if issue:
                return issue, ""
            gap = gap or uncertainty
    if adopted and isinstance(decision, TaskFinish) and decision.answer != quote_body(adopted):
        return TaskValidationIssue(code="table_statement_unbound", field="answer",
                                   message="表格事实须保持核对后的原格、原行和对应脚注。"), ""
    return None, gap
