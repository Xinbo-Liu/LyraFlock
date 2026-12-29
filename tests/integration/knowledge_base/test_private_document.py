"""私有文档通过实际隔离进程保留原文及其所属位置。"""

import asyncio
import hashlib
import io
import sys
import zipfile
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image
from pydantic import TypeAdapter

from agent_contracts.foundation.visual_index import VisualText
from agent_contracts.tasks.models import TaskFinish, TaskObservation
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.attachment_tool import AttachmentTool
from app.application.tasks.materials import AttachmentSelection
from app.application.tasks.models import TaskOwner
from app.application.tasks.observation_references import read_task_observation
from app.application.tasks.ports import TaskToolContext
from app.composition.attachment_reader import ConversationMediaReader
from app.composition.visual_recognition import ImageRecognition
from app.schemas.attachments import AttachmentData
from knowledge_base.adapters.document_processing.private_document import IsolatedDocumentReader
from tests.unit.knowledge_base.import_processing._xlsx_test_support import write_xlsx_fixture_v1

pytestmark = [
    pytest.mark.platform_linux,
    pytest.mark.skipif(sys.platform != "linux", reason="私有文档解析依赖 Linux seccomp 与资源限制"),
]


@pytest.mark.parametrize("phase", ["creation", "reading"])
def test_repeated_cancellation_reaps_the_process_before_releasing_capacity(
    monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    """重复取消不替换首次取消，且进程和管道回收后才释放解析名额。"""
    kill = asyncio.subprocess.Process.kill
    create_process = asyncio.create_subprocess_exec

    async def run() -> None:
        entered = asyncio.Event()
        deliver = asyncio.Event()
        process: asyncio.subprocess.Process | None = None

        async def create_and_wait(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            nonlocal process
            # 原进程、参数和管道不变，只暂停真实句柄向调用方的交付。
            process = await create_process(*args, **kwargs)
            entered.set()
            await deliver.wait()
            return process

        def kill_and_cancel_again(child: asyncio.subprocess.Process) -> None:
            nonlocal process
            process = child
            kill(child)
            if phase == "reading":
                task = asyncio.current_task()
                assert task is not None
                task.cancel("second cancellation")

        async def chunks() -> AsyncIterator[bytes]:
            yield b"input"
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(asyncio.subprocess.Process, "kill", kill_and_cancel_again)
        if phase == "creation":
            monkeypatch.setattr(asyncio, "create_subprocess_exec", create_and_wait)
        reader = IsolatedDocumentReader()
        task = asyncio.create_task(reader.read(
            chunks(), kind="docx", page=1, image=1, offset=0, render=False,
            deadline=datetime.now(UTC) + timedelta(seconds=5),
        ))
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            task.cancel("first cancellation")
            if phase == "creation":
                await asyncio.sleep(0)
                task.cancel("second cancellation")
                deliver.set()
            with pytest.raises(asyncio.CancelledError, match="^first cancellation$"):
                await task
            assert process is not None and process.stdout is not None
            assert process.returncode is not None
            assert process.stdout.at_eof()
            assert reader._capacity._value == 2
        finally:
            if process is not None:
                if process.returncode is None:
                    kill(process)
                await process.communicate()

    asyncio.run(run())


def test_docx_preserves_delimiters_and_nested_paragraph_locations() -> None:
    """分隔符与嵌套段落保留原位置，长段切片仍携带完整段落的 Unicode 字符数。"""
    document = """<w:document
        xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
        xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
        xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">
      <w:body>
        <w:p><w:r><w:t>成本</w:t><w:tab/><w:t>20</w:t><w:br/>
          <w:t>收入</w:t><w:tab/><w:t>30</w:t><w:cr/><w:t>型号 A</w:t><w:noBreakHyphen/><w:t>B</w:t></w:r></w:p>
        <w:p><w:r><w:t>正文</w:t><w:drawing><wp:inline><a:graphic>
          <a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">
            <wps:wsp><wps:txbx><w:txbxContent>
              <w:p><w:r><w:t>框内文字</w:t></w:r></w:p>
            </w:txbxContent></wps:txbx></wps:wsp>
          </a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>
      </w:body>
    </w:document>"""
    extra = ["𠮷" * 4000, "甲" * 4000 + "尾句", "尾句", *(f"资料段落 {i}" for i in range(62))]
    document = document.replace("</w:body>", "".join(
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in extra
    ) + "</w:body>")
    document = document.replace("<w:p><w:r><w:t>尾句</w:t>", '<w:p><w:pPr><w:outlineLvl w:val="2"/></w:pPr>'
                                "<w:r><w:t>尾句</w:t>").replace("<w:r><w:t>资料段落 3</w:t>",
                                "<w:r><w:rPr><w:b/></w:rPr><w:t>资料段落 3</w:t>")
    source = io.BytesIO()
    with zipfile.ZipFile(source, "w") as package:
        package.writestr("[Content_Types].xml", """
          <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
            <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
            <Default Extension="xml" ContentType="application/xml"/>
            <Override PartName="/word/document.xml"
              ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
          </Types>""")
        package.writestr("_rels/.rels", """
          <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
            <Relationship Id="document" Target="word/document.xml"
              Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>
          </Relationships>""")
        package.writestr("word/document.xml", document)

    async def chunks() -> AsyncIterator[bytes]:
        yield source.getvalue()

    page, image = asyncio.run(IsolatedDocumentReader().read(
        chunks(), kind="docx", page=1, image=1, offset=0, render=False,
        deadline=datetime.now(UTC) + timedelta(seconds=10),
    ))
    assert page.next_offset is not None and page.next_offset == page.native_passage_count == len(page.passages)
    continuation, second_image = asyncio.run(IsolatedDocumentReader().read(
        chunks(), kind="docx", page=1, image=1, offset=page.next_offset, render=False,
        deadline=datetime.now(UTC) + timedelta(seconds=10),
    ))
    assert continuation.next_offset is None
    assert continuation.start_character == sum(len(p.text) for p in page.passages)
    passages = (*page.passages, *continuation.passages)
    paragraphs = ["成本\t20\n收入\t30\n型号 A\u2011B", "正文", "框内文字", *extra]
    assert [passage.text for passage in passages] == [
        *paragraphs[:4], extra[1][:4000], extra[1][4000:], *extra[2:]
    ]
    assert [passage.location for passage in passages] == [
        {"part": "word/document.xml", "paragraph": ordinal, "character": start,
         "paragraph_characters": len(paragraphs[ordinal - 1]),
         **({"section_paragraph": 10 if ordinal >= 10 else 6} if ordinal >= 6 else {})}
        for ordinal, start in ((1, 0), (2, 0), (3, 0), (4, 0), (5, 0), (5, 4000), (6, 0),
                               *((ordinal, 0) for ordinal in range(7, len(paragraphs) + 1)))
    ]
    assert all(passage.verbatim for passage in passages)
    assert page.units == 1 and page.images == 0 and not page.limitations and image == second_image == b""


@pytest.mark.anyio
async def test_attachment_window_disclosure_closes_only_after_contiguous_actual_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实工作表按实际窗口合并覆盖；空尾表可确认无材料，跳过正文的空尾窗不能充当已读。"""
    path = tmp_path / "阅读范围.xlsx"
    rows = "".join(f'<row r="{i}"><c r="A{i}" t="inlineStr"><is><t>事实 {i}</t></is></c></row>'
                   for i in range(1, 64))
    write_xlsx_fixture_v1(path, [("资料", rows), ("空表", "")])
    content = path.read_bytes()
    file = AttachmentData(attachment_ref="01940000-0000-7000-8000-000000000001",
        conversation_id="conversation", filename=path.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(), state="attached", expires_at=None)

    async def chunks(*_args: object) -> AsyncIterator[bytes]:
        yield content

    reader = ConversationMediaReader(None, None)
    tool = AttachmentTool(Mock(get=AsyncMock(return_value=file), chunks=chunks), reader)
    context = TaskToolContext("task", "first", TaskOwner(source="workbench", namespace="test", principal_id="owner"),
                              (), datetime.now(UTC) + timedelta(minutes=1),
                              conversation_id=file.conversation_id,
                              attachments=AttachmentSelection(approved=(file.attachment_ref,),
                                  versions=((file.attachment_ref, file.sha256 or ""),)))
    absent = await tool.execute({"attachment_ref": file.attachment_ref, "page": 3},
                                replace(context, step_ref="absent"))
    assert absent.status == "unavailable" and not absent.reading_coverage
    first = await tool.execute({"attachment_ref": file.attachment_ref}, context)
    first = read_task_observation(TypeAdapter(TaskObservation).dump_json(first).decode())
    coverage = first.reading_coverage[0]
    assert not coverage.reached_end and coverage.start_unit == coverage.end_unit == 0
    assert coverage.end_character == sum(len(c.quote or "") for c in first.citations)
    final = TaskFinish(answer=f"首条为事实 1。[^{first.citations[0].citation_id}]",
                       citation_ids=(first.citations[0].citation_id,))
    partial, issues = await validate_task_answer(final, observations=(first,), is_root=True)
    assert partial is not None and not issues and any("尚未覆盖" in item for item in partial.limitations)
    unmarked, issues = await validate_task_answer(replace(final, answer="以下是刚才那份文件的全文概述。"),
        observations=(first,), is_root=True)
    assert unmarked is None and any(issue.code == "citation_required" and issue.field == "answer" for issue in issues)
    unadopted, issues = await validate_task_answer(TaskFinish(answer="当前未形成基于该附件的结论。"),
        observations=(first,), is_root=True)
    assert unadopted is not None and not issues and not unadopted.citations
    assert any("工作表" in item and "尚未覆盖" in item for item in unadopted.limitations)
    assert any("未采用其内容依据" in item for item in unadopted.limitations)
    assert not any("结论仅适用于" in item for item in unadopted.limitations)
    next_read = first.data["next_read"]
    assert isinstance(next_read, dict)
    # 隔离解析器暂时未能读取续窗，组合层仍须保留正式失败回执及其原位置。
    with monkeypatch.context() as patch:
        patch.setattr(reader._documents, "read", AsyncMock(side_effect=OSError))
        failed_tail = await tool.execute(next_read, replace(context, step_ref="failed_tail"))
    assert failed_tail.status == "unavailable" and not failed_tail.reading_coverage
    assert failed_tail.source_bindings == first.source_bindings and failed_tail.data["page"] == 1
    empty = await tool.execute({"attachment_ref": file.attachment_ref, "page": 2}, replace(context, step_ref="empty"))
    retry = await tool.execute({"attachment_ref": file.attachment_ref}, replace(context, step_ref="retry"))
    for later in ((empty,), (empty, retry)):
        incomplete, issues = await validate_task_answer(final, observations=(first, failed_tail, *later), is_root=True)
        assert incomplete is not None and not issues
        assert any("工作表序号 1" in note and "未取得可读材料" in note for note in incomplete.limitations)
    tail = await tool.execute(next_read, replace(context, step_ref="tail"))
    assert tail.reading_coverage[0].start_character == coverage.end_character
    assert not tail.reading_coverage[0].reached_end and "next_read" not in tail.data
    assert [c.quote for c in (*first.citations, *tail.citations)] == [f"事实 {i}" for i in range(1, 64)]
    exhausted = await tool.execute({"attachment_ref": file.attachment_ref,
        "offset": len(first.citations) + len(tail.citations)}, replace(context, step_ref="exhausted"))
    assert exhausted.status == "unavailable" and not exhausted.citations
    assert exhausted.reading_coverage[0].read_characters == 0
    assert exhausted.reading_coverage[0].start_character == sum(
        len(c.quote or "") for c in (*first.citations, *tail.citations))
    unread, issues = await validate_task_answer(TaskFinish(answer="所选工作表没有可读材料。"),
        observations=(exhausted,), is_root=True)
    assert unread is not None and not issues
    assert len(unread.limitations) == 1 and "未取得可读材料" in unread.limitations[0]
    assert empty.status == "success" and not empty.citations and not empty.limitations
    assert empty.reading_coverage[0].read_characters == 0 and empty.reading_coverage[0].reached_end
    repaired, issues = await validate_task_answer(final,
        observations=(absent, first, failed_tail, empty, tail), is_root=True)
    assert repaired is not None and not issues and not repaired.limitations
    after_end, issues = await validate_task_answer(final,
        observations=(absent, first, failed_tail, empty, tail, exhausted), is_root=True)
    assert after_end == repaired and not issues
    failed = TaskObservation(tool_ref="attachment.read", status="unavailable", text="原件不可读。",
        data={"attachment_ref": file.attachment_ref, "filename": file.filename})
    rejected = TaskObservation(tool_ref="attachment.read", status="rejected", text="编号不在本轮范围。",
        data={"available_attachments": [{"filename": file.filename}]})
    complete, issues = await validate_task_answer(final, observations=(tail, first, failed, rejected, empty),
                                                 is_root=True)
    assert complete is not None and not issues and not complete.limitations
    last = TaskFinish(answer=f"末条为事实 63。[^{tail.citations[-1].citation_id}]",
                      citation_ids=(tail.citations[-1].citation_id,))
    skipped, issues = await validate_task_answer(last, observations=(tail, empty), is_root=True)
    assert skipped is not None and not issues and any("尚未覆盖" in item for item in skipped.limitations)


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", ({"page": 2}, {"image": 2}, {"offset": 1}))
async def test_image_read_recovers_after_invalid_position(
    invalid: dict[str, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """独立图片的参数纠正复用真实读取组合层，完整识别不要求正文字符窗口。"""
    content = _transparent_png((1, 1))
    file = AttachmentData(attachment_ref="01940000-0000-7000-8000-000000000001",
        conversation_id="conversation", filename="image.png", media_type="image/png", size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(), state="attached", expires_at=None)

    async def chunks(*_args: object) -> AsyncIterator[bytes]:
        yield content

    reader = ConversationMediaReader(None, None)
    monkeypatch.setattr(reader._images, "read", AsyncMock(return_value=ImageRecognition(
        blocks=(VisualText(method="ocr", model_ref="ocr", revision=1, deployment="a" * 64, text="图中文字"),),
        completed=True)))
    tool = AttachmentTool(Mock(get=AsyncMock(return_value=file), chunks=chunks), reader)
    context = TaskToolContext("task", "failed", TaskOwner(source="workbench", namespace="test", principal_id="owner"),
        (), datetime.now(UTC) + timedelta(minutes=1),
        conversation_id=file.conversation_id,
        attachments=AttachmentSelection(approved=(file.attachment_ref,),
            versions=((file.attachment_ref, file.sha256 or ""),)))
    failed = await tool.execute({"attachment_ref": file.attachment_ref, **invalid}, context)
    read = await tool.execute({"attachment_ref": file.attachment_ref}, replace(context, step_ref="read"))
    assert failed.status == "unavailable" and not failed.reading_coverage and "images" not in failed.data
    assert read.status == "success" and not read.reading_coverage and read.data["images"] == {"total": 1, "read": 1}
    reference = read.citations[0].citation_id
    answer, issues = await validate_task_answer(
        TaskFinish(answer=f"图中文字。[^{reference}]", citation_ids=(reference,)),
        observations=(failed, read), is_root=True)
    assert answer is not None and not issues and not answer.limitations


def _transparent_png(size: tuple[int, int]) -> bytes:
    stream = io.BytesIO()
    with Image.new("RGBA", size) as original:
        original.save(stream, format="PNG")
    return stream.getvalue()


@pytest.mark.anyio
async def test_grayscale_scan_preserves_tones_and_transparent_sample() -> None:
    """扫描件映射到识别灰阶，同一高字节内仅透明色值应变为白色。"""
    levels = [0, 16384, 32768, 49152, 49153, 65535]
    original = io.BytesIO()
    row = b"".join(level.to_bytes(2, "little") * 16 for level in levels)
    with Image.frombytes("I;16", (len(levels) * 16, 16), row * 16) as scan:
        scan.save(original, format="PNG", transparency=49152)

    async def chunks() -> AsyncIterator[bytes]:
        yield original.getvalue()

    _, content = await IsolatedDocumentReader().read(chunks(), kind="png", page=1, image=1, offset=0,
        render=True, deadline=datetime.now(UTC) + timedelta(seconds=10))
    with Image.open(io.BytesIO(content)) as image:
        gray = image.convert("L")
        assert [gray.getpixel((16 * i + 8, 8)) for i in range(len(levels))] == pytest.approx(
            [0, 64, 128, 255, 192, 255], abs=1)


@pytest.mark.anyio
async def test_full_size_transparent_attachment_fits_isolated_reader() -> None:
    """上传边界上的透明原图能在真实隔离预算内生成完整白底识别副本。"""
    async def chunks() -> AsyncIterator[bytes]:
        yield _transparent_png((8000, 10000))

    page, content = await IsolatedDocumentReader().read(chunks(), kind="png", page=1, image=1, offset=0,
        render=True, deadline=datetime.now(UTC) + timedelta(seconds=30))
    assert page.image_location == {"page": 1} and page.image_type == "image/jpeg"
    with Image.open(io.BytesIO(content)) as image:
        assert image.size == (4000, 5000) and image.getpixel((2000, 2500)) == (255, 255, 255)


@pytest.mark.anyio
async def test_isolated_jpeg_preserves_display_orientation() -> None:
    """在真实文件访问限制下解码带方向的 JPEG，输出按显示方向旋转一次。"""
    source = io.BytesIO()
    with Image.new("RGB", (80, 40), "white") as original:
        original.paste("black", (0, 0, 40, 40))
        exif = Image.Exif()
        exif[274] = 6
        original.save(source, format="JPEG", exif=exif)

    async def chunks() -> AsyncIterator[bytes]:
        yield source.getvalue()

    page, content = await IsolatedDocumentReader().read(chunks(), kind="jpeg", page=1, image=1, offset=0,
        render=True, deadline=datetime.now(UTC) + timedelta(seconds=10))
    assert page.image_type == "image/jpeg"
    with Image.open(io.BytesIO(content)) as image:
        assert image.size == (40, 80)
        assert image.getexif().get(274, 1) == 1
        gray = image.convert("L")
        assert [gray.getpixel((20, y)) for y in (10, 70)] == pytest.approx([0, 255], abs=7)
