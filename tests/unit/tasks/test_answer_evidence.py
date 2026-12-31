"""显式引文与派生数值由原记录校验；自由正文语义不冒充机械验证。"""

import asyncio
import json
from dataclasses import asdict, replace
from datetime import UTC, datetime

import pytest
from pydantic import JsonValue, TypeAdapter, ValidationError

from agent_contracts.runtime.native_model import MessageRole, ModelRequest, ModelTurn
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import (
    AnswerCheck,
    CalculationRecord,
    DisplayArtifact,
    DisplaySuggestion,
    ReadingCoverage,
    TaskAnswer,
    TaskAnswerDeclaration,
    TaskAskUser,
    TaskCalculation,
    TaskDirectQuote,
    TaskFinish,
    TaskObservation,
)
from agent_contracts.tasks.outputs import markdown_output
from agent_contracts.tasks.sources import AttachmentSourceBinding
from agent_runtime.errors import ModelInputTooLarge
from agent_runtime.state import RuntimeLimits
from app.application.answers.citations import answer_citations, number_answer_citations
from app.application.answers.evidence import requires_answer_declaration
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.calculator import CalculatorTool
from app.application.tasks.control_tool_specs import TaskAnswerPreparation
from app.application.tasks.models import TaskRoundSnapshot, TaskState
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.ports import TaskAnswerValidatorPort, TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.user import task_result
from app.policies.assistant_output import PublicAssistantOutputError
from tests.unit.tasks.support import (
    CITATION,
    OWNER,
    ScriptModel,
    ScriptResult,
    Tool,
    native_assistant_turn,
    native_tool_turn,
    setup_run,
    source_binding,
    source_result,
    task_answer_turns,
    task_ask_user_turn,
    tool_reply,
)

_ARGUMENTS: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
# 每次仍验证当前观察正文；仅复用固定合同，保留独立嵌套数据和真实来源断言。
_OBSERVATION = TypeAdapter(TaskObservation)
_MODEL_OBSERVATION = TypeAdapter(ModelObservation)


@pytest.mark.parametrize(("text", "valid"), (
    ("见春季.xlsx。[^C1] 见秋季.xlsx。[^EXT]", True),
    ("春季.xlsx 和秋季.xlsx 均有记录。[^EXT][^C1]", True),
    ("记录见秋季.xlsx。[^C1] 另一条见春季.xlsx。[^EXT]", False),
    ("春季.xlsx 中有记录。[^C1] 说明书.pdf 中没有。[^C1]", False),
    ("原表为春季.xlsx。[^C1] 表中附注为“联络表.docx”。[^C1]", True),
    ("原表为春季.xlsx。[^C1] 详情见 `计划.xlsx`。[^C1]", False),
))
def test_table_source_name_is_checked_on_published_passages(text: str, valid: bool) -> None:
    """声明和普通正文共用脚注核对。并列脚注只在本段内共同生效。"""
    rows = tuple(replace(CITATION, citation_id=key, source_ref=key, sheet="记录", row=3,
                         source_label=f"{season}.xlsx", quote=f"{season} 附注 联络表.docx")
                 for key, season in (("C1", "春季"), ("EXT", "秋季")))
    observed = TaskObservation(tool_ref="knowledge.search", status="success", text="检索完成", citations=rows)
    used = tuple(dict.fromkeys(item.reference for item in answer_citations(text)))
    quotes = (TaskDirectQuote(citation_id="C1", text="联络表.docx"),) if "“" in text else ()
    value, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=text, citation_ids=used, direct_quotes=quotes),
        observations=(observed,), is_root=True, knowledge_citation_ids=frozenset(used),
    ))
    if valid:
        # 文件名相符仍不能代替原格坐标核验。
        assert not value and issues[0].code == "table_context_required"
    else:
        assert not value and issues[0].code == "citation_filename_mismatch"
        assert issues[0].field == "answer" and "文件名" in issues[0].message


@pytest.mark.anyio
async def test_declaration_requires_only_evidence_actually_used() -> None:
    """有来源而无计算时仅选来源就能交付，不应要求重复声明或伪造空列表。"""
    model = ScriptModel(native_tool_turn(("knowledge.search", {})),
                        native_tool_turn(("task.prepare_answer", {"citation_ids": ["C1"]})),
                        native_assistant_turn("依据材料给出结论。[^C1]"))
    runner, _, _, _, run = await setup_run(model, tool=Tool(source_result))
    result = await runner.run(run)
    assert result.state is TaskState.COMPLETED and result.result
    assert result.result.citations == (CITATION,) and not result.result.calculations
    assert (result.round.model_calls, result.round.tool_calls) == (3, 2)
    tool = next(item for item in model.requests[1].tools if item.tool_ref == "task.prepare_answer")
    schema = json.loads(tool.parameters_json)
    assert not schema.get("required")
    assert not {"direct_quotes", "checks", "calculations"}.intersection(schema["properties"])
    assert "TaskCalculation" not in tool.parameters_json


@pytest.mark.parametrize(("failed", "declared", "used", "disclosed"), (
    (True, (), (), True),
    (True, ("EXT",), ("EXT",), True),
    (True, ("C1", "EXT"), ("EXT",), True),
    (True, ("C1",), ("C1",), False),
    (True, ("C1", "EXT"), ("C1", "EXT"), False),
    (False, (), (), False),
))
def test_unavailable_knowledge_disclosure_uses_the_delivered_evidence(
    failed: bool, declared: tuple[str, ...], used: tuple[str, ...], disclosed: bool,
) -> None:
    """只用正文实际采用的知识引用抵消检索缺口，外部引用和冗余声明不能隐藏限制。"""
    external = replace(CITATION, citation_id="EXT", source_ref="external", source_version_ref="external_version")
    observations = (
        TaskObservation(tool_ref="knowledge.read", status="success", text="已读原文。", citations=(CITATION,)),
        TaskObservation(tool_ref="external.search", status="success", text="公开来源。", citations=(external,)),
    )
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer="以下说明一般概念。" + "".join(f"[^{reference}]" for reference in used),
                   citation_ids=declared), observations=observations, is_root=True,
        knowledge_unavailable=failed, knowledge_citation_ids=frozenset({"C1"}),
    ))
    assert answer is not None and not issues
    assert ("本次回答未采用知识库资料。" in answer.limitations) is disclosed
    assert tuple(value.citation_id for value in answer.citations) == used


@pytest.mark.parametrize("reading", ("rejected", "empty", "partial_empty", "complete_empty_parts",
                                   "unavailable_tail", "foreign_empty"))
def test_attachment_without_citations_preserves_its_actual_reading_gap(reading: str) -> None:
    """具体失败不重复披露；只有同一选件的成功空窗口完整覆盖原件时，才可确认没有材料。"""
    reference = "01940000-0000-7000-8000-000000000001"
    rejected = TaskObservation(tool_ref="attachment.read", status="rejected", text="编号不在本轮范围。",
        data={"reason_code": "attachment_not_selected", "available_attachments": [{"filename": "乙资料.docx"}]})
    binding = AttachmentSourceBinding(conversation_id="conversation", attachment_ref=reference,
                                      content_digest="a" * 64)
    empty = TaskObservation(tool_ref="attachment.read", status="success", text="当前窗口没有材料。",
        source_bindings=(binding,),
        data={"attachment_ref": reference, "filename": "乙资料.docx"},
        reading_coverage=(ReadingCoverage(reading_ref="empty", total_units=1, start_unit=0, start_character=0,
            end_unit=1, end_character=0, read_characters=0, reached_end=True),))
    observations: tuple[TaskObservation, ...]
    if reading == "rejected":
        observations = (rejected, rejected)
    elif reading in {"partial_empty", "complete_empty_parts"}:
        first = replace(empty, reading_coverage=(replace(empty.reading_coverage[0], total_units=2,
                                                        reached_end=False),))
        last = replace(empty, reading_coverage=(replace(empty.reading_coverage[0], total_units=2,
                                                       start_unit=1, end_unit=2),))
        observations = (first, last) if reading == "complete_empty_parts" else (last,)
    elif reading == "unavailable_tail":
        observations = (replace(empty, status="unavailable", reading_coverage=(
            replace(empty.reading_coverage[0], start_character=100),)),)
    elif reading == "foreign_empty":
        observations = (replace(empty, source_bindings=(replace(binding,
            attachment_ref="01940000-0000-7000-8000-000000000002"),)),)
    else:
        observations = (empty,)
    assert requires_answer_declaration(observations)
    body = ("该文件没有可读取的文字或图像材料。" if reading in {"empty", "complete_empty_parts"}
            else "该文件包含年度经营数据。")
    answer, issues = asyncio.run(validate_task_answer(TaskFinish(answer=body),
        observations=observations, is_root=True, attachment_refs=(reference,)))
    assert answer is not None and not issues and not answer.citations
    if reading in {"empty", "complete_empty_parts"}:
        assert not answer.limitations
    else:
        assert len(answer.limitations) == (2 if reading == "partial_empty" else 1)
        if reading in {"rejected", "unavailable_tail"}:
            assert "乙资料.docx" in answer.limitations[0]
            assert "尚未读到" in answer.limitations[0] or "未取得" in answer.limitations[0]
        elif reading == "partial_empty":
            assert "共 2 个阅读单元" in answer.limitations[0] and "尚未覆盖" in answer.limitations[0]
            assert "未形成基于该附件的结论" in answer.limitations[1]
        else:
            assert "未采用" in answer.limitations[0] and "乙资料.docx" in answer.limitations[0]


@pytest.mark.parametrize("recovered", (False, True))
def test_attachment_read_failure_is_removed_only_by_that_files_success(recovered: bool) -> None:
    """先前成功不能消除后续错号或原件不可读；随后读到同一目标才撤销缺口。"""
    first_ref, second_ref = "01940000-0000-7000-8000-000000000001", "01940000-0000-7000-8000-000000000002"
    source = replace(CITATION, source_ref=first_ref, source_version_ref="a" * 64, source_label="甲资料")
    first = TaskObservation(tool_ref="attachment.read", status="success", text="读取成功", citations=(source,),
        source_bindings=(AttachmentSourceBinding(conversation_id="conversation", attachment_ref=first_ref,
                                                content_digest="a" * 64),),
        reading_coverage=(ReadingCoverage(reading_ref="first", total_units=1, start_unit=0, start_character=0,
            end_unit=1, end_character=0, read_characters=len(source.quote or ""), reached_end=True),))
    failed = TaskObservation(tool_ref="attachment.read", status="unavailable", text="原件不可读。",
        data={"attachment_ref": second_ref, "filename": "乙资料"})
    second = replace(first, citations=(replace(source, citation_id="C2", source_ref=second_ref,
                                               source_version_ref="b" * 64, source_label="乙资料"),),
        source_bindings=(AttachmentSourceBinding(conversation_id="conversation", attachment_ref=second_ref,
                                                content_digest="b" * 64),))
    rejected = TaskObservation(tool_ref="attachment.read", status="rejected", text="编号不在本轮范围。",
        data={"reason_code": "attachment_not_selected", "available_attachments": [{"filename": "乙资料"}]})
    unsubstantiated = replace(second, citations=(), reading_coverage=())
    observations = (second, first, failed, rejected, unsubstantiated, *((second,) if recovered else ()))
    selected = ("C1", "C2") if recovered else ("C1",)
    body = "甲资料的事实。[^C1]" + ("乙资料的事实。[^C2]" if recovered else "")
    answer, issues = asyncio.run(validate_task_answer(TaskFinish(answer=body, citation_ids=selected),
        observations=observations, is_root=True))
    assert answer is not None and not issues
    assert tuple(citation.citation_id for citation in answer.citations) == selected
    assert bool(answer.limitations) is not recovered
    if not recovered:
        assert len(answer.limitations) == 2
        assert all("乙资料" in item for item in answer.limitations)
        assert any("未取得" in item for item in answer.limitations)
        assert any("尚未读到" in item for item in answer.limitations)


@pytest.mark.parametrize(("read_second_page", "read_second_image", "adopted", "remaining"), (
    (False, False, True, "尚未覆盖"), (True, False, True, "图片内容"), (True, True, True, None),
    (True, True, False, "未采用其内容依据"), (True, True, True, "显示文字"),
))
def test_attachment_coverage_keeps_unread_parts_and_images_but_drops_unused_sources(
    read_second_page: bool, read_second_image: bool, adopted: bool, remaining: str | None,
) -> None:
    """引用只保留正文采用的片段，已读取附件的范围与图像缺口仍按原事实披露。"""
    reference, unused_ref = "01940000-0000-7000-8000-000000000001", "01940000-0000-7000-8000-000000000002"
    citation = replace(CITATION, source_ref=reference, source_version_ref="a" * 64, source_label="报告")
    display = replace(citation, citation_id="unverified", quote=None, locator=json.dumps({
        "locator_kind": "attachment", "sheet": "数据", "cell": "A1", "display_status": "unverified"}))
    if remaining == "显示文字":
        citation = replace(display, citation_id=citation.citation_id)
    binding = AttachmentSourceBinding(conversation_id="conversation", attachment_ref=reference, content_digest="a" * 64)
    first = TaskObservation(tool_ref="attachment.read", status="success", text="原文", citations=(citation, display),
        source_bindings=(binding,), data={"page": 1},
        reading_coverage=(ReadingCoverage(reading_ref="report", total_units=3, start_unit=0, start_character=0,
            end_unit=2, end_character=0, read_characters=len(citation.quote or "")),))
    second = replace(first, citations=(replace(citation, citation_id="C2"),),
        data={"page": 3, "images": {"total": 2, "read": 1}},
        reading_coverage=(ReadingCoverage(reading_ref="report", total_units=3, start_unit=2, start_character=0,
            end_unit=3, end_character=0, read_characters=len(citation.quote or ""), reached_end=True),))
    unused = replace(first, citations=(replace(citation, citation_id="unused", source_ref=unused_ref,
                                               source_version_ref="b" * 64, source_label="未采用材料"),),
        source_bindings=(replace(binding, attachment_ref=unused_ref, content_digest="b" * 64),))
    observations = (first, unused, *((second,) if read_second_page else ()),
        *((replace(second, data={"page": 3, "images": {"total": 2, "read": 2}}),) if read_second_image else ()))
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer="所问事实见第一页。" + ("[^C1]" if adopted else ""),
                   citation_ids=("C1", "unused", "unverified") if adopted else ()),
        observations=observations, is_root=True, attachment_refs=(reference, unused_ref)))
    assert answer is not None and not issues and answer.citations == ((citation,) if adopted else ())
    unused_limits = tuple(item for item in answer.limitations if "未采用材料" in item)
    assert len(unused_limits) == 2 and "尚未覆盖" in unused_limits[0]
    assert "未采用其内容依据" in unused_limits[1]
    adopted_limits = tuple(item for item in answer.limitations if item not in unused_limits)
    if remaining is None:
        assert not adopted_limits
    else:
        assert len(adopted_limits) == 1 and remaining in adopted_limits[0]
        if not read_second_page:
            assert "共 3 个工作表" in adopted_limits[0] and "涉及其中" not in adopted_limits[0]


@pytest.mark.parametrize("unknown_reference", ["[^2]", "[^0]", "[^01]"])
def test_markdown_citations_ignore_code_and_escaped_examples(unknown_reference: str) -> None:
    """引用号取真实行内 token，代码、转义及 HTML 属性不会形成来源声明。"""
    text = '结论[^read:2]，`[^9]`，\\[^8]。\r\n\r\n```\r\n[^7]\r\n```\r\n\r\n<a title="[^6]">资料</a>[^read:1]'
    markers = answer_citations(text)
    assert tuple(marker.reference for marker in markers) == ("read:2", "read:1")
    assert number_answer_citations(text, markers, ("read:2", "read:1")) == text.replace(
        "[^read:2]", "[^1]").replace("[^read:1]", "[^2]")
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=f'结论{unknown_reference}', citation_ids=(CITATION.citation_id,)),
        observations=(TaskObservation(tool_ref='knowledge.search', status='success', text='已读取',
                                     citations=(CITATION,)),), is_root=True,
    ))
    assert answer is None
    assert any(issue.field == 'answer' and issue.code == 'citation_unknown' for issue in issues)


def test_unused_optional_passages_are_omitted_from_delivered_answer() -> None:
    """只交付正文实际采用的普通来源，不为多余声明再次生成正文。"""
    body = "标记[^read:2]，归属人[^read:2]，范围[^read:2]"
    sources = tuple(replace(CITATION, citation_id=f"read:{number}", locator=f"片段 {number}")
                    for number in (2, 1, 3))
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=body, citation_ids=tuple(item.citation_id for item in sources)),
        observations=(TaskObservation(tool_ref="knowledge.read", status="success", text="原文", citations=sources),),
        is_root=True,
    ))
    assert answer is not None and not issues
    assert answer.citations == sources[:1]
    assert answer.text == body.replace("[^read:2]", "[^1]")


@pytest.mark.parametrize("body", (
    "无引用标记", "普通链接[^C1](business)", "`[^C1]`", '{"stored_message": 8, "content_available": false}',
))
def test_declared_sources_must_not_all_disappear_from_the_answer(body: str) -> None:
    """有依据的交付须实际采用来源，普通链接、示例和索引文本不能抵消该要求。"""
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=body, citation_ids=("C1",)),
        observations=(TaskObservation(tool_ref="knowledge.read", status="success", text="原文",
                                      citations=(CITATION,)),), is_root=True,
    ))
    assert answer is None
    assert [(issue.code, issue.field) for issue in issues] == [("citation_required", "answer")]


@pytest.mark.parametrize("cited", (False, True))
def test_json_answer_preserves_its_declared_evidence_without_shape_restrictions(cited: bool) -> None:
    """合法 JSON 可直接交付；需要来源时在字符串中保留真实引用，不依赖输出键名。"""
    body = json.dumps({"summary": "甲方案有前置条件。" + ("[^C1]" if cited else "")}, ensure_ascii=False)
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=body, citation_ids=("C1",) if cited else ()),
        observations=(TaskObservation(tool_ref="knowledge.read", status="success", text="原文",
                                      citations=(CITATION,)),) if cited else (), is_root=True,
    ))
    assert answer is not None and not issues
    assert json.loads(answer.text) == {"summary": "甲方案有前置条件。" + ("[^1]" if cited else "")}
    assert answer.citations == ((CITATION,) if cited else ())


@pytest.mark.parametrize("source_kind", ["quote", "unknown", "context", "unsafe"])
def test_unused_declarations_do_not_hide_required_or_invalid_sources(source_kind: str) -> None:
    """收敛不删除直接引文依据，也不能吞掉未读取或不存在的来源问题。"""
    source = replace(CITATION, requires_context=source_kind == "context",
                     quote="api_key=sk-synthetic-secret-value" if source_kind == "unsafe" else CITATION.quote)
    decision = TaskFinish(answer="结论", citation_ids=("missing" if source_kind == "unknown" else "C1",),
        direct_quotes=(TaskDirectQuote(citation_id="C1", text=source.quote or "结论"),)
        if source_kind == "quote" else ())
    answer, issues = asyncio.run(validate_task_answer(decision,
        observations=(TaskObservation(tool_ref="knowledge.read", status="success", text="原文", citations=(source,)),),
        is_root=True))
    assert answer is None
    expected = dict(quote="citation_required", unknown="citation_unknown",
                    context="citation_context_required", unsafe="citation_content_unsafe")[source_kind]
    assert expected in {issue.code for issue in issues}


def test_passage_identities_determine_numbers_and_survive_repeated_use() -> None:
    """来源声明顺序和读取顺序不同仍准确编号，同一片段支撑多项事实时保持相同目标。"""
    sources = tuple(replace(CITATION, citation_id=f"read:{number}", locator=f"片段 {number}")
                    for number in (1, 2, 3))
    body = "- 标记[^read:2]\n- 归属人[^read:1]\n- 范围[^read:1]\n\n> 说明[^read:3]"
    examples = ('\n\n`[^read:1]`，\\[^read:1]，<span title="[^read:1]">资料</span>。'
                '\n\n```\n[^read:1]\n```'
                '\n\n![图示[^read:1]](business)'
                '\n\n普通[^inline](business)，[^unsafe](javascript:example)，'
                '[^reference][business]，[^collapsed][]，[^shortcut]。'
                '\n\n[business]: /business\n[^collapsed]: /collapsed\n[^shortcut]: /shortcut')
    nested = '\n\n> - 外层[^read:3]\n>   - 内层 `[^read:1]` 与真实[^read:1]'
    linked = '\n\n[^标签 [^read:1]](business)'
    expected = ("- 标记[^1]\n- 归属人[^2]\n- 范围[^2]\n\n> 说明[^3]" + examples
                + nested.replace("外层[^read:3]", "外层[^3]").replace("真实[^read:1]", "真实[^2]")
                + linked.replace("[^read:1]", "[^2]"))
    body = (body + examples + nested + linked).replace("\n", "\r\n")
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=body, citation_ids=("read:2", "read:1", "read:3", "read:2")),
        observations=(TaskObservation(tool_ref="knowledge.read", status="success", text="原文", citations=sources),),
        is_root=True,
    ))
    assert not issues and answer is not None
    assert answer.text == expected
    assert tuple(item.citation_id for item in answer.citations) == ("read:2", "read:1", "read:3")
    assert tuple(item.locator for item in answer.citations) == ("片段 2", "片段 1", "片段 3")


@pytest.mark.parametrize("binding", ["complete", "unmarked", "undeclared"])
def test_citation_convergence_keeps_actual_calculation_dependencies(binding: str) -> None:
    """仅剔除无依赖的来源；计算依据须同时在声明和正文中保留。"""
    record = CalculationRecord(calculation_ref="calc_1", value="10", unit="元", citation_ids=("C1",))
    decision = TaskFinish(answer="计算结果为 10 元。" + ("[^C1]" if binding == "complete" else ""),
        citation_ids=("C2",) if binding == "undeclared" else ("C1", "C2"),
        calculations=(TaskCalculation(calculation_ref="calc_1", value="10", unit="元"),))
    answer, issues = asyncio.run(validate_task_answer(decision, observations=(
        TaskObservation(tool_ref="knowledge.read", status="success", text="来源",
                        citations=(CITATION, replace(CITATION, citation_id="C2"))),
        TaskObservation(tool_ref="calculator.compute", status="success", text="计算结果", calculations=(record,)),
    ), is_root=True))
    if binding == "complete":
        assert answer is not None and not issues
        assert answer.citations == (CITATION,) and answer.calculations == decision.calculations
    else:
        assert answer is None
        assert [issue.code for issue in issues] == [
            "citation_required" if binding == "unmarked" else "calculation_citation_missing"]


def test_numbered_citations_reject_markdown_definition_collisions() -> None:
    """编号不能让原来源标记变成普通链接；冲突反馈不改写正文或定义。"""
    body = "事实[^read:1]，另一处事实[^read:1]\n\n[^1]: https://example.org"
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=body, citation_ids=("read:1",)),
        observations=(TaskObservation(tool_ref="knowledge.read", status="success", text="已读取",
                                      citations=(replace(CITATION, citation_id="read:1"),)),), is_root=True,
    ))
    assert answer is None
    assert [(issue.code, issue.field) for issue in issues] == [("citation_conflict", "answer")]
    assert "example.org" not in issues[0].message and "read:1" not in issues[0].message


@pytest.mark.parametrize("origin", ["observation", "definition"])
def test_citation_conflict_locates_the_body_definition_separately_from_source_identity(origin: str) -> None:
    """原文身份冲突和正文脚注定义冲突分别定位，反馈只包含安全的字段与行号。"""
    body = "已核实条件。[^C1]\n\n下一段说明。"
    sources = (CITATION, replace(CITATION, source_ref="other")) if origin == "observation" else (CITATION,)
    if origin == "definition":
        body += "\n\n[^C1]: 另一份不可采用的来源。"
    answer, issues = asyncio.run(validate_task_answer(TaskFinish(answer=body, citation_ids=("C1",)),
        observations=tuple(TaskObservation(tool_ref="archive.read", status="success", text="已读取", citations=(item,))
                           for item in sources),
        is_root=True))
    assert answer is None
    issue, = issues
    assert issue.code == "citation_conflict"
    assert issue.field == ("observations.citations" if origin == "observation" else "answer")
    assert issue.index == (None if origin == "observation" else 4)
    if origin == "definition":
        assert "第 5 行" in issue.message and "另一份" not in issue.message


def test_source_definitions_cannot_erase_the_delivered_citations() -> None:
    """脱敏复现 14 个来源、17 处标记和 14 条定义；删除冲突后仍按原来源顺序编号。"""
    sources = tuple(replace(CITATION, citation_id=f"read:{number}", locator=f"片段 {number}")
                    for number in range(1, 15))
    references = (1, 2, 1, *range(3, 15), 14, 3)
    body = "\n".join(f"- 事实 {index}[^read:{number}]" for index, number in enumerate(references, 1))
    definitions = "\n".join(f"[^read:{number}]: /source-{number}" for number in range(1, 15))
    observations = (TaskObservation(tool_ref="knowledge.read", status="success", text="已读原文",
                                    citations=sources),)
    decision = TaskFinish(answer=f"{body}\n\n{definitions}",
                          citation_ids=tuple(source.citation_id for source in sources))
    answer, issues = asyncio.run(validate_task_answer(decision, observations=observations, is_root=True))
    assert answer is None
    assert [(issue.code, issue.field) for issue in issues] == [("citation_conflict", "answer")]
    answer, issues = asyncio.run(validate_task_answer(replace(decision, answer=body),
                                                      observations=observations, is_root=True))
    assert not issues and answer is not None and answer.citations == sources
    assert answer.text == "\n".join(f"- 事实 {index}[^{number}]" for index, number in enumerate(references, 1))
    assert len(answer_citations(answer.text)) == 17


@pytest.mark.parametrize("successful", [False, True])
def test_rejected_receipt_cannot_supply_or_replace_an_original_citation(successful: bool) -> None:
    """失败观察不能提供出处；先前已有成功原文时也不能以失败观察的同号内容替换。"""
    actual = replace(CITATION, source_label="已读简报", source_ref="original")
    failed = replace(actual, source_label="未读报告", source_ref="other")
    good = TaskObservation(tool_ref="archive.read", status="success", text="已读", citations=(actual,))
    rejected = replace(good, status="rejected", citations=(failed,))
    source = actual if successful else failed
    result, issues = asyncio.run(validate_task_answer(TaskFinish(
        answer=f"签收情况已说明。[^C1]\r\r[^C1]: {source.source_label}（{source.source_ref}）",
        citation_ids=("C1",)), observations=(good, rejected) if successful else (rejected,), is_root=True))
    if successful:
        assert result and not issues and result.text == "签收情况已说明。[^1]" and result.citations == (actual,)
    else:
        assert result is None and any(issue.code == "citation_unknown" for issue in issues)


@pytest.mark.parametrize(("definitions", "valid"), [
    ("[^C1]: 项目简报（rev2025）\n[^C2]: 项目简报（cash2025）", True),
    ("[^C1]: 项目简报（cash2025）", False),
    ("[^C1]: 另一份材料（rev2025）", False),
    ("[^unknown]: 项目简报（rev2025）", False),
    ("[^C1]: 项目简报（rev2025）\n[^C1]: /other", False),
])
def test_only_redundant_authoritative_source_definitions_are_removed(definitions: str, valid: bool) -> None:
    """同名材料按原来源身份区分；只有原正文确实引用且挂牌信息一致的末尾定义可收敛。"""
    a = replace(CITATION, citation_id="C1", source_label="项目简报", source_ref="rev2025")
    b = replace(a, citation_id="C2", source_ref="cash2025")
    body = "报告显示租金增长。[^C1]\n附表已完成核对。[^C2]"
    result, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=body + "\n\n" + definitions, citation_ids=("C2", "C1")),
        observations=(TaskObservation(tool_ref="archive.read", status="success", text="已获取原件", citations=(a, b)),),
        is_root=True))
    if valid:
        assert result and not issues and result.text == "报告显示租金增长。[^2]\n附表已完成核对。[^1]"
        assert result.citations == (b, a)
    else:
        assert result is None and [(i.field, i.code) for i in issues] == [("answer", "citation_conflict")]


@pytest.mark.parametrize(("reference", "definition", "declared"), [
    ("read:1", "[^READ:1]: /source", True),
    ("read:1", "[^read:1]: /first\n[^READ:1]: /second", False),
    ("read: one", "[^read:\n  one]: /source", False),
    ("straße", "[^STRASSE]: /source", True),
])
def test_source_definition_conflicts_use_markdown_label_identity(
    reference: str, definition: str, declared: bool,
) -> None:
    """无正文标记或未选择来源也须核对定义；大小写、折行空白和重复标签沿用解析库规则。"""
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=f"说明。\n\n{definition}", citation_ids=(reference,) if declared else ()),
        observations=(TaskObservation(tool_ref="knowledge.read", status="success", text="已读取",
                                      citations=(replace(CITATION, citation_id=reference),)),), is_root=True,
    ))
    assert answer is None
    assert [(issue.code, issue.field) for issue in issues] == [("citation_conflict", "answer")]


def test_declared_unknown_source_definition_keeps_both_validation_issues() -> None:
    """声明来源也受保护，未知来源问题不能被正文的零引用收敛掩盖。"""
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer="说明。\n\n[^missing]: /source", citation_ids=("missing",)),
        observations=(), is_root=True,
    ))
    assert answer is None
    assert [(issue.code, issue.field) for issue in issues] == [
        ("citation_unknown", "citation_ids"), ("citation_conflict", "answer")]


def test_literal_source_definitions_remain_examples() -> None:
    """代码、转义及普通链接定义不占用来源身份，正文仍只转换真实引用。"""
    body = ("事实[^read:1]\n\n`[^read:1]: /inline`\n\n```markdown\n[^read:1]: /fenced\n```"
            "\n\n\\[^read:1]: /escaped\n\n[普通链接][reference]\n\n[reference]: /source")
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=body, citation_ids=("read:1",)),
        observations=(TaskObservation(tool_ref="knowledge.read", status="success", text="已读取",
                                      citations=(replace(CITATION, citation_id="read:1"),)),), is_root=True,
    ))
    assert not issues and answer is not None
    assert answer.text == body.replace("事实[^read:1]", "事实[^1]")
    assert len(answer.citations) == 1


@pytest.mark.parametrize("literal", [False, True])
def test_literal_citation_syntax_in_direct_quote_is_preserved_in_published_answer(literal: bool) -> None:
    """资料自身含引用语法时用代码保留原句，不能让展示编号转换悄然改变逐字引文。"""
    original = "格式示例[^C1]"
    body = f"`{original}`[^C1]" if literal else original
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=body, citation_ids=("C1",),
                   direct_quotes=(TaskDirectQuote(citation_id="C1", text=original),)),
        observations=(TaskObservation(tool_ref="knowledge.read", status="success", text=original,
                                      citations=(replace(CITATION, quote=original),)),), is_root=True,
    ))
    if literal:
        assert not issues and answer is not None and answer.text == f"`{original}`[^1]"
    else:
        assert answer is None and [issue.code for issue in issues] == ["quote_not_in_answer"]


def test_quoted_passage_uses_its_own_source_marker() -> None:
    """同一回答采用两个片段时，段首提示和另一条事实的标记均不能替代引文后的来源。"""
    original = "核定容量为 18 MWh。"
    sources = (replace(CITATION, citation_id="capacity", quote=original),
               replace(CITATION, citation_id="equipment", quote="设备编号为 K-07。"))
    observation = TaskObservation(tool_ref="knowledge.read", status="success", text="已读取", citations=sources)
    decision = TaskFinish(answer=f"设备编号为 K-07。[^equipment]\n\n原文如下。[^capacity]\n\n> {original}",
                          citation_ids=("capacity", "equipment"),
                          direct_quotes=(TaskDirectQuote(citation_id="capacity", text=original),))

    async def scenario() -> None:
        for body in (decision.answer, f"{original}[^equipment] 编号如下。[^capacity]"):
            answer, issues = await validate_task_answer(
                replace(decision, answer=body), observations=(observation,), is_root=True,
            )
            assert answer is None
            assert [(issue.code, issue.field, issue.index) for issue in issues] == [
                ("citation_required", "direct_quotes", 0),
            ]
        answer, issues = await validate_task_answer(replace(decision, answer=f"> {original}[^equipment] [^capacity]"),
                                                    observations=(observation,), is_root=True)
        assert not issues and answer is not None and answer.text == f"> {original}[^2] [^1]"
        two_paragraphs = f"资料记录如下。\n\n{original}"
        answer, issues = await validate_task_answer(
            TaskFinish(answer=two_paragraphs + "[^capacity]", citation_ids=("capacity",),
                       direct_quotes=(TaskDirectQuote(citation_id="capacity", text=two_paragraphs),)),
            observations=(replace(observation, citations=(replace(sources[0], quote=two_paragraphs),)),), is_root=True,
        )
        assert not issues and answer is not None and answer.text == two_paragraphs + "[^1]"

    asyncio.run(scenario())


def _tool_reply(request: ModelRequest, tool_ref: str) -> str:
    """读取同一原生请求中绑定到目标调用的完整工具反馈。"""
    return next(message.content_text for message in reversed(request.messages)
                if message.role is MessageRole.TOOL and message.tool_ref == tool_ref
                and (tool_ref != "task.prepare_answer" or message.content_text.startswith("{")))


def _final_feedback(request: ModelRequest) -> str | None:
    """读取当前任务最近一次正文核验反馈。"""
    return tool_reply(request, "answer_feedback")


def _generated_body(request: ModelRequest) -> str:
    """被拒的正文保留在私有模型历史，声明参数中不复制答案。"""
    return next(message.content_text for message in reversed(request.messages)
                if message.role is MessageRole.ASSISTANT and message.content_text)


def _assistant_call(request: ModelRequest, tool_ref: str) -> dict[str, JsonValue]:
    """从真实 assistant 批次读取耐久的业务调用参数。"""
    call = next(call for message in request.messages for call in message.tool_calls
                if call.tool_ref == tool_ref)
    return _ARGUMENTS.validate_json(call.arguments_json)


def test_unrelated_search_does_not_force_citations_into_an_inability_answer() -> None:
    """检索返回无关资料时，无法比较的答复不能被迫附带无关引用。"""
    async def scenario() -> None:
        """经过真实搜索与交付链路，保留模型明确选择的空来源集合。"""
        async def source(context: TaskToolContext) -> TaskObservation:
            """返回无关项目的预算，不提供双方方案可比较的条件。"""
            return TaskObservation(tool_ref="knowledge.search", status="success",
                text="另一个项目的物资预算为16000元。",
                citations=(replace(CITATION, quote="另一个项目的物资预算为16000元。"),),
                source_bindings=(source_binding(),))

        decision = TaskFinish(answer="检索未提供双方方案的比较条件，我无法据此比较。", citation_ids=())
        model = ScriptModel(native_tool_turn(("knowledge.search", {"query": "双方方案条件"})),
                            task_answer_turns(decision))
        tool = Tool(source)
        runner, _, _, _, run = await setup_run(model, tool=tool)
        result = await runner.run(run)

        assert result.state is TaskState.COMPLETED
        assert result.result and result.result.text == decision.answer
        assert result.result.citations == ()
        assert result.result.direct_quotes == ()
        assert result.result.calculations == ()
        assert tool.calls == 1
        assert result.round.model_calls == len(model.requests) == 3 and result.round.tool_calls == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("source_space,quote_space,body_space", [
    (" ", " ", " "), ("\u00a0", "\u00a0", "\u00a0"),
    ("\u00a0", " ", " "), (" ", "\u00a0", " "), (" ", " ", "\u00a0"),
    (" ", "\u00a0", "\u00a0"), ("\u00a0", " ", "\u00a0"), ("\u00a0", "\u00a0", " "),
])
@pytest.mark.parametrize("is_root", [True, False])
def test_direct_quote_space_equivalence_preserves_originals(
    source_space: str, quote_space: str, body_space: str, is_root: bool,
) -> None:
    """根任务和委派结果共用限定空格等价；来源、声明和最终正文保留各自原值。"""
    source = replace(CITATION, quote=f"前文。金额为{source_space}10{source_space}元。后文。")
    quotes = (TaskDirectQuote(citation_id="C1", text=f"金额为{quote_space}10{quote_space}元。"),)
    observation = TaskObservation(tool_ref="knowledge.read", status="success", text=source.quote or "",
                                  citations=(source,))
    declaration = TaskAnswerDeclaration(citation_ids=("C1",), direct_quotes=quotes)
    finish = TaskFinish(answer=f"金额为{body_space}10{body_space}元。[^C1]",
                        citation_ids=("C1",), direct_quotes=quotes)

    async def scenario() -> None:
        assert await validate_task_answer(declaration, observations=(observation,),
                                          is_root=is_root) == (None, ())
        answer, issues = await validate_task_answer(finish, observations=(observation,), is_root=is_root)
        assert not issues and answer is not None
        assert answer.text == f"金额为{body_space}10{body_space}元。[^1]"
        assert answer.citations == (source,)
        assert answer.direct_quotes == quotes
        assert observation.citations == (source,) and observation.text == source.quote

    asyncio.run(scenario())


@pytest.mark.parametrize("changed", [
    pytest.param("金额为 11 元。", id="number"),
    pytest.param("金额为 10 元！", id="punctuation"),
    pytest.param("金额为 10 万。", id="text"),
    pytest.param("金额为  10 元。", id="extra-space"),
    pytest.param("金额为10 元。", id="missing-space"),
    pytest.param("金额为 \u00a010 元。", id="extra-nbsp"),
    pytest.param("金额为\n10 元。", id="newline"),
    pytest.param("金额为\t10 元。", id="tab"),
    pytest.param("金额为 \u200b10 元。", id="zero-width"),
    pytest.param("金额为\u202f10 元。", id="narrow-nbsp"),
    pytest.param("金额为\u300010 元。", id="ideographic-space"),
])
@pytest.mark.parametrize("stage", ["source", "answer"])
def test_direct_quote_other_changes_remain_rejected_at_original_index(changed: str, stage: str) -> None:
    """仅一对一空格映射可通过；其他差异仍定位到来源或正文中的第二项引文。"""
    original = "金额为 10 元。"
    source_text = "首项。" + (original if stage == "source" else changed)
    observation = TaskObservation(tool_ref="knowledge.read", status="success", text=source_text,
                                  citations=(replace(CITATION, quote=source_text),))
    decision = TaskFinish(answer="首项。" + (changed if stage == "source" else original) + "[^C1]",
                          citation_ids=("C1",), direct_quotes=(
                              TaskDirectQuote(citation_id="C1", text="首项。"),
                              TaskDirectQuote(citation_id="C1", text=changed),
                          ))
    answer, issues = asyncio.run(validate_task_answer(decision, observations=(observation,), is_root=True))
    assert answer is None
    assert [(issue.code, issue.field, issue.index) for issue in issues] == [
        ("quote_not_in_source" if stage == "source" else "quote_not_in_answer", "direct_quotes", 1),
    ]


@pytest.mark.parametrize("unused", [False, True])
def test_direct_quote_space_equivalence_completes_without_correction(unused: bool) -> None:
    """限定空格差异和普通冗余声明均不触发重写，真实引文与原始声明仍可追溯。"""
    async def scenario() -> None:
        original = "金额为\u00a010\u00a0元。"
        citation = replace(CITATION, quote=original)

        async def source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text=original,
                                   citations=(citation, replace(citation, citation_id="C2")))

        decision = TaskFinish(answer=original + "[^C1]", citation_ids=("C1", "C2") if unused else ("C1",),
                              direct_quotes=(TaskDirectQuote(citation_id="C1", text="金额为 10 元。"),))
        model = ScriptModel(native_tool_turn(("knowledge.search", {})), task_answer_turns(decision))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED
        assert result.round.model_calls == len(model.requests) == 3
        assert result.round.tool_calls == 2
        assert result.result is not None
        assert result.result.text == original + "[^1]"
        assert result.result.citations == (citation,) and result.result.direct_quotes == decision.direct_quotes
        assert _assistant_call(model.requests[-1], "task.prepare_answer")["citation_ids"] == list(decision.citation_ids)
        assert all("output_rejection" not in (step.result_json or "") for step in store.journal[run.task_ref])

    asyncio.run(scenario())


def test_whole_excerpt_requires_one_unambiguous_readable_version() -> None:
    """选择整条不需要重抄。表格、摘要、视觉解释、冲突版本和未读内容均不能借用编号。"""
    selection = TaskAnswerPreparation(citation_ids=("C1",), quotes_only=True)
    original = replace(CITATION, quote="留有  空格和原标点。")
    item = TaskObservation(tool_ref="knowledge.read", status="success", text="", citations=(original,))
    assert selection.declaration((item, item)).direct_quotes == (
        TaskDirectQuote(citation_id="C1", text="留有  空格和原标点。"),)
    for observations in (
        (), (replace(item, status="unavailable"),),
        (replace(item, citations=(replace(original, requires_context=True),)),),
        (replace(item, citations=(replace(original, quote=None, interpretation="识别结果"),)),),
        (replace(item, citations=(replace(original, sheet="清单", row=2),)),),
        (item, replace(item, citations=(replace(original, source_version_ref="other"),))),
        (item, replace(item, citations=(replace(original, quote="其他内容"),))),
    ):
        with pytest.raises(ValueError, match="original_not_available"):
            selection.declaration(observations)


@pytest.mark.anyio
@pytest.mark.parametrize("choice", ["only", "whole", "explain", "mixed", "changed", "other", "missing", "revoked"])
async def test_explicit_originals_reuse_verified_sources(choice: str) -> None:
    """只根据本次明确选择排版。不改正错引，不覆盖其他正文，撤权后禁止交付。"""
    original = "东翼入口净宽 90 厘米。"
    citation = replace(CITATION, quote=original)

    async def source(_: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="knowledge.search", status="success", text=original, citations=(citation,))

    def select(request: ModelRequest) -> ScriptResult:
        spec = next(t for t in request.tools if t.tool_ref == "task.prepare_answer")
        assert "quotes_only" in json.loads(spec.parameters_json)["properties"]
        if choice == "revoked":
            auth.allowed = False
        args: dict[str, JsonValue] = {"direct_quotes": [{
            "citation_id": "C1", "text": original.replace("厘米", "米") if choice == "changed" else original,
        }]}
        if choice != "explain":
            args["quotes_only"] = True
        if choice == "other":
            args["citation_ids"] = ["C1", "C2"]
        if choice in ("whole", "revoked", "missing"):
            args.pop("direct_quotes")
            if choice != "missing":
                args["citation_ids"] = ["C1"]
        call = native_tool_turn(("task.prepare_answer", args))
        return replace(call, message=replace(call.message, content_text="另有说明。")) if choice == "mixed" else call

    answer = original + "[^C1]"
    fallback = (native_assistant_turn(answer) if choice == "explain"
                else task_ask_user_turn(TaskAskUser(question="请确认要使用的原件。")))
    model = ScriptModel(native_tool_turn(("knowledge.search", {})), select, fallback)
    runner, _, auth, _, task = await setup_run(model, tool=Tool(source))
    result = await runner.run(task)
    for t in model.requests[0].tools:
        assert "quotes_only" not in json.loads(t.parameters_json)["properties"]
    if choice in ("only", "whole", "explain"):
        assert result.state is TaskState.COMPLETED and result.result and result.result.citations == (citation,)
        assert result.result.direct_quotes == (TaskDirectQuote(citation_id="C1", text=original),)
        assert result.result.text == (answer.replace("C1", "1") if choice == "explain" else f"- “{original}” [^1]")
        assert len(model.requests) == (3 if choice == "explain" else 2)
    else:
        assert not result.result and result.state in {TaskState.REVOKED, TaskState.WAITING_INPUT}
        if choice != "revoked":
            assert "rejected" in _tool_reply(model.requests[-1], "task.prepare_answer")


@pytest.mark.anyio
@pytest.mark.parametrize("variant", ("selected", "other", "edited"))
async def test_prepared_text_uses_only_the_chosen_original_marker(variant: str) -> None:
    """短标记只替代身份录入，不能扩大已选范围或修补错误的逐字引文。"""
    citation = replace(CITATION, citation_id="observed:1", quote="场馆在周四闭馆。")
    other = replace(citation, citation_id="observed:2", quote="雨天可改期。")

    async def source(_: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="knowledge.search", status="success", text="公告", citations=(citation, other))

    def author(request: ModelRequest) -> ScriptResult:
        view = json.loads(_tool_reply(request, "knowledge.search"))
        chosen, = view["citations"]
        assert chosen["citation_id"] == citation.citation_id and chosen["answer_marker"] == "[^s1.1]"
        marker = chosen["answer_marker"] if variant != "other" else "[^s1.2]"
        content = "场馆在周五闭馆。" if variant == "edited" else chosen["quote"]
        return native_assistant_turn(content + marker)

    model = ScriptModel(native_tool_turn(("knowledge.search", {})),
        native_tool_turn(("task.prepare_answer", {"direct_quotes": [
            {"citation_id": citation.citation_id, "text": citation.quote}]})), author,
        task_ask_user_turn(TaskAskUser(question="请确认参考资料。")))
    runner, _, _, _, task = await setup_run(model, tool=Tool(source))
    run = await runner.run(task)
    if variant == "selected":
        assert run.state is TaskState.COMPLETED and run.result and run.result.citations == (citation,)
        assert run.result.text == "场馆在周四闭馆。[^1]" and len(model.requests) == 3
    else:
        assert run.state is TaskState.WAITING_INPUT and not run.result
        assert ("quote_not_in_answer" if variant == "edited" else "citation_unknown") in (
            _final_feedback(model.requests[-1]) or "")


def test_direct_quote_mismatch_feedback_accepts_original_quote() -> None:
    """首次错误引文不能发布；模型收到原引用反馈后可提交逐字匹配的声明。"""
    async def scenario() -> None:
        """完整工具和模型循环同时校验原引用与答复正文中的声明。"""
        async def source(context: TaskToolContext) -> TaskObservation:
            """原引用限定真实可逐字核验的文字。"""
            return TaskObservation(tool_ref="knowledge.search", status="success", text="原文：金额为 10 元。",
                                   citations=(replace(CITATION, quote="金额为 10 元。"),))
        bad = TaskFinish(answer="原文‘金额为 11 元。’[^C1]", citation_ids=("C1",),
                         direct_quotes=(TaskDirectQuote(citation_id="C1", text="金额为 11 元。"),))
        good = TaskFinish(answer="原文‘金额为 10 元。’[^C1]", citation_ids=("C1",),
                          direct_quotes=(TaskDirectQuote(citation_id="C1", text="金额为 10 元。"),))
        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})), task_answer_turns(bad), task_answer_turns(good),
        )
        runner, _, _, _, run = await setup_run(model, tool=Tool(source))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED
        assert result.round.model_calls == len(model.requests) == 4
        assert result.round.tool_calls == 3
        assert result.result and result.result.direct_quotes == good.direct_quotes
        correction, writing = model.requests[-2:]
        assert _assistant_call(correction, "task.prepare_answer")["direct_quotes"] == [
            {"citation_id": "C1", "text": "金额为 11 元。"},
        ]
        assert "未逐字出现在对应来源原文" in _tool_reply(correction, "task.prepare_answer")
        assert _assistant_call(writing, "task.prepare_answer")["direct_quotes"] == [
            {"citation_id": "C1", "text": "金额为 10 元。"}]
    asyncio.run(scenario())


def test_runtime_feedback_json_locates_only_indented_table_quote() -> None:
    """真实 task.prepare_answer 反馈用索引定位表格引文；修正文排版后可完成。"""
    async def scenario() -> None:
        first = "第一项：已完成。"
        second = "第二项：待复核。"
        table_quote = "项目 计划\n青岚 已纳入\n星桥 待复核"
        indented_table = "\n".join(" " + line for line in table_quote.splitlines())
        source_text = "\n".join((first, second, table_quote))
        bad = TaskFinish(
            answer="\n".join((first, second, indented_table)) + "[^C1]",
            citation_ids=("C1",),
            direct_quotes=(
                TaskDirectQuote(citation_id="C1", text=first),
                TaskDirectQuote(citation_id="C1", text=second),
                TaskDirectQuote(citation_id="C1", text=table_quote),
            ),
        )
        correction_indices: list[int] = []

        async def source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(
                tool_ref="knowledge.search",
                status="success",
                text=source_text,
                citations=(replace(CITATION, quote=source_text),),
            )

        def respond(request: ModelRequest) -> ScriptResult:
            tool_replies = [message for message in request.messages if message.role is MessageRole.TOOL]
            if not any(message.tool_ref == "knowledge.search" for message in tool_replies):
                return native_tool_turn(("knowledge.search", {}))
            finish_feedback = _final_feedback(request)
            if finish_feedback is None:
                return task_answer_turns(bad)

            feedback = json.loads(finish_feedback)
            assert feedback["category"] == "answer_declaration"
            issues = feedback["issues"]
            assert len(issues) == 1
            issue, = issues
            assert issue["code"] == "quote_not_in_answer"
            assert issue["field"] == "direct_quotes"
            index = issue["index"]
            assert index == 2
            correction_indices.append(index)

            failed_call = _assistant_call(request, "task.prepare_answer")
            quotes = failed_call["direct_quotes"]
            assert isinstance(quotes, list)
            quote_record = quotes[index]
            assert isinstance(quote_record, dict)
            quote = quote_record["text"]
            answer = _generated_body(request)
            assert isinstance(quote, str) and isinstance(answer, str)
            assert quote == table_quote and indented_table in answer
            corrected = replace(bad, answer=answer.replace(indented_table, quote))
            return task_answer_turns(corrected)

        model = ScriptModel(respond, respond, respond)
        runner, _, _, _, run = await setup_run(model, tool=Tool(source))
        result = await runner.run(run)

        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.round.model_calls == len(model.requests) == 5
        assert result.round.tool_calls == 3
        assert correction_indices == [2]
        assert result.result.text == "\n".join((first, second, table_quote)) + "[^1]"
        assert result.result.direct_quotes == bad.direct_quotes
        assert all(quote.text in source_text and quote.text in result.result.text
                   for quote in result.result.direct_quotes)

    asyncio.run(scenario())


def test_additional_validator_failure_returns_safe_feedback_before_completion() -> None:
    """扩展校验错误经真实 finish 工具反馈修正，且不回显验证器私有文本。"""
    async def scenario() -> None:
        sensitive = "API_KEY=sk-synthetic-validator-secret-value"
        rejected = TaskFinish(answer="旧答复需要外部核实。")
        corrected = TaskFinish(answer="修正后的答复仍需外部核实。")

        class Validator:
            """首轮拒绝并在模型修正后通过的受控校验端口。"""

            def __init__(self) -> None:
                self.answers: list[str] = []

            async def validate(
                self, answer: TaskAnswer, observations: tuple[TaskObservation, ...],
            ) -> tuple[str, ...]:
                self.answers.append(answer.text)
                return (f"内部校验诊断 {sensitive}",) if len(self.answers) == 1 else ()

        test_validator = Validator()
        validator: TaskAnswerValidatorPort = test_validator

        def respond(request: ModelRequest) -> ScriptResult:
            feedback = _final_feedback(request)
            if feedback is None:
                return task_answer_turns(rejected)

            payload = json.loads(feedback)
            assert payload["category"] == "answer_declaration"
            issues = payload["issues"]
            assert len(issues) == 1
            issue, = issues
            assert issue["code"] == "additional_validation_failed"
            assert issue["field"] == "answer"
            assert issue["index"] is None
            assert isinstance(issue["message"], str) and 0 < len(issue["message"]) <= 512
            assert sensitive not in feedback
            assert _generated_body(request) == rejected.answer
            return task_answer_turns(corrected)

        model = ScriptModel(respond, respond)
        base_runner, store, authorization, clock, run = await setup_run(model)
        runner = TaskRunner(
            store, model, base_runner.tools, authorization, validator=validator, clock=clock,
            model_semaphore=base_runner.model_semaphore,
        )
        result = await runner.run(run)

        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == corrected.answer
        assert test_validator.answers == [rejected.answer, corrected.answer]
        assert result.round.model_calls == len(model.requests) == 2
        assert result.round.tool_calls == 0
        assert sensitive not in json.dumps(asdict(result.result), ensure_ascii=False)
        assert sensitive not in json.dumps(
            [step.model_dump(mode="json") for step in await store.steps(OWNER, run.task_ref)],
            ensure_ascii=False,
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("verbatim", (False, True))
def test_quote_body_mismatch_feedback_preserves_complete_public_decision(verbatim: bool) -> None:
    """来源真实但正文改写标点时，明确定位失败声明，允许自然转述或真正逐字引用。"""
    async def scenario() -> None:
        original = "设备验收通过。发布还需完成权限复核。"

        async def source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text=original,
                                   citations=(replace(CITATION, quote=original),))

        bad = TaskFinish(answer="设备验收通过；发布还需完成权限复核。[^C1]", citation_ids=("C1",),
                         limitations=("未提供复核完成记录。",),
                         direct_quotes=(TaskDirectQuote(citation_id="C1", text=original),))

        corrected = TaskFinish(answer=(original if verbatim else "验收已完成，发布仍取决于权限复核。") + "[^C1]",
            citation_ids=("C1",), limitations=bad.limitations,
            direct_quotes=bad.direct_quotes if verbatim else ())
        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})), task_answer_turns(bad), task_answer_turns(corrected),
        )
        runner, store, _, _, run = await setup_run(model, tool=Tool(source))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.round.model_calls == len(model.requests) == 5 and result.round.tool_calls == 3
        assert bool(result.result.direct_quotes) is verbatim
        assert result.result.text != bad.answer and result.result.citations[0].quote == original
        correction_request = model.requests[-1]
        assert _assistant_call(correction_request, "task.prepare_answer")["limitations"] == list(bad.limitations)
        assert "未逐字出现在 answer 正文" in (_final_feedback(model.requests[-2]) or "")
        previous = json.loads(_final_feedback(correction_request) or "{}")
        assert previous["issues"] == [{"code": "quote_not_in_answer"}]
        assert "next_action" not in previous and "redeclare_with" not in previous
        assert not any(step.error_code for step in await store.steps(OWNER, run.task_ref))
    asyncio.run(scenario())


def test_finish_model_rejects_unbounded_public_result_fields() -> None:
    """当前业务完成结果自身保留公开字段容量。"""
    public = TaskFinish(answer="答复。", citation_ids=(), limitations=(), direct_quotes=(), calculations=())
    with pytest.raises(ValueError):
        replace(public, answer="甲" * 64001)
    with pytest.raises(ValueError):
        replace(public, citation_ids=("甲" * 257,))
    with pytest.raises(ValueError):
        replace(public, limitations=("甲" * 64001,))
    assert replace(CITATION, interpretation="甲" * 16000).interpretation == "甲" * 16000
    with pytest.raises(ValueError):
        replace(CITATION, interpretation="甲" * 16001)


def test_visual_interpretation_is_citable_but_cannot_supply_a_direct_quote() -> None:
    """逐条保存的视觉解读可支持转述，不能冒充图中原文通过逐字引文校验。"""
    source = replace(CITATION, quote=None, interpretation="蓝色柱体高于灰色柱体。")
    observation = TaskObservation(tool_ref="attachment.read", status="success", text="已读取",
                                  citations=(source,))
    finish = TaskFinish(answer="图中蓝色柱体较高。[^C1]", citation_ids=("C1",))
    answer, issues = asyncio.run(validate_task_answer(finish, observations=(observation,), is_root=True))
    assert not issues and answer is not None and answer.citations == (source,)
    invalid = replace(finish, direct_quotes=(TaskDirectQuote(citation_id="C1", text=source.interpretation or ""),))
    answer, issues = asyncio.run(validate_task_answer(invalid, observations=(observation,), is_root=True))
    assert answer is None and "quote_source_unavailable" in {issue.code for issue in issues}
    gap = TaskAnswerDeclaration(citation_ids=("C1",), checks=(AnswerCheck(name="柱体高度", quotes=()),))
    _, issues = asyncio.run(validate_task_answer(gap, observations=(observation,), is_root=True))
    assert [issue.code for issue in issues] == ["check_visual_evidence"]


def test_oversized_native_finish_call_is_not_silently_truncated() -> None:
    """完整 Finish 工具调用超过输入上限时明确停止，不剪掉声明或扩大模型额度。"""
    async def scenario() -> None:
        original = "原" * 16000

        async def source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text=original,
                                   citations=(replace(CITATION, quote=original),))

        bad = TaskFinish(answer="自然综合。[^C1]", citation_ids=("C1",),
            direct_quotes=tuple(TaskDirectQuote(citation_id="C1", text=original) for _ in range(32)))
        def enforce_native_input_limit(request: ModelRequest) -> None:
            payload = json.dumps(asdict(request), ensure_ascii=False, allow_nan=False).encode("utf-8")
            if len(payload) > request.max_input_bytes:
                raise ModelInputTooLarge("model_context_capacity_exhausted")

        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})), task_answer_turns(bad),
            request_validator=enforce_native_input_limit,
        )
        runner, store, _, _, run = await setup_run(model, tool=Tool(source))
        stopped = await runner.run(run)
        assert stopped.state is TaskState.WAITING_INPUT and stopped.reason == "model_input_too_large"
        assert stopped.result is None and stopped.round.model_calls == 2 and stopped.round.tool_calls == 2
        assert len(model.requests) == 2 and len(model.validated_requests) == 3
        oversized = model.validated_requests[-1]
        direct_quotes = _assistant_call(oversized, "task.prepare_answer").get("direct_quotes")
        assert isinstance(direct_quotes, list) and len(direct_quotes) == 32
    asyncio.run(scenario())


@pytest.mark.parametrize("location", ("citation", "quote_reference", "calculation_unit"))
def test_sensitive_public_reference_fields_never_enter_feedback_or_public_result(location: str) -> None:
    """引用标识、直接引用的标识及计算单位均接受安全校验，纠错反馈与公开结果不回显凭据。"""
    async def scenario() -> None:
        secret = "API_KEY=synthetic-test-credential-feedback-invalid"
        bad = TaskFinish(answer="普通答复。", citation_ids=(secret,) if location == "citation" else (),
            direct_quotes=(TaskDirectQuote(citation_id=secret, text="普通答复。"),)
                if location == "quote_reference" else (),
            calculations=(TaskCalculation(calculation_ref="step_calc", value="1", unit=secret),)
                if location == "calculation_unit" else ())
        model = ScriptModel(native_tool_turn(("knowledge.search", {})), task_answer_turns(bad),
                            task_answer_turns(TaskFinish(answer="未取得可采用的资料。")))
        runner, _, _, _, run = await setup_run(model, tool=Tool(source_result))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.round.model_calls == 4 and result.round.tool_calls == 3
        feedback = _tool_reply(model.requests[-2], "task.prepare_answer")
        assert json.loads(feedback)["category"] == "answer_declaration"
        assert secret not in feedback
        assert secret not in json.dumps(asdict(model.requests[-1]), ensure_ascii=False)
        assert secret not in json.dumps(asdict(result.result), ensure_ascii=False)
    asyncio.run(scenario())


@pytest.mark.anyio
async def test_calculation_feedback_can_bind_a_structured_revision_without_repeating_the_tool() -> None:
    """遗漏声明的首稿撤回，按实际记录号补交；改稿没有重算或重用错误正文。"""
    from agent_runtime.native_model import StructuredModelRequest

    def revise(request: ModelRequest) -> ScriptResult:
        assert isinstance(request, StructuredModelRequest) and not request.tools
        receipt = _MODEL_OBSERVATION.validate_json(_tool_reply(request, "calculator.compute"))
        reference = receipt.data["calculation_ref"]
        assert isinstance(reference, str) and reference in request.response_schema_json
        return native_assistant_turn(json.dumps({"answer": "合计为 27。", "calculation_refs": [reference]}))

    model = ScriptModel(native_tool_turn(("calculator.compute", {
        "operation": "multiply", "operands": [{"constant": "3"}, {"constant": "9"}],
    })), native_assistant_turn("合计为 29。"), revise)
    runner, store, _, _, run = await setup_run(model)
    runner.tools = TaskToolBindings((CalculatorTool(),))
    result = await runner.run(store._save_run(run.model_copy(update={"goal": "计算 3 × 9。"})))
    assert result.state is TaskState.COMPLETED
    assert result.result and result.result.text == "合计为 27。"
    assert len(result.result.calculations) == 1 and result.result.calculations[0].value.startswith("27")
    assert (result.round.model_calls, result.round.tool_calls) == (3, 1)


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", ("check", "unknown", "invented"))
async def test_clock_check_rejection_revises_from_the_same_reading(invalid: str) -> None:
    """普通读钟不能拿日期片段代替逐项证明，退回后允许改用同一回执重写正文。"""
    from agent_runtime.native_model import StructuredModelRequest
    from app.application.tasks.calendar_tool import CalendarTaskTool

    readings: list[str] = []

    def invalid_check(request: ModelRequest) -> ScriptResult:
        receipt = _MODEL_OBSERVATION.validate_json(_tool_reply(request, "calendar.query"))
        clock, = receipt.citations
        readings.append(clock.citation_id)
        if invalid == "invented":
            return native_tool_turn(("task.prepare_answer", {
                "citation_ids": [clock.citation_id], "calculations": [{"operands": [{"constant": "2026-12-21"}]}],
            }))
        ref = "not-the-clock" if invalid == "unknown" else clock.citation_id
        return native_tool_turn(("task.prepare_answer", {
            "body_complete": True, "calculations": [], "citation_ids": [ref],
            "checks": [{"name": "当地日期和星期", "quotes": [0]}],
            "direct_quotes": [{"citation_id": ref, "text": "2026-12-21"}],
        }))

    def revise(request: ModelRequest) -> ScriptResult:
        feedback = json.loads(_tool_reply(request, "task.prepare_answer"))
        if invalid == "unknown":
            assert not isinstance(request, StructuredModelRequest)
            assert feedback["issues"][0]["code"] == "citation_unknown"
            return task_answer_turns(TaskFinish(
                answer=f"2026-12-21，星期一。[^{readings[0]}]", citation_ids=tuple(readings),
            ))
        expected = "check_source_missing" if invalid == "check" else "parameter_invalid"
        assert feedback["issues"][0]["code"] == expected
        assert isinstance(request, StructuredModelRequest) and not request.tools
        assert readings[0] in request.response_schema_json
        assert "calculation_refs" not in json.loads(request.response_schema_json)["properties"]
        return native_assistant_turn(json.dumps({
            "answer": "2026-12-21，星期一。", "citation_ids": readings,
        }))

    model = ScriptModel(native_tool_turn(("calendar.query", {
        "action": "today", "timezone": "America/Los_Angeles",
    })), invalid_check, revise)
    runner, store, _, _, run = await setup_run(model)
    runner.tools = TaskToolBindings((CalendarTaskTool(
        display_timezone="Asia/Shanghai", clock=lambda: datetime(2026, 12, 21, 19, 10, tzinfo=UTC),
    ),))
    goal = "请实际调用 calendar.query 查询 America/Los_Angeles 当地的今天是几月几日、星期几？仅报告当地日期和星期。"
    result = await runner.run(store._save_run(run.model_copy(update={"goal": goal})))
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert "2026-12-21，星期一" in result.result.text
    assert [r.citation_id for r in result.result.citations] == readings
    assert (result.round.model_calls, result.round.tool_calls) == ((4, 3) if invalid == "unknown" else (3, 2))
    assert not result.result.calculations


@pytest.mark.anyio
@pytest.mark.parametrize("repair", ("ordinary", "check", "question"))
async def test_retry_clock_after_rejected_check_selects_only_fresh_receipts(repair: str) -> None:
    """前轮被退回的准备动作不覆盖读钟事实，跨日重试只能选择新一轮核实过的时间来源。"""
    from agent_runtime.native_model import StructuredModelRequest
    from app.application.tasks.calendar_tool import CalendarTaskTool

    refs: list[str] = []
    dates = iter((datetime(2026, 12, 21, 19, tzinfo=UTC), datetime(2026, 12, 22, 19, tzinfo=UTC)))

    def read_clock() -> ScriptResult:
        return native_tool_turn(("calendar.query", {"action": "today", "timezone": "America/Los_Angeles"}))

    def submit(request: ModelRequest) -> ScriptResult:
        citation, = _MODEL_OBSERVATION.validate_json(_tool_reply(request, "calendar.query")).citations
        refs.append(citation.citation_id)
        if len(refs) == 2 and repair == "ordinary":
            return native_assistant_turn("今天是 2026-12-21。")
        label = ("America/Los_Angeles 当地的今天是几月几日、星期几？"
                 if len(refs) == 2 and repair == "question" else "当地日期和星期")
        return native_tool_turn(("task.prepare_answer", {
            "body_complete": True, "calculations": [], "citation_ids": [refs[-1]],
            "checks": [{"name": label, "quotes": [0]}],
            "direct_quotes": [{"citation_id": refs[-1], "text": f"2026-12-{20 + len(refs)}"}],
        }))

    def revise(request: ModelRequest) -> ScriptResult:
        assert isinstance(request, StructuredModelRequest) and not request.tools
        assert refs[1] in request.response_schema_json and refs[0] not in request.response_schema_json
        return native_assistant_turn(json.dumps({
            "answer": "2026-12-22，星期二。", "citation_ids": [refs[1]],
        }))

    model = ScriptModel(read_clock(), submit, read_clock(), submit, revise)
    runner, store, _, clock, run = await setup_run(model, limits=RuntimeLimits(model_calls=2))
    runner.tools = TaskToolBindings((CalendarTaskTool(display_timezone="Asia/Shanghai", clock=lambda: next(dates)),))
    goal = "请实际调用 calendar.query 查询 America/Los_Angeles 当地的今天是几月几日、星期几？仅报告当地日期和星期。"
    paused = await runner.run(store._save_run(run.model_copy(update={"goal": goal})))
    assert paused.state is TaskState.WAITING_INPUT and paused.result is None and len(refs) == 1
    continued = await store.control(OWNER, run.task_ref, expected_revision=paused.revision, action="continue",
        now=clock(), new_round=run.round.model_copy(update={"number": 2, "limits": RuntimeLimits()}))
    result = await runner.run(continued)
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert "2026-12-22，星期二" in result.result.text and "2026-12-21" not in result.result.text
    assert [r.citation_id for r in result.result.citations] == [refs[1]]
    assert result.round.model_calls == 3 and result.round.tool_calls == (1 if repair == "ordinary" else 2)


def test_calendar_repair_keeps_the_original_clock_reference() -> None:
    """时区查询可补交本次读数标识，不能丢掉引用或替换成其他日期来源。"""
    from agent_contracts.tasks.models import SourceCitation
    from app.application.answers.evidence import AnswerEvidence

    citation = SourceCitation(citation_id="clock:1", source_ref="system_clock",
        source_version_ref="2026-12-21", locator="America/Los_Angeles", quote="2026-12-21")
    read = TaskObservation(tool_ref="calendar.query", status="success", text="2026-12-21，星期一",
                           citations=(citation,), data={"date": "2026-12-21"})
    reply = AnswerEvidence.read((read,)).receipt_answer()
    assert reply is not None
    raw = '{"answer":"2026-12-21，星期一","citation_ids":["clock:1"]}'
    assert (parsed := reply.read(raw)) and parsed[0].endswith("[^clock:1]") and parsed[1].citation_ids == ("clock:1",)
    assert reply.read(raw.replace('"clock:1"', '')) is None
    assert reply.read(raw.replace('clock:1', 'other')) is None
    assert AnswerEvidence.read((replace(read, tool_ref="plugin.other"),)).receipt_answer() is None
    assert citation.quote
    for body, quoted, valid in (
        ("当地是 2026-12-21，星期一。[^clock:1]", False, True),
        ("当地是 2026-12-21，星期四。[^clock:1]", False, False),
        ("当地是 2026-12-21，星期一[^clock:1]。", True, True),
        ("当地是 2026-12-21，星期四[^clock:1]。", True, False),
        ("2026-12-21[^clock:1]，星期四。", True, False),
        ("星期四，即 **2026-12-21**[^clock:1]。", True, False),
    ):
        direct = (TaskDirectQuote(citation_id=citation.citation_id, text=citation.quote),) if quoted else ()
        candidate = TaskFinish(answer=body, citation_ids=("clock:1",), direct_quotes=direct)
        answer, issues = asyncio.run(validate_task_answer(candidate, observations=(read,), is_root=True))
        assert (answer is not None) == valid, body
        assert any(issue.code == "calendar_mismatch" for issue in issues) != valid, body


def test_short_declaration_rejects_unbound_values_and_cited_sources() -> None:
    """短声明不能编造、重复使用编号，也不适用于需校核原件或披露限制的场合。"""
    from app.application.answers.evidence import AnswerEvidence

    item = TaskObservation(tool_ref="calculator.compute", status="success", text="计算结果",
                           calculations=(CalculationRecord(calculation_ref="entry", value="14", unit="台"),))
    reply = AnswerEvidence.read((item,)).receipt_answer()
    assert reply is not None
    for raw in ('{"answer":"结论","calculation_refs":["missing"]}',
                '{"answer":"结论","calculation_refs":["entry","entry"]}',
                '{"answer":"结论","calculation_refs":["entry"],"value":"18"}',
                '{"answer":"结论","calculation_refs":["entry"],"calculation_refs":[]}'):
        assert reply.read(raw) is None
    assert AnswerEvidence.read((replace(item, required_disclosures=("仅供参考",)),)).receipt_answer() is None
    bound = replace(item.calculations[0], citation_ids=("passage",))
    assert AnswerEvidence.read((replace(item, calculations=(bound,)),)).receipt_answer() is None


@pytest.mark.anyio
async def test_followup_calculation_keeps_local_tool_and_binds_a_bare_decimal_result() -> None:
    model = ScriptModel(native_tool_turn(("calculator.compute", {
        "operation": "add", "operands": [{"constant": "8980"}, {"constant": "89980"}], "decimal_places": 2,
    })), native_assistant_turn("98,960"))
    runner, store, _, _, run = await setup_run(model)
    runner.tools = TaskToolBindings((CalculatorTool(),))
    history = [{"role": "user", "text": "上一个问题"}, {"role": "assistant", "text": "前一答"}]
    run = store._save_run(run.model_copy(update={"goal": "8980+89980",
                                                 "metadata": {**run.metadata, "history": history}}))
    result = await runner.run(run)
    assert "calculator.compute" in {tool.tool_ref for tool in model.requests[0].tools}
    assert result.result and result.result.text == "98,960" and not result.result.limitations
    assert (result.round.model_calls, result.round.tool_calls) == (2, 1)


@pytest.mark.parametrize("wrong", ("value", "unit", "reference"))
def test_calculation_declaration_must_match_real_record(wrong: str) -> None:
    """不存在的引用、不同数值与单位不能通过声明校验；修正额度与引文共用。"""
    async def scenario() -> None:
        """调用真实 Decimal 工具，再根据实际生成 step_ref 声明结果。"""
        def respond(request: ModelRequest) -> ScriptResult:
            finish_feedback = [message for message in request.messages
                               if message.role is MessageRole.TOOL and message.tool_ref == "task.prepare_answer"]
            if not any(message.role is MessageRole.TOOL and message.tool_ref == "calculator.compute"
                       for message in request.messages):
                return native_tool_turn(("calculator.compute", {
                    "operation": "add", "operands": [{"constant": "0.1"}, {"constant": "0.2"}],
                }))
            observation = _MODEL_OBSERVATION.validate_json(
                _tool_reply(request, "calculator.compute"),
            )
            reference = observation.data["calculation_ref"]
            assert isinstance(reference, str)
            corrected = bool(finish_feedback)
            declaration = TaskCalculation(
                calculation_ref=reference if corrected or wrong != "reference" else "missing",
                value="0.3" if corrected or wrong != "value" else "0.4",
                unit="" if corrected or wrong != "unit" else "元",
            )
            return task_answer_turns(TaskFinish(answer="合计为 0.3。", calculations=(declaration,)))

        model = ScriptModel(*(respond for _ in range(3)))
        runner, _, _, _, run = await setup_run(model)
        runner.tools = TaskToolBindings((CalculatorTool(),))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED
        assert result.round.model_calls == len(model.requests) == 4 and result.round.tool_calls == 3
        assert result.result and result.result.calculations[0].value == "0.3"
        feedback = _tool_reply(model.requests[-2], "task.prepare_answer")
        expected = {
            "reference": "计算引用不存在",
            "value": "value 与原计算记录不一致",
            "unit": "unit 与原计算记录不一致",
        }[wrong]
        assert expected in feedback
    asyncio.run(scenario())


@pytest.mark.parametrize("revoke_during_feedback", (False, True))
def test_mixed_quote_and_fact_reference_errors_allow_authorized_real_calculation_after_feedback(
    revoke_during_feedback: bool,
) -> None:
    """一次反馈两类现存问题；后续计算仍受本轮来源授权约束。"""
    async def scenario() -> None:
        originals = ("星桥计划装机容量：12 MW。", "北辰计划装机容量：14 MW。")
        citations = (replace(CITATION, quote=originals[0]),
                     replace(CITATION, citation_id="C2", source_ref="source2", quote=originals[1]))
        bindings = (source_binding("source1"), source_binding("source2"))

        async def source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="\n".join(originals),
                citations=citations, source_bindings=bindings, data={"numeric_facts": [
                    {"fact_ref": "fact_star", "value": "12", "unit": "MW", "citation_id": "C1"},
                    {"fact_ref": "fact_north", "value": "14", "unit": "MW", "citation_id": "C2"},
                ]})

        bad = TaskFinish(answer="星桥为 12 MW，北辰为 14 MW，差额为 2 MW；尚不能确定哪份权威。[^C1][^C2]",
            citation_ids=("C1", "C2"),
            direct_quotes=tuple(TaskDirectQuote(citation_id=item.citation_id, text=text)
                                for item, text in zip(citations, originals, strict=True)),
            calculations=(TaskCalculation(calculation_ref="fact_star", value="12", unit="MW"),
                          TaskCalculation(calculation_ref="fact_north", value="14", unit="MW")))

        def respond(request: ModelRequest) -> ScriptResult:
            tool_replies = [message for message in request.messages if message.role is MessageRole.TOOL]
            reply_refs = {message.tool_ref for message in tool_replies}
            if "knowledge.search" not in reply_refs:
                return native_tool_turn(("knowledge.search", {}))
            if "task.prepare_answer" not in reply_refs:
                return task_answer_turns(bad)
            if "calculator.compute" not in reply_refs:
                failed = _assistant_call(request, "task.prepare_answer")
                direct_quotes = failed.get("direct_quotes")
                calculations = failed.get("calculations")
                assert isinstance(direct_quotes, list) and isinstance(calculations, list)
                assert len(direct_quotes) == len(calculations) == 2
                assert "citation_ids" in failed and "limitations" in failed
                feedback = _tool_reply(request, "task.prepare_answer")
                assert "逐字出现在 answer 正文" not in feedback
                assert feedback.count("计算引用不存在") == 2
                source_observation = _MODEL_OBSERVATION.validate_json(
                    _tool_reply(request, "knowledge.search"),
                )
                assert not source_observation.calculations
                if revoke_during_feedback:
                    authorization.allowed = False
                return native_tool_turn(("calculator.compute", {
                    "operation": "subtract",
                    "operands": [{"fact_ref": "fact_north"}, {"fact_ref": "fact_star"}],
                }))
            observed = _MODEL_OBSERVATION.validate_json(
                _tool_reply(request, "calculator.compute"),
            )
            record, = observed.calculations
            assert record.value == "2.000000" and record.unit == "MW"
            assert set(record.citation_ids) == {"C1", "C2"}
            assert '"source_bindings"' not in _tool_reply(request, "calculator.compute")
            assert {(item.citation_id, item.quote) for item in observed.citations} == {
                (item.citation_id, item.quote) for item in citations}
            return task_answer_turns(TaskFinish(answer=bad.answer, citation_ids=bad.citation_ids,
                calculations=(TaskCalculation(calculation_ref=record.calculation_ref,
                                               value=record.value, unit=record.unit),)))

        class CountedCalculator(CalculatorTool):
            """记录计算器是否产生了实际副作用。"""

            def __init__(self) -> None:
                self.calls = 0

            async def execute(
                self, arguments: dict[str, JsonValue], context: TaskToolContext,
            ) -> TaskObservation:
                self.calls += 1
                return await super().execute(arguments, context)

        calculator = CountedCalculator()
        model = ScriptModel(*(respond for _ in range(4)))
        runner, store, authorization, _, run = await setup_run(model)
        runner.tools = TaskToolBindings((Tool(source), calculator))
        result = await runner.run(run)
        assert result.round.model_calls == len(model.requests) == (3 if revoke_during_feedback else 5)
        assert result.round.deadline_at == run.round.deadline_at
        assert set(authorization.calls[-1]) == set(bindings)
        steps = await store.steps(OWNER, run.task_ref)
        if revoke_during_feedback:
            assert result.state is TaskState.REVOKED and result.result is None
            assert result.round.tool_calls == 2
            assert calculator.calls == 0
        else:
            assert result.state is TaskState.COMPLETED and result.result is not None
            assert result.round.tool_calls == 4
            assert calculator.calls == 1
            calculation_step, = (step for step in steps if step.kind == "tool" and
                                 step.input_json and '"calculator.compute"' in step.input_json)
            assert result.result.calculations[0].calculation_ref == calculation_step.step_ref
            assert result.result.citations == citations and not result.result.direct_quotes
            assert calculation_step.state == "completed"
            assert calculation_step.result_json is not None
            persisted = _OBSERVATION.validate_json(calculation_step.result_json)
            assert set(persisted.source_bindings) == set(bindings)
            persisted_record, = persisted.calculations
            final_calculation, = result.result.calculations
            assert (persisted_record.calculation_ref, persisted_record.value, persisted_record.unit) == (
                final_calculation.calculation_ref, final_calculation.value, final_calculation.unit)
            assert persisted_record.calculation_ref == calculation_step.step_ref
            assert persisted_record.value == "2.000000" and persisted_record.unit == "MW"
            assert set(persisted_record.citation_ids) == {"C1", "C2"}
            assert len(persisted.citations) == len(citations) and set(persisted.citations) == set(citations)
            assert {item.citation_id: item.quote for item in persisted.citations} == dict(
                zip(("C1", "C2"), originals, strict=True))
    asyncio.run(scenario())


def test_many_quote_errors_keep_later_calculation_issue_with_actual_count() -> None:
    """三十二项引文问题不能挤掉计算问题；同类定位合并后仍沿用原反馈容量。"""
    async def scenario() -> None:
        async def source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="原文金额为 10 元。",
                                   citations=(replace(CITATION, quote="原文金额为 10 元。"),))

        bad = TaskFinish(answer="资料记载金额为十元。[^C1]", citation_ids=("C1",),
            direct_quotes=tuple(TaskDirectQuote(citation_id="C1", text="原文金额为 11 元。") for _ in range(32)),
            calculations=(TaskCalculation(calculation_ref="fact_is_not_calculation", value="10", unit="元"),))
        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})), task_answer_turns(bad),
            task_answer_turns(TaskFinish(answer="资料记载金额为十元。[^C1]", citation_ids=("C1",))),
        )
        runner, _, _, _, run = await setup_run(model, tool=Tool(source))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED
        assert result.round.model_calls == 4 and result.round.tool_calls == 3
        feedback_request = model.requests[-2]
        direct_quotes = _assistant_call(feedback_request, "task.prepare_answer").get("direct_quotes")
        assert isinstance(direct_quotes, list) and len(direct_quotes) == 32
        feedback = _tool_reply(feedback_request, "task.prepare_answer")
        assert "32 项" in feedback and "计算引用不存在" in feedback
    asyncio.run(scenario())


def test_identical_invalid_calculation_stops_before_another_model_call() -> None:
    """数值、单位和依赖错误保留完整反馈。不因模型仍有预算重复核验原样提交。"""
    async def scenario() -> None:
        async def source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="原文金额为 10 元。",
                citations=(replace(CITATION, quote="原文金额为 10 元。"),), data={"numeric_facts": [
                    {"fact_ref": "fact_amount", "value": "10", "unit": "元", "citation_id": "C1"}]})

        def respond(request: ModelRequest) -> ScriptResult:
            replies = {message.tool_ref for message in request.messages if message.role is MessageRole.TOOL}
            if "knowledge.search" not in replies:
                return native_tool_turn(("knowledge.search", {}))
            if "calculator.compute" not in replies:
                return native_tool_turn(("calculator.compute", {"operation": "add", "operands": [
                    {"fact_ref": "fact_amount"}, {"fact_ref": "fact_amount"}]}))
            if "task.prepare_answer" in replies:
                feedback = _tool_reply(request, "task.prepare_answer")
                for phrase in ("citation_ids 项不是", "value 与原计算记录不一致",
                               "unit 与原计算记录不一致", "原来源未全部纳入 citation_ids"):
                    assert phrase in feedback
            observation = _MODEL_OBSERVATION.validate_json(
                _tool_reply(request, "calculator.compute"),
            )
            record, = observation.calculations
            return task_answer_turns(TaskFinish(answer="合计 21 万元。[^missing]", citation_ids=("missing",),
                calculations=(TaskCalculation(calculation_ref=record.calculation_ref,
                                               value="21", unit="万元"),)))

        model = ScriptModel(*(respond for _ in range(6)))
        runner, _, _, _, run = await setup_run(model, limits=RuntimeLimits(model_calls=6, tool_calls=6))
        runner.tools = TaskToolBindings((Tool(source), CalculatorTool()))
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.result is None and result.round.model_calls == len(model.requests) == 4
        assert result.round.tool_calls == 4
    asyncio.run(scenario())


@pytest.mark.parametrize("correct", [True, False])
def test_field_feedback_reaches_next_request_and_bounds_same_error(correct: bool) -> None:
    async def scenario() -> None:
        class Query(Tool):
            @property
            def definition(self) -> ToolSpec:
                return replace(super().definition, parameters_json=json.dumps({"type": "object", "allOf": [
                    {"properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}},
                    {"properties": {"limit": {"type": "number", "minimum": 1, "maximum": 20}}}]}))
        tool = Query(source_result)
        model = ScriptModel(*(native_tool_turn(("knowledge.search", {"query": f"查询{index}",
            "limit": 5 if correct and index == 2 else "5"})) for index in range(3)),
            task_answer_turns(TaskFinish(answer="依据资料给出结论。[^C1]", citation_ids=("C1",))))
        runner, _, _, _, run = await setup_run(model, tool=tool)
        await runner.run(run)
        assert json.loads(_tool_reply(model.requests[1], "knowledge.search"))["data"]["argument_issues"] == [{
            "path": ["limit"], "rule": "type", "expected_types": ["integer"], "actual_type": "string",
            "bounds": {"minimum": 1, "maximum": 20}}]
        assert "重复" in _tool_reply(model.requests[2], "knowledge.search")
        assert tool.calls == int(correct)
        if not correct:
            assert len(model.requests) == 3
    asyncio.run(scenario())


def test_invalid_tool_arguments_are_not_dispatched_or_published() -> None:
    """模型提供非法 native 参数时工具不执行，隐藏字段不进入反馈或公开结果。"""
    async def scenario() -> None:
        class CountedCalculator(CalculatorTool):
            """仅当只读目录通过 schema 后才记录实际计算执行。"""

            def __init__(self) -> None:
                self.calls = 0

            async def execute(
                self, arguments: dict[str, JsonValue], context: TaskToolContext,
            ) -> TaskObservation:
                self.calls += 1
                return await super().execute(arguments, context)

        calculator = CountedCalculator()
        model = ScriptModel(
            native_tool_turn(("calculator.compute", {
                "operation": "add", "operands": [{"constant": "1"}, {"constant": "2"}],
                "thinking": "synthetic_hidden_text",
            })),
            task_answer_turns(TaskFinish(answer="该计算请求不符合能力合同。")),
        )
        runner, _, _, _, run = await setup_run(model)
        runner.tools = TaskToolBindings((calculator,))
        finished = await runner.run(run)
        assert finished.state is TaskState.COMPLETED and finished.result is not None
        assert finished.round.model_calls == len(model.requests) == 2
        assert finished.round.tool_calls == 1 and calculator.calls == 0
        assert "参数不符合能力合同" in _tool_reply(model.requests[-1], "calculator.compute")
        assert "synthetic_hidden_text" not in json.dumps(asdict(finished.result), ensure_ascii=False)
        assert "synthetic_hidden_text" not in _tool_reply(model.requests[-1], "calculator.compute")
    asyncio.run(scenario())


@pytest.mark.parametrize(("delegated", "asks_user"), ((False, False), (True, False), (True, True)))
def test_actual_source_disclosure_survives_model_omission_and_reader_synthesis(
    delegated: bool, asks_user: bool,
) -> None:
    """明确来源限制不能被模型省略；reader 追问由根任务读取证据后再交付。"""
    async def scenario() -> None:
        disclosure = "本轮日历结果来自合成开发资料，不是正式市场事实。"

        async def source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="合成日历事实。",
                citations=(CITATION,), limitations=("此前检索不足。",),
                required_disclosures=(disclosure,))

        def respond(request: ModelRequest) -> ScriptResult:
            called = {call.tool_ref for message in request.messages for call in message.tool_calls}
            if request.trace_id.startswith("child_"):
                if "knowledge.search" not in called:
                    return native_tool_turn(("knowledge.search", {}))
                if asks_user:
                    return task_ask_user_turn(TaskAskUser(question="请提供明确日期范围。"))
                return task_answer_turns(TaskFinish(answer="已综合资料。[^C1]", citation_ids=("C1",)))
            if delegated:
                if "agent.delegate" not in called:
                    return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "核对日期资料"}))
                if "agent.wait" not in called:
                    delegate_result = next(message for message in request.messages
                        if message.role is MessageRole.TOOL and message.tool_ref == "agent.delegate")
                    child_ref = json.loads(delegate_result.content_text)["job_ref"]
                    return native_tool_turn(("agent.wait", {"job_ref": child_ref}))
                if "knowledge.search" not in called:
                    return native_tool_turn(("knowledge.search", {}))
                return task_answer_turns(TaskFinish(answer="已完成整体综合。[^C1]", citation_ids=("C1",)))
            if "knowledge.search" not in called:
                return native_tool_turn(("knowledge.search", {}))
            if asks_user:
                return task_ask_user_turn(TaskAskUser(question="请提供明确日期范围。"))
            return task_answer_turns(TaskFinish(answer="已综合资料。[^C1]", citation_ids=("C1",)))

        model = ScriptModel(*(respond for _ in range(8)))
        runner, _, _, _, run = await setup_run(model, tool=Tool(source))
        finished = await runner.run(run)
        if not delegated and asks_user:
            assert finished.state is TaskState.WAITING_INPUT and finished.question == "请提供明确日期范围。"
            return
        assert finished.state is TaskState.COMPLETED and finished.result
        assert finished.result.limitations == (disclosure,)
        assert finished.result.citations == (CITATION,)
    asyncio.run(scenario())


def test_required_disclosures_accumulate_across_legal_observations() -> None:
    """多次合法读取的必要限制全部交付，重复事实仅保留一次。"""
    first = tuple(f"来源 {index} 仅覆盖已读取窗口。" for index in range(32))
    last = "后续来源的显示文字尚未核实。"
    observations = (
        TaskObservation(tool_ref="knowledge.read", status="success", text="第一组材料。",
                        required_disclosures=first),
        TaskObservation(tool_ref="knowledge.read", status="success", text="第二组材料。",
                        required_disclosures=(first[0], last)),
    )
    answer, issues = asyncio.run(validate_task_answer(TaskFinish(answer="结论限于已读取的材料。"),
        observations=observations, is_root=True))
    assert answer is not None and not issues
    assert answer.limitations == (*first, last)


def test_verified_technical_quote_keeps_original_bytes_without_source_wrapper() -> None:
    """合法技术原文中的路径与地址逐字保留，引用不要求旧枚举编号或强制原文包装。"""
    async def scenario() -> None:
        """观察经正常来源采用后，正文自由组织且直接引文对应原片段。"""
        original = "文档入口 https://example.org/manual；配置路径 /opt/example/config.toml；模块 src/example.py。"

        async def source(context: TaskToolContext) -> TaskObservation:
            """这里只提供已授权材料里的合成技术说明，不声称它是当前宿主配置。"""
            return TaskObservation(tool_ref="knowledge.search", status="success", text=original,
                                   citations=(replace(CITATION, quote=original),))

        answer = TaskFinish(answer=f"材料说明了以下入口：{original} 可据此核对配置说明。[^C1]", citation_ids=("C1",),
                            direct_quotes=(TaskDirectQuote(citation_id="C1", text=original),))
        model = ScriptModel(native_tool_turn(("knowledge.search", {})), task_answer_turns(answer))
        runner, _, _, _, run = await setup_run(model, tool=Tool(source))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED
        assert result.round.model_calls == 3 and result.round.tool_calls == 2
        assert result.result and result.result.text == f"材料说明了以下入口：{original} 可据此核对配置说明。[^1]"
        assert result.result.citations[0].quote == original and result.result.direct_quotes == answer.direct_quotes
    asyncio.run(scenario())


def test_cross_field_credential_shape_is_rejected_before_public_result() -> None:
    """分散到正文和限制说明的凭据赋值同样受保护，不靠字段分割绕过采纳前校验。"""
    async def scenario() -> None:
        """先生成跨字段形态，随后修正；私有轮次保留响应，公开结果与反馈拒绝泄露。"""
        credential_example = "abcdefghijklmnopqrstuvwxyz123456"
        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})),
            task_answer_turns(TaskFinish(answer="业务信息api_", limitations=("key=" + credential_example,))),
            task_answer_turns(TaskFinish(answer="只提供业务结论。")),
        )
        runner, _, _, _, run = await setup_run(model, tool=Tool(source_result))
        result = await runner.run(run)
        assert result.result and result.result.text == "只提供业务结论。"
        assert result.round.model_calls == 5 and result.round.tool_calls == 3
        feedback = _final_feedback(model.requests[-2])
        assert feedback is not None
        assert json.loads(feedback)["category"] == "output_security"
        assert json.loads(feedback)["issues"] == [{"code": "internal_fragment", "scope": "answer_content",
                                                  "rule_id": "credential_assignment", "match_count": 1}]
        assert credential_example not in feedback
        previous = _final_feedback(model.requests[-1])
        assert previous and credential_example not in previous and "next_action" not in previous
        assert json.loads(previous)["issues"] == [{"code": "internal_fragment"}]
        assert credential_example not in json.dumps(asdict(result.result), ensure_ascii=False)
    asyncio.run(scenario())


@pytest.mark.parametrize("placement", ("label_description", "between_options", "question_option", "option_identity"))
def test_question_payload_rejects_credentials_before_waiting(placement: str) -> None:
    """问题及选项共同构成公开正文，隐藏选项身份不能掩盖拆分凭据。"""
    async def scenario() -> None:
        tail = "abcdefghijklmnopqrstuvwxyz123456"
        question = "请选择处理范围："
        options: list[JsonValue]
        if placement == "label_description":
            options = [{"option_id": "choice", "label": "sk-", "description": tail}]
        elif placement == "between_options":
            options = [{"option_id": "first", "label": "sk-"}, {"option_id": "second", "label": tail}]
        elif placement == "question_option":
            question = "请选择：sk-"
            options = [{"option_id": "choice", "label": tail}]
        else:
            options = [{"option_id": "sk-" + tail, "label": "继续"}]
        safe = "请说明需要比较的资料范围。"
        model = ScriptModel(native_tool_turn(("task.ask_user", {"question": question, "options": options})),
                            task_ask_user_turn(TaskAskUser(question=safe)))
        runner, _, _, _, run = await setup_run(model)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.question == safe and result.question_options == ()
        feedback = _tool_reply(model.requests[-1], "task.ask_user")
        rejection = json.loads(feedback)
        if placement == "option_identity":
            assert rejection["category"] == "parameters"
            assert rejection["issues"] == [{"code": "parameter_invalid", "field": "options.0"}]
        else:
            assert rejection["category"] == "output_security"
            assert rejection["issues"] == [{"code": "internal_fragment", "scope": "question_content",
                                             "rule_id": "provider_key", "match_count": 1}]
        assert tail not in feedback
    asyncio.run(scenario())


@pytest.mark.parametrize("split", ("answer_disclosure", "limitation_disclosure"))
def test_source_disclosure_cannot_complete_a_credential_in_the_answer(split: str) -> None:
    """最终采用同时检查正文、模型限制及来源必要限制，来源字段不形成拆分凭据缺口。"""
    secret = "synthetic-test-" + "abcdefgh123456" * 2
    decision = TaskFinish(answer="业务api_" if split == "answer_disclosure" else "公开业务结论。",
                          limitations=() if split == "answer_disclosure" else ("api_",))
    observation = TaskObservation(tool_ref="knowledge.read", status="success", text="业务材料",
                                  required_disclosures=("key=" + secret,))
    with pytest.raises(PublicAssistantOutputError) as caught:
        asyncio.run(validate_task_answer(decision, observations=(observation,), is_root=True))
    assert caught.value.field_name == "answer_content"
    assert caught.value.rule_id == "credential_assignment" and caught.value.match_count == 1
    assert secret not in str(caught.value)


@pytest.mark.parametrize("split", (False, True))
def test_unsafe_required_disclosure_stops_before_rewriting_the_body(split: bool) -> None:
    """来源自身的必要披露不安全时，准备阶段指出来源原因并终止无进展修正。"""
    async def scenario() -> None:
        secret = "synthetic-test-" + "abcdefgh123456" * 2

        async def source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="业务资料",
                required_disclosures=("api_", "key=" + secret) if split else ("api_key=" + secret,))

        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
                            *(task_answer_turns(TaskFinish(answer="尚未生成的正文。"))[0] for _ in range(3)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source))
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.result is None and result.round.model_calls == result.round.tool_calls == 4
        receipts = [json.loads(step.result_json) for step in store.journal[run.task_ref]
                    if step.kind == "tool" and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        assert [item["data"]["output_rejection"]["consecutive_count"] for item in receipts] == [1, 2, 3]
        for receipt in receipts:
            rejection = receipt["data"]["output_rejection"]
            assert rejection["category"] == "output_security"
            assert rejection["issues"][0]["rule_id"] == "credential_assignment"
            assert rejection["issues"][0]["field"].startswith("source_disclosure")
            assert "重写正文" in receipt["text"] and "不能修复" in receipt["text"]
        assert secret not in json.dumps(receipts, ensure_ascii=False)

    asyncio.run(scenario())


@pytest.mark.parametrize("selection", ("replacement", "window"))
def test_card_safety_checks_only_the_actual_public_selection(selection: str) -> None:
    """同引用旧版本和展示窗口外的卡片不进入公开答案；选中版本保留原顺序与限制提示。"""
    old = DisplayArtifact(card_ref="card_original", title="公开标题", text="内部提示词：隐藏值。")
    visible = ((replace(old, text="公开业务结果。"),) if selection == "replacement" else tuple(
        DisplayArtifact(card_ref=f"card_{index}", title="公开标题", text="公开业务结果。")
        for index in range(TASK_POLICY.result_cards)))
    answer, issues = asyncio.run(validate_task_answer(TaskFinish(answer="已提供业务结果。"),
        observations=(TaskObservation(tool_ref="catalog.list", status="success", text="业务结果",
                                      artifacts=(old, *visible)),), is_root=True))
    assert answer is not None and not issues
    assert tuple(card["card_ref"] for card in answer.cards) == tuple(card.card_ref for card in visible)
    assert all(card["text"] == "公开业务结果。" for card in answer.cards)
    assert answer.limitations == (() if selection == "replacement" else (
        f"仅展示 {TASK_POLICY.result_cards} 张结果卡片。",))


@pytest.mark.parametrize("surface", ("title", "action", "environment"))
def test_unsafe_tool_card_reports_source_feedback_instead_of_runtime_failure(surface: str) -> None:
    """卡片 Schema 的安全异常恢复为来源反馈，正文改写不能绕过固定工具卡片。"""
    async def scenario() -> None:
        secret = "synthetic-test-" + "abcdefgh123456" * 2
        artifact = (DisplayArtifact(card_ref="card_example", title="公开标题", text="https://example.invalid/document")
                    if surface == "environment" else
                    DisplayArtifact(card_ref="card_example", title="api_", text="key=" + secret)
                    if surface == "title" else DisplayArtifact(
                        card_ref="card_example", title="公开标题", text="公开正文",
                        actions=(DisplaySuggestion(action_ref="action_safe", label="按钮", description="说明",
                                                   submit_text="补充问题"),
                                 DisplaySuggestion(action_ref="action_split", label="api_", description="key=" + secret,
                                                   submit_text="补充问题"))))

        async def source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="业务资料",
                                   artifacts=(artifact,))

        model = ScriptModel(native_tool_turn(("knowledge.search", {})),
            *(task_answer_turns(TaskFinish(answer=f"第 {index} 次公开业务说明。")) for index in range(3)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source))
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
        assert result.result is None
        receipts = [json.loads(step.result_json) for step in store.journal[run.task_ref]
                    if step.kind == "validation" and step.result_json
                    and json.loads(step.result_json).get("status") == "rejected"]
        assert [item["data"]["output_rejection"]["consecutive_count"] for item in receipts] == [1, 2, 3]
        for receipt in receipts:
            rejection = receipt["data"]["output_rejection"]
            assert rejection["category"] == "output_security"
            assert rejection["issues"][0]["field"] == (
                "cards.0.text" if surface == "environment" else
                "cards.0.card_content" if surface == "title" else "cards.0.actions.1.action_content")
            if surface == "environment":
                assert rejection["issues"][0]["code"] == "environment_ref"
                assert "rule_id" not in rejection["issues"][0] and rejection["security_counts"] == {}
            else:
                assert rejection["issues"][0]["rule_id"] == "credential_assignment"
            assert "重写正文不会改变卡片内容" in receipt["text"]
        assert secret not in json.dumps(receipts, ensure_ascii=False)

    asyncio.run(scenario())


def test_authorized_source_does_not_exempt_public_credential_protection() -> None:
    """读取授权不能让含凭据的引用摘录进入公开结果，安全规则独立于引文逐字一致性。"""
    async def scenario() -> None:
        """模型仅引用来源编号也必须校验结果即将公开的原摘录。"""
        async def source(context: TaskToolContext) -> TaskObservation:
            """合成凭据只作为测试资料观察，不能被公开引用投影直接带出。"""
            return TaskObservation(tool_ref="knowledge.search", status="success", text="合成资料含敏感字段。",
                citations=(CITATION, replace(CITATION, citation_id="C2", quote="api_key=sk-synthetic-secret-value")))

        finish = TaskFinish(answer="材料有相关说明。[^C1][^C2]", citation_ids=("C1", "C2"))
        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})), task_answer_turns(finish), task_answer_turns(finish),
        )
        runner, _, _, _, run = await setup_run(
            model, tool=Tool(source), limits=RuntimeLimits(model_calls=3, tool_calls=3),
        )
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.result is None
        assert result.round.model_calls == len(model.requests) == 3 and result.round.tool_calls == 3
        assert result.reason == "model_calls_exhausted"
        feedback = _tool_reply(model.requests[-1], "task.prepare_answer")
        assert "所选引用包含不应公开" in feedback and "sk-synthetic-secret-value" not in feedback
        issue = json.loads(feedback)["issues"][0]
        assert (issue["field"], issue["index"], issue["rule_id"], issue["match_count"]) == (
            "citation_ids", 1, "provider_key", 1)
    asyncio.run(scenario())


def test_many_unsafe_sources_keep_their_complete_match_count() -> None:
    """大量安全来源问题保留各自身份、位置和完整计数，不因跨过普通反馈条数改变语义。"""
    count, per_source = 37, 1777
    citations = tuple(replace(CITATION, citation_id=f"unsafe:{index}", locator=f"片段 {index}",
                              quote="<think>x\n" * per_source)
                      for index in range(count))
    answer, issues = asyncio.run(validate_task_answer(
        TaskAnswerDeclaration(citation_ids=tuple(item.citation_id for item in citations)),
        observations=(TaskObservation(tool_ref="knowledge.read", status="success", text="资料",
                                      citations=citations),), is_root=True))
    assert answer is None and len(issues) == count
    assert [(issue.code, issue.field, issue.index, issue.rule_id, issue.match_count)
            for issue in issues] == [
        ("citation_content_unsafe", "citation_ids", index, "reasoning", per_source) for index in range(count)]
    assert len({issue.source_identity for issue in issues}) == count
    assert all(issue.source_identity is not None for issue in issues)
    assert sum(issue.match_count or 0 for issue in issues) == count * per_source == 65749


def test_navigation_citation_requires_the_original_read_before_answer_adoption() -> None:
    """定位命中不是完整证据；原文阅读形成的新引用可以正常采用。"""
    located = replace(CITATION, quote=None, requires_context=True)
    read = replace(CITATION, citation_id="read:1", requires_context=False)
    for selected, expected in ((located, "citation_context_required"), (read, None)):
        answer, issues = asyncio.run(validate_task_answer(
            TaskFinish(answer=f"原文结论[^{selected.citation_id}]", citation_ids=(selected.citation_id,)),
            observations=(TaskObservation(tool_ref="knowledge.search", status="success",
                                          text="定位命中", citations=(located,)),
                          TaskObservation(tool_ref="knowledge.read", status="success", text="原文", citations=(read,))),
            is_root=True,
        ))
        assert (answer is not None) == (expected is None)
        assert tuple(issue.code for issue in issues) == (() if expected is None else (expected,))


@pytest.mark.parametrize("surface", (
    "answer", "limitations", "combined", "direct_quotes", "quote_ref", "calculations", "interpretation", "safe",
))
def test_stored_result_projection_applies_current_public_text_policy(surface: str) -> None:
    """序列化旧结果按当前公开边界核验；安全记录及独立声明保持原值，无需数据库准备。"""
    private = "私有提示词：synthetic。"
    answer = TaskAnswer(outputs=(markdown_output("公开术语：system prompt。"),), limitations=("资料范围有限。",),
        direct_quotes=(TaskDirectQuote(citation_id="source:1", text="文档说明"),),
        calculations=(TaskCalculation(calculation_ref="calc:1", value="12.3", unit="万元"),))
    if surface == "answer":
        answer = replace(answer, outputs=(markdown_output(private),))
    elif surface == "limitations":
        answer = replace(answer, limitations=(private,))
    elif surface == "combined":
        answer = replace(answer, outputs=(markdown_output("api_"),), limitations=("key=synthetic12345678901234567890",))
    elif surface == "direct_quotes":
        answer = replace(answer, direct_quotes=(TaskDirectQuote(citation_id="source:1", text=private),))
    elif surface == "quote_ref":
        answer = replace(answer, direct_quotes=(TaskDirectQuote(
            citation_id="sk-synthetic-credential-never-public", text="文档说明"),))
    elif surface == "calculations":
        answer = replace(answer, calculations=(TaskCalculation(calculation_ref="calc:1", value="12.3", unit=private),))
    elif surface == "interpretation":
        answer = replace(answer, citations=(replace(CITATION, quote=None, interpretation=private),))
    snapshot = TaskRoundSnapshot(task_ref="task_stored_policy", round_number=1, revision=3,
        state=TaskState.COMPLETED, updated_at=datetime(2026, 11, 2, tzinfo=UTC), result=answer)
    restored = TaskRoundSnapshot.model_validate_json(snapshot.model_dump_json())
    if surface == "safe":
        result = task_result(restored)
        assert result.text == answer.text and result.limitations == list(answer.limitations)
        assert result.direct_quotes == list(answer.direct_quotes) and result.calculations == list(answer.calculations)
    else:
        with pytest.raises(ValidationError) as caught:
            task_result(restored)
        cause = caught.value.errors(include_input=False, include_url=False)[0].get("ctx", {}).get("error")
        assert isinstance(cause, PublicAssistantOutputError)
        assert cause.rule_id == ("credential_assignment" if surface == "combined"
                                else "provider_key" if surface == "quote_ref" else "private_prompt")
        assert private not in str(cause)
    assert restored.result == answer


def test_paraphrase_can_redeclare_after_a_rejected_literal_quote() -> None:
    """转述必须重新声明，保留有效来源。曾经被退回的引文不能随正文静默交付。"""
    async def source(context: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="knowledge.search", status="success", text="开会地点为银杏厅。",
                               citations=(replace(CITATION, quote="开会地点为银杏厅。"),))

    async def scenario() -> None:
        answer = TaskFinish(answer="会议在银杏厅举行。[^C1]", citation_ids=("C1",),
                            limitations=("以下只转述核对到的地点。",))
        wrong = replace(answer, limitations=(),
                        direct_quotes=(TaskDirectQuote(citation_id="C1", text="开会地点为银杏厅。"),))
        model = ScriptModel(
            native_tool_turn(("knowledge.search", {})), task_answer_turns(wrong), task_answer_turns(answer),
        )
        runner, _, _, _, run = await setup_run(model, tool=Tool(source))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        rejected = _final_feedback(model.requests[-2])
        assert rejected is not None
        feedback = json.loads(rejected)
        assert feedback["issues"][0]["code"] == "quote_not_in_answer"
        assert feedback["redeclare_with"] == "task.prepare_answer"
        assert "direct_quotes" in feedback["next_action"] and "quotes_only" in feedback["next_action"]
        assert result.result.direct_quotes == ()
        offered = {tool.tool_ref: json.loads(tool.parameters_json) for tool in model.requests[-2].tools}
        schema = offered["task.prepare_answer"]
        assert "quotes_only" in schema["properties"]
        assert schema["properties"]["citation_ids"]["items"]["enum"] == ["C1"]
        assert schema["$defs"]["TaskDirectQuote"]["properties"]["citation_id"]["enum"] == ["C1"]
        assert "calculations" not in schema["properties"]
        assert len(model.requests) == 5
        assert result.round.tool_calls == 3

    asyncio.run(scenario())


@pytest.mark.anyio
async def test_check_correction_can_keep_an_unsupported_item_without_inventing_a_quote() -> None:
    """错绑被拒后继续开放逐项修订，用现有空引文保留缺项。"""
    line = "东库容量为7升。"
    citation = replace(CITATION, quote=line, space_ref="vault")

    async def search(_: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="knowledge.search", status="success", text=line, citations=(citation,))

    def submit(indices: list[JsonValue]) -> ModelTurn:
        return native_tool_turn(("task.prepare_answer", {
            "direct_quotes": [{"citation_id": "C1", "text": line}],
            "checks": [{"name": "容量", "quotes": [0]}, {"name": "库存", "quotes": indices}],
        }))

    model = ScriptModel(native_tool_turn(("knowledge.search", {})), submit([0]), submit([]))
    runner, store, _, _, run = await setup_run(model, tool=Tool(search), limits=RuntimeLimits(model_calls=3))
    result = await runner.run(store._save_run(run.model_copy(update={
        "goal": "请核实东库的容量和库存。", "metadata": {**run.metadata, "space_ref": "vault"},
    })))
    repair = model.requests[2]
    assert "check_source_missing" in repair.messages[-1].content_text
    assert any(t.tool_ref == "task.prepare_answer" for t in repair.tools)
    assert result.state is TaskState.WAITING_INPUT and result.reason == "evidence_incomplete" and result.result
    assert line in result.result.text and "尚未核实库存" in result.result.text
    assert result.result.citations == (citation,)


@pytest.mark.anyio
@pytest.mark.parametrize("wrong", [False, True])
@pytest.mark.parametrize("outside", [False, True])
async def test_revise_rejected_check_uses_only_the_real_search_and_revalidates_the_selection(
    wrong: bool, outside: bool,
) -> None:
    """用户问句不能当原文字段。修订时必须由模型重新选取陈述，错配的值仍被拦截。"""
    query, line = "东库的容量是多少升？", "东库的容量为7升。"
    citation = replace(CITATION, quote=line, space_ref="vault")

    async def search(_: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="knowledge.search", status="success", text=line, citations=(citation,))

    def revise(request: ModelRequest) -> ScriptResult:
        assert any(t.tool_ref == "task.prepare_answer" for t in request.tools)
        expected = "check_outside_request" if outside else "check_source_missing"
        assert expected in request.messages[-1].content_text
        return native_tool_turn(("task.prepare_answer", {
            "direct_quotes": [{"citation_id": "C1", "text": line.replace("7", "9") if wrong else line}],
            "checks": [{"name": "容量", "quotes": [0]}],
        }))

    proposal = native_tool_turn(("task.prepare_answer", {
        "direct_quotes": [{"citation_id": "C1", "text": line}],
        "checks": [{"name": "西库" if outside else query, "quotes": [0]}],
    }))
    model = ScriptModel(native_tool_turn(("knowledge.search", {})), proposal, revise)
    runner, store, _, _, run = await setup_run(model, tool=Tool(search), limits=RuntimeLimits(model_calls=3))
    result = await runner.run(store._save_run(run.model_copy(update={
        "goal": query, "metadata": {**run.metadata, "space_ref": "vault"},
    })))
    assert len(model.requests) == 3
    if wrong:
        assert result.state is not TaskState.COMPLETED and not result.result
    else:
        assert result.state is TaskState.COMPLETED and result.result
        assert line in result.result.text and result.result.citations == (citation,)
