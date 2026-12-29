"""解析 Unlimited-OCR-2 原生块标记和表格；异常结构降级，不猜测缺失内容。"""

import re
from dataclasses import dataclass
from html.parser import HTMLParser

from agent_contracts.plugins.ocr import OCR_TABLE_MAX_CELLS, OCR_TABLE_MAX_DIMENSION, OcrBlock, OcrCell, OcrTable

_BLOCK = re.compile(
    r"<BLOCK>([a-z_]{1,40})(?:<LEVEL[1-9][0-9]?>)?"
    r"\[\s*([0-9]{1,4})\s*,\s*([0-9]{1,4})\s*,\s*([0-9]{1,4})\s*,\s*([0-9]{1,4})\s*\]<FORK>"
)
_TEXT_KINDS = frozenset(
    {"text", "title", "other", "page_number", "header", "footer", "caption", "footnote", "page_footnote"}
)


class _TableParser(HTMLParser):
    """仅接受单一表格结构；有界占位检测拒绝重叠跨度、嵌套和不完整标签。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.cells: list[OcrCell] = []
        self.occupied: set[tuple[int, int]] = set()
        self.row = -1
        self.column = 0
        self.pending: tuple[int, int, bool] | None = None
        self.text: list[str] = []
        self.finished = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """属性闭合，跨度不超过表格上限；忽略标签的风险不能转嫁给 HTML 净化器。"""
        parent = self.stack[-1] if self.stack else None
        if tag == "br" and parent in {"td", "th"} and not attrs:
            self.text.append("\n")
            return
        allowed = {
            None: {"table"},
            "table": {"thead", "tbody", "tfoot", "tr"},
            "thead": {"tr"},
            "tbody": {"tr"},
            "tfoot": {"tr"},
            "tr": {"td", "th"},
        }
        if self.finished or tag not in allowed.get(parent, set()):
            raise ValueError("ocr_table_structure_invalid")
        if tag in {"td", "th"}:
            values = dict(attrs)
            if len(values) != len(attrs) or set(values) - {"rowspan", "colspan"}:
                raise ValueError("ocr_table_attributes_invalid")
            spans = []
            for key in ("rowspan", "colspan"):
                value = values.get(key, "1")
                if value is None or not value.isascii() or not value.isdigit() or len(value) > 4:
                    raise ValueError("ocr_table_span_invalid")
                span = int(value)
                if not 1 <= span <= OCR_TABLE_MAX_DIMENSION:
                    raise ValueError("ocr_table_span_invalid")
                spans.append(span)
            self.pending = spans[0], spans[1], tag == "th"
            self.text = []
        elif attrs:
            raise ValueError("ocr_table_attributes_invalid")
        if tag == "tr":
            self.row += 1
            self.column = 0
            if self.row >= OCR_TABLE_MAX_DIMENSION:
                raise ValueError("ocr_table_size_invalid")
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        """每个单元格只在闭合后采用，后续错误使整张表降级。"""
        if tag == "br" and self.stack and self.stack[-1] in {"td", "th"}:
            return
        if not self.stack or self.stack.pop() != tag:
            raise ValueError("ocr_table_structure_invalid")
        if tag in {"td", "th"}:
            if self.pending is None:
                raise ValueError("ocr_table_structure_invalid")
            rowspan, colspan, header = self.pending
            while (self.row, self.column) in self.occupied:
                self.column += 1
            if (
                self.column + colspan > OCR_TABLE_MAX_DIMENSION
                or self.row + rowspan > OCR_TABLE_MAX_DIMENSION
                or len(self.occupied) + rowspan * colspan > OCR_TABLE_MAX_CELLS
            ):
                raise ValueError("ocr_table_size_invalid")
            positions = {
                (row, column)
                for row in range(self.row, self.row + rowspan)
                for column in range(self.column, self.column + colspan)
            }
            if positions & self.occupied:
                raise ValueError("ocr_table_overlap")
            self.occupied.update(positions)
            self.cells.append(OcrCell(self.row, self.column, "".join(self.text), rowspan, colspan, header))
            self.column += colspan
            self.pending = None
        if tag == "table":
            self.finished = True

    def handle_data(self, data: str) -> None:
        """单元格之外只接受排版空白。"""
        if self.pending is not None:
            self.text.append(data)
        elif data.strip():
            raise ValueError("ocr_table_text_outside_cell")

    def handle_comment(self, data: str) -> None:
        raise ValueError("ocr_table_comment_invalid")

    def handle_decl(self, decl: str) -> None:
        raise ValueError("ocr_table_declaration_invalid")

    def unknown_decl(self, data: str) -> None:
        raise ValueError("ocr_table_declaration_invalid")

    def handle_pi(self, data: str) -> None:
        raise ValueError("ocr_table_instruction_invalid")

    def result(self) -> OcrTable:
        """要求表和跨度都在显式行内结束，不生成模型未给出的行。"""
        if not self.finished or self.stack or not self.cells or any(row > self.row for row, _column in self.occupied):
            raise ValueError("ocr_table_incomplete")
        return OcrTable(self.row + 1, max(column for _row, column in self.occupied) + 1, tuple(self.cells))


@dataclass(frozen=True, slots=True)
class NativeBlocks:
    """解析块、告警和有界分类计数；未知标签只累计数量。"""

    blocks: tuple[OcrBlock, ...]
    warnings: tuple[str, ...]
    unsupported: int = 0
    equations: int = 0


def parse_blocks(raw: str) -> NativeBlocks:
    """保留阅读顺序；异常标记、坐标及表格均带告警返回。"""
    warnings: list[str] = []
    unsupported = equations = 0
    if raw.count("<PAGE>") != 1 or not raw.lstrip().startswith("<PAGE>"):
        warnings.append("page_markers_invalid")
    matches = tuple(_BLOCK.finditer(raw))
    if not matches:
        return NativeBlocks((), (*warnings, "empty_output" if not raw.strip() else "blocks_unparsed"))
    blocks = []
    prefix = raw[: matches[0].start()].strip()
    if prefix != "<PAGE>":
        warnings.append("block_markers_invalid")
        if prefix:
            blocks.append(OcrBlock("text", prefix))
    for index, match in enumerate(matches):
        kind = match[1]
        if "<LEVEL" in match[0] and kind != "title":
            warnings.append("block_markers_invalid")
        coordinates = tuple(int(match[position]) for position in range(2, 6))
        x0, y0, x1, y1 = coordinates
        bbox = (x0, y0, x1, y1) if 0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000 else None
        if bbox is None:
            warnings.append("coordinates_invalid")
        text = raw[match.end() : matches[index + 1].start() if index + 1 < len(matches) else len(raw)].strip()
        if any(marker in text for marker in ("<PAGE>", "<BLOCK>", "<FORK>")):
            warnings.append("block_markers_invalid")
        table = None
        if kind == "table":
            try:
                parser = _TableParser()
                parser.feed(text)
                parser.close()
                table = parser.result()
            except (ValueError, AssertionError):
                # HTMLParser 对非法声明也会抛出 AssertionError，按同一结构失败保留原文。
                warnings.append("table_parse_failed")
            if table is not None:
                text = table.reading_text()
        elif kind not in _TEXT_KINDS:
            warnings.append("unsupported_block_kind")
            unsupported += 1
            equations += kind == "equation"
        blocks.append(OcrBlock("table" if table is not None else "text", text, bbox, table))
    if not any(block.text.strip() for block in blocks):
        warnings.append("empty_output")
    return NativeBlocks(tuple(blocks), tuple(dict.fromkeys(warnings)), unsupported, equations)
