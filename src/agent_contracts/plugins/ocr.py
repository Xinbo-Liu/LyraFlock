"""单图 OCR 的中立结果合同；数值始终保留原文，不承载任务或账号状态。"""

from dataclasses import dataclass
from html import escape
from math import isfinite
from typing import Literal

from agent_contracts.foundation.visual_index import VisualAttribute, VisualPosition

OCR_RESULT_CONTRACT = "ocr.result.v1"
OCR_SCOPE = "workbench.ocr.use"
OCR_AUTHORIZATION_REF = "ocr.recognize"
OCR_TABLE_MAX_DIMENSION = 1000
OCR_TABLE_MAX_CELLS = 10000


class OcrStructureError(ValueError):
    """结果语义冲突以固定原因码标记，校验异常不承载正文。"""

    @property
    def code(self) -> str:
        """供诊断采用校验器给出的固定原因码。"""
        return str(self.args[0])


@dataclass(frozen=True, slots=True)
class OcrCell:
    """零基行列位置和合并跨度；未出现的单元格不自动补齐。"""

    row: int
    column: int
    text: str
    rowspan: int = 1
    colspan: int = 1
    header: bool = False

    def __post_init__(self) -> None:
        if (any(type(value) is not int for value in (self.row, self.column, self.rowspan, self.colspan))
                or not 0 <= self.row < OCR_TABLE_MAX_DIMENSION or not 0 <= self.column < OCR_TABLE_MAX_DIMENSION
                or not 1 <= self.rowspan <= OCR_TABLE_MAX_DIMENSION
                or not 1 <= self.colspan <= OCR_TABLE_MAX_DIMENSION):
            raise OcrStructureError("ocr_cell_position_invalid")


@dataclass(frozen=True, slots=True)
class OcrTable:
    """通过结构校验的单表；不推断金额、公式和跨图关系。"""

    rows: int
    columns: int
    cells: tuple[OcrCell, ...]

    def __post_init__(self) -> None:
        """引擎替换后仍核对有界、非重叠结构，导出不依赖特定适配器的校验细节。"""
        if (type(self.rows) is not int or type(self.columns) is not int
                or not 1 <= self.rows <= OCR_TABLE_MAX_DIMENSION
                or not 1 <= self.columns <= OCR_TABLE_MAX_DIMENSION
                or not 1 <= len(self.cells) <= OCR_TABLE_MAX_CELLS):
            raise OcrStructureError("ocr_table_size_invalid")
        occupied: set[tuple[int, int]] = set()
        previous = (-1, -1)
        for cell in self.cells:
            if (cell.row + cell.rowspan > self.rows or cell.column + cell.colspan > self.columns
                    or (cell.row, cell.column) <= previous
                    or len(occupied) + cell.rowspan * cell.colspan > OCR_TABLE_MAX_CELLS):
                raise OcrStructureError("ocr_table_structure_invalid")
            positions = {(row, column) for row in range(cell.row, cell.row + cell.rowspan)
                         for column in range(cell.column, cell.column + cell.colspan)}
            if positions & occupied:
                raise OcrStructureError("ocr_table_overlap")
            occupied.update(positions)
            previous = cell.row, cell.column

    def reading_text(self) -> str:
        """按核验后的行列顺序抄录已有单元格，合并格只记一次，保留原数字格式。"""
        lines: list[list[str]] = [[] for _ in range(self.rows)]
        for cell in self.cells:
            lines[cell.row].append(cell.text)
        return "\n".join("\t".join(row) for row in lines)


@dataclass(frozen=True, slots=True)
class OcrBlock:
    """数组次序即阅读顺序；区域为千分比坐标，缺乏可靠坐标时为空。"""

    kind: Literal["text", "table"]
    text: str
    bbox: tuple[int, int, int, int] | None = None
    table: OcrTable | None = None

    def __post_init__(self) -> None:
        if self.kind not in {"text", "table"} or (self.kind == "table") != (self.table is not None):
            raise OcrStructureError("ocr_block_structure_invalid")
        if self.bbox is not None:
            if len(self.bbox) != 4 or any(type(value) is not int for value in self.bbox):
                raise OcrStructureError("ocr_block_coordinates_invalid")
            x0, y0, x1, y1 = self.bbox
            if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
                raise OcrStructureError("ocr_block_coordinates_invalid")


@dataclass(frozen=True, slots=True)
class OcrDocument:
    """完整单图结果和可复现身份；原始输出仅供授权查看，不直接作为 HTML。"""

    blocks: tuple[OcrBlock, ...]
    raw_output: str
    model_revision: str
    runtime_revision: str
    preprocessing_revision: str
    parameters_json: str
    finish_reason: str
    warnings: tuple[str, ...]
    elapsed_seconds: float
    positions: tuple[VisualPosition, ...] = ()
    attributes: tuple[VisualAttribute, ...] = ()

    def __post_init__(self) -> None:
        if not isfinite(self.elapsed_seconds) or self.elapsed_seconds < 0:
            raise ValueError("ocr_elapsed_invalid")


def ocr_text(document: OcrDocument) -> str:
    """文本导出使用已解析阅读顺序，无法解析时保留原始文本。"""
    return "\n\n".join(block.text for block in document.blocks) if document.blocks else document.raw_output


def ocr_html(document: OcrDocument) -> str:
    """只从规范结构生成 HTML；模型文本及所有单元格内容均作纯文本转义。"""
    parts = []
    for block in document.blocks:
        if block.table is None:
            parts.append("<p>" + escape(block.text).replace("\n", "<br>") + "</p>")
            continue
        rows: dict[int, list[str]] = {}
        for cell in block.table.cells:
            tag = "th" if cell.header else "td"
            rows.setdefault(cell.row, []).append(
                f'<{tag} rowspan="{cell.rowspan}" colspan="{cell.colspan}">'
                + escape(cell.text).replace("\n", "<br>") + f"</{tag}>")
        parts.append("<table>" + "".join("<tr>" + "".join(rows.get(row, [])) + "</tr>"
                                      for row in range(block.table.rows)) + "</table>")
    return "<!doctype html><html><head><meta charset=\"utf-8\"></head><body>" + (
        "".join(parts) if parts else "<pre>" + escape(document.raw_output) + "</pre>"
    ) + "</body></html>"
