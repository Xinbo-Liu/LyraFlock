"""用同一版直传工作表的逐格引用核对答复与文档选列。"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.spreadsheet_coordinates import xlsx_cell_origin_v1
from agent_contracts.tasks.models import TaskObservation, TaskValidationIssue
from agent_contracts.tasks.sources import AttachmentSourceBinding
from app.application.answers.table_fields import FieldRow, has_column_limit, review_fields


@dataclass(slots=True)
class _Sheet:
    cells: dict[int, dict[int, tuple[str, str]]] = field(default_factory=lambda: defaultdict(dict))
    chosen: dict[str, int] = field(default_factory=dict)
    context: tuple[int, int] | None = None
    invalid: set[int] = field(default_factory=set)

    def rows(self) -> list[FieldRow]:
        """参照行及所选数据行均须按记录的行宽读全，不能把未读列当成不存在。"""
        if not self.context:
            return []
        first, width = self.context
        headers = self.cells.get(first)
        if not headers or first in self.invalid or len(headers) != width:
            return []
        result = []
        for number, cells in self.cells.items():
            if number <= first:
                continue
            values = {address: value for address, value in cells.values()}
            selected = values.keys() & self.chosen.keys()
            if number in self.invalid or cells.keys() != headers.keys():
                if selected:
                    return []
                continue
            refs = {address: headers[column] for column, (address, _) in cells.items()}
            result.append(FieldRow(values, refs, selected, min((self.chosen[a] for a in selected), default=None)))
        return result


def review_attachment_table(
    observations: Iterable[TaskObservation], selected: tuple[str, ...], statements: tuple[str, ...],
    body: str,
) -> tuple[TaskValidationIssue | None, str]:
    """只使用本轮附件原件的授权、版本、坐标和实际引用。图片、辅助解读及计算回执不能补齐行。"""
    if not selected or not statements:
        return None, ""
    positions = {ref: i for i, ref in enumerate(selected)}
    sheets: dict[tuple[AttachmentSourceBinding, str], _Sheet] = defaultdict(_Sheet)
    for item in observations:
        if (item.tool_ref != "attachment.read" or item.status != "success" or len(item.source_bindings) != 1
                or not isinstance(binding := item.source_bindings[0], AttachmentSourceBinding)):
            continue
        for source in item.citations:
            try:
                location = loads_strict_json(source.locator)
            except ValueError:
                continue
            if (not isinstance(location, dict) or location.get("locator_kind") != "attachment"
                    or not isinstance(name := location.get("sheet"), str) or not name
                    or not isinstance(address := location.get("cell"), str)
                    or not (pos := xlsx_cell_origin_v1(address))):
                continue
            row, column = pos
            sheet = sheets[binding, name]
            if source.citation_id in positions:
                sheet.chosen[address] = positions[source.citation_id]
            context = location.get("row_context")
            if (source.source_ref != binding.attachment_ref or source.source_version_ref != binding.content_digest
                    or source.content_digest != "sha256:" + binding.content_digest
                    or source.requires_context or source.interpretation or not source.quote
                    or location.get("character") != 0 or location.get("formula_cache") is not False
                    or not isinstance(context, list) or len(context) != 2
                    or type(context[0]) is not int or type(context[1]) is not int
                    or not 1 <= context[0] <= row or context[1] < 2
                    or sheet.context and sheet.context != tuple(context)):
                sheet.invalid.add(row)
            else:
                sheet.context = context[0], context[1]
            value = address, source.quote or ""
            if sheet.cells[row].setdefault(column, value) != value:
                sheet.invalid.add(row)

    gap = ""
    for sheet in sheets.values():
        if not sheet.chosen:
            continue
        records = sheet.rows()
        if not any(row.selected for row in records):
            context_row = sheet.context[0] if sheet.context else min(sheet.cells)
            if context_row not in sheet.cells or has_column_limit(statements, list(sheet.cells[context_row].values())):
                return TaskValidationIssue(code="table_context_required", field="citation_ids",
                    index=min(sheet.chosen.values()),
                    message="无法从当前附件核对所选原行与同列参照。请补读原表，或说明无法确认的列。"), ""
            continue
        issue, uncertainty = review_fields(records, statements, attachment=True, prose=body)
        if issue:
            return issue, ""
        gap = gap or uncertainty
    return None, gap
