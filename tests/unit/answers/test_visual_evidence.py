"""用实际附件工具和任务执行器验证相对位置、画面身份及最终交付。"""

import json
from collections.abc import AsyncIterator
from dataclasses import asdict, replace
from hashlib import sha256
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import JsonValue

from agent_contracts.foundation.visual_index import VisualAttribute, VisualPosition
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from agent_contracts.tasks.models import SourceCitation, TaskDirectQuote, TaskFinish, TaskObservation
from agent_contracts.tasks.sources import AttachmentSourceBinding
from app.application.answers.citations import answer_citations
from app.application.answers.visual_evidence import visual_body, visual_readings
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.attachment_tool import AttachmentTool
from app.application.tasks.models import TaskState
from app.application.tasks.tools import TaskToolBindings
from app.composition.attachment_reader import ConversationMediaReader
from app.composition.visual_recognition import ImageRecognition
from app.policies.markdown_output import markdown_projection
from app.schemas.attachments import AttachmentData
from tests.ocr_test_support import png
from tests.unit.tasks.support import ScriptModel, native_tool_turn, setup_run

_LEFT = (20, 30, 240, 225)
_RIGHT = (630, 100, 940, 760)
_PAIR = VisualPosition("甲", _LEFT, "乙", _RIGHT, "horizontal")
_REF = "01940000-0000-7000-8000-000000000001"
_RAW = png()
_HASH = sha256(_RAW).hexdigest()


def _receipt() -> TaskObservation:
    locator = {"locator_kind": "attachment", "method": "visual", "page": 2, "image": 3,
               "visual_kind": "position", "frame_digest": "sha256:" + _HASH,
               "bbox": _LEFT, "position": asdict(_PAIR)}
    citation = SourceCitation(citation_id="area", source_ref=_REF, source_version_ref=_HASH,
        content_digest="sha256:" + _HASH, locator=json.dumps(locator), interpretation=_PAIR.statement)
    return TaskObservation(tool_ref="attachment.read", text="", status="success", citations=(citation,),
        data={"visual_attempt": 3, "page": 2, "visual_frame_digest": "sha256:" + _HASH, "attachment_ref": _REF,
              "images": {"total": 3, "read": 3}},
        source_bindings=(AttachmentSourceBinding(conversation_id="test", attachment_ref=_REF, content_digest=_HASH),))


@pytest.mark.parametrize("damage", ["page", "image", "frame", "version", "name", "swap", "axis", "missing", "receipt"])
def test_visual_selection_checks_the_two_regions_in_one_frame(damage: str) -> None:
    event = _receipt()
    assert visual_readings((event,)) == {"area": _PAIR.statement}
    citation, = event.citations
    location = json.loads(citation.locator)
    if damage in {"image", "page"}:
        location[damage] += 1
    if damage == "frame":
        location["frame_digest"] = "sha256:" + "1" * 64
    if damage == "version":
        citation = replace(citation, source_version_ref="2" * 64)
    if damage == "name":
        location["position"]["subject"] = "别的对象"
    if damage == "axis":
        location["position"]["axis"] = "vertical"
    if damage == "swap":
        location["position"].update(bbox=_RIGHT, reference_bbox=_LEFT)
        location["bbox"] = _RIGHT
    if damage == "missing":
        del location["position"]["reference_bbox"]
    if damage == "receipt":
        event = replace(event, source_bindings=())
    changed = replace(event, citations=(replace(citation, locator=json.dumps(location)),))
    assert visual_readings((changed,)) == {"area": None}


def test_attributes_require_typed_value_region_and_frame() -> None:
    """验证入口不接受只有文字的普通标签、拼接位置或移植的区域。"""
    event = _receipt()
    field = VisualAttribute("外观", "甲", "透明", _LEFT)
    location = json.loads(event.citations[0].locator)
    del location["position"]
    location.update(visual_kind="attribute", attribute=asdict(field))

    def bound(data: dict[str, object], wording: str = field.text) -> str | None:
        citation = replace(event.citations[0], locator=json.dumps(data), interpretation=wording)
        return visual_readings((replace(event, citations=(citation,)),))["area"]

    assert bound(location) == "视觉识别　" + field.text
    assert bound(location, "可见标签　甲：乙的另一侧") is None
    assert bound({**location, "attribute": {**asdict(field), "basis": "可见标签"}}, "可见标签　甲：透明") is None
    assert bound({**location, "attribute": None}) is None
    assert bound({**location, "bbox": _RIGHT}) is None
    assert bound({**location, "position": asdict(_PAIR)}) is None


@pytest.mark.anyio
@pytest.mark.parametrize("relation", [False, True])
async def test_visual_names_are_literal_data_at_every_delivery_boundary(relation: bool) -> None:
    """名称中的排版符号既不影响对象身份，也不能增加链接或脚注。"""
    event = _receipt()
    source, = event.citations
    locator = json.loads(source.locator)
    subject = "T+R / [A] (旧)"
    reference = "组**甲**[^ghost]"
    if relation:
        pair = VisualPosition(subject, _LEFT, reference, _RIGHT, "horizontal")
        locator["position"] = asdict(pair)
        value = pair.statement
    else:
        field = VisualAttribute("外观", subject, "[墨色](ref) " + reference, _LEFT)
        del locator["position"]
        locator.update(visual_kind="attribute", attribute=asdict(field))
        value = field.text
    citation = replace(source, locator=json.dumps(locator), interpretation=value)
    event = replace(event, citations=(citation,))
    finish = TaskFinish(answer=".", citation_ids=("area",))
    rendered = visual_body(finish, visual_readings((event,)))
    view = markdown_projection(rendered)
    assert value in view.text and not view.attributes
    assert [x.reference for x in answer_citations(rendered)] == ["area"]
    result, issues = await validate_task_answer(
        replace(finish, answer=rendered), observations=(event,), is_root=True)
    assert result and not issues and len(result.citations) == 1
    assert result.citations[0].interpretation == value


@pytest.mark.parametrize("name", ["", " A", "A\nB", "X\u202eY", "A" * 65])
def test_ambiguous_visual_names_do_not_enter_a_region_or_a_statement(name: str) -> None:
    with pytest.raises(ValueError):
        VisualPosition(name, _LEFT, "Q", _RIGHT, "horizontal")
    with pytest.raises(ValueError):
        VisualAttribute("外观", name, "圆弧", _LEFT)


@pytest.mark.anyio
@pytest.mark.parametrize("wrong", ["甲位于乙右侧", "乙比甲更靠左", "甲在乙的左侧，但其实顺序相反"])
async def test_free_text_cannot_override_the_rendered_relation(wrong: str) -> None:
    event = _receipt()
    answer = TaskFinish(answer=f"- {_PAIR.statement} [^area]", citation_ids=("area",))
    result, issues = await validate_task_answer(answer, observations=(event,), is_root=True)
    assert result and not issues
    value, issues = await validate_task_answer(replace(answer, answer=f"{wrong} [^area]"),
                                                observations=(event,), is_root=True)
    assert value is None and issues[0].code == "visual_statement_unbound"
    value, issues = await validate_task_answer(TaskFinish(answer=wrong), observations=(event,), is_root=True)
    assert value is None and issues[0].code == "visual_evidence_required"


@pytest.mark.anyio
async def test_mixed_visual_and_verbatim_answer_binds_each_line_to_its_own_receipt() -> None:
    event = _receipt()
    original = replace(event.citations[0], citation_id="note", quote="作者注记。", interpretation=None,
                       locator='{"locator_kind":"attachment","method":"ocr","page":2}')
    event = replace(event, citations=(*event.citations, original))
    answer = TaskFinish(answer=f"- 作者注记。 [^note]\n- {_PAIR.statement} [^area]", citation_ids=("note", "area"),
                        direct_quotes=(TaskDirectQuote(citation_id="note", text="作者注记。"),))
    assert visual_body(answer, visual_readings((event,))) == answer.answer
    result, issues = await validate_task_answer(answer, observations=(event,), is_root=True)
    assert result and not issues
    for wrong in ("甲比乙更靠右。", "甲比乙更靠右。 [^note]"):
        value, issues = await validate_task_answer(replace(answer, answer=f"{answer.answer}\n{wrong}"),
                                                  observations=(event,), is_root=True)
        assert value is None and issues[0].code == "visual_statement_unbound"


@pytest.mark.anyio
@pytest.mark.parametrize(("mode", "paired", "access"), [
    (None, True, "granted"), (None, False, "granted"), ("comparison", True, "granted"),
    ("comparison", False, "granted"), ("observations", True, "granted"),
    ("comparison", True, "revoked"), ("comparison", True, "unconfirmed"),
])
async def test_task_agent_selects_original_visual_records_and_cannot_author_the_direction(
    mode: str | None, paired: bool, access: str,
) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield _RAW

    item = AttachmentData(attachment_ref=_REF, conversation_id="chat", filename="标记.png",
        media_type="image/png", size_bytes=len(_RAW), sha256=_HASH, state="attached", expires_at=None)
    files = Mock(get=AsyncMock(return_value=item), chunks=Mock(side_effect=lambda *_: chunks()))
    reader = ConversationMediaReader(None, None)
    observed = VisualAttribute("外观", "甲", "蓝色", _LEFT)
    recognition = (ImageRecognition(attributes=(observed,), completed=True, positions=(_PAIR,)) if paired else
                   ImageRecognition(attributes=(observed,), limitations=("所选区域交叠，位置关系未核实。",)))
    if mode == "comparison" and not paired:
        absolute = VisualPosition("甲", _LEFT, None, None, "horizontal")
        recognition = ImageRecognition(attributes=(observed,), positions=(absolute,), completed=True)
    def recognize(*_: object) -> ImageRecognition:
        if access == "revoked":
            auth.allowed = False
        return recognition

    read = AsyncMock(side_effect=recognize)
    reader._images = Mock(read=read)
    query = "甲的外观和相对于乙的位置？"

    def select(request: ModelRequest) -> ModelTurn:
        choices = next(json.loads(t.parameters_json) for t in request.tools if t.tool_ref == "task.prepare_answer")
        assert not {"body_complete", "rows", "checks", "direct_quotes"}.intersection(choices["properties"])
        refs = choices["properties"]["citation_ids"]["items"]["enum"]
        assert len(refs) == (2 if paired else 1)
        return native_tool_turn(("task.prepare_answer", {"citation_ids": refs}))

    args: dict[str, JsonValue] = {"attachment_ref": _REF, "question": query}
    if mode:
        args["return_visual"] = mode
    model = ScriptModel(native_tool_turn(("attachment.read", args)), select)
    runner, store, auth, _, run = await setup_run(model)
    refs = "offered_attachment_refs" if access == "unconfirmed" else "attachment_refs"
    runner.tools = TaskToolBindings((AttachmentTool(files, reader),))
    run = run.model_copy(update={"goal": query, "metadata": {**run.metadata, "conversation_id": "chat",
        refs: [_REF], "attachment_digests": {_REF: _HASH}, "attachment_catalog": [
            {"attachment_ref": _REF, "filename": item.filename, "media_type": item.media_type, "available": True}]}})
    result = await runner.run(store._save_run(run))
    if access == "unconfirmed":
        assert not read.called and not files.get.called and not files.chunks.called
        assert result.state is TaskState.WAITING_INPUT and not result.result and result.question_options
        return
    read.assert_awaited_once()
    if access == "revoked":
        assert result.state is TaskState.REVOKED and not result.result and len(model.requests) == 1
        return
    assert result.result is not None and result.state is (TaskState.COMPLETED if paired else TaskState.WAITING_INPUT)
    assert len(model.requests) == (1 if mode else 2) and len(result.result.citations) == (2 if paired else 1)
    assert (_PAIR.statement in result.result.text) is paired and "视觉识别" in result.result.text
    assert result.result.partial_reason == result.reason == (None if paired else "visual_incomplete")
    if not paired:
        expected = "无法核实相对位置" if mode else "交叠"
        assert any(expected in limit for limit in result.result.limitations)
        assert "画面" not in result.result.text
    assert all(c.source_version_ref == _HASH and not c.quote for c in result.result.citations)
