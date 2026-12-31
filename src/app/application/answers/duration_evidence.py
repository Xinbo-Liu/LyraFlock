"""从授权附件的原格和普通正文中核对时长用语。不从文件名推断共享定义。"""

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.spreadsheet_coordinates import xlsx_cell_origin_v1
from agent_contracts.tasks.models import TaskObservation
from agent_contracts.tasks.sources import AttachmentSourceBinding

_FIELD = re.compile(r"(?:采样|采集|全程|作业|计划|预计|估计|预估|预测|实测|实际|全部|完整|总){1,4}(?:时长|用时|耗时)")


def duration_evidence(
    observations: Iterable[TaskObservation], selected: set[str],
) -> Iterator[tuple[list[str], set[str]]]:
    """只对同一附件版本和工作表中逐字读过的列作约束。缺少表头不能确认用时。"""
    sheets: dict[tuple[AttachmentSourceBinding, str], dict[tuple[int, int], set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    adopted: dict[tuple[AttachmentSourceBinding, str], set[tuple[int, int]]] = defaultdict(set)
    prose: set[str] = set()
    for item in observations:
        if item.status != "success":
            continue
        for source in item.citations:
            if not source.quote or source.interpretation or source.requires_context:
                continue
            if item.tool_ref != "attachment.read":
                if source.citation_id in selected:
                    prose.update(_FIELD.findall(source.quote))
                continue
            if (len(item.source_bindings) != 1
                    or not isinstance(binding := item.source_bindings[0], AttachmentSourceBinding)):
                continue
            try:
                location = loads_strict_json(source.locator)
            except ValueError:
                continue
            if (not isinstance(location, dict) or location.get("locator_kind") != "attachment"
                    or source.source_ref != binding.attachment_ref
                    or source.source_version_ref != binding.content_digest
                    or source.content_digest != "sha256:" + binding.content_digest):
                continue
            sheet, address = location.get("sheet"), location.get("cell")
            if not isinstance(sheet, str) or not isinstance(address, str) or not (pos := xlsx_cell_origin_v1(address)):
                if source.citation_id in selected:
                    prose.update(_FIELD.findall(source.quote))
                continue
            key = binding, sheet
            if source.citation_id in selected:
                adopted[key].add(pos)
            if location.get("character") == 0 and location.get("formula_cache") is False:
                sheets[key][pos].add(source.quote)
    if prose:
        yield sorted(prose), prose
    for key, positions in adopted.items():
        labels: list[str] = []
        chosen: set[str] = set()
        cells = sheets[key]
        for (row, column), values in cells.items():
            if len(values) != 1:
                continue
            label = next(iter(values))
            if not _FIELD.search(label):
                continue
            labels.append(label)
            if any(number > row and c == column and len(cells.get((number, c), ())) == 1 for number, c in positions):
                chosen.add(label)
        yield labels, chosen
