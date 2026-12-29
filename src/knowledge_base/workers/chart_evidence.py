"""读取 OOXML 原生图表的系列及点位。只跟踪静态内部来源，保留字面量、缓存和原格的区别。"""

from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from xml.etree.ElementTree import Element

from knowledge_base.application.import_processing.ooxml_package import CHART_NAMESPACE, OOXMLPackageV1
from knowledge_base.workers.xlsx_provenance import XlsxCellProvenanceV1

_C = "{" + CHART_NAMESPACE + "}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_ROLES = {"tx": "系列名称", "cat": "类别", "val": "值", "xVal": "X", "yVal": "Y", "bubbleSize": "气泡大小"}


@dataclass(frozen=True, slots=True)
class ChartEvidence:
    """图表系列中的可定位材料，文字保留字面量、缓存及原格核对结果。"""

    part: str
    series: int
    text: str


def _same(left: str, right: str, numeric: bool) -> bool:
    if left == right:
        return True
    if numeric and max(len(left), len(right)) <= 1024:
        try:
            return Decimal(left) == Decimal(right)
        except InvalidOperation:
            pass
    return False


def _values(role: Element, book: XlsxCellProvenanceV1 | None) -> Iterator[str]:
    label = _ROLES[role.tag.removeprefix(_C)]
    for source in role:
        kind = source.tag.removeprefix(_C)
        if kind == "v":
            yield f"{label}（图表字面量） {source.text or ''}"
            continue
        if kind not in {"strLit", "numLit", "strRef", "numRef"}:
            yield f"{label}的来源类型尚未解读"
            continue
        formula = source.findtext(_C + "f", "")
        reference = kind.endswith("Ref")
        points = source.find(_C + ("numCache" if kind == "numRef" else "strCache")) if reference else source
        cached: dict[int, str] = {}
        ambiguous: set[int] = set()
        for point in () if points is None else points.findall(_C + "pt"):
            index = point.get("idx", "")
            if not index.isascii() or not index.isdecimal() or len(index) > 6:
                continue
            key = int(index)
            if key in cached:
                ambiguous.add(key)
            cached[key] = point.findtext(_C + "v", "")
        original = book.chart_range(formula) if reference and book is not None and formula else {}
        indexes = sorted(original.keys() | cached.keys())
        for i in indexes:
            origin = original.get(i)
            prefix = f"{label}[{i + 1}]"
            if i in ambiguous:
                yield f"{prefix} 同一位置有多条缓存，无法确认图示精确值"
                continue
            if origin is None:
                method = "图表缓存，原格未核实" if reference else "图表字面量"
                yield f"{prefix}（{method}） {cached[i]}"
            else:
                address, value, formula_cell = origin
                if i in cached and not _same(value, cached[i], kind == "numRef"):
                    yield f"{prefix} 来源冲突，{address} 原格 {value}，图表缓存 {cached[i]}；无法确认图示精确值"
                else:
                    method = "原格公式缓存" if formula_cell else "原格"
                    yield f"{prefix}（{method} {address}） {value}"
        if not indexes:
            yield f"{label}的原格或缓存不可读"


def chart_evidence(
    package: OOXMLPackageV1, book: XlsxCellProvenanceV1 | None = None, *, parts: Iterable[str] | None = None,
) -> Iterator[ChartEvidence]:
    """每条证据保留图表部件和系列序号；缺数据只影响相应系列。"""
    for part in package.chart_parts() if parts is None else parts:
        graph = package.xml(part)
        with ExitStack() as resources:
            source = book
            backing = next((r.part for r in package.embedded_workbooks() if r.source_part == part), None)
            if backing:
                child = resources.enter_context(package.open_embedded_workbook(backing))
                source = XlsxCellProvenanceV1(child.archive, package=child)
            title_node = graph.find("./" + _C + "chart/" + _C + "title")
            title = "" if title_node is None else "".join(n.text or "" for n in title_node.iter(_A + "t"))
            for i, series in enumerate(graph.iter(_C + "ser"), 1):
                prefix = f"图表 {title or part} 系列 {i}"
                for role in series:
                    if role.tag.removeprefix(_C) in _ROLES and role.tag.startswith(_C):
                        for value in _values(role, source):
                            yield ChartEvidence(part, i, prefix + " " + value)
