"""引用阅读投影保留原证据，验证结构化摘录及同文件不同构建的准确关联。"""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal

import pytest
from pydantic import ValidationError

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
from agent_contracts.knowledge.evidence import ByteRangeV1, EvidenceBundle, EvidenceLocatorV1, GroundedGenerationInputV1
from agent_contracts.knowledge.reauthorization import (
    KnowledgeAclPolicyIdentityV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
    KnowledgeReauthorizationResultV1,
    KnowledgeReauthorizationStatus,
    KnowledgeReauthorizedEvidenceV1,
)
from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from agent_contracts.tasks.models import SourceCitation as TaskSourceCitation
from agent_contracts.tasks.models import TaskAnswer, TaskFinish, TaskObservation
from agent_contracts.tasks.outputs import DocumentOutput, DocumentReference, OutputAddress, markdown_output
from agent_contracts.tasks.sources import EvidenceSourceBinding
from app.application.answers.citations import quote_body
from app.application.answers.table_evidence import TableSelection, selected_cells
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.exports import export_output
from app.application.tasks.models import TaskRoundSnapshot, TaskState
from app.application.tasks.user import task_result
from app.policies.assistant_output import PublicAssistantOutputError
from app.schemas.citations import SourceCitation
from app.schemas.tasks import TaskResultData
from business_workbench.citations import present_citations, present_task_result
from knowledge_base.application.agent_tools.evidence import search_evidence_observation
from knowledge_base.application.query.facts import SourceNumericExtractorV1
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _Query
from tests.unit.knowledge_base.agent_tools.reading_support import _ReadingWorld, _setup
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _row


def _ref(number: int) -> str:
    """生成稳定合同身份，测试不查询真实资料。"""
    return f"01940000-0000-7000-8000-{number:012d}"


def _stored_source_result(source: TaskSourceCitation) -> TaskResultData:
    """恢复旧答案的持久字节后走真实结果投影，不复用生成时的安全结论。"""
    snapshot = TaskRoundSnapshot(task_ref="task_old", round_number=1, revision=1, state=TaskState.COMPLETED,
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        result=TaskAnswer(outputs=(markdown_output("已保存的正文。"),), citations=(source,)))
    return task_result(TaskRoundSnapshot.model_validate_json(snapshot.model_dump_json()))


def _search_observation(raw: str, *, material_kind: Literal["prose", "table"] = "table",
                        requires_context: bool = False) -> TaskObservation:
    """用完整原证据和独立授权绑定调用实际检索投影，保留原数值提取路径。"""
    query = _Query(change_before_write=False)
    material = query.materials[0]
    item = replace(query.evidence[0], content=raw, content_digest="sha256:" + sha256(raw.encode()).hexdigest(),
                   material_kind=material_kind, requires_context=requires_context,
                   locator=EvidenceLocatorV1({"locator_kind": "canonical_node", "node_ordinal": 1,
                       "node_path": ("document", "table-000001" if material_kind == "table" else "text-000001"),
                       "byte_range": ByteRangeV1(0, len(raw.encode()))}))
    bundle = EvidenceBundle("sha256:" + "a" * 64, (item,), 200)
    allowed = KnowledgeReauthorizationResultV1(KnowledgeReauthorizationStatus.ALLOWED, _ref(1), _ref(6), 1,
        _NOW, _NOW + timedelta(seconds=30), (material,), (KnowledgeReauthorizedEvidenceV1(
            material, item.evidence_unit_ref, "sha256:" + "b" * 64, item.content_digest,
            ByteRangeV1(0, len(raw.encode()))),), (), None)
    numbers = SourceNumericExtractorV1().extract(bundle, native_sources={
        item.material_ref: ("sha256:" + "a" * 64, "xlsx" if material_kind == "table" else "text_pdf")})
    return search_evidence_observation(bundle, GroundedGenerationInputV1("核对原材料", bundle, numbers), allowed,
        KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"), "step")


def test_preview_prefers_relevant_paragraph_before_truncation() -> None:
    """文档标题与正文分段时，用问题中的普通词选择原文，平分保持原有顺序。"""
    from agent_contracts.knowledge.evidence import Evidence
    from knowledge_base.application.agent_tools.evidence import _preview_order

    base = _Query(change_before_write=False).evidence[0]

    def paragraph(raw: str) -> Evidence:
        return replace(base, content=raw, content_digest="sha256:" + sha256(raw.encode()).hexdigest(),
                       material_kind="prose", locator=EvidenceLocatorV1({"locator_kind": "canonical_node",
                           "node_ordinal": 1, "node_path": ("document", "text-000001"),
                           "byte_range": ByteRangeV1(0, len(raw.encode()))}))

    items = (paragraph("水泵设备手册 DOC-A127"), paragraph("安全说明。"),
             paragraph("维护前需关闭主电源。"), paragraph("更换密封圈的检修周期为六个月。"))
    ordered = _preview_order(items, "请问 DOC-A127 中密封圈的检修周期？")
    assert ordered == (items[3], *items[:3])
    assert _preview_order(items, "查不到的内容") == items


@pytest.mark.parametrize(("question", "expected_row"), [
    ("工单123456，东侧位置", 3), ("工单123456的负责人", 3), ("工单123456789的负责人", 2), ("查询00123456", 4),
    ("查 zx-4", 5), ("123456.2", 2), ("123456-7", 2), ("谁负责", 2), ("2026-11-19", 2),
])
def test_limited_table_preview_uses_entire_cell_and_keeps_its_binding(question: str, expected_row: int) -> None:
    """截断后保留原行、原证据和原引用，不将表头、短前缀或数字类型当作命中。"""
    query = _Query(change_before_write=False)
    material = query.materials[0]
    evidence = []
    bindings = []
    for row, ticket in enumerate(("123456789", "123456", "00123456", "ZX-4", "123456"), 2):
        raw = table_row_bytes_v1({
            "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "a" * 64,
            "sheet": "工单", "sheet_ordinal": 1, "row_start": row, "row_end": row,
            "column_start": 1, "column_end": 2,
            "headers": [["A1", "123456", None, "builtin:0", False, 1, 1],
                        ["B1", "位置", None, "builtin:0", False, 1, 1]],
            "cells": [[f"A{row}", ticket, None, "builtin:0", False, 1, 1],
                      [f"B{row}", "东侧" if row == 3 else "西侧", None, "builtin:0", False, 1, 1]],
        })
        span = ByteRangeV1(0, len(raw))
        item = replace(query.evidence[0], content=raw.decode(), content_digest="sha256:" + sha256(raw).hexdigest(),
            evidence_unit_ref=_ref(50 + row), citation_id=f"CIT-{row-1:02}", evidence_fact_refs=(f"f{row}",),
            material_kind="table", locator=EvidenceLocatorV1({"locator_kind": "canonical_node",
                "node_ordinal": row, "node_path": ("document", f"table-{row:06}"), "byte_range": span}))
        evidence.append(item)
        bindings.append(KnowledgeReauthorizedEvidenceV1(
            material, item.evidence_unit_ref, "sha256:" + "b" * 64, item.content_digest, span))
    bundle = EvidenceBundle("sha256:" + "a" * 64, tuple(evidence), 1000)
    allowed = KnowledgeReauthorizationResultV1(KnowledgeReauthorizationStatus.ALLOWED, _ref(1), _ref(6), 1,
        _NOW, _NOW + timedelta(seconds=30), (material,), tuple(bindings), (), None)
    scope = KnowledgeScopeV1(KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance")
    generation = GroundedGenerationInputV1(question, bundle, ())
    result = search_evidence_observation(bundle, generation, allowed, scope, "search", per_source_limit=1)
    citation, = result.citations
    assert citation.row == expected_row and citation.content_digest == evidence[expected_row-2].content_digest
    assert _ref(50 + expected_row) in str(result.source_bindings)
    full = search_evidence_observation(bundle, generation, allowed, scope, "search")
    assert full.citations[0].row == 2
    views = full.data["evidence_views"]
    assert isinstance(views, list)
    assert all(isinstance(v, dict) and v["row_cells"] and "matched_cell" not in v for v in views)
    assert all(full.citations[i].quote and v["citation_id"] == full.citations[i].citation_id
               for i, v in enumerate(views) if isinstance(v, dict))


@pytest.mark.parametrize("kind", ["complete", "budget", "fragment"])
def test_search_table_excerpt_keeps_complete_reading_and_original_numeric_positions(kind: str) -> None:
    """表格完整解码后才交付摘录；超预算或缺上下文时只给位置，不发布未展示数值。"""
    raw = table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "a" * 64,
        "sheet": "计划", "sheet_ordinal": 2, "row_start": 11, "row_end": 11,
        "column_start": 1, "column_end": 2, "headers": [],
        "cells": [["A11", " " * 17000 + "说明" if kind == "budget" else "完成原文预览",
                   None, "builtin:0", False, 1, 1], ["B11", "120", "120", "builtin:0", False, 1, 1]],
    }).decode()
    if kind == "fragment":
        raw = raw[30:80]
    observed = _search_observation(raw, requires_context=kind == "fragment")
    citation, = observed.citations
    assert citation.content_digest == "sha256:" + sha256(raw.encode()).hexdigest()
    views = observed.data["evidence_views"]
    assert isinstance(views, list)
    view, = views
    assert isinstance(view, dict)
    assert view["included_characters"] == len(citation.quote or "")
    if kind == "complete":
        assert citation.quote == "计划，第 11—11 行\nA11 · 完成原文预览\nB11 · 120"
        assert not citation.requires_context and view["omitted_characters"] == 0
        assert (citation.sheet, citation.row) == ("计划", 11)
        facts = observed.data["numeric_facts"]
        assert isinstance(facts, list)
        fact, = facts
        assert isinstance(fact, dict)
        assert isinstance(fact["value_start_byte"], int) and isinstance(fact["value_end_byte"], int)
        assert raw.encode()[fact["value_start_byte"]:fact["value_end_byte"]] == b"120"
    else:
        assert citation.requires_context and citation.quote is None
        assert isinstance(view["omitted_characters"], int)
        assert view["omitted_characters"] > 0 and observed.data["numeric_facts"] == []


@pytest.mark.parametrize("location", ["sheet", "headers", "cells", "safe"])
def test_answer_checks_readable_table_excerpt_without_rewriting_source(location: str) -> None:
    """表格在实际生产者解码，最终可读正文的安全核验覆盖工作表、参考格和原单元格。"""
    credential = "Bearer\n" + "a1" * 12
    value = "场馆租金\n按原币种列示" if location == "safe" else credential
    raw = table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "a" * 64,
        "sheet": value if location == "sheet" else "计划", "sheet_ordinal": 1,
        "row_start": 2, "row_end": 2, "column_start": 1, "column_end": 1,
        "headers": [["A1", value, None, "builtin:0", False, 1, 1]] if location == "headers" else [],
        "cells": [["A2", "业务正文" if location in {"sheet", "headers"} else value,
                   None, "builtin:0", False, 1, 1]],
    }).decode()
    observed = _search_observation(raw)
    source, = observed.citations
    quotes = selected_cells((TableSelection(source.citation_id, ("A2",)),), (observed,)) if location == "safe" else ()
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer=quote_body(quotes) if quotes else "资料结论[^step:1]",
                   citation_ids=(source.citation_id,), direct_quotes=quotes),
        observations=(observed,), is_root=True, user_statements=(value,) if quotes else (),
    ))
    if location == "safe":
        assert not issues and answer is not None and answer.citations == (source,)
        assert _stored_source_result(source).citations[0].quote == source.quote
        assert value in (source.quote or "")
    else:
        assert credential in (source.quote or "")
        assert answer is None and len(issues) == 1
        assert (issues[0].field, issues[0].index, issues[0].rule_id) == ("citation_ids", 0, "bearer_token")
        assert credential not in issues[0].message
        with pytest.raises(ValidationError) as rejected:
            _stored_source_result(source)
        cause = rejected.value.errors(include_input=False)[0]["ctx"]["error"]
        assert isinstance(cause, PublicAssistantOutputError) and cause.rule_id == "bearer_token"
    assert source.content_digest == "sha256:" + sha256(raw.encode()).hexdigest()


@pytest.mark.parametrize("text", ['{"cells": 120}', '{"cells": 业务字段示例。'])
def test_plain_search_json_keeps_its_text_and_numeric_semantics(text: str) -> None:
    """正文类型由材料记录提供，形似行编码的JSON和说明文字仍是原文。"""
    observed = _search_observation(text, material_kind="prose")
    citation, = observed.citations
    assert citation.quote == _stored_source_result(citation).citations[0].quote == text
    facts = observed.data["numeric_facts"]
    assert isinstance(facts, list)
    values = []
    for fact in facts:
        assert isinstance(fact, dict)
        values.append(fact["value"])
    assert values == (["120"] if "120" in text else [])


@pytest.mark.parametrize("location", ["part", "source_part", "sheet", "browser_json", "safe", "hidden", "invalid_json"])
def test_answer_checks_displayed_locator_without_rewriting_source(location: str) -> None:
    """定位只解码实际展示的自由文本；展示检查不要求完整 Origin 身份，损坏结构沿用展示降级。"""
    credential = '密钥:"' + "a1" * 12 + '"'
    origin = {
        "part": "attachments/budget.xlsx", "source_part": "word/document.xml", "sheet": "预算",
        "reference_ordinal": 24, "row_start": 2, "row_end": 5, "column_start": 1, "column_end": 27,
    }
    origin[location if location in {"part", "source_part", "sheet"} else "sheet"] = (
        '预算（"年度调整"）' if location == "safe" else credential)
    if location == "hidden":
        origin["column_start"] = 0
    locator = json.dumps({"locator_kind": "canonical_node", "node_ordinal": 8, "embedded_workbook": origin},
                         ensure_ascii=False, separators=(",", ":"))
    if location == "browser_json":
        # JSON.parse 沿用最后的重复键，也接受无关数字溢出；两者不应跳过仍会展示的原文字段。
        locator = locator.replace('"sheet":', '"sheet":"先前值","sheet":').replace(
            '"node_ordinal":8', '"node_ordinal":8,"ignored":1e400')
    elif location == "invalid_json":
        locator = locator.replace('"node_ordinal":8', '"node_ordinal":8,"ignored":NaN')
    source = TaskSourceCitation(citation_id="step:1", source_ref=_ref(2), source_version_ref=_ref(3),
        space_ref=_ref(1), locator=locator, quote="原文资料。")
    answer, issues = asyncio.run(validate_task_answer(
        TaskFinish(answer="资料结论[^step:1]", citation_ids=(source.citation_id,)),
        observations=(TaskObservation(tool_ref="knowledge.read", status="success", text="已读取",
                                      citations=(source,)),),
        is_root=True,
    ))
    if location in {"safe", "hidden", "invalid_json"}:
        assert not issues and answer is not None and answer.citations == (source,)
        assert _stored_source_result(source).citations[0].locator == locator
    else:
        assert answer is None and len(issues) == 1
        assert (issues[0].field, issues[0].index, issues[0].rule_id) == ("citation_ids", 0, "credential_assignment")
        assert credential not in issues[0].message
        assert issues[0].risk_counts == {"credential_assignment": 1}
        with pytest.raises(ValidationError) as rejected:
            _stored_source_result(source)
        cause = rejected.value.errors(include_input=False)[0]["ctx"]["error"]
        assert isinstance(cause, PublicAssistantOutputError) and cause.rule_id == "credential_assignment"
    assert source.locator == locator


def test_each_observation_preserves_its_own_build_version() -> None:
    """同文件同资料版本可引用不同构建；不能用当前活动版本覆盖原观察的版本。"""
    scope = KnowledgeScopeV1(
        KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "organization", use_context="general_assistance"
    )
    target = KnowledgeHistoricalEvidenceBindingV1(
        KnowledgeHistoricalMaterialBindingV1(_ref(2), _ref(3), _ref(4),
            KnowledgeAclPolicyIdentityV1(_ref(5), 1, "sha256:" + "a" * 64)),
        1, "CIT-01", _ref(6), "sha256:" + "b" * 64,
    )
    first = SourceCitation(citation_id="first:1", source_ref=_ref(2), source_version_ref=_ref(3),
                           space_ref=_ref(1), locator="第 2 页", quote="原文")
    citations = [first, first.model_copy(update={"citation_id": "second:1"}),
                 first.model_copy(update={"citation_id": "historical"})]
    bindings = {step: (EvidenceSourceBinding.from_group(KnowledgeDependencyGroupV1(
        scope, _ref(1), _ref(version), 1, (target,))),) for step, version in (("first", 7), ("second", 8))}
    readings = present_citations(citations, bindings)
    assert [item.knowledge_version_ref for item in readings] == [_ref(7), _ref(8), None]


def test_output_preview_and_file_share_evidence_without_renumbering() -> None:
    first = TaskSourceCitation(citation_id="first:1", source_ref="attachment", source_version_ref="version",
        source_label="简报原件", locator='{"locator_kind":"attachment","page":2}')
    second = replace(first, citation_id="second:1", locator='{"locator_kind":"attachment","page":18}')
    note = markdown_output("附言中的字面编号[^1]。")
    document = markdown_output("\ufeff# 核查报告\n\n采用第二处原文。[^2]  \n", title="核查报告")
    assert isinstance(document, DocumentOutput)
    document = replace(document, citation_ids=(second.citation_id,), limitation_indexes=(2, 1))
    reference = DocumentReference(kind="document_reference", output_ref="reference", title="原报告",
        source=OutputAddress(task_ref="original", round_number=1, output_ref="document"))
    answer = TaskAnswer(outputs=(note, document, reference), citations=(first, second),
                        limitations=("未采用的限制", "限于已披露材料", "尚未核验实物"))
    snapshot = TaskRoundSnapshot(task_ref="task_outputs", round_number=2, revision=2, state=TaskState.COMPLETED,
        updated_at=datetime(2026, 1, 1, tzinfo=UTC), result=answer)
    projected = present_task_result(task_result(snapshot), {}).model_dump(mode="json")
    assert projected["output_evidence"] == {
        note.output_ref: {"citation_numbers": [], "limitation_indexes": []},
        document.output_ref: {"citation_numbers": [2], "limitation_indexes": [1, 2]},
    }
    assert export_output(note, answer, "md").content == "附言中的字面编号[^1]。".encode()
    assert export_output(document, answer, "md").content == (
        "\ufeff# 核查报告\n\n采用第二处原文。[^2]  \n\n\n[^2]: 简报原件 · 第 18 页"
        "\n\n## 限制说明\n\n- 限于已披露材料\n- 尚未核验实物"
    ).encode()
    standalone = snapshot.model_copy(update={"result": replace(answer, outputs=(note, reference))})
    assert present_task_result(task_result(standalone), {}).model_dump(mode="json")["output_evidence"] == {
        note.output_ref: {"citation_numbers": [1, 2], "limitation_indexes": [0, 1, 2]},
    }


@pytest.mark.parametrize("continuation", ["完整原单元格" * 40, '{"cells": 业务系统字段示例，并非表格编码。'])
def test_xlsx_character_continuation_preserves_readable_text(continuation: str) -> None:
    """全文窗口展示真实可读文字，跨窗续读和原引用保持一致。"""
    async def scenario() -> None:
        prefix = "计划，第 1—1 行\nA1 · "
        cell_text = "甲" * (100 - len(prefix)) + continuation
        raw = table_row_bytes_v1({
            "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "4" * 64,
            "sheet": "计划", "sheet_ordinal": 1, "row_start": 1, "row_end": 1,
            "column_start": 1, "column_end": 1, "headers": [],
            "cells": [["A1", cell_text, None, "builtin:0", False, 1, 1]],
        }).decode()
        world = _ReadingWorld(nodes=1, bodies=(raw,))
        original = world.materials[0]
        value = original.to_object()
        material, document = value["material"], value["document"]
        assert isinstance(material, dict) and isinstance(document, dict)
        identity = document["source_identity"]
        assert isinstance(identity, dict)
        material["material_kind"] = "table"
        identity["media_type"] = "xlsx"
        world.materials[0] = _row(original.record_kind, original.record_ref, value)
        tool, context, _runtime = _setup(world)
        first = await tool.execute({"character_limit": 100}, context)
        assert first.status == "success" and first.citations
        cursor = first.data["next"]
        assert isinstance(cursor, dict) and cursor["character_offset"] == 100
        second_context = replace(context, step_ref="step_rest", observations=(first,))
        second = await tool.execute({**cursor, "character_limit": 16000}, second_context)
        assert second.status == "success" and second.citations
        assert json.loads(second.citations[0].locator)["locator_kind"] == "canonical_node"
        expected = prefix + cell_text
        assert (first.citations[0].quote or "") + (second.citations[0].quote or "") == expected
        for step, observed in ((context.step_ref, first), (second_context.step_ref, second)):
            reading, = present_citations(
                [SourceCitation.model_validate(item) for item in observed.citations], {step: observed.source_bindings}
            )
            assert _stored_source_result(observed.citations[0]).citations[0].quote == observed.citations[0].quote
            assert reading.knowledge_version_ref == _ref(2)

    asyncio.run(scenario())
