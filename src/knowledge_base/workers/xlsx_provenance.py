"""核对 Docling XLSX 表格与原生单元格来源，补齐遗漏坐标但不推断业务数值。

列头上下文采用 Docling 的表块首行标记，不表示业务字段已确认；原件地址和绝对范围必须完整落在物理网格内。
网格原点先核精确类型与有限性，再复用整数偏移；有限数值显示必须与原件等价。
不一致内容不降级为普通正文。
布尔显示仅由原件显式类型解码，字符串不借用布尔转换规则。
共享字符串与内联字符串只取可见正文，rPh 注音不参与单元格文本。
DTD 按 XML 声明事件拒绝；注释和 CDATA 中的同名字面量不改写、不误拒绝。
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import unicodedata
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from itertools import groupby
from pathlib import Path
from xml.etree import ElementTree as ET

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from agent_contracts.runtime.spreadsheet_coordinates import (
    xlsx_cell_origin_v1,
    xlsx_column_name_v1,
    xlsx_physical_range_v1,
)
from host_filesystem.file_identity import same_file_snapshot_v1
from knowledge_base.application.import_processing.ooxml_package import OOXMLPackageV1
from knowledge_base.application.import_processing.safe_xml import XmlContentError, iter_xml_events_v1, read_xml_root_v1
from knowledge_base.application.import_processing.source_links import (
    SourceLinkV1,
    literal_hyperlink_formula_label_v1,
    literal_hyperlink_formula_v1,
)
from knowledge_base.workers.xlsx_display import CellDisplay, display_cell

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_SHARED_STRINGS_RELATIONSHIP_TYPE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings"
)
_STYLES_RELATIONSHIP_TYPE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"
)
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")
_CELL_TYPES = frozenset({"b", "d", "e", "inlineStr", "n", "s", "str"})


@dataclass(frozen=True, slots=True)
class _Cell:
    """原 OOXML 值、公式标记与格式；原始十进制不经过二进制浮点再编码。"""

    text: str
    literal: str | None
    number_format: str
    formula: bool
    cell_type: str = "n"


class XlsxCellProvenanceV1:
    """核对 Docling 表格的原生格，并按原坐标补齐未被表格覆盖的有效格。"""

    def __init__(self, archive: zipfile.ZipFile, *, package: OOXMLPackageV1 | None = None) -> None:
        """固定原归档与样式身份；逐表扫描有效格供核验及遗漏补齐。

        参数:
            archive（zipfile.ZipFile）表示已经由稳定输入句柄打开的原 ZIP 归档，不写回或重新压缩。
        """
        self._archive = archive
        if archive.fp is None:
            raise KnowledgeContractError("xlsx_source_unavailable")
        source = archive.fp
        previous = source.tell()
        source.seek(0, os.SEEK_END)
        remaining = source.tell()
        if not 0 < remaining <= 268_435_456:
            raise KnowledgeContractError("xlsx_source_limit")
        source.seek(0)
        digest = hashlib.sha256()
        while remaining:
            chunk = source.read(min(65_536, remaining))
            if not chunk:
                raise KnowledgeContractError("xlsx_source_changed")
            digest.update(chunk)
            remaining -= len(chunk)
        if source.read(1):
            raise KnowledgeContractError("xlsx_source_changed")
        self._source_digest = "sha256:" + digest.hexdigest()
        source.seek(previous)
        self._sheets: list[tuple[str, str]] = []
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise KnowledgeContractError("xlsx_duplicate_member")
        try:
            self._package = package if package is not None else OOXMLPackageV1(archive)
            main = self._package.main_part()
            if main is None:
                raise ValueError("ooxml_main_part_invalid")
            relationships = self._package.relationships(main)
            properties = self._package.xml(main).find(_NS + "workbookPr")
            self._date1904 = properties is not None and properties.get("date1904") in ("1", "true")
        except (XmlContentError, KeyError) as error:
            raise KnowledgeContractError("xlsx_provenance_xml_invalid") from error
        except ValueError as error:
            raise KnowledgeContractError("xlsx_relationship_target_invalid") from error
        if any(item.external for item in relationships):
            raise KnowledgeContractError("xlsx_external_relation")
        paths = {item.identifier: (item.target, item.relationship_type) for item in relationships}
        try:
            sheets = self._package.workbook_sheets()
        except (XmlContentError, KeyError) as error:
            raise KnowledgeContractError("xlsx_provenance_xml_invalid") from error
        except ValueError as error:
            raise KnowledgeContractError("xlsx_sheet_provenance_unavailable") from error
        for sheet in sheets:
            if not sheet.visible:
                raise KnowledgeContractError("workbook_hidden_sheet_unsupported")
            self._sheets.append((sheet.name, sheet.part))
        shared_strings_path = _single_relationship_member_v1(paths, _SHARED_STRINGS_RELATIONSHIP_TYPE)
        styles_path = _single_relationship_member_v1(paths, _STYLES_RELATIONSHIP_TYPE)
        self._strings: list[str] = []
        if shared_strings_path is not None:
            for item in self._xml(shared_strings_path).findall(_NS + "si"):
                self._strings.append(_rich_text_content_v1(item))
        self._formats = ["builtin:0"]
        if styles_path is not None:
            styles = self._xml(styles_path)
            custom: dict[int, str] = {}
            for item in styles.findall(_NS + "numFmts/" + _NS + "numFmt"):
                identifier = _ooxml_uint32_v1(
                    item.attrib.get("numFmtId"), failure_code="xlsx_cell_format_invalid"
                )
                format_code = item.attrib.get("formatCode")
                if not isinstance(format_code, str) or identifier in custom:
                    raise KnowledgeContractError("xlsx_cell_format_invalid")
                custom[identifier] = format_code
            self._formats = []
            for item in styles.findall(_NS + "cellXfs/" + _NS + "xf"):
                raw_identifier = item.attrib.get("numFmtId", "0")
                identifier = _ooxml_uint32_v1(
                    raw_identifier, failure_code="xlsx_cell_format_invalid"
                )
                self._formats.append(custom.get(identifier, f"builtin:{identifier}"))
            if not self._formats:
                raise KnowledgeContractError("xlsx_cell_formats_missing")
        self._sheet_cells: dict[int, dict[str, _Cell]] = {}
        self._sheet_merges: dict[int, dict[str, tuple[int, int]]] = {}
        self._sheet_links: dict[int, tuple[SourceLinkV1, ...]] = {}
        self._covered: dict[int, set[str]] = {}
        self._semantic_cells = 0

    def _xml(self, name: str) -> ET.Element:
        """按已核部件身份读取 UTF-8 / UTF-16，非法声明及损坏字节沿用来源错误码。"""
        try:
            info = self._package.parts[name]
            if not 0 < info.file_size <= 67_108_864:
                raise KnowledgeContractError("xlsx_provenance_member_limit")
            with self._archive.open(info) as source:
                return read_xml_root_v1(source, maximum_bytes=info.file_size)
        except (KeyError, RuntimeError, zipfile.BadZipFile, XmlContentError) as error:
            raise KnowledgeContractError("xlsx_provenance_xml_invalid") from error

    def _sheet(self, ordinal: int) -> tuple[str, dict[str, _Cell]]:
        """流式索引一张工作表的有效单元格；空白样式节点不占来源索引。"""
        if not 1 <= ordinal <= len(self._sheets):
            raise KnowledgeContractError("xlsx_provenance_sheet_mismatch")
        name, member = self._sheets[ordinal - 1]
        if ordinal not in self._sheet_cells:
            # 一张表只扫描一次；校验完整通过后才缓存，供 Docling 核对和遗漏补齐共用。
            cells: dict[str, _Cell] = {}
            merges: dict[str, tuple[int, int]] = {}
            seen: set[int] = set()
            physical_cells = 0
            links: list[SourceLinkV1] = []
            hyperlink_attributes: list[dict[str, str]] = []
            location = (("part", member), ("sheet", name), ("sheet_ordinal", str(ordinal)))
            sheet_data: ET.Element | None = None
            try:
                info = self._package.parts[member]
                if not 0 < info.file_size <= 1_073_741_824:
                    raise KnowledgeContractError("xlsx_provenance_member_limit")
                with self._archive.open(info) as source:
                    events = iter_xml_events_v1(source, maximum_bytes=info.file_size)
                    for event, element in events:
                        if event == "start" and element.tag == _NS + "sheetData":
                            sheet_data = element
                        if event != "end":
                            continue
                        if element.tag == _NS + "c":
                            physical_cells += 1
                            if physical_cells > 2_000_000:
                                raise KnowledgeContractError("xlsx_cell_count_invalid")
                            address, kind = element.attrib.get("r", ""), element.attrib.get("t", "n")
                            origin = xlsx_cell_origin_v1(address)
                            if origin is None or xlsx_physical_range_v1(*origin) is None:
                                raise KnowledgeContractError("xlsx_cell_identity_invalid")
                            cell_key = origin[0] * 16_384 + origin[1]
                            if cell_key in seen:
                                raise KnowledgeContractError("xlsx_cell_identity_invalid")
                            seen.add(cell_key)
                            if kind not in _CELL_TYPES:
                                raise KnowledgeContractError("xlsx_cell_type_invalid")
                            style = _ooxml_uint32_v1(
                                element.attrib.get("s", "0"), failure_code="xlsx_cell_format_invalid"
                            )
                            if style >= len(self._formats):
                                raise KnowledgeContractError("xlsx_cell_format_invalid")
                            # 只有纯数值型且没有值、公式、内联文本或扩展的节点才是可忽略的格式空白。
                            if (kind == "n" and set(element.attrib) <= {"r", "s", "t"}
                                    and all(child.tag == _NS + "v" and not child.text for child in element)
                                    and not (element.text or "").strip()):
                                element.clear()
                                continue
                            formula = element.find(_NS + "f") is not None
                            raw = element.findtext(_NS + "v", "")
                            native_numeric = _literal(raw) if kind == "n" and raw else None
                            literal = native_numeric if not formula else None
                            if kind == "s":
                                index = _ooxml_uint32_v1(raw, failure_code="xlsx_shared_string_invalid")
                                if index >= len(self._strings):
                                    raise KnowledgeContractError("xlsx_shared_string_invalid")
                                text = self._strings[index]
                            elif kind == "inlineStr":
                                text = _rich_text_content_v1(element.find(_NS + "is"))
                            elif kind == "b":
                                if raw not in {"0", "1"}:
                                    raise KnowledgeContractError("xlsx_cell_type_invalid")
                                text = str(raw == "1")
                            else:
                                text = raw
                            cells[address] = _Cell(_normal(text), literal, self._formats[style], formula, kind)
                            expression = element.findtext(_NS + "f", "")
                            formula_link = literal_hyperlink_formula_v1(expression) if formula else None
                            if formula_link is not None:
                                if len(links) >= 100_000:
                                    raise KnowledgeContractError("source_link_count_limit")
                                links.append(SourceLinkV1(
                                    "xlsx", _normal(text) or literal_hyperlink_formula_label_v1(expression),
                                    formula_link[0], location + (("cell", address), ("link", "formula")),
                                    formula_link[1],
                                ))
                            if self._semantic_cells + len(cells) > 1_000_000:
                                raise KnowledgeContractError("xlsx_cell_count_invalid")
                            element.clear()
                        elif element.tag == _NS + "row" and sheet_data is not None:
                            sheet_data.clear()
                        elif element.tag == _NS + "mergeCell":
                            reference = element.attrib.get("ref", "")
                            bounds = reference.split(":")
                            if len(bounds) != 2:
                                raise KnowledgeContractError("xlsx_merge_range_invalid")
                            start, end = (xlsx_cell_origin_v1(value) for value in bounds)
                            if (start is None or end is None or end[0] < start[0] or end[1] < start[1]
                                    or bounds[0] in merges):
                                raise KnowledgeContractError("xlsx_merge_range_invalid")
                            merges[bounds[0]] = (end[0] - start[0] + 1, end[1] - start[1] + 1)
                            element.clear()
                        elif element.tag == _NS + "mergeCells":
                            element.clear()
                        elif element.tag == _NS + "hyperlink":
                            if len(hyperlink_attributes) >= 100_000:
                                raise KnowledgeContractError("source_link_count_limit")
                            hyperlink_attributes.append(dict(element.attrib))
                            element.clear()
            except (KeyError, RuntimeError, zipfile.BadZipFile, XmlContentError, OSError) as error:
                raise KnowledgeContractError("xlsx_provenance_xml_invalid") from error
            # 合并起点可以没有物理 <c>；其关系仍来自原工作表，不能依赖 Docling 恰好补出空格。
            for address in merges:
                cells.setdefault(address, _Cell("", None, "builtin:0", False))
            if self._semantic_cells + len(cells) > 1_000_000:
                raise KnowledgeContractError("xlsx_cell_count_invalid")
            relations = {item.identifier: item for item in self._package.relationships(member)}
            for link_ordinal, attributes in enumerate(hyperlink_attributes, 1):
                address = attributes.get("ref", "")
                bounds = address.split(":")
                origins = [xlsx_cell_origin_v1(bound) for bound in bounds]
                if len(bounds) > 2 or any(
                    origin is None or xlsx_physical_range_v1(*origin) is None for origin in origins
                ):
                    raise KnowledgeContractError("source_link_location_invalid")
                start, end = origins[0], origins[-1]
                assert start is not None and end is not None
                if end[0] < start[0] or end[1] < start[1]:
                    raise KnowledgeContractError("source_link_location_invalid")
                relation_id = attributes.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
                target: str | None = None
                limitation: str | None = None
                if relation_id is not None:
                    relation = relations.get(relation_id)
                    if (relation is None or not relation.external or relation.relationship_type
                            != "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"):
                        raise KnowledgeContractError("source_link_relationship_invalid")
                    target = relation.target
                else:
                    limitation = "工作簿内部定位：" + attributes.get("location", "未声明")
                display = attributes.get("display")
                if display is None:
                    cell = cells.get(address)
                    display = cell.text if cell is not None else ""
                    if len(bounds) == 2:
                        limitation = "范围链接未声明统一显示文字；各格原文仍保留在表格中"
                links.append(SourceLinkV1(
                    "xlsx", display, target, location + (("cell", address), ("link", str(link_ordinal))), limitation,
                ))
            self._semantic_cells += len(cells)
            self._sheet_cells[ordinal] = cells
            self._sheet_merges[ordinal] = merges
            self._sheet_links[ordinal] = tuple(links)
        return name, self._sheet_cells[ordinal]

    def sheet_cells(self, ordinal: int) -> Iterator[tuple[str, str, CellDisplay, _Cell, tuple[int, int] | None]]:
        """随原格记录同列参照所在行及行宽。只描述物理对齐关系，不能据此认定业务含义。"""
        name, cells = self._sheet(ordinal)
        ordered = sorted(cells, key=_required_cell_origin_v1)
        reference: tuple[int, set[int]] | None = None
        for number, group in groupby(ordered, lambda a: _required_cell_origin_v1(a)[0]):
            row = list(group)
            columns = {_required_cell_origin_v1(address)[1] for address in row}
            # 标题、合并区域、缺列和截断的长文字不提供可复核的单行参照。
            if (row[0] == ordered[0] and not self._sheet_merges[ordinal] and len(row) > 1
                    and all(cells[a].cell_type in {"s", "inlineStr", "str"} for a in row)):
                reference = number, columns
            if reference and columns != reference[1]:
                reference = None
            complete = all(not cells[a].formula and cells[a].text.strip() and len(cells[a].text) <= 4000 for a in row)
            context = (reference[0], len(row)) if reference and complete else None
            for address in row:
                cell = cells[address]
                display = display_cell(cell.text, cell_type=cell.cell_type, literal=cell.literal,
                                       number_format=cell.number_format, date1904=self._date1904)
                yield name, address, display, cell, context

    def chart_range(self, formula: str) -> dict[int, tuple[str, str, bool]]:
        """只读取单一工作表一维 A1 区间，返回从零起点、原格位置、原值及公式缓存标记。"""
        match = re.fullmatch(r"(?:'((?:''|[^'])+)'|([^'!\[\]]+))!\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6})"
                             r"(?::\$?([A-Z]{1,3})\$?([1-9][0-9]{0,6}))?", formula)
        if match is None:
            return {}
        quoted, plain, first_col, first_row, last_col, last_row = match.groups()
        name = quoted.replace("''", "'") if quoted is not None else plain
        ordinal = next((i for i, (sheet, _) in enumerate(self._sheets, 1) if sheet == name), None)
        if ordinal is None:
            return {}
        start_row, start_col = _required_cell_origin_v1(first_col + first_row)
        end_row, end_col = _required_cell_origin_v1((last_col or first_col) + (last_row or first_row))
        if ((start_row != end_row and start_col != end_col) or end_row < start_row or end_col < start_col
                or max(end_row - start_row, end_col - start_col) >= 10000):
            return {}
        _, cells = self._sheet(ordinal)
        result = {}
        for i in range(max(end_row - start_row, end_col - start_col) + 1):
            column = xlsx_column_name_v1(start_col + (i if end_col != start_col else 0))
            if column is None:
                return {}
            address = column + str(start_row + (i if end_row != start_row else 0))
            if cell := cells.get(address):
                result[i] = (name + "!" + address, cell.text, cell.formula)
        return result

    def source_links(self) -> Iterator[SourceLinkV1]:
        """复用逐表扫描的链接与原格缓存，不为提取链接再次解析工作表。"""
        for ordinal in range(1, len(self._sheets) + 1):
            self._sheet(ordinal)
            yield from self._sheet_links[ordinal]

    def table_text(self, item: object) -> str:
        """逐格核同一 Docling 表，再形成含表头的完整原行组，原表身份不增加。

        参数:
            item（object）表示唯一 Docling 解析器实际输出的完整表对象及其原工作表坐标。

        返回:
            str: 逐格核同后带完整表头与显式行列组边界的规范表正文。
        """
        provenance = getattr(item, "prov", None)
        data = getattr(item, "data", None)
        if not isinstance(provenance, list) or len(provenance) != 1:
            raise KnowledgeContractError("xlsx_docling_provenance_missing")
        origin = provenance[0]
        ordinal = getattr(origin, "page_no", None)
        bbox = getattr(origin, "bbox", None)
        if type(ordinal) is not int:
            raise KnowledgeContractError("xlsx_docling_origin_invalid")
        left = _origin_coordinate_v1(getattr(bbox, "l", None))
        top = _origin_coordinate_v1(getattr(bbox, "t", None))
        if str(getattr(getattr(bbox, "coord_origin", None), "value", "")) != "TOPLEFT":
            raise KnowledgeContractError("xlsx_docling_origin_invalid")
        name, raw_cells = self._sheet(ordinal)
        cells = getattr(data, "table_cells", None)
        if not isinstance(cells, list) or not cells:
            raise KnowledgeContractError("xlsx_docling_cells_missing")
        grouped: dict[int, list[list[object]]] = {}
        header_addresses: set[str] = set()
        spans: dict[int, int] = {}
        seen: set[str] = set()
        for cell in cells:
            row, col = getattr(cell, "start_row_offset_idx", None), getattr(cell, "start_col_offset_idx", None)
            row_span, col_span = getattr(cell, "row_span", None), getattr(cell, "col_span", None)
            text = getattr(cell, "text", None)
            if (
                type(row) is not int
                or row < 0
                or type(col) is not int
                or col < 0
                or type(row_span) is not int
                or row_span < 1
                or type(col_span) is not int
                or col_span < 1
                or not isinstance(text, str)
            ):
                raise KnowledgeContractError("xlsx_docling_cell_invalid")
            absolute_row, absolute_col = top + row + 1, left + col + 1
            column_name = xlsx_column_name_v1(absolute_col)
            if column_name is None:
                raise KnowledgeContractError("xlsx_column_invalid")
            if xlsx_physical_range_v1(
                absolute_row, absolute_col, row_span=row_span, column_span=col_span
            ) is None:
                raise KnowledgeContractError("xlsx_docling_cell_invalid")
            address = column_name + str(absolute_row)
            if address in seen:
                raise KnowledgeContractError("xlsx_docling_cell_duplicate")
            seen.add(address)
            row_span, col_span = self._sheet_merges[ordinal].get(address, (1, 1))
            raw = raw_cells.get(address, _Cell("", None, "builtin:0", False))
            content = _normal(text)
            literal = raw.literal
            if literal is not None:
                # Docling/openpyxl 可损失小数尾数；只证明同一个有限数值显示后恢复原 OOXML 十进制。
                raw_number = float(literal)
                if not math.isfinite(raw_number):
                    raise KnowledgeContractError("xlsx_numeric_display_nonfinite")
                try:
                    displayed_number = float(content)
                except ValueError:
                    literal = None  # 日期格式等实际非数值显示不产生数值事实。
                else:
                    # 合同拒绝不在浮点转换的异常捕获范围内，不能降级成普通文本。
                    if not math.isfinite(displayed_number):
                        raise KnowledgeContractError("xlsx_numeric_display_nonfinite")
                    if raw_number != displayed_number:
                        raise KnowledgeContractError("xlsx_docling_cell_source_mismatch")
                    content = literal
            elif not raw.formula and raw.text != content:
                raise KnowledgeContractError("xlsx_docling_cell_source_mismatch")
            row_value: list[object] = [address, content, literal, raw.number_format, raw.formula, row_span, col_span]
            # 共享字符串可显式指向空文本，仍须保存它的原坐标；仅已证实的样式空格在 _sheet 排除。
            if address in raw_cells or content or (row_span, col_span) != (1, 1):
                grouped.setdefault(absolute_row, []).append(row_value)
            spans[absolute_row] = max(spans.get(absolute_row, absolute_row), absolute_row + row_span - 1)
            if getattr(cell, "column_header", False) is True:
                header_addresses.add(address)
        covered = self._covered.setdefault(ordinal, set())
        # 有跨行单元格的相邻原行必须一起保留，不能把同一单元格切成两个证据。
        rows = sorted(grouped)
        # 仅保留解析器标记的上下文格，不能扩大到同行其他正文或确认其业务字段含义。
        header_values = [cell for row in rows for cell in grouped[row] if cell[0] in header_addresses]
        output: list[bytes] = []
        position = 0
        while position < len(rows):
            start = rows[position]
            end = spans[start]
            members: list[list[object]] = []
            while position < len(rows) and rows[position] <= end:
                row = rows[position]
                members.extend(grouped[row])
                end = max(end, spans[row])
                position += 1
            member_addresses = {member[0] for member in members}
            headers = [cell for cell in header_values if cell[0] not in member_addresses]
            maximum = max(_cell_column_end_v1(cell) for cell in members)
            output.append(table_row_bytes_v1({
                "schema": TABLE_ROW_SCHEMA_V1, "source_digest": self._source_digest,
                "sheet": name, "sheet_ordinal": ordinal, "row_start": start, "row_end": end,
                "column_start": 1, "column_end": maximum, "headers": headers, "cells": members,
            }))
        result = b"\n".join(output).decode("utf-8")
        covered.update(address for address in seen if address in raw_cells)
        return result

    def uncovered_table_materials(self, *, maximum_bytes: int) -> Iterator[bytes]:
        """逐表补齐 Docling 未形成表格坐标的原生格；复用已扫描的工作表。"""
        if maximum_bytes < 2:
            raise KnowledgeContractError("xlsx_uncovered_row_limit")
        # 为 writer 在非首节点前插入的 LF 预留一字节。
        limit = maximum_bytes - 1
        for ordinal in range(1, len(self._sheets) + 1):
            name, raw_cells = self._sheet(ordinal)
            covered = self._covered.get(ordinal, set())
            merges = self._sheet_merges[ordinal]
            missing = sorted(
                ((_required_cell_origin_v1(address), address, cell)
                 for address, cell in raw_cells.items() if address not in covered),
                key=lambda item: item[0],
            )
            grouped: dict[int, list[list[object]]] = {}
            spans: dict[int, int] = {}
            for origin, address, cell in missing:
                row_span, col_span = merges.get(address, (1, 1))
                row = origin[0]
                grouped.setdefault(row, []).append(
                    [address, cell.text, cell.literal, cell.number_format, cell.formula, row_span, col_span]
                )
                spans[row] = max(spans.get(row, row), row + row_span - 1)
            rows = sorted(grouped)
            position = 0
            material = bytearray()
            while position < len(rows):
                start = rows[position]
                end = spans[start]
                members: list[list[object]] = []
                while position < len(rows) and rows[position] <= end:
                    row = rows[position]
                    members.extend(grouped[row])
                    end = max(end, spans[row])
                    position += 1
                encoded = table_row_bytes_v1({
                    "schema": TABLE_ROW_SCHEMA_V1, "source_digest": self._source_digest,
                    "sheet": name, "sheet_ordinal": ordinal, "row_start": start, "row_end": end,
                    "column_start": 1, "column_end": max(_cell_column_end_v1(cell) for cell in members),
                    "headers": [], "cells": members,
                })
                if len(encoded) > limit:
                    raise KnowledgeContractError("xlsx_uncovered_row_limit")
                if material and len(material) + 1 + len(encoded) > limit:
                    yield bytes(material)
                    material.clear()
                if material:
                    material.extend(b"\n")
                material.extend(encoded)
            if material:
                yield bytes(material)


def _origin_coordinate_v1(value: object) -> int:
    """原坐标只接受非负整数或有限整数浮点；一次转换后复用，不允许布尔或字符串中转。"""
    if type(value) is int:
        if value >= 0:
            return value
    elif type(value) is float and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    raise KnowledgeContractError("xlsx_docling_origin_invalid")


def _required_cell_origin_v1(address: str) -> tuple[int, int]:
    """已扫描的单元格地址必须始终映射到合法物理坐标。"""
    origin = xlsx_cell_origin_v1(address)
    if origin is None:
        raise KnowledgeContractError("xlsx_cell_address_invalid")
    return origin


def _cell_column_end_v1(cell: list[object]) -> int:
    """对已经通过 Docling 与规范行组字段校验的内部七元组计算真实列终点，不做类型中转。"""
    assert len(cell) == 7 and type(cell[6]) is int
    origin = xlsx_cell_origin_v1(cell[0])
    assert origin is not None
    return origin[1] + cell[6] - 1


@contextmanager
def open_xlsx_cell_provenance_v1(path: Path) -> Iterator[XlsxCellProvenanceV1]:
    """固定原件句柄，成功消费后复核身份；消费失败时关闭资源并保留原异常。

    参数:
        path（Path）表示父任务已经固定的原 XLSX 文件路径，不跟随符号链接或替换路径。

    返回:
        Iterator[XlsxCellProvenanceV1]: 持有原件句柄的读取器；正常退出复核 inode、大小和时间。
    """
    # 先以非阻塞方式打开，保证 FIFO 替换不能在普通文件身份检查之前挂住工作器。
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0),
    )
    with os.fdopen(descriptor, "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise KnowledgeContractError("xlsx_source_identity_invalid")
        try:
            with zipfile.ZipFile(source) as archive:
                yield XlsxCellProvenanceV1(archive)
        except zipfile.BadZipFile as error:
            raise KnowledgeContractError("xlsx_source_invalid") from error
        if not same_file_snapshot_v1(before, os.fstat(source.fileno())) or not same_file_snapshot_v1(
            before, os.lstat(path)
        ):
            raise KnowledgeContractError("xlsx_source_identity_changed")


def _single_relationship_member_v1(
    paths: dict[str, tuple[str, str]], relationship_type: str
) -> str | None:
    """读取 workbook 中至多一个单例关系成员；重复类型没有稳定来源身份。"""
    members = [path for path, kind in paths.values() if kind == relationship_type]
    if len(members) > 1:
        raise KnowledgeContractError("xlsx_relationship_target_invalid")
    return members[0] if members else None


def _ooxml_uint32_v1(value: object, *, failure_code: str) -> int:
    """按 OOXML 无符号整数字段读取 uint32；允许规范空白、前导零和可选正号，不让 int 异常逃逸。"""
    if not isinstance(value, str):
        raise KnowledgeContractError(failure_code)
    text = value.strip()
    if text.startswith("+"):
        text = text[1:]
    if not text or not text.isascii() or not text.isdigit():
        raise KnowledgeContractError(failure_code)
    significant = text.lstrip("0") or "0"
    if len(significant) > 10 or (len(significant) == 10 and significant > "4294967295"):
        raise KnowledgeContractError(failure_code)
    return int(significant)


def _literal(text: str) -> str:
    """原生十进制只去等价指数和冗余零，不能推算比例、金额或期间。"""
    if _NUMBER.fullmatch(text) is None or len(text) > 1000:
        raise KnowledgeContractError("xlsx_numeric_literal_invalid")
    try:
        value = Decimal(text)
    except InvalidOperation as error:
        raise KnowledgeContractError("xlsx_numeric_literal_invalid") from error
    if not value.is_finite() or abs(value.adjusted()) > 1000:
        raise KnowledgeContractError("xlsx_numeric_literal_invalid")
    if not value:
        return "0"
    result = format(value, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def _rich_text_content_v1(value: ET.Element | None) -> str:
    """si/is 共用可见正文投影；只读取直接 t 和 r/t，注音及格式节点不构成原单元格值。

    按原节点顺序连接富文本片段，不删除恰好与注音同名的正文；缺省内联文本仍为空。
    NFC 与换行处理继续由原单元格规范化入口统一执行。
    """
    if value is None:
        return ""
    parts: list[str] = []
    for child in value:
        if child.tag == _NS + "t":
            parts.append(child.text or "")
        elif child.tag == _NS + "r":
            parts.extend(node.text or "" for node in child.findall(_NS + "t"))
    return "".join(parts)


def _normal(text: str) -> str:
    """与规范解析文本使用相同 NFC 和换行，不按语言翻译来源标签。"""
    return unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n")).strip()
