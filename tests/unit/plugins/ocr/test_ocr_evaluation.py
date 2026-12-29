"""OCR 计分拒绝有歧义的输入，保留实际列位置及失败、缺失和多识别。"""

from pathlib import Path

import pytest

from agent_contracts.plugins.ocr import OcrBlock, OcrCell, OcrDocument, OcrTable
from scripts.ocr_evaluation import edit_distance, parse_manifest, report, score_sample


@pytest.mark.parametrize(("cells", "expected_row", "anchor_column", "expected"), [
    pytest.param(
        (OcrCell(0, 0, "item"), OcrCell(0, 1, ""), OcrCell(0, 2, "42")),
        ["item", "", "42"], 0, {}, id="empty-cell",
    ),
    pytest.param(
        (OcrCell(0, 0, "item"), OcrCell(0, 2, "42")),
        ["item", "", "42"], 0,
        {"exact_cells": 2, "missing_cells": 1, "matching_row_widths": 0}, id="missing-middle",
    ),
    pytest.param(
        (OcrCell(0, 0, "item", colspan=2), OcrCell(0, 2, "42")),
        ["item", "", "42"], 0,
        {"exact_cells": 2, "missing_cells": 1, "matching_row_widths": 0}, id="merged-span",
    ),
    pytest.param(
        (OcrCell(0, 1, "item"), OcrCell(0, 2, "42")),
        ["note", "item", "42"], 1,
        {"characters": 10, "character_errors": 4, "exact_cells": 2,
         "missing_cells": 1, "matching_row_widths": 0}, id="nonzero-anchor",
    ),
    pytest.param(
        (OcrCell(0, 0, "item"), OcrCell(0, 1, ""), OcrCell(0, 2, "42"), OcrCell(0, 4, "7")),
        ["item", "", "42"], 0,
        {"character_errors": 1, "extra_cells": 1, "matching_row_widths": 0}, id="extra-column",
    ),
    pytest.param(
        (OcrCell(0, 0, "item"), OcrCell(0, 2, "42"), OcrCell(0, 3, "7")),
        ["item", "", "42"], 0,
        {"character_errors": 1, "exact_cells": 2, "missing_cells": 1,
         "extra_cells": 1, "matching_row_widths": 0}, id="gap-and-extra",
    ),
    pytest.param(
        (OcrCell(0, 0, "item"), OcrCell(0, 1, ""), OcrCell(0, 2, "42"),
         OcrCell(1, 0, "item"), OcrCell(1, 1, ""), OcrCell(1, 2, "42")),
        ["item", "", "42"], 0,
        {"character_errors": 6, "exact_cells": 0, "exact_numeric_cells": 0,
         "missing_cells": 3, "ambiguous_rows": 1, "matching_row_widths": 0}, id="ambiguous-anchor",
    ),
    pytest.param(
        (OcrCell(0, 0, "item"), OcrCell(0, 1, ""), OcrCell(0, 2, "42")),
        ["item", "", "42"], 1, {}, id="empty-anchor",
    ),
    pytest.param(
        (OcrCell(0, 0, "item"), OcrCell(0, 2, "42")),
        ["item", "", "42"], 1,
        {"character_errors": 6, "exact_cells": 0, "exact_numeric_cells": 0,
         "missing_cells": 3, "missing_rows": 1, "matching_row_widths": 0}, id="missing-anchor",
    ),
])
def test_selected_rows_preserve_cell_positions(
    cells: tuple[OcrCell, ...], expected_row: list[str], anchor_column: int, expected: dict[str, int],
) -> None:
    """按列比较已标注行；缺格、跨度和重复锚点不能被压缩或补齐后计为正确。"""
    table = OcrTable(max(cell.row + cell.rowspan for cell in cells),
                     max(cell.column + cell.colspan for cell in cells), cells)
    document = OcrDocument((OcrBlock("table", "", table=table),), "", "m", "r", "p", "{}", "stop", (), 0)
    assert score_sample({"mode": "selected_table_rows", "rows": [expected_row],
                         "anchor_column": anchor_column}, document) == {
        "mode": "selected_table_rows", "characters": 6, "character_errors": 0, "cells": 3,
        "exact_cells": 3, "numeric_cells": 1, "exact_numeric_cells": 1, "missing_cells": 0,
        "extra_cells": 0, "annotated_rows": 1, "missing_rows": 0, "ambiguous_rows": 0,
        "matching_row_widths": 1, **expected,
    }


def test_evaluation_rejects_duplicate_keys_without_replacing_annotations_or_results(tmp_path: Path) -> None:
    """标准答案、成功状态和引擎身份不能由重复键覆盖；合法成功与失败仍按原文计分。"""
    manifest_content = (
        b'{"annotation_method":"synthetic","identity":{"model_revision":"m","runtime_revision":"r",'
        b'"preprocessing_revision":"p","parameters_json":"{}"},"samples":[{"id":"sample",'
        b'"source":"synthetic","annotation":{"mode":"full_page_text","text":"42"}}]}'
    )
    with pytest.raises(ValueError):
        parse_manifest(manifest_content.replace(b'"text":"42"', b'"text":"0","text":"42"'))
    manifest = parse_manifest(manifest_content)
    successful = (
        '{"id":"sample","status":"success","document":{"blocks":[],"raw_output":"42",'
        '"model_revision":"m","runtime_revision":"r","preprocessing_revision":"p",'
        '"parameters_json":"{}","finish_reason":"stop","warnings":[],"elapsed_seconds":0},'
        '"warnings":[],"wall_seconds":0}'
    )
    path = tmp_path / "sample.json"
    for original, duplicate in (
        ('"status":"success"', '"status":"failed","status":"success"'),
        ('"model_revision":"m"', '"model_revision":"changed","model_revision":"m"'),
    ):
        path.write_text(successful.replace(original, duplicate), encoding="utf-8")
        with pytest.raises(ValueError):
            report(manifest, tmp_path)
    for receipt, failed, errors in (
        (successful, 0, 0),
        ('{"id":"sample","status":"failed","document":null,"warnings":[],"wall_seconds":0}', 1, 2),
    ):
        path.write_text(receipt, encoding="utf-8")
        group = report(manifest, tmp_path)["groups"]["synthetic:full_page_text"]
        assert (group["samples"], group["failed"], group["characters"], group["character_errors"]) == (
            1, failed, 2, errors,
        )


@pytest.mark.parametrize(("expected", "actual", "distance"), [
    ("", "", 0), ("", "42", 2), ("42", "", 2), ("same", "same", 0),
    ("prefix-old", "prefix-new", 3), ("old-tail", "new-tail", 3),
    ("prefix-12-tail", "prefix-2-tail", 1), ("金额12.00元", "金额13.00元", 1),
    ("é", "e\u0301", 2),
])
def test_edit_distance_preserves_exact_counts_at_common_boundaries(expected: str, actual: str, distance: int) -> None:
    """共同边界、空串和长度差不改变编辑计数；字符组合形式不在距离函数中归一化。"""
    assert edit_distance(expected, actual) == distance
