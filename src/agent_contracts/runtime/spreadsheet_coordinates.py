"""XLSX 行列坐标的纯领域合同；规范表格与原件核验不得维护平行地址算法。"""

from __future__ import annotations

import re

XLSX_MAXIMUM_ROW_V1 = 1_048_576
XLSX_MAXIMUM_COLUMN_V1 = 16_384

_XLSX_CELL_ADDRESS = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})")


def xlsx_cell_origin_v1(address: object) -> tuple[int, int] | None:
    """把语法合法的 A1 地址转换为一基行列序，不在此处裁剪 Excel 物理网格。

    返回空值表示输入类型或 A1 语法非法。物理最大行列与跨度由具体调用合同独立判定，
    从而保留规范表格和 OOXML 原件各自已有的错误分类。
    """
    if not isinstance(address, str):
        return None
    match = _XLSX_CELL_ADDRESS.fullmatch(address)
    if match is None:
        return None
    column = 0
    for scalar in match[1]:
        column = column * 26 + ord(scalar) - ord("A") + 1
    return int(match[2]), column


def xlsx_column_name_v1(index: object) -> str | None:
    """把 Excel 物理网格内的一基列序转换为列名；非法类型或越界返回空值。"""
    if type(index) is not int or not 1 <= index <= XLSX_MAXIMUM_COLUMN_V1:
        return None
    text = ""
    value = index
    while value:
        value, digit = divmod(value - 1, 26)
        text = chr(ord("A") + digit) + text
    return text


def xlsx_physical_range_v1(
    row: object,
    column: object,
    *,
    row_span: object = 1,
    column_span: object = 1,
) -> tuple[int, int, int, int] | None:
    """核对一基起点与跨度完整落在 Excel 物理网格内，不接收布尔、浮点或字符串中转值。"""
    if (
        type(row) is not int
        or type(column) is not int
        or type(row_span) is not int
        or type(column_span) is not int
        or not 1 <= row <= XLSX_MAXIMUM_ROW_V1
        or not 1 <= column <= XLSX_MAXIMUM_COLUMN_V1
        or not 1 <= row_span <= XLSX_MAXIMUM_ROW_V1
        or not 1 <= column_span <= XLSX_MAXIMUM_COLUMN_V1
    ):
        return None
    row_end = row + row_span - 1
    column_end = column + column_span - 1
    if row_end > XLSX_MAXIMUM_ROW_V1 or column_end > XLSX_MAXIMUM_COLUMN_V1:
        return None
    return row, row_end, column, column_end
