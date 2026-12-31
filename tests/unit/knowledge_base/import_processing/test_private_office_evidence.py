"""验证会话与文件库的 Office 原文、数值和来源位置，以及图片阅读回执。"""

import hashlib
import sys
import zipfile
from base64 import urlsafe_b64encode
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as Node
from unittest.mock import AsyncMock, Mock
from xml.etree.ElementTree import fromstring

import pytest
from PIL import Image
from pydantic import JsonValue, TypeAdapter

from agent_contracts.foundation.document_media import DocumentPage, DocumentPassage
from agent_contracts.foundation.visual_index import VISUAL_MAX_BLOCKS, VisualAttribute, VisualReading, VisualText
from agent_contracts.tasks.models import ReadingCoverage, TaskFinish, TaskObservation
from agent_contracts.tasks.outputs import DocumentPlan
from app.application.tasks import attachment_tool
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.attachment_tool import AttachmentRead, AttachmentReading, AttachmentTool
from app.application.tasks.calculator import CalculatorTool
from app.application.tasks.materials import AttachmentSelection
from app.application.tasks.observation_projection import model_observation, serialize_model_observation
from app.application.tasks.observation_references import read_task_observation
from app.application.tasks.ports import TaskToolContext
from app.composition.attachment_reader import ConversationMediaReader
from app.composition.visual_recognition import ImageRecognition, InstanceImageReader
from app.schemas.attachments import AttachmentData, AttachmentMediaType
from knowledge_base.application.import_processing.ooxml_package import OOXMLPackageV1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1
from knowledge_base.workers import document_parser_once as worker
from knowledge_base.workers.office_document import read_office_part
from knowledge_base.workers.word_table_locations import WORD, document_paragraphs
from knowledge_base.workers.xlsx_display import CellDisplay, display_cell
from tests.unit.knowledge_base.import_processing._xlsx_test_support import write_xlsx_fixture_v1
from tests.unit.tasks.support import OWNER


@pytest.mark.anyio
@pytest.mark.parametrize("ocr_complete", (False, True))
async def test_library_full_ocr_only_requests_description_when_it_can_confirm_coverage(
    monkeypatch: pytest.MonkeyPatch, ocr_complete: bool,
) -> None:
    """满帧且 OCR 尚有遗漏时保留部分回执；完整 OCR 仍可由空的视觉结果确认覆盖。"""
    blocks = (VisualText("ocr", "reader", 1, "a" * 64, "原文"),) * VISUAL_MAX_BLOCKS
    reader = InstanceImageReader(None, None)
    read = AsyncMock(side_effect=[ImageRecognition(blocks, completed=ocr_complete), ImageRecognition(completed=True)])
    monkeypatch.setattr(reader, "read", read)
    result = await reader.library(
        b"image", True, datetime.now(UTC) + timedelta(minutes=1), AsyncMock(return_value=True),
    )
    assert result.blocks == blocks and result.complete is ocr_complete
    assert read.await_count == (2 if ocr_complete else 1)


@pytest.mark.anyio
async def test_image_reading_keeps_interpretation_separate_from_verbatim_material() -> None:
    """同图的 OCR、作者说明和视觉解读各自保存，模型只收到一次正文，回看无需重新识别。"""
    passages = (
        DocumentPassage("销售额 120 万元", {"page": 1, "method": "ocr"}),
        DocumentPassage("图中蓝色柱体明显较高。", {"page": 1, "method": "visual"}, verbatim=False),
        DocumentPassage("作者说明：年度对照", {"page": 1, "method": "author_caption"}),
        DocumentPassage("图表系列：收入", {"chart": "chart1.xml", "series": 1}, verbatim=False),
        DocumentPassage("未核实显示格式：0.25", {"cell": "A1", "display_status": "unverified"}, verbatim=False),
    )
    file = AttachmentData(attachment_ref="01940000-0000-7000-8000-000000000001",
        conversation_id="conversation", filename="chart.png", media_type="image/png", size_bytes=100,
        sha256="a" * 64, state="attached", expires_at=None)
    store = Mock(get=AsyncMock(return_value=file))
    interpreter = Mock(read=AsyncMock(return_value=AttachmentReading(passages)))
    context = TaskToolContext("task", "read", OWNER, (), datetime.now(UTC) + timedelta(minutes=1),
        conversation_id=file.conversation_id,
        attachments=AttachmentSelection(approved=(file.attachment_ref,),
            versions=((file.attachment_ref, file.sha256 or ""),)))
    original = await AttachmentTool(store, interpreter).execute({"attachment_ref": file.attachment_ref}, context)
    restored = read_task_observation(TypeAdapter(TaskObservation).dump_json(original).decode())
    assert restored == original and interpreter.read.await_count == 1
    assert [(item.quote, item.interpretation) for item in restored.citations] == [
        (passages[0].text, None), (None, passages[1].text), (passages[2].text, None), (None, None), (None, None)]
    assert all(item.source_version_ref == file.sha256 for item in restored.citations)
    visible = model_observation(restored)
    assert visible.citations[1].interpretation == passages[1].text and visible.citations[1].quote is None
    serialized = serialize_model_observation(restored)
    assert all(serialized.count(passage.text) == 1 for passage in passages)


async def _read_workbook(path: Path) -> tuple[TaskObservation, DocumentPage, TaskToolContext]:
    """将实际解析的工作表交给附件读取工具，保留原始定位、显示状态和文件版本。"""
    content = path.read_bytes()
    page, _ = read_office_part(content, ImportMediaTypeV1.XLSX, 1, 1, 0)
    data = AttachmentData(attachment_ref="01940000-0000-7000-8000-000000000001",
                          conversation_id="conversation", filename=path.name,
                          media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest(),
                          state="attached", expires_at=None)
    store = Mock(get=AsyncMock(return_value=data))
    interpreter = Mock(read=AsyncMock(return_value=AttachmentReading(page.passages, page.limitations,
        coverage=ReadingCoverage(reading_ref="workbook", total_units=page.units,
            start_unit=0, start_character=0, end_unit=1, end_character=0,
            read_characters=sum(len(p.text) for p in page.passages), reached_end=True),
        window_passage_count=len(page.passages))))
    context = TaskToolContext("task", "read", OWNER, (), datetime.now(UTC) + timedelta(minutes=1),
                              conversation_id=data.conversation_id,
                              attachments=AttachmentSelection(approved=(data.attachment_ref,),
                                  versions=((data.attachment_ref, data.sha256 or ""),)))
    observed = await AttachmentTool(store, interpreter).execute({"attachment_ref": data.attachment_ref}, context)
    return observed, page, context


@pytest.mark.anyio
@pytest.mark.parametrize("merged", (False, True))
async def test_workbook_columns_in_chat_and_document_share_the_verified_row(tmp_path: Path, merged: bool) -> None:
    path = tmp_path / "测站.xlsx"
    rows = (
        '<row r="2"><c r="A2" t="inlineStr"><is><t>编号</t></is></c>'
        '<c r="B2" t="inlineStr"><is><t>时长（秒）</t></is></c>'
        '<c r="C2" t="inlineStr"><is><t>采样时长（秒）</t></is></c></row>'
        '<row r="7"><c r="A7" t="inlineStr"><is><t>YS-51</t></is></c>'
        '<c r="B7"><v>25</v></c><c r="C7"><v>18</v></c></row>'
    )
    write_xlsx_fixture_v1(path, [("测站", rows)], merged_ranges=[["C7:D7"]] if merged else None)
    observed, _, _ = await _read_workbook(path)
    ids = {source.quote: source.citation_id for source in observed.citations}
    for plan in (None, DocumentPlan(title="测站", headings=())):
        for readings, actual in (("18", "18"), ("25", "25"), ("18 25", "18 25"), ("18", "18 25")):
            selected = (ids["YS-51"], ids["采样时长（秒）"], *(ids[value] for value in readings.split()))
            title = "# 测站\n\n" if plan else ""
            body = title + "YS-51 采样时长（秒） " + actual + "".join(f"[^{ref}]" for ref in selected)
            finish = TaskFinish(answer=body, citation_ids=selected, document=plan)
            result, issues = await validate_task_answer(finish, observations=(observed,), is_root=True,
                user_statements=("YS-51 只要采样时长，不要时长",))
            if merged:
                assert not result and issues[0].code == "table_context_required"
            elif actual == "18":
                assert result and not issues and not result.partial_reason
                assert {c.quote for c in result.citations} == {"YS-51", "采样时长（秒）", "18"}
                assert result.outputs[-1].kind == ("document" if plan else "message")
            else:
                assert not result and issues[0].code == "table_field_mismatch"
    if merged:
        return
    correct = TaskFinish(answer=f"采样记录 [^{ids['18']}]", citation_ids=(ids["18"],))
    for item in (replace(observed, citations=observed.citations[1:]),
                 replace(observed, citations=observed.citations[3:]),
                 replace(observed, citations=tuple(replace(c, source_version_ref="b" * 64) if c.quote == "25" else c
                                                    for c in observed.citations))):
        result, issues = await validate_task_answer(correct, observations=(item,), is_root=True,
            user_statements=("YS-51 只要采样时长",))
        assert not result and issues[0].code == "table_context_required"


@pytest.mark.anyio
async def test_private_workbook_amounts_reach_calculator_with_their_original_cell_units(tmp_path: Path) -> None:
    path = tmp_path / "预算.xlsx"
    rows = (
        '<row r="1"><c r="A1" t="inlineStr"><is><t>预算（万元）</t></is></c><c r="B1"><v>120</v></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>支出（万元）</t></is></c><c r="B2"><v>90</v></c></row>'
        '<row r="3"><c r="A3" s="1"><v>0.125</v></c><c r="B3" s="2"><v>45658</v></c>'
        '<c r="C3" s="3"><v>42</v></c><c r="D3"><v>0.125</v></c>'
        '<c r="E3"><f>B1-B2</f><v>30</v></c><c r="F3" s="4"><v>1.001</v></c>'
        '<c r="G3" s="5"><v>45658</v></c><c r="H3" s="6"><v>0.5</v></c></row>'
    )
    styles = ('<numFmts><numFmt numFmtId="164" formatCode="0.0%"/><numFmt numFmtId="165" formatCode="yyyy-mm-dd"/>'
              '<numFmt numFmtId="166" formatCode="000000"/>'
              '<numFmt numFmtId="167" formatCode="dddd, mmmm d, yyyy"/>'
              '<numFmt numFmtId="168" formatCode="# ?/?"/></numFmts><cellXfs>'
              + "".join(f'<xf numFmtId="{i}"/>' for i in (0, 164, 165, 166, 2, 167, 168)) + '</cellXfs>')
    write_xlsx_fixture_v1(path, [("经营指标", rows)], styles=styles)
    observed, page, context = await _read_workbook(path)
    assert [p.text for p in page.passages[4:10]] == ["12.5%", "2025-01-01", "000042", "0.125", "30", "1.00"]
    assert all(p.location["display_status"] == "unverified" and not p.verbatim for p in page.passages[10:])
    assert all(c.locator for c in model_observation(observed).citations)
    by_quote = {c.quote: c.citation_id for c in observed.citations}
    facts = observed.data["numeric_facts"]
    assert isinstance(facts, list)
    by_id = {f["citation_id"]: f for f in facts if isinstance(f, dict) and isinstance(f["citation_id"], str)}
    assert set(by_id) == {by_quote[q] for q in ("120", "90", "12.5%", "0.125", "1.00")}
    assert by_id[by_quote["12.5%"]]["unit"] == "%"
    assert by_id[by_quote["1.00"]]["value"] == "1.001"
    operands: list[JsonValue] = []
    for amount, heading in [("120", "预算（万元）"), ("90", "支出（万元）")]:
        operands.append({"fact_ref": by_id[by_quote[amount]]["fact_ref"],
                         "unit_source": {"unit": "万元", "citation_id": by_quote[heading], "quote": heading}})
    result = await CalculatorTool().execute({"operation": "subtract", "operands": operands},
                                           replace(context, step_ref="calc", observations=(observed,)))
    assert result.status == "success"
    assert [(record.value, record.unit) for record in result.calculations] == [("30.000000", "万元")]
    expected = {by_quote[q] for q in ("120", "90", "预算（万元）", "支出（万元）")}
    assert {item.citation_id for item in result.citations} == expected

    # 一次原件解析同时核对显示原文、底层值和同窗未采用的格式告警。
    for index, body, limited in (
        (4, "A3 显示为 12.5%。", False), (10, "G3 显示为 45658。", True),
        (10, "G3 的底层值为 45658。", True), (11, "H3 显示为 0.5。", True),
    ):
        citation = observed.citations[index]
        answer, issues = await validate_task_answer(
            TaskFinish(answer=f"{body}[^{citation.citation_id}]", citation_ids=(citation.citation_id,)),
            observations=(observed,), is_root=True)
        assert answer is not None and not issues
        assert bool(answer.limitations) is limited
        if limited:
            assert len(answer.limitations) == 1 and "Excel 显示原文" in answer.limitations[0]


@pytest.mark.anyio
@pytest.mark.parametrize("visual_tail", (False, True))
async def test_attachment_capacity_cursor_counts_only_delivered_passages(
    monkeypatch: pytest.MonkeyPatch, visual_tail: bool,
) -> None:
    """容量只计实际交付材料；原生文字读完后可让出窗口继续读取图像，图片缺口随之消除。"""
    file = AttachmentData(attachment_ref="01940000-0000-7000-8000-000000000001",
        conversation_id="conversation", filename="正文.docx",
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        size_bytes=1, sha256="a" * 64, state="attached", expires_at=None)
    passages = (DocumentPassage("甲" * 64, {"page": 1}),
        DocumentPassage("乙" * 64, {"page": 1, "method": "visual" if visual_tail else "native"},
                        verbatim=not visual_tail))
    reading = AttachmentReading(passages, coverage=ReadingCoverage(reading_ref="file", total_units=1,
        start_unit=0, start_character=0, end_unit=1, end_character=0,
        read_characters=64 if visual_tail else 128, reached_end=True),
        window_passage_count=1 if visual_tail else 2, image_count=int(visual_tail), image_read=visual_tail)
    interpreter = Mock(read=AsyncMock(return_value=reading))
    tool = AttachmentTool(Mock(get=AsyncMock(return_value=file)), interpreter)
    context = TaskToolContext("task", "read", OWNER, (), datetime.now(UTC) + timedelta(minutes=1),
        conversation_id=file.conversation_id,
        attachments=AttachmentSelection(approved=(file.attachment_ref,),
            versions=((file.attachment_ref, file.sha256 or ""),)))
    monkeypatch.setattr(attachment_tool, "OBSERVATION_TEXT_MAX_CHARS", 100)
    observed = await tool.execute({"attachment_ref": file.attachment_ref}, context)
    assert [c.quote for c in observed.citations] == [passages[0].text]
    next_read = observed.data["next_read"]
    assert isinstance(next_read, dict) and next_read["offset"] == 1
    actual = observed.reading_coverage[0]
    if visual_tail:
        assert actual == reading.coverage and observed.data["images"] == {"total": 1, "read": None}
        final = TaskFinish(answer=f"甲资料。[^{observed.citations[0].citation_id}]",
                           citation_ids=(observed.citations[0].citation_id,))
        partial, issues = await validate_task_answer(final, observations=(observed,), is_root=True)
        assert not issues and partial is not None and len(partial.limitations) == 1
        assert "图片内容" in partial.limitations[0]
        interpreter.read.return_value = replace(reading, passages=passages[1:], window_passage_count=0,
            coverage=replace(actual, start_character=64, read_characters=0))
        tail = await tool.execute(next_read, replace(context, step_ref="image"))
        assert tail.citations[0].interpretation == passages[1].text and "next_read" not in tail.data
        assert tail.data["images"] == {"total": 1, "read": 1}
        complete, issues = await validate_task_answer(final, observations=(observed, tail), is_root=True)
        assert not issues and complete is not None and not complete.limitations
        return
    assert not actual.reached_end and actual.end_unit == 0
    assert actual.end_character == actual.read_characters == len(passages[0].text)


@pytest.fixture
def png_content() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (1, 1)).save(stream, format="PNG")
    return stream.getvalue()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ("no_service", "text", "timeout", "invalid_page", "revoked"))
async def test_visual_capability_status_cannot_substitute_for_access_or_processing_errors(
    monkeypatch: pytest.MonkeyPatch, png_content: bytes, case: str,
) -> None:
    """能力缺口只能来自授权图片的视觉提问，不能从正文推测或覆盖读取后的权限变化。"""
    ref = "01940000-0000-7000-8000-000000000001"
    file = AttachmentData(attachment_ref=ref, conversation_id="conversation", filename="图.png",
        media_type="image/png", size_bytes=len(png_content), sha256=hashlib.sha256(png_content).hexdigest(),
        state="attached", expires_at=None)
    reader = ConversationMediaReader(None, None)
    if case == "timeout":
        monkeypatch.setattr(reader._images, "read", AsyncMock(return_value=ImageRecognition(
            limitations=("识别服务暂不可用，可以重试当前图片。",))))

    async def chunks(*_args: object) -> AsyncIterator[bytes]:
        yield png_content

    after = file.model_copy(update={"sha256": "b" * 64}) if case == "revoked" else file
    context = TaskToolContext("task", "image", OWNER, (), datetime.now(UTC) + timedelta(minutes=1),
        conversation_id=file.conversation_id,
        attachments=AttachmentSelection(approved=(ref,),
            versions=((ref, file.sha256 or ""),)))
    files = Mock(get=AsyncMock(side_effect=[file, after]), chunks=chunks)
    arguments: dict[str, JsonValue] = {"attachment_ref": ref, "page": 2 if case == "invalid_page" else 1}
    if case != "text":
        arguments["question"] = "图中是什么形状？"
    observed = await AttachmentTool(files, reader).execute(arguments, context)
    assert observed.status == "unavailable" and not observed.citations
    assert (observed.data.get("reason_code") == "visual_model_unavailable") is (case == "no_service")
    if case == "revoked":
        assert not observed.source_bindings and observed.data["reason_code"] == "attachment_unavailable"
    else:
        assert len(observed.source_bindings) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(("completed", "limited", "expected_read"), (
    (True, False, 1), (False, False, None), (True, True, None),
))
async def test_image_receipt_tracks_completed_and_delivered_material_without_character_offsets(
    monkeypatch: pytest.MonkeyPatch, png_content: bytes, completed: bool, limited: bool, expected_read: int | None,
) -> None:
    """识别未完成或工具截断不能记作整图已读，视觉解读也不产生原文字符游标。"""
    file = AttachmentData(attachment_ref="01940000-0000-7000-8000-000000000001",
        conversation_id="conversation", filename="图.png", media_type="image/png", size_bytes=len(png_content),
        sha256=hashlib.sha256(png_content).hexdigest(), state="attached", expires_at=None)
    reader = ConversationMediaReader(None, None)
    attributes = tuple(VisualAttribute("外观", "图形", text * 49, None) for text in ("甲", "乙"))
    result = ImageRecognition(completed=completed, attributes=attributes)
    monkeypatch.setattr(reader._images, "read", AsyncMock(return_value=result))

    async def chunks(*_args: object) -> AsyncIterator[bytes]:
        yield png_content

    if limited:
        monkeypatch.setattr(attachment_tool, "OBSERVATION_TEXT_MAX_CHARS", 100)
    context = TaskToolContext("task", "image", OWNER, (), datetime.now(UTC) + timedelta(minutes=1),
        conversation_id=file.conversation_id,
        attachments=AttachmentSelection(approved=(file.attachment_ref,),
            versions=((file.attachment_ref, file.sha256 or ""),)))
    observed = await AttachmentTool(Mock(get=AsyncMock(return_value=file), chunks=chunks), reader).execute(
        {"attachment_ref": file.attachment_ref, "question": "画面中有什么？"}, context)
    assert observed.status == "success" and not observed.reading_coverage and "next_read" not in observed.data
    assert len(observed.citations) == (1 if limited else 2)
    assert observed.data["images"] == {"total": 1, "read": expected_read}
    citation = observed.citations[0]
    answer, issues = await validate_task_answer(TaskFinish(
        answer=f"- 视觉识别　{citation.interpretation} [^{citation.citation_id}]",
        citation_ids=(citation.citation_id,)), observations=(observed,), is_root=True)
    assert answer is not None and not issues
    assert bool(answer.limitations) is (expected_read is None)
    if expected_read is None:
        assert len(answer.limitations) == 1 and "图片内容" in answer.limitations[0]


@pytest.mark.anyio
@pytest.mark.parametrize(("media_type", "arguments"), (
    ("image/png", {}), ("image/png", {"offset": 1}), ("application/pdf", {"image": 2}),
))
async def test_image_empty_or_invalid_position_cannot_report_completed_reading(
    monkeypatch: pytest.MonkeyPatch, png_content: bytes,
    media_type: AttachmentMediaType, arguments: dict[str, JsonValue],
) -> None:
    """空识别不证明已读；独立图片没有片段游标，PDF 画面只能使用实际整页序号。"""
    file = AttachmentData(attachment_ref="01940000-0000-7000-8000-000000000001",
        conversation_id="conversation", filename="图", media_type=media_type, size_bytes=len(png_content),
        sha256=hashlib.sha256(png_content).hexdigest(), state="attached", expires_at=None)
    reader = ConversationMediaReader(None, None)
    image_read = AsyncMock(return_value=ImageRecognition(limitations=("未取得图像文字。",), completed=True))
    document_read = AsyncMock()
    monkeypatch.setattr(reader._images, "read", image_read)
    monkeypatch.setattr(reader._documents, "read", document_read)

    async def chunks() -> AsyncIterator[bytes]:
        assert not arguments, "无效位置应在读取原件前返回"
        yield png_content

    result = await reader.read(file, chunks(), AttachmentRead.model_validate(
        {"attachment_ref": file.attachment_ref, **arguments}), deadline=datetime.now(UTC) + timedelta(minutes=1),
        authorize=AsyncMock(return_value=True))
    assert not result.passages and not result.image_read and result.coverage is None and result.next_offset is None
    assert result.limitations
    assert image_read.await_count == (0 if arguments else 1)
    document_read.assert_not_awaited()


def test_workbook_chart_and_picture_keep_their_actual_sheet_and_relationship_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """附件与文件库共用真实包关系，非首表及含空格表名不依赖部件序号。"""
    path = tmp_path / "图表.xlsx"
    sheet_name = " 经营 指标 "
    write_xlsx_fixture_v1(path, [("首页", ""), (sheet_name, "")])
    with zipfile.ZipFile(path) as source:
        parts = {name: source.read(name) for name in source.namelist()}
    relations = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    drawing = "http://schemas.openxmlformats.org/drawingml/2006"
    sheet_part = "xl/reports/results.xml"
    parts[sheet_part] = parts.pop("xl/worksheets/sheet2.xml").replace(
        b'</worksheet>', f'<drawing xmlns:r="{relations}" r:id="plot"/></worksheet>'.encode())
    parts["xl/_rels/workbook.xml.rels"] = parts["xl/_rels/workbook.xml.rels"].replace(
        b'worksheets/sheet2.xml', b'reports/results.xml')
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
        b'/xl/worksheets/sheet2.xml', b'/xl/reports/results.xml').replace(b'</Types>', (
            b'<Default Extension="png" ContentType="image/png"/>'
            b'<Override PartName="/xl/drawings/plot.xml" '
            b'ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>'
            b'<Override PartName="/xl/charts/figure.xml" '
            b'ContentType="application/vnd.openxmlformats-officedocument.drawingml.chart+xml"/></Types>'
        ))
    parts["xl/reports/_rels/results.xml.rels"] = (
        f'<Relationships xmlns="{package}"><Relationship Id="plot" '
        f'Type="{relations}/drawing" Target="../drawings/plot.xml"/></Relationships>').encode()
    parts["xl/drawings/plot.xml"] = (
        f'<xdr:wsDr xmlns:xdr="{drawing}/spreadsheetDrawing" xmlns:a="{drawing}/main" '
        f'xmlns:c="{drawing}/chart" xmlns:r="{relations}"><xdr:oneCellAnchor>'
        '<xdr:pic><xdr:nvPicPr><xdr:cNvPr id="1" name="image" descr="图注"/></xdr:nvPicPr>'
        '<xdr:blipFill><a:blip r:embed="image"/></xdr:blipFill></xdr:pic>'
        '</xdr:oneCellAnchor><xdr:oneCellAnchor><xdr:graphicFrame><a:graphic><a:graphicData>'
        '<c:chart r:id="chart"/></a:graphicData></a:graphic></xdr:graphicFrame>'
        '</xdr:oneCellAnchor></xdr:wsDr>').encode()
    parts["xl/drawings/_rels/plot.xml.rels"] = (
        f'<Relationships xmlns="{package}"><Relationship Id="image" '
        f'Type="{relations}/image" Target="../media/figure.png"/><Relationship Id="chart" '
        f'Type="{relations}/chart" Target="../charts/figure.xml"/></Relationships>').encode()
    parts["xl/charts/figure.xml"] = (
        f'<c:chartSpace xmlns:c="{drawing}/chart"><c:chart><c:plotArea><c:barChart><c:ser>'
        '<c:val><c:numLit><c:pt idx="0"><c:v>120</c:v></c:pt></c:numLit></c:val>'
        '</c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>').encode()
    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
        "0000000c49444154789c63f8ffff3f0005fe02fe0def46b80000000049454e44ae426082")
    parts["xl/media/figure.png"] = png
    with zipfile.ZipFile(path, "w") as archive:
        for name, payload in parts.items():
            archive.writestr(name, payload)
    page, image = read_office_part(path.read_bytes(), ImportMediaTypeV1.XLSX, 2, 1, 0)
    chart = next(passage for passage in page.passages if "chart" in passage.location)
    caption = next(passage for passage in page.passages if passage.location.get("method") == "author_caption")
    assert chart.location["sheet"] == caption.location["sheet"] == page.image_location["sheet"] == sheet_name
    assert chart.location["part"] == sheet_part and chart.location["chart"] == "xl/charts/figure.xml"
    assert page.image_location["part"] == "xl/drawings/plot.xml"
    assert page.image_location["image_part"] == "xl/media/figure.png" and image == png
    assert "cell" not in chart.location and "cell" not in page.image_location

    # 只替换像素解码；工作表、绘图、图片与图表关系均从同一原包读取。
    monkeypatch.setitem(sys.modules, "PIL", Node(Image=Node(open=lambda source, **_kwargs: source)))
    monkeypatch.setattr(worker, "_normalized_pixels", lambda source: source.read())
    with zipfile.ZipFile(path) as archive:
        office = OOXMLPackageV1(archive)
        worksheets = {sheet.part: sheet.name for sheet in office.workbook_sheets()}
        pictures = tuple(picture for part in office.displayed_parts(workbook=True)
                         for picture in office.pictures(part))
        assert len(pictures) == 1 and pictures[0].source_part == sheet_part
        visual = worker._office_visual_nodes(office, pictures, lambda *_args: VisualReading(True, (
            VisualText("visual", "fixture", 1, "a" * 64, "当次解读"),)), worksheets=worksheets)
        nodes = tuple(worker._iter_docling_nodes(Node(iterate_items=lambda: ()), source_path=path,
            media_type=ImportMediaTypeV1.XLSX, package=office, visual_nodes=visual))
    position = ("worksheet", urlsafe_b64encode(sheet_name.encode()).decode().rstrip("="))
    chart_node = next(node for node in nodes if node.node_path[1] == "chart")
    caption_node = next(node for node in nodes if node.node_path[-1] == "author-caption")
    interpretation = next(node for node in nodes if "visual-unit" in node.node_path)
    assert chart_node.node_path[-2:] == caption_node.node_path[-3:-1] == interpretation.node_path[-11:-9] == position
    assert chart_node.node_path[:5] == ("document", "chart", "xl", "charts", "figure.xml")
    assert interpretation.node_path[:7] == ("document", "picture", "part", "3", "xl", "drawings", "plot.xml")


def test_weekday_fields_remain_unverified_unless_quoted_as_literal_text() -> None:
    def display(code: str) -> CellDisplay:
        return display_cell("45658", cell_type="n", literal="45658", number_format=code, date1904=False)

    for weekday in ("ddd", "dddd"):
        result = display(f"yyyy-mm-dd {weekday}")
        assert not result.verbatim and result.numeric_value is None
    assert display('yyyy-mm-dd "dddd"') == CellDisplay("2025-01-01 dddd")


def test_date_system_and_unverified_formats_do_not_become_numeric_facts() -> None:
    def show(value: str, code: str, date1904: bool = False) -> CellDisplay:
        return display_cell(value, cell_type="n", literal=value, number_format=code, date1904=date1904)

    assert show("0", "yyyy-mm-dd", True).text == "1904-01-01"
    assert show("60", "yyyy-mm-dd").text == "1900-02-29"
    assert show("45658.9999999", "yyyy-mm-dd").text == "2025-01-01"
    assert show("-12345.555", "#,##0.00").text == "-12,345.56"
    assert show("-12345.555", "builtin:40").text == "(12,345.56)"
    assert show("42", '"￥"#,##0.00').text == "￥42.00"
    assert display_cell("2025-01-01T12:30:00", cell_type="d", literal=None,
                        number_format="yyyy-mm-dd hh:mm", date1904=False).text == "2025-01-01 12:30"
    assert display_cell("A", cell_type="s", literal=None,
                        number_format='"项目"@', date1904=False).text == "项目A"
    unknown = show("42", "[DBNum1][$-804]General")
    assert not unknown.verbatim and unknown.numeric_value is None and "42" in unknown.text


def test_word_grid_preserves_sparse_merged_and_nested_cell_coordinates() -> None:
    def cell(text: str, properties: str = "", nested: str = "") -> str:
        return f"<w:tc><w:tcPr>{properties}</w:tcPr><w:p><w:r><w:t>{text}</w:t></w:r></w:p>{nested}</w:tc>"

    nested_table = "<w:tbl><w:tr>" + cell("内表") + "</w:tr></w:tbl>"
    first = cell("跨行列", '<w:gridSpan w:val="2"/><w:vMerge w:val="restart"/>') + cell("右上")
    second = cell("", '<w:gridSpan w:val="2"/><w:vMerge/>') + cell("右下", nested=nested_table)
    before = '<w:trPr><w:gridBefore w:val="1"/></w:trPr>'
    root = fromstring(f'<w:document xmlns:w="{WORD[1:-1]}"><w:tbl><w:tr>{before}{first}</w:tr>'
                      f'<w:tr>{before}{second}</w:tr></w:tbl></w:document>')
    locations = {p.findtext(".//" + WORD + "t"): position for p, position in document_paragraphs(root)}
    assert locations["跨行列"] == {"table": 1, "row": 1, "column": 2, "row_span": 2, "column_span": 2}
    assert locations["右下"] == {"table": 1, "row": 2, "column": 4}
    assert locations["内表"] == {"table": 2, "row": 1, "column": 1}
    assert locations[""]["merged_from_row"] == 1
