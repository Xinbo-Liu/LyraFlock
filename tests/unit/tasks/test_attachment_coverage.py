"""正文窗口、图片回执与答案采用的来源各自保留真实范围。"""

import json
from dataclasses import replace

import pytest
from pydantic import JsonValue

from agent_contracts.tasks.models import ReadingCoverage, SourceCitation, TaskFinish, TaskObservation
from agent_contracts.tasks.outputs import DocumentPlan
from agent_contracts.tasks.sources import AttachmentSourceBinding
from app.application.answers.attachment_coverage import (
    attachment_coverage,
    attachment_disclosures,
    attachment_image_counts,
)
from app.application.answers.evidence import AnswerEvidence
from app.application.tasks.answer_validation import validate_task_answer

_REFERENCE = "01940000-0000-7000-8000-000000000001"
_DIGEST = "a" * 64
_BINDING = AttachmentSourceBinding(conversation_id="conversation", attachment_ref=_REFERENCE, content_digest=_DIGEST)
_CITATION = SourceCitation(citation_id="first", source_ref=_REFERENCE, source_version_ref=_DIGEST,
    source_label="材料.docx", quote="原文事实", locator=json.dumps({"locator_kind": "attachment",
        "part": "word/document.xml", "paragraph": 1}))


def _window(start: int, end: int | None, *, citation_id: str) -> TaskObservation:
    """一个 Word 部件的三段窗口；末窗到达部件末尾，内部位置采用原生字符数。"""
    return TaskObservation(tool_ref="attachment.read", status="success", text="原文材料",
        source_bindings=(_BINDING,), citations=(replace(_CITATION, citation_id=citation_id),),
        data={"page": 1}, reading_coverage=(ReadingCoverage(reading_ref="attachment:" + _REFERENCE,
            total_units=1, start_unit=0, start_character=start, end_unit=0 if end is not None else 1,
            end_character=end or 0, read_characters=(end if end is not None else 30) - start,
            reached_end=end is None),))


@pytest.mark.anyio
@pytest.mark.parametrize("document", [False, True])
@pytest.mark.parametrize("mode", ["omitted", "complete", "wrong", "claims_none", "title_only", "corrected"])
async def test_multi_item_attachment_body_needs_per_item_evidence(document: bool, mode: str) -> None:
    """任务报告、标题、原文与逐项出处分别核验，不把标题、错引和断言不存在当成已答。"""
    location = "地址为北街。"
    owner = "负责人是小林。"
    citations: tuple[SourceCitation, ...] = (replace(_CITATION, quote=location),)
    if mode in {"complete", "wrong"}:
        citations += (replace(_CITATION, citation_id="second", quote=owner),)
    source = replace(_window(0, None, citation_id="first"), citations=citations)
    body = location + "[^first]"
    if mode == "complete":
        body += "\n\n" + owner + "[^second]"
    if mode == "wrong":
        body = location + "[^second]\n\n" + owner + "[^first]"
    if mode == "claims_none":
        body += "没有负责人。"
    if mode == "title_only":
        body += "\n\n## 负责人"
    plan = DocumentPlan(title="核实结果", headings=()) if document else None
    decision = TaskFinish(answer=("# 核实结果\n\n" if plan else "") + body, document=plan,
                          citation_ids=tuple(c.citation_id for c in citations))
    statements: tuple[str, ...] = ("列出地址和负责人。",)
    if mode == "corrected":
        statements += ("把负责人改为值班时间。",)
    result, issues = await validate_task_answer(decision, observations=(source,), is_root=True,
                                                user_statements=statements, attachment_refs=(_REFERENCE,))
    if mode in {"wrong", "claims_none"}:
        assert result is None and issues[0].code == "answer_item_unsupported"
    else:
        assert result and not issues and location in result.text
        assert bool(result.partial_reason) == (mode != "complete")
        if mode != "complete":
            name = "值班时间" if mode == "corrected" else "负责人"
            assert f"尚未核实{name}。" in result.limitations


@pytest.mark.anyio
@pytest.mark.parametrize("unread", [True, False])
async def test_reading_one_attachment_cannot_rule_out_a_record_in_another(unread: bool) -> None:
    quote = "地址为北街。"
    source = replace(_window(0, None, citation_id="first"), citations=(replace(_CITATION, quote=quote),))
    refs = (_REFERENCE, "01940000-0000-7000-8000-000000000002") if unread else (_REFERENCE,)
    result, issues = await validate_task_answer(TaskFinish(answer=quote + "[^first]", citation_ids=("first",)),
        observations=(source,), is_root=True, user_statements=("列出地址，附件中有电话就附上。",),
        attachment_refs=refs)
    assert not issues and result and bool(result.partial_reason) is unread
    assert any("未见电话记录" in note for note in result.limitations) is not unread


def _missing_vision(binding: AttachmentSourceBinding = _BINDING) -> TaskObservation:
    """构造独立图片已核权但没有可用视觉模型的回执。"""
    return TaskObservation(tool_ref="attachment.read", status="unavailable", text="未取得可读材料。",
        source_bindings=(binding,), data={"attachment_ref": binding.attachment_ref, "page": 1, "offset": 0,
        "visual_attempt": 1, "images": {"total": 1, "read": None}, "reason_code": "visual_model_unavailable"})


def test_visual_status_requires_all_selected_originals_and_no_other_evidence() -> None:
    """只读状态不消费其他工具或零散来源，旧会话和变更版本也不能混入。"""
    first = _missing_vision()
    other = replace(_BINDING, attachment_ref="01940000-0000-7000-8000-000000000002")
    second = _missing_vision(other)
    meta: dict[str, JsonValue] = {"conversation_id": "conversation", "attachment_refs": [_REFERENCE]}
    both: dict[str, JsonValue] = {**meta, "attachment_refs": [_REFERENCE, other.attachment_ref]}
    assert AnswerEvidence.read((first, first)).visual_model_unavailable(meta)
    assert AnswerEvidence.read((second, first)).visual_model_unavailable(both)
    assert not AnswerEvidence.read((first,)).visual_model_unavailable(both)
    assert not AnswerEvidence.read((first, second)).visual_model_unavailable(meta)
    assert not AnswerEvidence.read((first,)).visual_model_unavailable(
        {"conversation_id": "conversation", "recent_attachment_refs": [_REFERENCE]})
    for additional in (
        _missing_vision(replace(_BINDING, content_digest="b" * 64)),
        _missing_vision(replace(_BINDING, conversation_id="another")),
        replace(first, source_bindings=()),
        replace(first, data={**first.data, "visual_attempt": True}),
        replace(first, data={**first.data, "reason_code": "attachment_unavailable"}),
        replace(first, data={**first.data, "attachment_ref": other.attachment_ref}),
        _window(0, None, citation_id="read"),
        TaskObservation(tool_ref="knowledge.search", status="unavailable", text="尚未发布。"),
    ):
        assert not AnswerEvidence.read((first, additional)).visual_model_unavailable(meta)


@pytest.mark.parametrize("case", ("ocr", "other_version", "other_conversation", "partial", "visual"))
def test_missing_vision_is_resolved_only_by_a_later_visual_read_of_that_image(case: str) -> None:
    """提字成功不等同于完成视觉提问，换版本、换会话和部分可读仍保留能力缺口。"""
    binding = _BINDING
    if case == "other_version":
        binding = replace(_BINDING, content_digest="b" * 64)
    if case == "other_conversation":
        binding = replace(_BINDING, conversation_id="another")
    later = TaskObservation(tool_ref="attachment.read", status="success", text="补读。",
        source_bindings=(binding,), citations=(replace(_CITATION, source_version_ref=binding.content_digest),),
        data={"attachment_ref": _REFERENCE, "page": 1, "visual_attempt": None if case == "ocr" else 1,
              "images": {"total": 1, "read": None if case == "partial" else 1}})
    observations = (_missing_vision(), later)
    notes = attachment_disclosures(observations, ("first",), attachment_coverage(observations))
    assert any("没有可用的视觉模型" in note for note in notes) is (case != "visual")


def test_overlapping_reads_and_repeated_image_do_not_increase_confirmed_extent() -> None:
    first = _window(0, 18, citation_id="first")
    tail = _window(12, None, citation_id="tail")
    picture = replace(first, data={"page": 1, "images": {"total": 2, "read": 1}})
    coverage = attachment_coverage((tail, first, picture, picture))[(_REFERENCE, _DIGEST)]
    assert coverage.complete_text and coverage.unique_text_characters() == 30
    assert attachment_image_counts(coverage.observations) == (1, 2)
    next_image = coverage.next_image_read(_REFERENCE)
    assert next_image and (next_image["page"], next_image["image"]) == (1, 2)
    attempted = replace(first, data={"page": 1, "visual_attempt": 2, "images": {"total": 2, "read": None}})
    following = attachment_coverage((*coverage.observations, attempted))[(_REFERENCE, _DIGEST)]
    assert following.next_image_read(_REFERENCE) is None and following.unread_images
    missing = attachment_coverage((first, _window(20, None, citation_id="end")))[(_REFERENCE, _DIGEST)]
    assert not missing.complete_text and missing.unique_text_characters() == 28


@pytest.mark.parametrize(("selection", "complete"), (
    ((0,), False), ((0, 2), False), ((1, 2), False), ((2,), False),
    ((0, 1, 2), True), ((2, 0, 1, 0), True),
))
def test_same_part_requires_contiguous_windows_even_when_tail_was_read(
    selection: tuple[int, ...], complete: bool,
) -> None:
    """漏中窗、跳过开头和只读尾窗均不能证明完整；乱序与重复不改变实际覆盖。"""
    windows = (_window(0, 10, citation_id="first"), _window(10, 20, citation_id="middle"),
               _window(20, None, citation_id="last"))
    observations = tuple(windows[index] for index in selection)
    grouped = attachment_coverage(observations)
    assert grouped[(_REFERENCE, _DIGEST)].complete_text is complete
    limits = attachment_disclosures(observations, (observations[0].citations[0].citation_id,), grouped)
    assert any("尚未覆盖" in item for item in limits) is not complete
    if not complete:
        assert any("1 个Word 部件" in item for item in limits)
        assert any("结论仅适用于已读且实际采用的部分" in item for item in limits)
    if selection == (0,):
        assert any("同一Word 部件内仍有后续材料" in item for item in limits)


@pytest.mark.parametrize(("complete_text", "image_read", "adopted"), (
    (False, False, False), (False, True, False), (True, False, False), (True, True, False),
    (False, False, True), (True, False, True), (True, True, True),
))
def test_text_images_and_actual_adoption_are_disclosed_independently(
    complete_text: bool, image_read: bool, adopted: bool,
) -> None:
    """范围或图片提示不能吞掉零采用事实，也不能在未采用时暗示已形成文件结论。"""
    first = replace(_window(0, None if complete_text else 10, citation_id="first"),
        data={"page": 1, "images": {"total": 1, "read": 1 if image_read else None}})
    observations = (first,)
    limits = attachment_disclosures(observations, ("first",) if adopted else (), attachment_coverage(observations))
    assert any("尚未覆盖" in item for item in limits) is not complete_text
    assert any("图片内容未完成读取" in item for item in limits) is not image_read
    assert any("未形成基于该附件的结论" in item for item in limits) is not adopted
    assert any("结论仅适用于" in item for item in limits) is (adopted and not complete_text)


def test_a_different_version_cannot_fill_a_missing_window() -> None:
    """相同附件的另一内容版本不补齐本版中窗。"""
    first = _window(0, 10, citation_id="first")
    last = _window(20, None, citation_id="last")
    middle = replace(_window(10, 20, citation_id="middle"),
        source_bindings=(replace(_BINDING, content_digest="b" * 64),),
        citations=(replace(_CITATION, citation_id="middle", source_version_ref="b" * 64),))
    grouped = attachment_coverage((first, middle, last))
    assert not grouped[(_REFERENCE, _DIGEST)].complete_text
    assert not grouped[(_REFERENCE, "b" * 64)].complete_text


@pytest.mark.parametrize("tail_last", (False, True))
def test_empty_offset_after_last_passage_does_not_reopen_verified_content(tail_last: bool) -> None:
    """同版同部件的实际末窗已读，空尾请求出现的先后不改变覆盖；单独空尾仍不能证明正文可读。"""
    first = replace(_window(0, 10, citation_id="first"), data={"page": 1, "offset": 0})
    tail = replace(_window(10, None, citation_id="last"), data={"page": 1, "offset": 2})
    empty = TaskObservation(tool_ref="attachment.read", status="unavailable", text="本次没有可读取的附件材料。",
        data={"attachment_ref": _REFERENCE, "page": 1, "offset": 3}, source_bindings=(_BINDING,),
        reading_coverage=(replace(tail.reading_coverage[0], start_character=30, read_characters=0),))
    records = (first, empty, tail) if tail_last else (first, tail, empty)
    assert not attachment_disclosures(records, ("first", "last"), attachment_coverage(records))
    assert any("未取得可读材料" in note for note in attachment_disclosures((empty,), (), attachment_coverage((empty,))))


@pytest.mark.parametrize("retry", ("none", "other_version", "image"))
@pytest.mark.parametrize("adopted", (False, True), ids=("unused", "adopted"))
def test_local_read_failure_needs_subsequent_same_version_text_coverage(retry: str, adopted: bool) -> None:
    """局部失败须由后续同版原生材料解除，读取提示与实际采用各自披露。"""
    first = replace(_window(0, None, citation_id="first"), data={"page": 1, "offset": 0})
    failed = TaskObservation(tool_ref="attachment.read", status="unavailable", text="所选位置未能解析。",
        source_bindings=(_BINDING,), data={"attachment_ref": _REFERENCE, "page": 1, "offset": 0})
    later: tuple[TaskObservation, ...] = ()
    if retry == "other_version":
        later = (replace(first, source_bindings=(replace(_BINDING, content_digest="b" * 64),),
            citations=(replace(_CITATION, citation_id="later", source_version_ref="b" * 64),)),)
    elif retry == "image":
        later = (replace(first, reading_coverage=(), citations=(replace(_CITATION, citation_id="later"),),
            data={"page": 1, "offset": 0, "images": {"total": 1, "read": 1}}),)
    observations = (first, failed, *later)
    notes = attachment_disclosures(observations, ("first",) if adopted else (), attachment_coverage(observations))
    assert any("Word 部件序号 1" in note and "尚未完成补读" in note for note in notes)
    assert any("未形成基于该附件的结论" in note for note in notes) is not adopted


@pytest.mark.parametrize(("location", "unit", "unreadable", "positions", "adopted"), (
    ({"part": "word/document.xml"}, "Word 部件", (0,), "1", True),
    ({"part": "word/document.xml"}, "Word 部件", (0, *range(2, 1002), 1004, 1006, 1006),
     "1、3–1002、1005、1007", False),
    ({"page": 1}, "PDF 页", (3, 0, 3), "1、4", False),
    ({"sheet": "资料"}, "工作表", (1, 2), "2–3", True),
))
def test_unreadable_unit_survives_complete_window_endpoints(
    location: dict[str, str | int], unit: str, unreadable: tuple[int, ...], positions: str, adopted: bool,
) -> None:
    """抵达末尾不抹掉不可读位置；序号转为一开始，连续长区间压缩且不吞掉零采用事实。"""
    whole = _window(0, None, citation_id="first")
    whole = replace(whole,
        citations=(replace(_CITATION, locator=json.dumps({"locator_kind": "attachment", **location})),),
        reading_coverage=(replace(whole.reading_coverage[0], total_units=max(unreadable) + 1,
                                  end_unit=max(unreadable) + 1, unreadable_units=unreadable),))
    grouped = attachment_coverage((whole,))
    assert not grouped[(_REFERENCE, _DIGEST)].complete_text
    limits = attachment_disclosures((whole,), ("first",) if adopted else (), grouped)
    assert any("尚未覆盖" in item for item in limits)
    assert any(f"不可读的 {unit} 序号：{positions}。" in item for item in limits)
    assert any("未形成基于该附件的结论" in item for item in limits) is not adopted


@pytest.mark.parametrize(("location", "unit"), (
    ({"sheet": "数据", "cell": "A1"}, "工作表"),
    ({"part": "word/document.xml", "paragraph": 1}, "Word 部件"),
    ({"page": 1}, "PDF 页"),
    ({}, "阅读单元"),
))
def test_unit_comes_from_source_location_without_guessing_from_filename(
    location: dict[str, str | int], unit: str,
) -> None:
    """定位信息区分部件与页；同名文件或缺少定位均不推断排版页数。"""
    first = _window(0, 10, citation_id="first")
    first = replace(first, citations=(replace(_CITATION,
        locator=json.dumps({"locator_kind": "attachment", **location})),))
    limits = attachment_disclosures((first,), ("first",), attachment_coverage((first,)))
    assert any(f"1 个{unit}" in item for item in limits)
