"""同一条读取回执的行、列、值和坐标。"""

import json
from dataclasses import replace

import pytest
from pydantic import JsonValue

from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from agent_contracts.knowledge.table_reading import parsed_table_row_reading_v1
from agent_contracts.tasks.models import TaskFinish, TaskObservation
from agent_contracts.tasks.sources import EvidenceSourceBinding
from app.application.answers.citations import quote_body
from app.application.answers.table_evidence import TableSelection, read_rows, selected_cells
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.models import TaskState
from app.application.tasks.ports import TaskToolContext
from tests.unit.knowledge_base.agent_tools.query_support import _dependency_group, _Query
from tests.unit.knowledge_base.agent_tools.reading_support import _setup, _workbook
from tests.unit.tasks.support import CITATION, ScriptModel, Tool, native_tool_turn, setup_run


def _frame(*, unit: str = "厘米", merged: bool = False) -> dict[str, object]:
    return {
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "4" * 64,
        "sheet_ordinal": 1, "column_start": 1, "column_end": 3,
        "sheet": "测站", "row_start": 7, "row_end": 7,
        "headers": [[f"{letter}2", title, None, "General", False, 1, 1]
                    for letter, title in zip("ABC", ("编号", "宽度", "高度"), strict=True)],
        "cells": [["A7", "YS-51", None, "General", False, 1, 1],
                  ["B7", "20" + unit, None, "General", False, 1, 1],
                  ["C7", "20" + unit, None, "General", False, 1, 2 if merged else 1]],
    }


def _record(*, merged: bool = False, frame: dict[str, object] | None = None,
            ref: str = "C1", row: int = 7) -> TaskObservation:
    reading = parsed_table_row_reading_v1(frame or _frame(merged=merged))
    query = _Query(change_before_write=False)
    group = _dependency_group(query)
    source = query.evidence[0]
    cell_ranges: list[JsonValue] = [list(item) for item in reading.cell_text_ranges] if reading.single_row else []
    data: dict[str, JsonValue] = {"evidence_views": [
        {"citation_id": ref, "row_cells": cell_ranges, "omitted_characters": 0}]}
    citation = replace(CITATION, citation_id=ref, quote=reading.text, sheet="测站", row=row, source_label="样本.xlsx",
        space_ref=group.space_ref, source_ref=source.source_ref, source_version_ref=source.source_version_ref,
        content_digest=source.content_digest, locator=json.dumps(source.locator.to_object()))
    return TaskObservation(tool_ref="knowledge.search", status="success", text="测站记录", citations=(citation,),
                           data=data, source_bindings=(EvidenceSourceBinding.from_group(group),))


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ("knowledge.search", "knowledge.read"))
async def test_verified_row_excludes_the_equal_value_in_another_column(tool: str) -> None:
    if tool == "knowledge.read":
        reader, context, _ = _setup(_workbook([table_row_bytes_v1(_frame())]))
        item = await reader.execute({}, context)
    else:
        item = _record()
    observed = (item,)
    ref = item.citations[0].citation_id
    chosen = selected_cells((TableSelection(ref, ("A7", "C7")),), observed)
    assert [q.text for q in chosen] == ["A2 · 编号", "A7 · YS-51", "C2 · 高度", "C7 · 20厘米"]
    finish = TaskFinish(answer=quote_body(chosen), citation_ids=(ref,), direct_quotes=chosen)
    result, issues = await validate_task_answer(finish, observations=observed, user_statements=("请查 YS-51 的高度。",),
                                                is_root=True)
    assert result and not issues and result.partial_reason is None
    assert result.direct_quotes == chosen and "B7" not in result.text and "[^1]" in result.text
    subset, issues = await validate_task_answer(finish, observations=observed, user_statements=("YS-51 的读数",),
                                                is_root=True)
    assert subset and not issues and subset.partial_reason == "evidence_incomplete"
    assert subset.direct_quotes == chosen and "B7" not in subset.text
    assert "B2" in subset.text and "C2" in subset.text
    all_cells = selected_cells((TableSelection(ref, ("A7", "B7", "C7")),), observed)
    whole, issues = await validate_task_answer(
        replace(finish, answer=quote_body(all_cells), direct_quotes=all_cells),
        observations=observed, user_statements=("YS-51 的读数",), is_root=True)
    assert whole and not issues and whole.partial_reason == subset.partial_reason
    for field, bad in (("field", "YS-51 的宽度"), ("field", "YS-51 的 B7"), ("field", "YS-51 的 B2"),
                       ("subject", "YS-512 的高度"), ("unit", "YS-51 的高度多少克")):
        value, issues = await validate_task_answer(finish, observations=observed, user_statements=(bad,), is_root=True)
        assert not value and issues[0].code == f"table_{field}_mismatch"
    value, issues = await validate_task_answer(replace(finish, answer="另一个测站。\n\n" + finish.answer),
        observations=observed, is_root=True, user_statements=("YS-51 的高度",))
    assert not value and issues[0].code == "table_statement_unbound"


@pytest.mark.parametrize("cell", ["C2", "C6", "C8", "D7", "A7", ""])
def test_cell_coordinates_cannot_cross_records_or_be_used_twice(cell: str) -> None:
    with pytest.raises(ValueError, match="invalid_table"):
        selected_cells((TableSelection("C1", ("A7", cell)),), (_record(),))


def test_cell_selection_refuses_changed_incomplete_or_merged_sources() -> None:
    read = _record()
    citation, = read.citations
    moved = replace(read, citations=(replace(citation, source_version_ref="other"),))
    for records in ((read, moved), (_record(merged=True),), (replace(read, data={}),),
                    (replace(read, source_bindings=()),),
                    (replace(read, citations=(replace(citation, quote="截断"),)),)):
        assert not read_rows(records).get("C1")
        with pytest.raises(ValueError, match="invalid_table"):
            selected_cells((TableSelection("C1", ("A7", "C7")),), records)


@pytest.mark.anyio
async def test_agent_chooses_the_row_and_host_resolves_exact_cells_in_one_step() -> None:
    async def read(_: TaskToolContext) -> TaskObservation:
        return _record()

    model = ScriptModel(native_tool_turn(("knowledge.search", {})),
                        native_tool_turn(("task.prepare_answer", {
                            "rows": [{"citation_id": "C1", "cells": ["A7", "C7"]}],
                        })))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    result = await runner.run(store._save_run(run.model_copy(update={"goal": "YS-51 的高度有多少？"})))
    assert result.state is TaskState.COMPLETED and result.result
    assert len(model.requests) == 2
    assert result.result.direct_quotes[-1].text == "C7 · 20厘米"
    schema = next(json.loads(item.parameters_json) for item in model.requests[-1].tools
                  if item.tool_ref == "task.prepare_answer")
    assert schema["$defs"]["TableSelection"]["properties"]["citation_id"]["enum"] == ["C1"]
    assert not {"direct_quotes", "citation_ids", "body_complete", "checks"}.intersection(schema["properties"])
    document = next(item for item in model.requests[-1].tools if item.tool_ref == "task.prepare_document")
    assert "reuse_document" not in document.parameters_json
    assert "OutputAddress" not in document.parameters_json


@pytest.mark.anyio
async def test_selected_units_must_come_from_the_requested_column() -> None:
    """同一行里另一列数值相等、量纲不同，整行选择也不能借用它的单位。"""
    frame = _frame()
    cells, headers = frame["cells"], frame["headers"]
    assert isinstance(cells, list) and isinstance(headers, list)
    headers[1][1] = "质量"
    cells[1][1] = "20克"
    observed = (_record(frame=frame),)
    chosen = selected_cells((TableSelection("C1", ("A7", "B7", "C7")),), observed)
    finish = TaskFinish(answer=quote_body(chosen), citation_ids=("C1",), direct_quotes=chosen)
    for unit, accepted in (("厘米", False), ("克", True)):
        result, issues = await validate_task_answer(
            finish, observations=observed, is_root=True, user_statements=(f"YS-51 的质量多少{unit}？",))
        if accepted:
            assert result and not issues
        else:
            assert not result and issues[0].code == "table_unit_mismatch"


@pytest.mark.anyio
@pytest.mark.parametrize("corrected", [True, False])
@pytest.mark.parametrize("extra", [True, False])
async def test_reread_new_id_does_not_change_the_selection(corrected: bool, extra: bool) -> None:
    """缺对象时指出可核对地址，不补填。重读只有实质改选才能通过。"""
    # 第二次引用编号恰与表头地址同名。地址仍是原始数据。
    refs = iter(("C1", "C2"))

    async def read(_: TaskToolContext) -> TaskObservation:
        item = _record()
        key = next(refs)
        views = item.data["evidence_views"]
        assert isinstance(views, list) and isinstance(views[0], dict)
        # 第二次也可携带额外观察，原行、授权与单元格均未变。
        return replace(item, citations=(replace(item.citations[0], citation_id=key),),
                       text="另有不相干的记录" if extra and key == "C2" else item.text,
                       data={"evidence_views": [{**views[0], "citation_id": key}]})

    model = ScriptModel(
        native_tool_turn(("knowledge.search", {})),
        native_tool_turn(("task.prepare_answer", {"rows": [{"citation_id": "C1", "cells": ["B7", "C7"]}]})),
        native_tool_turn(("knowledge.search", {"query": "YS-51"})),
        native_tool_turn(("task.prepare_answer", {
            "rows": [{"citation_id": "C2", "cells": ["A7", "C7"] if corrected else ["C7", "B7"]}]})),
    )
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    result = await runner.run(store._save_run(run.model_copy(update={"goal": "YS-51 的高度"})))
    if corrected:
        assert result.state is TaskState.COMPLETED and result.result
        assert result.result.direct_quotes[1].text == "A7 · YS-51"
    else:
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
    assert len(model.requests) == 4
    feedback = next(m.content_text for m in model.requests[2].messages if "table_subject_mismatch" in m.content_text)
    assert "A7" in feedback and "source_identity" not in feedback
    assert "rows.0.cells" in feedback and "direct_quotes" not in feedback
    assert all(key in feedback for key in ("C1", "B7", "C7"))



def _station(first: str = "预计时长（秒）") -> dict[str, object]:
    frame = _frame()
    frame["column_end"] = 4
    cells, headers = frame["cells"], frame["headers"]
    assert isinstance(cells, list) and isinstance(headers, list)
    headers[1][1], headers[2][1] = first, "采样时长（秒）"
    cells[1][1], cells[2][1] = "25", "18"
    headers.append(["D2", "保存位置", None, "General", False, 1, 1])
    cells.append(["D7", "东站", None, "General", False, 1, 1])
    return frame


@pytest.mark.anyio
@pytest.mark.parametrize(("first", "question", "accepted"), [
    ("时长（秒）", "采样时长", {"C", "BC", "CD"}),
    ("时长（秒）", "采样时长和时长", {"BC"}),
    ("预计时长（秒）", "只要采样时长，不要预计时长", {"C"}),
    ("预计时长（秒）", "只查采样时长", {"C"}),
    ("预计时长（秒）", "采样时长，不需要预计时长和保存位置", {"C"}),
    ("预计时长（秒）", "不要预计时长，采样时长", {"C", "CD"}),
    ("预计时长（秒）", "采样时长，排除 B2", {"C", "CD"}),
    ("预计时长（秒）", "仅需“采样时长”，不要“预计时长”", {"C"}),
    ("未审批", "是否未审批，采样时长是多少？", {"BC"}),
    ("预计时长（秒）", "对比采样时长和预计时长", {"BC"}),
    ("预计时长（秒）", "对比采样时长和预计时长。原话：“不要预计时长”", {"BC"}),
    ("预计时长（秒）", "假设不要预计时长。实际请比较预计时长和采样时长", {"BC"}),
    ("预计时长（秒）", "采样时长，保存位置可选", {"C", "BC", "CD"}),
    ("预计时长（秒）", "采样时长，如果有需要再附保存位置", {"C", "BC", "CD"}),
    ("采样时长（秒）", "C7 的采样时长", {"C", "BC", "CD"}),
    ("采样时长（秒）", "采样时长（C2）", {"C", "BC", "CD"}),
    ("采样时长（米）", "采样时长（秒）", {"C", "BC", "CD"}),
    ("预计时长（米）", "采样时长，不要预计时长（米）", {"C", "CD"}),
    ("预计时长（秒）", "B7 的采样时长", set()),
])
async def test_explicit_columns_are_scoped_to_distinct_mentions(
    first: str, question: str, accepted: set[str],
) -> None:
    observed = (_record(frame=_station(first)),)
    for columns in ("B", "C", "BC", "CD"):
        selected = TableSelection("C1", tuple(letter + "7" for letter in "A" + columns))
        quotes = selected_cells((selected,), observed)
        answer, issues = await validate_task_answer(
            TaskFinish(answer=quote_body(quotes), citation_ids=("C1",), direct_quotes=quotes),
            observations=observed, is_root=True, user_statements=("YS-51 的" + question,))
        if columns in accepted:
            assert answer and not issues and not answer.partial_reason
            assert ("25" in answer.text) == ("B" in columns)
        else:
            assert not answer and issues[0].code == "table_field_mismatch"


@pytest.mark.anyio
async def test_distinct_subjects_need_their_own_fields_and_both_rows() -> None:
    other = _station()
    other["row_start"] = other["row_end"] = 8
    other["cells"] = [[col + "8", value, None, "General", False, 1, 1]
                      for col, value in zip("ABCD", ("YS-52", "30", "21", "西站"), strict=True)]
    observed = (_record(frame=_station()), _record(frame=other, row=8, ref="C2"))
    for first, second in (("C7", "B8"), ("B7", "C8"), ("C7", "")):
        selection: tuple[TableSelection, ...] = (TableSelection("C1", ("A7", first)),)
        if second:
            selection += (TableSelection("C2", ("A8", second)),)
        quotes = selected_cells(selection, observed)
        answer, issues = await validate_task_answer(
            TaskFinish(answer=quote_body(quotes), citation_ids=tuple(s.citation_id for s in selection),
                       direct_quotes=quotes),
            observations=observed, is_root=True,
            user_statements=("YS-51 只查采样时长，不要预计时长，YS-52 只查预计时长",))
        if first == "C7" and second:
            assert answer and not issues and not answer.partial_reason and "18" in answer.text and "30" in answer.text
        else:
            assert not answer and issues[0].code in {"table_field_mismatch", "table_subject_mismatch"}

    quotes = selected_cells((TableSelection("C1", ("A7", "C7")),), observed)
    finish = TaskFinish(answer=quote_body(quotes), citation_ids=("C1",), direct_quotes=quotes)
    result, issues = await validate_task_answer(finish, observations=observed, is_root=True,
        user_statements=("YS-51 的 C8",))
    assert not result and issues[0].code == "table_field_mismatch"
    result, issues = await validate_task_answer(finish, observations=observed, is_root=True,
        user_statements=("YS-51 的采样时长和预计时长", "预计时长不要了"))
    assert result and not issues and not result.partial_reason and "25" not in result.text
    result, issues = await validate_task_answer(replace(finish, limitations=("预计时长 25 秒。",)),
        observations=observed, is_root=True, user_statements=("YS-51 采样时长，不要预计时长",))
    assert not result and issues[0].code == "table_field_mismatch"


@pytest.mark.anyio
async def test_excluded_column_is_rejected_then_corrected_before_delivery() -> None:
    async def read(_: TaskToolContext) -> TaskObservation:
        return _record(frame=_station())

    model = ScriptModel(
        native_tool_turn(("knowledge.search", {})),
        native_tool_turn(("task.prepare_answer", {"rows": [{"citation_id": "C1", "cells": ["A7", "B7", "C7"]}]})),
        native_tool_turn(("task.prepare_answer", {"rows": [{"citation_id": "C1", "cells": ["A7", "C7"]}]})),
    )
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    result = await runner.run(store._save_run(run.model_copy(update={"goal": "YS-51 只要采样时长，不要预计时长"})))
    assert result.state is TaskState.COMPLETED and result.result and len(model.requests) == 3
    assert "18" in result.result.text and "25" not in result.result.text
    feedback = next(m.content_text for m in model.requests[-1].messages if "table_field_mismatch" in m.content_text)
    assert "rows.0.cells" in feedback and "排除" in feedback


@pytest.mark.anyio
async def test_original_columns_survive_paraphrases_without_lifting_actual_constraints() -> None:
    """用原始坐标交付，问法不决定摘录能否成立。增选无关列不能消解真冲突。"""
    frame = _station()
    headers = frame["headers"]
    assert isinstance(headers, list)
    paraphrase = "YS-51 采集了多久，存在哪里？"
    for selection in (("A7", "C7", "D7"), ("A7", "B7", "C7", "D7")):
        observed = (_record(frame=frame),)
        excerpts = selected_cells((TableSelection("C1", selection),), observed)
        finish = TaskFinish(answer=quote_body(excerpts), citation_ids=("C1",), direct_quotes=excerpts)
        for question in (paraphrase, "YS-51 的采样时长及保存位置", "YS-51 采样时长(秒)和保存位置",
                         "YS-51 采样时长（秒）及保存位置"):
            result, issues = await validate_task_answer(
                finish, observations=observed, user_statements=(question,), is_root=True)
            assert result and not issues and result.partial_reason is None
            assert result.direct_quotes == excerpts and any("选列" in note for note in result.limitations)
        for question, code in (("YS-51 的采样时长多少米？", "unit"), ("YS-51 的预计时长", "field")):
            if code == "field" and "B7" in selection:
                continue
            result, issues = await validate_task_answer(
                finish, observations=observed, user_statements=(question,), is_root=True)
            assert not result and issues[0].code == f"table_{code}_mismatch"
    headers[1][1] = headers[2][1]
    observed = (_record(frame=frame),)
    for selection in (("A7", "C7", "D7"), ("A7", "B7", "C7", "D7")):
        excerpts = selected_cells((TableSelection("C1", selection),), observed)
        finish = TaskFinish(answer=quote_body(excerpts), citation_ids=("C1",), direct_quotes=excerpts)
        result, issues = await validate_task_answer(
            finish, observations=observed, user_statements=(paraphrase,), is_root=True)
        assert result and not issues and result.partial_reason == "evidence_incomplete"
        assert "B2" in result.text and "C2" in result.text


@pytest.mark.anyio
@pytest.mark.parametrize(("ref", "cells", "goal", "code", "path"), [
    ("unknown", ["A7", "C7"], "高度", "table_selection_invalid", "citation_id"),
    ("C1", ["A7", "C8"], "高度", "table_cell_invalid", "cells"),
    ("C1", ["A7", "B7"], "高度", "table_field_mismatch", "cells"),
    ("C1", ["A7", "B7"], "宽度是多少克", "table_unit_mismatch", "cells"),
])
async def test_public_row_feedback_only_addresses_writable_parameters(
    ref: str, cells: list[JsonValue], goal: str, code: str, path: str,
) -> None:
    """在模型可见的下一请求检查参数路径，拒绝把派生引文当成可写输入。"""
    async def read(_: TaskToolContext) -> TaskObservation:
        return _record()

    model = ScriptModel(
        native_tool_turn(("knowledge.search", {})),
        native_tool_turn(("task.prepare_answer", {"rows": [{"citation_id": ref, "cells": cells}]})),
        native_tool_turn(("task.ask_user", {"question": "请确认原表中的列。"})),
    )
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    await runner.run(store._save_run(run.model_copy(update={"goal": "YS-51 的" + goal})))
    request = model.requests[2]
    schema = next(json.loads(item.parameters_json) for item in request.tools if item.tool_ref == "task.prepare_answer")
    assert "rows" in schema["properties"] and "direct_quotes" not in schema["properties"]
    assert path in schema["$defs"]["TableSelection"]["properties"]
    feedback = next(m.content_text for m in request.messages if "rejected" in m.content_text)
    assert code in feedback and f"rows.0.{path}" in feedback
    assert "direct_quotes" not in feedback and "unknown" not in feedback
