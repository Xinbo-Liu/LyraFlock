"""XLSX provenance 单元测试共用的真实 OOXML 包装与 Docling 表壳；业务单元格内容由各测试显式声明。"""

from __future__ import annotations

import zipfile
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import quoteattr

_SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_CONTENT_TYPE_NS = "http://schemas.openxmlformats.org/package/2006/content-types"


def write_xlsx_fixture_v1(
    path: Path,
    sheets: Sequence[tuple[str, str]],
    *,
    shared_strings: str | None = None,
    styles: str | None = None,
    merged_ranges: Sequence[Sequence[str]] | None = None,
) -> None:
    """写入 provenance 测试共用工作表；行内容及合并范围均属于原始 OOXML。"""
    if not sheets or (merged_ranges is not None and len(merged_ranges) != len(sheets)):
        raise ValueError("xlsx_test_fixture_requires_sheet")
    sheet_nodes: list[str] = []
    relationships: list[str] = []
    overrides: list[str] = []
    for ordinal, (name, _rows) in enumerate(sheets, 1):
        relation = f"rId{ordinal}"
        member = f"worksheets/sheet{ordinal}.xml"
        sheet_nodes.append(
            f'<sheet name={quoteattr(name)} sheetId="{ordinal}" r:id="{relation}"/>'
        )
        relationships.append(
            f'<Relationship Id="{relation}" Type="{_OFFICE_REL_NS}/worksheet" Target="{member}"/>'
        )
        overrides.append(
            f'<Override PartName="/xl/{member}" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        )
    next_relation = len(sheets) + 1
    if shared_strings is not None:
        relationships.append(
            f'<Relationship Id="rId{next_relation}" Type="{_OFFICE_REL_NS}/sharedStrings" '
            'Target="sharedStrings.xml"/>'
        )
        overrides.append(
            '<Override PartName="/xl/sharedStrings.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        )
        next_relation += 1
    if styles is not None:
        relationships.append(
            f'<Relationship Id="rId{next_relation}" Type="{_OFFICE_REL_NS}/styles" Target="styles.xml"/>'
        )
        overrides.append(
            '<Override PartName="/xl/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            f'<Types xmlns="{_CONTENT_TYPE_NS}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            + "".join(overrides)
            + '</Types>',
        )
        archive.writestr(
            "_rels/.rels",
            f'<Relationships xmlns="{_PACKAGE_REL_NS}"><Relationship Id="rId1" '
            f'Type="{_OFFICE_REL_NS}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        )
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{_SPREADSHEET_NS}" xmlns:r="{_OFFICE_REL_NS}">'
            f'<sheets>{"".join(sheet_nodes)}</sheets></workbook>',
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{_PACKAGE_REL_NS}">{"".join(relationships)}</Relationships>',
        )
        for ordinal, (_name, rows) in enumerate(sheets, 1):
            ranges = () if merged_ranges is None else merged_ranges[ordinal - 1]
            merge_xml = (f'<mergeCells count="{len(ranges)}">'
                         + ''.join(f'<mergeCell ref={quoteattr(item)}/>' for item in ranges)
                         + '</mergeCells>') if ranges else ''
            archive.writestr(
                f"xl/worksheets/sheet{ordinal}.xml",
                f'<worksheet xmlns="{_SPREADSHEET_NS}"><sheetData>{rows}</sheetData>{merge_xml}</worksheet>',
            )
        if shared_strings is not None:
            archive.writestr(
                "xl/sharedStrings.xml",
                f'<sst xmlns="{_SPREADSHEET_NS}">{shared_strings}</sst>',
            )
        if styles is not None:
            archive.writestr(
                "xl/styles.xml",
                f'<styleSheet xmlns="{_SPREADSHEET_NS}">{styles}</styleSheet>',
            )


def docling_table_v1(
    cells: Sequence[SimpleNamespace],
    *,
    page_no: int = 1,
    left: object = 0,
    top: object = 0,
) -> SimpleNamespace:
    """只形成 Docling 表对象的结构外壳；单元格角色、偏移与显示文本由调用测试自己构造。"""
    return SimpleNamespace(
        prov=[SimpleNamespace(
            page_no=page_no,
            bbox=SimpleNamespace(l=left, t=top, coord_origin=SimpleNamespace(value="TOPLEFT")),
        )],
        data=SimpleNamespace(table_cells=list(cells)),
    )
