"""规范表格的可读、检索与材料文本投影；编码和原格校验由共享合同核心承担。"""

from __future__ import annotations

import json
from bisect import bisect_left, bisect_right
from hashlib import sha256
from typing import Literal

import agent_contracts.knowledge.table as knowledge_table
from agent_contracts.foundation.numeric import source_decimal_v1
from agent_contracts.knowledge.analysis import KnowledgeDocumentRowV1
from agent_contracts.knowledge.evidence import EvidenceLocatorV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table_reading import (
    parsed_table_row_reading_v1,
)
from knowledge_base.domain.analysis.source_numbers import is_derived_document_material_v1, source_number_positions_v1


def readable_material_numbers_v1(
    text: str, *, material_kind: Literal["prose", "table"], native_source_digest: str | None,
    locator: EvidenceLocatorV1, source_byte_anchor: int | None = None,
    native_rows: list[KnowledgeDocumentRowV1] | None = None,
) -> tuple[str, tuple[tuple[int, int, int, int, str], ...], int | None]:
    """可读文字与数值共用原表解码，返回显示字符范围、原字节范围和原值。

    原生数值仅来自已核原件的主格；辅助解析材料、坐标、表头、跨度和公式显示值不生成事实。
    显示范围用于窗口裁剪，原字节范围用于事实身份，两者不能互相替代。
    引用锚点返回所属完整行组在可读文本中的起点；普通正文返回原字符位置。
    """
    positions: list[tuple[int, int, int, int, str]] = []
    anchor = None
    if material_kind != "table" or not knowledge_table.is_canonical_table_text_v1(text):
        raw = text.encode("utf-8")
        previous_byte = previous_character = 0
        for start, end, value in source_number_positions_v1(
            text, material_kind=material_kind, native_source_digest=native_source_digest, locator=locator,
        ):
            first = previous_character + len(raw[previous_byte:start].decode("utf-8"))
            last = first + len(raw[start:end].decode("utf-8"))
            positions.append((first, last, start, end, value))
            previous_byte, previous_character = end, last
        if source_byte_anchor is not None:
            anchor = len(raw[:source_byte_anchor].decode("utf-8"))
            groups = knowledge_table.table_row_scalar_ranges_v1(text) if material_kind == "table" else ()
            if groups:
                anchor = next(start for start, end in groups if start <= anchor < end)
        return text, tuple(positions), anchor
    parts: list[str] = []
    original_offset = display_offset = 0
    derived = is_derived_document_material_v1(locator)
    for start, end, row in knowledge_table.iter_table_row_frames_v1(text):
        raw = text[start:end].encode("utf-8")
        reading = parsed_table_row_reading_v1(row)
        if source_byte_anchor is not None and original_offset <= source_byte_anchor < original_offset + len(raw):
            anchor = display_offset
        if native_source_digest is not None:
            if row["source_digest"] != native_source_digest:
                raise KnowledgeContractError("knowledge_numeric_source_mismatch")
            if native_rows is not None:
                sheet, row_start = row["sheet"], row["row_start"]
                assert isinstance(sheet, str) and isinstance(row_start, int)
                native_rows.append(KnowledgeDocumentRowV1(
                    sheet, row_start, display_offset, display_offset + len(reading.text) + 2,
                    original_offset, original_offset + len(raw), "sha256:" + sha256(raw).hexdigest(),
                    reading.cell_text_ranges if reading.single_row else (),
                ))
            cells = {address: (first, last) for address, first, last in reading.cell_text_ranges}
            numbers = () if derived else knowledge_table.table_row_numeric_positions_v1(raw, row)
            for address, first_byte, last_byte, literal in numbers:
                canonical_value = source_decimal_v1(literal)
                if canonical_value is None:
                    continue
                first, last = cells[address]
                positions.append((display_offset + first, display_offset + last,
                                  original_offset + first_byte, original_offset + last_byte, canonical_value))
        parts.append(reading.text)
        original_offset += len(raw)
        display_offset += len(reading.text) + 2
    return "\n\n".join(parts), tuple(positions), anchor


def table_retrieval_text_v1(text: str) -> str:
    """索引工作表名与各主行的原单元格文本，重复参考格仅保留在完整证据中。

    每个原格由所属主行参加检索；不把相邻行的参考格重复计入当前行，也不把
    坐标、格式、来源摘要等存储字段交给检索模型。列内以 TAB、行间以 LF 分隔，
    空值、原标识符和数值文本均保留。完整编码保留为证据身份与数值校验依据。
    非规范表格保持原文；规范表格必须完整解析成功，不能降级或返回部分结果。
    """
    if not knowledge_table.is_canonical_table_text_v1(text):
        return text
    lines: list[str] = []
    for _start, _end, row in knowledge_table.iter_table_row_frames_v1(text):
        if not lines:
            lines.append(str(row["sheet"]))
        cells = row["cells"]
        assert isinstance(cells, list)
        lines.append("\t".join(cell[1] for cell in cells))
    return "\n".join(lines)


def table_fragment_retrieval_texts_v1(text: str, ranges: tuple[tuple[int, int], ...]) -> tuple[str, ...]:
    """投影原片段覆盖的主格文字；完整行先核来源，JSON 存储字段不进入检索。

    范围是原编码的 scalar 区间，转义字符只在其完整编码落入窗口时投影。
    同一主格一次计算原编码位置，再向相交窗口分配，避免长表按每个窗口重复解析。
    此投影只用于检索定位；不会把残缺行组变成数值事实或可直接引用的完整表格。
    """
    if not knowledge_table.is_canonical_table_text_v1(text):
        return tuple(text[start:end] for start, end in ranges)
    pieces: list[list[str]] = [[] for _ in ranges]
    ends = tuple(end for _start, end in ranges)
    for row_start, row_end, row in knowledge_table.iter_table_row_frames_v1(text):
        frame = text[row_start:row_end]
        cursor = 0
        cells = row["cells"]
        assert isinstance(cells, list)
        for cell in cells:
            address, value = cell[:2]
            prefix = json.dumps([address], ensure_ascii=False, separators=(",", ":"))[:-1] + ","
            encoded = json.dumps(value, ensure_ascii=False)
            # 完整规范行已验证，主格按编码顺序唯一出现；不扫描 headers 或任意同值字段。
            position = frame.index(prefix + encoded, cursor) + len(prefix) + 1
            cursor = position + len(encoded) - 1
            offsets = [row_start + position]
            for character in value:
                width = 2 if character in '\\"\b\f\n\r\t' else 6 if ord(character) < 32 else 1
                offsets.append(offsets[-1] + width)
            index = bisect_right(ends, offsets[0])
            while index < len(ranges) and ranges[index][0] < offsets[-1]:
                start, end = ranges[index]
                first, last = bisect_left(offsets, start), bisect_right(offsets, end) - 1
                part = value[first:last]
                if part:
                    pieces[index].append(part)
                index += 1
    return tuple("\n".join(parts) for parts in pieces)


def table_cell_texts_v1(text: str) -> tuple[str, ...] | None:
    """读取完整行组中的原单元格文本，不把坐标、格式或来源元数据投影成正文。

    参数:
        text（str）表示完整规范材料，行组分帧与构建分段共用同一实现。

    返回:
        tuple[str, ...] | None: 按首次出现顺序去重的单元格文本，重复表头不重复返回；
            非行组编码返回空值，损坏行组整体失败，不返回部分文本或降级扫描 JSON。
    """
    if not knowledge_table.is_canonical_table_text_v1(text):
        return None
    texts: dict[str, None] = {}
    for _start, _end, row in knowledge_table.iter_table_row_frames_v1(text):
        for name in ("headers", "cells"):
            cells = row[name]
            assert isinstance(cells, list)
            for cell in cells:
                # 已由唯一解码入口核验七字段；这里只收窄返回投影，不重新验证整行。
                assert isinstance(cell, list) and isinstance(cell[1], str)
                texts.setdefault(cell[1], None)
    return tuple(texts)
