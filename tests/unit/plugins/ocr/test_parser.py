"""OCR 表格和阅读顺序验证使用自制输入，不把模型预测当成标准答案。"""

import pytest

from agent_contracts.plugins.ocr import OcrDocument, ocr_html, ocr_text
from internal_plugins.ocr.parser import parse_blocks


def test_text_and_merged_table_preserve_reading_order_and_numeric_strings() -> None:
    """合并位置、负数、单位与末尾零都来自输入，不执行金额归一化。"""
    raw = ('<PAGE><BLOCK>title<LEVEL1>[10, 10, 900, 100]<FORK>财务摘要\n'
           '<BLOCK>table[10, 100, 900, 900]<FORK><table><tr><th rowspan="2">项目</th>'
           '<th colspan="2">人民币百万元</th></tr><tr><th>2025</th><th>2024</th></tr>'
           '<tr><td>利润</td><td>(1,234.00)</td><td>-56.70</td></tr></table>')
    parsed = parse_blocks(raw)
    blocks, warnings = parsed.blocks, parsed.warnings
    assert not warnings
    assert [block.kind for block in blocks] == ["text", "table"]
    table = blocks[1].table
    assert table is not None and (table.rows, table.columns) == (3, 3)
    assert [(cell.row, cell.column, cell.rowspan, cell.colspan) for cell in table.cells[:4]] == [
        (0, 0, 2, 1), (0, 1, 1, 2), (1, 1, 1, 1), (1, 2, 1, 1)]
    assert table.cells[-2].text == "(1,234.00)" and table.cells[-1].text == "-56.70"
    assert blocks[1].text == "项目\t人民币百万元\n2025\t2024\n利润\t(1,234.00)\t-56.70"
    document = OcrDocument(blocks, raw, "model", "runtime", "prep", "{}", "stop", warnings, 1)
    assert ocr_text(document).startswith("财务摘要")
    assert '<th rowspan="2" colspan="1">项目</th>' in ocr_html(document)


def test_native_other_blocks_and_title_levels_do_not_hide_table_content() -> None:
    """原生一般块是可读文本；紧凑坐标和带空格坐标采用同一读取规则。"""
    raw = ('<PAGE><BLOCK>other[1, 2, 500, 100]<FORK>单位：元\n'
           '<BLOCK>title<LEVEL2>[1,101,500,200]<FORK>收入\n'
           '<BLOCK>table[1, 201, 500, 700]<FORK><table><tr><td>收入</td><td>1.00</td></tr></table>')
    parsed = parse_blocks(raw)
    blocks, warnings = parsed.blocks, parsed.warnings
    assert not warnings and [block.text for block in blocks[:2]] == ["单位：元", "收入"]
    assert blocks[-1].table is not None and blocks[-1].table.cells[-1].text == "1.00"


def test_empty_image_block_does_not_export_control_markers_as_recognized_text() -> None:
    """已解析空块与无法解析不同；原始标记仍留在独立原文中供复核。"""
    raw = "<PAGE><BLOCK>image[0, 0, 626, 440]<FORK>"
    parsed = parse_blocks(raw)
    blocks, warnings = parsed.blocks, parsed.warnings
    document = OcrDocument(blocks, raw, "m", "r", "p", "{}", "stop", warnings, 1)
    assert "empty_output" in warnings and ocr_text(document) == ""
    assert "&lt;PAGE&gt;" not in ocr_html(document) and document.raw_output == raw
    parsed = parse_blocks("<PAGE><BLOCK>page_footnote[1, 900, 900, 990]<FORK>注：单位为元")
    blocks, warnings = parsed.blocks, parsed.warnings
    assert not warnings and blocks[0].text == "注：单位为元"


@pytest.mark.parametrize("table", [
    "<table><tr><td>unfinished", "<table><tr><td rowspan=10000000>x</td></tr></table>",
    "<table><tr><td><script>alert(1)</script></td></tr></table>",
    '<table><tr><td onclick="alert(1)">x</td></tr></table>',
    '<table><tr><td><![CDATA[1,234.00]]></td></tr></table>',
    '<table><tr><td><![bogus]></td></tr></table>',
    '<table><tr><td rowspan="2">x</td></tr></table>',
    "<table><tr><td>x</td></tr></table><table><tr><td>y</td></tr></table>",
    '<table><tr><td>x</td><td rowspan="2">y</td></tr><tr><td colspan="2">z</td></tr></table>',
])
def test_invalid_tables_degrade_without_guessing_or_executing_html(table: str) -> None:
    """非法或截断结构保留可读取原文；前端和导出不能接收未经校验的模型 HTML。"""
    raw = "<PAGE><BLOCK>table[0,0,1000,1000]<FORK>" + table
    parsed = parse_blocks(raw)
    blocks, warnings = parsed.blocks, parsed.warnings
    assert warnings == ("table_parse_failed",)
    assert blocks[0].table is None and blocks[0].text == table
    document = OcrDocument(blocks, raw, "m", "r", "p", "{}", "length", warnings, 1)
    assert "<script>" not in ocr_html(document) and "&lt;table&gt;" in ocr_html(document)


def test_marker_and_coordinate_anomalies_remain_visible() -> None:
    """异常页标记不能伪装为可靠区域；整段未解析输出仍可导出。"""
    raw = '<PAGE><BLOCK>text[900,0,100,10]<FORK>1.00<PAGE>tail'
    parsed = parse_blocks(raw)
    blocks, warnings = parsed.blocks, parsed.warnings
    assert blocks[0].bbox is None
    assert {"page_markers_invalid", "coordinates_invalid", "block_markers_invalid"} <= set(warnings)
    raw = '<script>alert(1)</script>'
    parsed = parse_blocks(raw)
    blocks, warnings = parsed.blocks, parsed.warnings
    document = OcrDocument(blocks, raw, "m", "r", "p", "{}", "stop", warnings, 1)
    assert ocr_text(document) == raw and "<script>" not in ocr_html(document)
    parsed = parse_blocks("<BLOCK>text[0,0,100,100]<FORK>123.00")
    blocks, warnings = parsed.blocks, parsed.warnings
    assert len(blocks) == 1 and blocks[0].text == "123.00"
    assert warnings == ("page_markers_invalid", "block_markers_invalid")


@pytest.mark.parametrize("position", [0, 1, 2], ids=["prefix", "between", "suffix"])
def test_unparsed_fragments_remain_in_reading_order_and_exports(position: int) -> None:
    """异常块在有效内容前、中、后均保留原文和金额，HTML 导出仍只显示转义文本。"""
    segments = [
        "<BLOCK>text[0,0,100,100]<FORK>期初余额 100.00",
        "<BLOCK>table[0,100,100,200]<FORK><table><tr><td>本期收入 456.00</td></tr></table>",
    ]
    fragment = "<BLOCK>text[bad]<FORK>期末现金余额 123.00<script>alert(1)</script>"
    segments.insert(position, fragment)
    raw = "<PAGE>" + "".join(segments)
    parsed = parse_blocks(raw)
    blocks, warnings = parsed.blocks, parsed.warnings
    assert "block_markers_invalid" in warnings
    document = OcrDocument(blocks, raw, "m", "r", "p", "{}", "stop", warnings, 1)
    text, html = ocr_text(document), ocr_html(document)
    amounts = ["100.00", "456.00"]
    amounts.insert(position, "123.00")
    assert all(text.count(amount) == 1 and html.count(amount) == 1 for amount in amounts)
    assert [text.index(amount) for amount in amounts] == sorted(text.index(amount) for amount in amounts)
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert document.raw_output == raw
    if position == 0:
        assert blocks[0].text == "<PAGE>" + fragment and blocks[0].bbox is None
    if position < 2:
        assert blocks[-1].table is not None
