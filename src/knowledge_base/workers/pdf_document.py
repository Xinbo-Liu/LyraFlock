"""读取 PDF 原生文字并渲染可定位的整页或图像区域，供会话和知识导入使用。"""

import io
import math
import struct
import zlib
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pypdfium2 as pdfium

from agent_contracts.foundation.document_media import DocumentPage
from knowledge_base.workers.document_passages import passage_window, text_segments


def _png(bitmap: Any, box: tuple[int, int, int, int] | None = None) -> bytes:
    """将 PDFium 的 RGB 行直接编码为 PNG，保留系列颜色并跳过行尾对齐字节。"""

    def chunk(kind: bytes, value: bytes) -> bytes:
        return struct.pack(">I", len(value)) + kind + value + struct.pack(">I", zlib.crc32(kind + value))

    pixels = memoryview(bitmap.buffer).cast("B")
    left, top, right, bottom = box or (0, 0, bitmap.width, bitmap.height)
    width, height = right - left, bottom - top
    line = width * 3
    compressor = zlib.compressobj(3)
    compressed = io.BytesIO()
    for y in range(top, bottom):
        start = y * bitmap.stride + left * 3
        compressed.write(compressor.compress(b"\x00"))
        compressed.write(compressor.compress(pixels[start : start + line]))
    compressed.write(compressor.flush())
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", compressed.getvalue())
        + chunk(b"IEND", b"")
    )


def read_pdf_page(content: bytes, page: int, offset: int, force_render: bool) -> tuple[DocumentPage, bytes]:
    """读取一页的文字窗口，按提问和页面内容决定是否附上整页画面。"""
    raw = pdfium.raw

    with pdfium.PdfDocument(content) as source:
        units = len(source)
        if not 1 <= page <= units:
            return DocumentPage((), units, 0, limitations=("所选 PDF 页不存在。",)), b""
        sheet = source[page - 1]
        text = sheet.get_textpage().get_text_bounded()
        passages, start_character, next_offset = passage_window(text_segments(text, {"page": page}), offset)
        visual = (
            force_render
            or not text.strip()
            or any(
                obj.type
                in {raw.FPDF_PAGEOBJ_IMAGE, raw.FPDF_PAGEOBJ_PATH, raw.FPDF_PAGEOBJ_SHADING, raw.FPDF_PAGEOBJ_FORM}
                for obj in sheet.get_objects()
            )
        )
        result = DocumentPage(passages, units, int(visual), native_passage_count=len(passages),
            next_offset=next_offset, start_character=start_character)
        if not visual:
            return result, b""
        bitmap = _render_page(sheet, raw.FPDFBitmap_BGR)
        if bitmap is None:
            return replace(result, limitations=("本页尺寸无法核实。",)), b""
        try:
            return replace(result, image_type="image/png", image_location={"page": page}), _png(bitmap)
        finally:
            bitmap.close()


def _render_page(sheet: Any, bitmap_format: int) -> Any:
    """在同一页坐标系内渲染可见画面，保留色彩并限制长边。"""
    width, height = sheet.get_size()
    if not math.isfinite(width + height) or min(width, height) <= 0:
        return None
    return sheet.render(scale=min(2.5, 1800 / max(width, height)), rev_byteorder=True,
                        force_bitmap_format=bitmap_format)


def render_pdf_regions(sheet: Any, count: int, *, whole_scan: bool) -> Iterator[tuple[int, bytes]]:
    """从一次可见渲染截取顶层图片，无法逐图定位的组合对象返回整页。"""
    raw = pdfium.raw

    bitmap = _render_page(sheet, raw.FPDFBitmap_BGR)
    if bitmap is None:
        return
    try:
        if whole_scan and count == 1:
            yield 1, _png(bitmap)
            return
        objects = list(sheet.get_objects(filter=[raw.FPDF_PAGEOBJ_IMAGE], max_depth=1))
        if len(objects) != count:
            yield 0, _png(bitmap)
            return
        convert = bitmap.get_posconv(sheet).to_bitmap
        for number, obj in enumerate(objects, 1):
            left, bottom, right, top = obj.get_bounds()
            a, b = convert(left, top), convert(right, bottom)
            x0, x1 = sorted((a[0], b[0]))
            y0, y1 = sorted((a[1], b[1]))
            box = (max(0, x0), max(0, y0), min(bitmap.width, x1), min(bitmap.height, y1))
            if box[2] > box[0] and box[3] > box[1]:
                yield number, _png(bitmap, box)
    finally:
        bitmap.close()
