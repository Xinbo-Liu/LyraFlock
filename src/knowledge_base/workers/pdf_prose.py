"""识别无图形、无分栏、逐行绘制的原生 PDF 文字；其他版式交回布局管线。"""

from collections.abc import Callable
from contextlib import closing
from math import isfinite
from pathlib import Path
from zlib import decompressobj
from zlib import error as ZlibError

# 仅允许文字定位、字号、显示字符串和无绘制的图形状态保存/恢复。
# 透明度、剪裁、字距数组、标记内容、颜色和绘图等均需要完整布局解析。
_TEXT_OPERATORS = frozenset({"q", "Q", "cm", "BT", "ET", "Tf", "Td", "TD", "Tm", "TL", "T*", "Tj"})


def read_single_column_pdf_v1(path: Path, check_deadline: Callable[[], object]) -> tuple[str, ...] | None:
    """源绘制操作与 PDFium 全页文字一致时按物理页返回；超过有界探测范围沿用 Docling。"""
    import pikepdf
    import pypdfium2
    if path.stat().st_size > 8 * 1024 * 1024:
        return None
    try:
        return _read_pages(path, check_deadline)
    except (pikepdf.PdfError, pypdfium2.PdfiumError, ValueError, TypeError):
        # 两个引擎无法核实字体、资源或 Unicode 时，由原布局管线裁决；超时和主机 I/O 错误继续传播。
        return None


def _read_pages(path: Path, check_deadline: Callable[[], object]) -> tuple[str, ...] | None:
    """逐页比对两种独立文字视图，仅接受所有页均满足的版式。"""
    import pikepdf
    import pypdfium2
    from pypdfium2 import raw

    pages: list[str] = []
    with pikepdf.open(path, attempt_recovery=False) as source, pypdfium2.PdfDocument(path) as document:
        if (not 1 <= len(document) <= 64 or len(source.pages) != len(document)
                or any(key in source.Root for key in ("/AcroForm", "/OCProperties", "/StructTreeRoot"))):
            return None
        for index, source_page in enumerate(source.pages):
            check_deadline()
            if "/Annots" in source_page or "/Group" in source_page:
                return None
            # Type 3 字形可包含任意绘制内容，不能当作纯文字证明。
            fonts = source_page.resources.get("/Font")
            if not fonts or any(str(font.get("/Subtype")) not in {"/Type0", "/Type1", "/TrueType", "/MMType1"}
                                for _, font in fonts.items()):
                return None
            contents = source_page.get("/Contents")
            streams = tuple(contents) if isinstance(contents, pikepdf.Array) else (contents,)
            if not streams or len(streams) > 8:
                return None
            decoded_size = 0
            for stream in streams:
                if not isinstance(stream, pikepdf.Stream) or "/DecodeParms" in stream:
                    return None
                length = stream.get("/Length")
                if type(length) is not int or not 0 < length <= 262144 - decoded_size:
                    return None
                codec = stream.get("/Filter")
                if codec is None:
                    decoded_size += length
                elif codec == pikepdf.Name.FlateDecode:
                    decoder = decompressobj()
                    try:
                        decoded_size += len(decoder.decompress(stream.read_raw_bytes(), 262145 - decoded_size))
                    except ZlibError:
                        return None
                    if decoded_size > 262144 or not decoder.eof or decoder.unused_data:
                        return None
                else:
                    return None
            for ordinal, cmd in enumerate(pikepdf.parse_content_stream(source_page)):
                if ordinal % 256 == 0:
                    check_deadline()
                if ordinal >= 8192 or str(cmd.operator) not in _TEXT_OPERATORS:
                    return None
            with closing(document[index]) as page, closing(page.get_textpage()) as text:
                if page.get_rotation() != 0 or not 0 < text.count_chars() <= 16384:
                    return None
                left, bottom, right, top = page.get_bbox()
                previous_bottom = top
                origin = None
                lines: list[str] = []
                for obj in page.get_objects(max_depth=1, textpage=text):
                    check_deadline()
                    if obj.type != raw.FPDF_PAGEOBJ_TEXT:
                        return None
                    matrix = obj.get_matrix()
                    x0, y0, x1, y1 = obj.get_bounds()
                    if ((matrix.a, matrix.b, matrix.c, matrix.d) != (1, 0, 0, 1)
                            or not all(map(isfinite, (matrix.e, matrix.f, x0, y0, x1, y1)))
                            or not (left <= x0 < x1 <= right and bottom <= y0 <= y1 < previous_bottom)
                            or (origin is not None and abs(origin - matrix.e) > 1)):
                        return None
                    line = obj.extract()
                    if not line.strip() or any(x in line for x in ("\n", "\r", "\t", "  ", "\ufffd")):
                        return None
                    if len(lines) >= 512:
                        return None
                    lines.append(line)
                    if origin is None:
                        origin = matrix.e
                    previous_bottom = y0
                original = text.get_text_bounded(errors="strict").splitlines()
                if not lines or lines != original:
                    return None
                pages.append("\n".join(lines))
    return tuple(pages)
