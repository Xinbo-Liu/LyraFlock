"""正文与表格分段共用完整 token 身份核验；同数量不能代替同一段编码。"""

from __future__ import annotations

import pytest

from knowledge_base.application.build.evidence_segmentation import (
    FixedSegmentationUnverifiable,
)
from knowledge_base.domain.foundation.content import (
    FixedProseSegmentV1,
    NonRetrievableStructureSegmentV1,
    TableFragmentSegmentV1,
)
from tests.unit.knowledge_base.build._segmentation_test_support import (
    _scalar_segmentation,
    _ScalarTokenizer,
    _table_row,
)


@pytest.mark.parametrize("fault", ("changed", "reordered", "repeated"))
@pytest.mark.parametrize("fail_on_segment", (0, 1))
@pytest.mark.parametrize("oversized", (False, True))
def test_table_rows_reject_equal_count_but_changed_token_identity(
    fault: str, fail_on_segment: int, oversized: bool,
) -> None:
    """不论首组或尾组、可检索或超长组，错误身份不能被接受或转成不可检索结构。"""
    text = "\n".join(_table_row(row, "甲乙" * (300 if oversized else 2)) for row in (1, 2))
    tokenizer = _ScalarTokenizer(fault=fault, fail_on_segment=fail_on_segment)
    with pytest.raises(FixedSegmentationUnverifiable, match="^table_row_group_token_boundary_unverifiable$"):
        _scalar_segmentation(tokenizer).segment_table_cells(canonical_table_text=text)
    assert len(tokenizer.calls) == fail_on_segment + 2


@pytest.mark.parametrize("entry", ("prose", "table"))
@pytest.mark.parametrize("fault", ("changed", "reordered", "repeated"))
def test_one_complete_segment_cannot_hide_encoding_drift(entry: str, fault: str) -> None:
    """单组也必须绑定首次全文编码，不能因为 scalar 区间覆盖全文就默认 ID 稳定。"""
    text = "ab中文" if entry == "prose" else _table_row(1, "ab中文")
    service = _scalar_segmentation(_ScalarTokenizer(fault=fault))
    expected = (
        "canonical_boundary_token_subsequence_mismatch" if entry == "prose"
        else "table_row_group_token_boundary_unverifiable"
    )
    with pytest.raises(FixedSegmentationUnverifiable, match=f"^{expected}$"):
        if entry == "prose":
            service.segment_prose(canonical_text=text)
        else:
            service.segment_table_cells(canonical_table_text=text)


@pytest.mark.parametrize("multiplicity", (1, 2, 4))
@pytest.mark.parametrize("text_value", ("甲𠀋e\u0301", "", "x" * 600))
@pytest.mark.parametrize("separator", ("\n", "\n\n"))
def test_valid_table_rows_preserve_exact_text_ranges_and_structure_classification(
    multiplicity: int, text_value: str, separator: str,
) -> None:
    """同一原文、token 编码和原生行分帧产生完全一致的三类坐标，不损失空行或多字节字符。"""
    text = separator.join(_table_row(row, text_value) for row in (1, 2))
    tokenizer = _ScalarTokenizer(multiplicity=multiplicity)
    segments = _scalar_segmentation(tokenizer).segment_table_cells(canonical_table_text=text)
    assert [segment.ordinal for segment in segments] == list(range(len(segments)))
    # 主格必须完整覆盖；原生行的存储字段留在原材料，不为纯元数据片段建立索引。
    import json
    for row in (1, 2):
        encoded = json.dumps(text_value, ensure_ascii=False)
        first = text.index(f'"A{row}",{encoded}') + len(f'"A{row}",')
        assert all(any(part.start_scalar <= i < part.end_scalar for part in segments)
                   for i in range(first, first + len(encoded)))
    for segment in segments:
        assert segment.text == text[segment.start_scalar:segment.end_scalar]
        assert segment.start_byte == len(text[:segment.start_scalar].encode("utf-8"))
        assert segment.end_byte_exclusive == len(text[:segment.end_scalar].encode("utf-8"))
        assert segment.token_count == len(segment.text) * multiplicity
        if isinstance(segment, NonRetrievableStructureSegmentV1):
            assert not text_value and segment.token_count > 512
        else:
            assert segment.token_count <= 512
            if isinstance(segment, TableFragmentSegmentV1):
                assert segment.retrieval_text and segment.retrieval_text in text_value


def test_rejected_table_does_not_poison_a_later_valid_call() -> None:
    """验证状态只属于本次全文，错误尾组不能留下跨调用的通过缓存或部分分段。"""
    text = _table_row(1, "first") + "\n" + _table_row(2, "second")
    tokenizer = _ScalarTokenizer(fault="changed", fail_on_segment=1)
    service = _scalar_segmentation(tokenizer)
    with pytest.raises(FixedSegmentationUnverifiable):
        service.segment_table_cells(canonical_table_text=text)
    tokenizer.calls.clear()
    tokenizer.fault = "none"
    result = service.segment_table_cells(canonical_table_text=text)
    assert len(result) == 2 and "".join(item.text for item in result) == text


def test_markdown_table_groups_preserve_headers_and_index_oversized_group_with_context() -> None:
    """PDF 行组分别核算容量；完整分隔符归前组，避免截开跨行末的 tokenizer token。"""
    prefix = "表 3（第 13 页，续表，表头见第 12 页）\n\n| 能力项 | 一级 | 二级 |\n| --- | --- | --- |\n"
    groups = [prefix + f"| {name} | {value} | 2%-4% |" for name, value in (
        ("资金投入", "必要信息技术投入"), ("超长完整单元格", "内容" * 300), ("其他要求", "完整保留"),
    )]
    text = "\n\n".join(groups)
    segments = _scalar_segmentation(_ScalarTokenizer()).segment_table_cells(canonical_table_text=text)
    assert segments[0].text == groups[0] + "\n\n"
    assert segments[-1].text == groups[-1]
    assert type(segments[0]) is type(segments[-1]) is FixedProseSegmentV1
    assert all(isinstance(item, TableFragmentSegmentV1) for item in segments[1:-1])
    assert all(any(item.start_scalar <= index < item.end_scalar for item in segments) for index in range(len(text)))
    assert all(item.token_count <= 512 for item in segments)


@pytest.mark.parametrize("text", (
    "| 字段 | 值 |\n| --- | --- |\n| 正文 | 完整 |\n\n未识别的结尾\n不能丢弃",
    "| 字段 | 值 |\n| --- | --- |\n| 正文 | 含 | 未转义分隔符 |",
))
def test_unrecognized_markdown_table_keeps_the_entire_material(text: str) -> None:
    """不完整分帧保留整表，不发布已识别前缀或猜测额外列。"""
    segments = _scalar_segmentation(_ScalarTokenizer()).segment_table_cells(canonical_table_text=text)
    assert len(segments) == 1 and segments[0].text == text
