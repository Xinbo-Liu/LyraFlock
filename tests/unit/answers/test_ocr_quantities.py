"""核对 OCR 的制表符表格能否同时支持行名与显式列名，并拒绝跨行借值。"""

from dataclasses import replace

import pytest

from app.application.answers.citations import answer_citations
from app.application.answers.quantities import quantity_issue, supported_quantity_statement
from tests.unit.tasks.support import CITATION

_GRID = "设备\t数量\t单位\n望远镜\t16\t台\n三脚架\t24\t套"
_REGION = "## 南区\n\n" + _GRID
_TWO_TABLES = _GRID + "\n\n物品\t数量\t单位\n望远镜\t25\t台"


@pytest.mark.parametrize(("quote", "statement", "expected"), [
    (_GRID, "望远镜数量为16台。", True),
    (_GRID, "三脚架的数量是24套。", True),
    (_GRID, "望远镜16台，三脚架24套。", True),
    (_GRID, "望远镜数量为24套。", False),
    (_GRID, "三脚架数量为16台。", False),
    (_GRID, "望远镜数量为16套。", False),
    (_GRID, "望远镜库存为16台。", False),
    (_GRID, "望远镜数量为16台，三脚架数量为16台。", False),
    (_GRID.replace("数量", "报废数量"), "望远镜数量为16台。", False),
    (_GRID.replace("数量", "报废数量"), "望远镜报废数量为16台。", True),
    (_GRID.replace("数量", "数量\t规格"), "望远镜数量为16台。", False),
    (_GRID.replace("设备", "设备\n说明"), "望远镜数量为16台。", False),
    (_GRID + "\n\n望远镜\t18\t台", "望远镜数量为18台。", False),
    ("项目\t净重\r\n工具包\t2.5kg", "工具包净重为2500克。", True),
    ("物品\t数量\t单位\n垫片\t10\t件\n垫片数量\t11\t件", "垫片数量为10件。", False),
])
def test_tabular_row_and_column_are_local_to_the_same_value(quote: str, statement: str, expected: bool) -> None:
    """只承认该表明示的列名，已有独立同名指标、缺单位和跨表串行不得放行。"""
    assert supported_quantity_statement(statement, (replace(CITATION, quote=quote),)) is expected


@pytest.mark.parametrize(("quote", "statement", "expected"), [
    (_GRID, "设备数量：望远镜 16 台，三脚架 24 套。", True),
    (_GRID, "设备数量：三脚架 24 套，望远镜 16 台。", True),
    ("品名\t净重\r\n工具包\t2.5kg", "品名净重：工具包2500克。", True),
    (_GRID, "库存数量：望远镜 16 台，三脚架 24 套。", False),
    (_GRID, "设备数量：望远镜 24 套，三脚架 16 台。", False),
    (_GRID, "设备数量：望远镜 16 套。", False),
    (_GRID, "设备数量：16 台。", False),
    (_GRID, "设备数量：照相机 16 台。", False),
    (_GRID, "## 南区\n\n设备数量：望远镜 16 台。", False),
    (_GRID, "设备数量：望远镜 16 台，三脚架 25 套。", False),
    (_GRID.replace("数量", "检修数量"), "设备数量：望远镜 16 台。", False),
    (_GRID.replace("设备", "物资"), "设备数量：望远镜 16 台。", False),
    (_GRID + "\n\n物资\t数量\t单位\n支架\t6\t台", "设备数量：支架 6 台。", False),
    (_GRID + "\n\n设备数量为30台。", "设备数量：望远镜 16 台。", False),
    (_REGION, "## 南区\n\n设备数量：望远镜 16 台。", True),
    (_REGION, "## 北区\n\n设备数量：望远镜 16 台。", False),
    (_REGION, "设备数量：望远镜 16 台。", False),
    (_TWO_TABLES, "设备数量：望远镜 16 台。", True),
    (_TWO_TABLES, "物品数量：望远镜 25 台。", True),
    (_TWO_TABLES, "设备数量：望远镜 25 台。", False),
    (_GRID.replace("\t", " "), "设备数量：望远镜 16 台。", False),
])
def test_table_heading_belongs_only_to_its_own_cells(quote: str, statement: str, expected: bool) -> None:
    """逐格核对组合表头。范围、表格、指标、行、量纲和值中的任一项不符都不能借用。"""
    assert supported_quantity_statement(statement, (replace(CITATION, quote=quote),)) is expected


def test_tabular_quantity_keeps_its_inline_citation() -> None:
    """复现图片回答的结构化修订，整行数量只能使用本行绑定的表格引文。"""
    table = replace(CITATION, citation_id="C1", quote=_GRID)
    place = replace(CITATION, citation_id="C2", quote="北湾站")
    text = "批次编号：GX-5738  \n地点：北湾站  \n设备数量：望远镜 16 台，三脚架 24 套"
    for marker, valid in ((" [^C1]", True), (" [^C2]", False), ("", False), ("\n\n[^C1]", False)):
        answer = text + marker
        issue = quantity_issue(answer, answer_citations(answer), (), (), citations={"C1": table, "C2": place})
        assert (issue is None) is valid, (marker, issue)
