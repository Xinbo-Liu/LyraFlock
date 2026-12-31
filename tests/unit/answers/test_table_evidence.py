"""同一条读取回执的行、列、值和坐标。"""

import json
from dataclasses import replace

import pytest
from pydantic import JsonValue

from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from agent_contracts.knowledge.table_reading import parsed_table_row_reading_v1
from agent_contracts.runtime.native_model import ModelTurn
from agent_contracts.tasks.models import TaskDirectQuote, TaskFinish, TaskObservation
from agent_contracts.tasks.sources import EvidenceSourceBinding
from agent_runtime.state import RuntimeLimits
from app.application.answers.citations import quote_body
from app.application.answers.table_evidence import (
    TableSelection,
    needs_table_review,
    read_rows,
    review_table,
    selected_cells,
)
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.models import TaskState
from app.application.tasks.ports import TaskToolContext
from tests.unit.knowledge_base.agent_tools.query_support import _dependency_group, _Query
from tests.unit.knowledge_base.agent_tools.reading_support import _setup, _workbook
from tests.unit.tasks.support import CITATION, ScriptModel, Tool, native_assistant_turn, native_tool_turn, setup_run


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


def _station_frame(first_duration: str = "预计时长（秒）", *, row: int = 7) -> dict[str, object]:
    """生成同一张表中时长只在表头标明单位的测站原行。"""
    names = ("编号", first_duration, "采样时长（秒）", "保存位置")
    values = {7: ("YS-51", "25", "18", "东站"), 8: ("YS-52", "30", "21", "西站")}[row]
    return {
        **_frame(), "column_end": 4, "row_start": row, "row_end": row,
        "headers": [[f"{letter}2", title, None, "General", False, 1, 1]
                    for letter, title in zip("ABCD", names, strict=True)],
        "cells": [[f"{letter}{row}", value, None, "General", False, 1, 1]
                  for letter, value in zip("ABCD", values, strict=True)],
    }


def _selection_turn(columns: str) -> ModelTurn:
    """按同一原行的列字母生成带独立调用号的选格请求。"""
    return native_tool_turn(("task.prepare_answer", {"rows": [{
        "citation_id": "C1", "columns": [x + "2" for x in columns],
        "cells": ["A7", *(x + "7" for x in columns)],
    }]}))


def _record(*, merged: bool = False, frame: dict[str, object] | None = None) -> TaskObservation:
    reading = parsed_table_row_reading_v1(frame or _frame(merged=merged))
    query = _Query(change_before_write=False)
    group = _dependency_group(query)
    source = query.evidence[0]
    cell_ranges: list[JsonValue] = [list(item) for item in reading.cell_text_ranges] if reading.single_row else []
    data: dict[str, JsonValue] = {"evidence_views": [
        {"citation_id": "C1", "row_cells": cell_ranges, "omitted_characters": 0}]}
    citation = replace(CITATION, quote=reading.text, sheet="测站", row=7, source_label="样本.xlsx",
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
    for question in ("YS-51 的读数", "YS-51 的宽度"):
        subset, issues = await validate_task_answer(
            finish, observations=observed, user_statements=(question,), is_root=True)
        assert subset and not issues and subset.partial_reason == "evidence_incomplete"
        assert subset.direct_quotes == chosen and "B7" not in subset.text
        assert "B2" in subset.text and "C2" in subset.text
    wrong, issues = await validate_task_answer(
        finish, observations=observed, user_statements=("YS-51 的宽度",), is_root=True,
        table_selections=(TableSelection(ref, ("A7", "C7"), ("B2",)),))
    assert not wrong and issues[0].code == "table_field_mismatch"
    ambiguous, issues = await validate_task_answer(
        finish, observations=observed, user_statements=("YS-51 的宽度 B7 是20厘米？",), is_root=True,
        table_selections=(TableSelection(ref, ("A7", "C7"), ("C2",)),))
    assert ambiguous and not issues and ambiguous.partial_reason == "evidence_incomplete"
    all_cells = selected_cells((TableSelection(ref, ("A7", "B7", "C7")),), observed)
    whole, issues = await validate_task_answer(
        replace(finish, answer=quote_body(all_cells), direct_quotes=all_cells),
        observations=observed, user_statements=("YS-51 的读数",), is_root=True)
    assert whole and not issues and whole.partial_reason == "evidence_incomplete"
    for field, bad in (("field", "YS-51 的宽度 B7"), ("field", "YS-51 的 B7"), ("field", "YS-51 的 B2"),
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


def test_row_ranges_must_cover_the_exact_projection() -> None:
    """遗漏任一原格、截短值或自报未读完，都不能让部分摘录变成完整行。"""
    item = _record(frame=_station_frame())
    views = item.data["evidence_views"]
    assert isinstance(views, list) and isinstance(views[0], dict)
    view = views[0]
    ranges = view["row_cells"]
    assert isinstance(ranges, list)
    for index in range(len(ranges)):
        incomplete: dict[str, JsonValue] = {**view, "row_cells": ranges[:index] + ranges[index + 1:]}
        assert read_rows((replace(item, data={"evidence_views": [incomplete]}),)) == {"C1": None}
    omitted: dict[str, JsonValue] = {**view, "omitted_characters": 1}
    assert read_rows((replace(item, data={"evidence_views": [omitted]}),)) == {"C1": None}
    last = ranges[-1]
    assert isinstance(last, list) and type(last[2]) is int
    last[2] -= 1
    assert read_rows((item,)) == {"C1": None}


def test_multiline_cells_and_formula_values_keep_the_original_ranges() -> None:
    """格内形似地址的换行不另起一格。公式提示不属于原值。"""
    frame = _station_frame()
    cells = frame["cells"]
    assert isinstance(cells, list)
    cells[2][4] = True
    cells[3][1] = "东站\nB7 · 记录"
    item = _record(frame=frame)
    quotes = selected_cells((TableSelection("C1", ("A7", "C7", "D7")),), (item,))
    assert [q.text for q in quotes[1::2]] == ["A7 · YS-51", "C7 · 18", "D7 · 东站\nB7 · 记录"]


@pytest.mark.anyio
async def test_complete_row_needs_no_additional_review() -> None:
    """采用全部非空原格时，完成取证后直接排版。"""
    async def read(_: TaskToolContext) -> TaskObservation:
        frame = _frame()
        cells = frame["cells"]
        assert isinstance(cells, list)
        cells[1][1] = ""
        return _record(frame=frame)

    model = ScriptModel(native_tool_turn(("knowledge.search", {})),
                        native_tool_turn(("task.prepare_answer", {
                            "rows": [{"citation_id": "C1", "columns": ["C2"], "cells": ["A7", "C7"]}],
                        })))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    result = await runner.run(store._save_run(run.model_copy(update={"goal": "YS-51 的高度有多少？"})))
    assert result.state is TaskState.COMPLETED and result.result
    assert len(model.requests) == 2
    assert result.result.direct_quotes[-1].text == "C7 · 20厘米"
    schema = next(json.loads(item.parameters_json) for item in model.requests[-1].tools
                  if item.tool_ref == "task.prepare_answer")
    assert schema["$defs"]["TableSelection"]["properties"]["citation_id"]["enum"] == ["C1"]
    assert "columns" in schema["$defs"]["TableSelection"]["required"]
    assert not {"direct_quotes", "citation_ids", "body_complete", "checks"}.intersection(schema["properties"])
    document = next(item for item in model.requests[-1].tools if item.tool_ref == "task.prepare_document")
    assert "reuse_document" not in document.parameters_json
    assert "OutputAddress" not in document.parameters_json


@pytest.mark.anyio
@pytest.mark.parametrize("extra_cell", [True, False])
async def test_selected_units_must_come_from_the_requested_column(extra_cell: bool) -> None:
    """同一行里另一列数值相等、量纲不同，整行选择也不能借用它的单位。"""
    frame = _station_frame() if extra_cell else _frame()
    cells, headers = frame["cells"], frame["headers"]
    assert isinstance(cells, list) and isinstance(headers, list)
    headers[1][1] = "质量"
    cells[1][1] = "20克"
    headers[2][1] = "宽度"
    cells[2][1] = "20厘米"
    observed = (_record(frame=frame),)
    addresses = ("A7", "B7", "C7", "D7") if extra_cell else ("A7", "B7", "C7")
    chosen = selected_cells((TableSelection("C1", addresses),), observed)
    finish = TaskFinish(answer=quote_body(chosen), citation_ids=("C1",), direct_quotes=chosen)
    for question, valid in (("YS-51 的 B7 多少克？YS-51 的 C7 多少厘米？", True),
                            ("YS-51 的 B7 多少厘米？YS-51 的 C7 多少克？", False)):
        result, issues = await validate_task_answer(
            finish, observations=observed, is_root=True, user_statements=(question,))
        assert bool(result) == valid
        if not valid:
            assert issues[0].code == "table_unit_mismatch"
    for field, unit, accepted in (("质量", "厘米", False), ("质量", "克", True), ("B2", "厘米", False),
                                  ("B7", "克", True), ("C7", "克", False)):
        result, issues = await validate_task_answer(
            finish, observations=observed, is_root=True, user_statements=(f"YS-51 的{field}多少{unit}？",))
        if accepted:
            assert result and not issues and result.partial_reason is None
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
        native_tool_turn(("task.prepare_answer", {
            "rows": [{"citation_id": "C1", "columns": ["C2"], "cells": ["B7", "C7"]}]})),
        native_tool_turn(("knowledge.search", {"query": "YS-51"})),
        native_tool_turn(("task.prepare_answer", {
            "rows": [{"citation_id": "C2", "columns": ["C2"],
                      "cells": ["A7", "C7"] if corrected else ["C7", "B7"]}]})),
        native_tool_turn(("task.prepare_answer", {
            "rows": [{"citation_id": "C2", "columns": ["C2"], "cells": ["A7", "C7"]}]})),
    )
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    result = await runner.run(store._save_run(run.model_copy(update={"goal": "YS-51 的高度"})))
    if corrected:
        assert result.state is TaskState.COMPLETED and result.result
        assert result.result.direct_quotes[1].text == "A7 · YS-51"
    else:
        assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_output"
    assert len(model.requests) == (5 if corrected else 4)
    feedback = next(m.content_text for m in model.requests[2].messages if "table_subject_mismatch" in m.content_text)
    assert "A7" in feedback and "source_identity" not in feedback
    assert "rows.0.cells" in feedback and "direct_quotes" not in feedback
    assert all(key in feedback for key in ("C1", "B7", "C7"))


@pytest.mark.anyio
@pytest.mark.parametrize(("title", "question"), [
    ("时长（秒）", "YS-51 的采样时长"),
    ("预计时长（秒）", "YS-51 的采样时长"),
    ("预计时长（秒）", "YS-51 只要采样时长，不要预计时长"),
    ("预计时长（秒）", "YS-51 只要采样时长（秒），不要预计时长（秒）"),
    ("预计时长（秒）", "YS-51 只要 C7，不要 B7"),
    ("预计时长（秒）", "YS-51 排除 B2，只查 C2"),
    ("预计时长（秒）", "YS-51 的采样时长是 18 秒吗？"),
])
async def test_agent_can_select_only_the_requested_column(title: str, question: str) -> None:
    """从模型提交的地址生成答复，未选的邻列即使出现在原问中也不进入结果。"""
    async def read(_: TaskToolContext) -> TaskObservation:
        return _record(frame=_station_frame(title))

    model = ScriptModel(native_tool_turn(("knowledge.search", {})), _selection_turn("C"), _selection_turn("C"))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    task = await runner.run(store._save_run(run.model_copy(update={"goal": question})))
    assert task.state is TaskState.COMPLETED and task.result and task.result.partial_reason is None
    assert [q.text for q in task.result.direct_quotes] == [
        "A2 · 编号", "A7 · YS-51", "C2 · 采样时长（秒）", "C7 · 18",
    ]
    assert "[^1]" in task.result.text and "B7" not in task.result.text and "25" not in task.result.text
    assert len(model.requests) == 3
    assert any("尚未交付" in m.content_text for m in model.requests[2].messages)
    assert any("对象标识格" in m.content_text and "排除" in m.content_text for m in model.requests[1].messages)


@pytest.mark.anyio
@pytest.mark.parametrize("first", [
    {"cells": ["A7", "C7"]},
    {"columns": [], "cells": ["A7", "C7"]},
    {"columns": ["C2", "B2"], "cells": ["A7", "C7"]},
    {"columns": ["C2", "B2"], "cells": ["A7", "B7"]},
    {"columns": ["C2", "B2"], "cells": ["A7", "B7", "D7"]},
    {"columns": ["C2", "B2"], "cells": ["A7", "B7", "C7", "D7"]},
    {"columns": ["C2", "C2"], "cells": ["A7", "C7"]},
    {"columns": ["C2", "B8"], "cells": ["A7", "B7", "C7"]},
])
async def test_agent_corrects_incomplete_comparison_before_delivery(first: dict[str, JsonValue]) -> None:
    """首轮漏列、错选、多选或缺少范围时不得交付，纠正同一原行后才能完成。"""
    async def read(_: TaskToolContext) -> TaskObservation:
        return _record(frame=_station_frame())

    model = ScriptModel(
        native_tool_turn(("knowledge.search", {})),
        native_tool_turn(("task.prepare_answer", {"rows": [{"citation_id": "C1", **first}]})),
        _selection_turn("BC"), _selection_turn("BC"),
    )
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    task = await runner.run(store._save_run(run.model_copy(update={"goal": "比较 YS-51 的采样时长和预计时长"})))
    assert len(model.requests) == 4
    assert task.state is TaskState.COMPLETED and task.result and task.result.partial_reason is None
    assert "C7 · 18" in task.result.text and "B7 · 25" in task.result.text and "D7" not in task.result.text


@pytest.mark.anyio
@pytest.mark.parametrize(("goal", "initial", "reviewed"), [
    ("YS-51 的采样时长和预计时长都要", "C", "BC"),
    ("YS-51 实际采集用了多少秒，存在哪里？", "BD", "CD"),
    ("YS-51 只要采样时长，不要预计时长", "BC", "C"),
])
async def test_review_can_revise_both_the_scope_and_the_cells(goal: str, initial: str, reviewed: str) -> None:
    """首次选列与选格一致仍可能误解原问。交付按复核后的完整选择，保留单次检索。"""
    async def read(_: TaskToolContext) -> TaskObservation:
        return _record(frame=_station_frame())

    model = ScriptModel(native_tool_turn(("knowledge.search", {})), _selection_turn(initial), _selection_turn(reviewed))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    task = await runner.run(store._save_run(run.model_copy(update={"goal": goal})))
    assert task.state is TaskState.COMPLETED and task.result and len(model.requests) == 3
    assert [q.text.split(" · ")[0] for q in task.result.direct_quotes] == [
        x + num for x in "A" + reviewed for num in ("2", "7")]
    assert any("尚未交付" in m.content_text for m in model.requests[2].messages)


@pytest.mark.anyio
@pytest.mark.parametrize(("initial", "reviewed", "calls"), [
    ("B", "", 3), ("", "BCD", 3), ("", "B", 4), ("BCD", "B", 4),
])
async def test_review_budget_tracks_partial_rows_per_object(initial: str, reviewed: str, calls: int) -> None:
    """复核时删除多选对象或补全整行不再重问。新增部分摘录或将整行改为部分时仍需复核。"""
    async def read(_: TaskToolContext) -> TaskObservation:
        first = _record(frame=_station_frame())
        query = _Query(change_before_write=False)
        source = query.evidence[1]
        reading = parsed_table_row_reading_v1(_station_frame(row=8))
        citation = replace(first.citations[0], citation_id="C2", row=8, quote=reading.text,
            source_ref=source.source_ref, source_version_ref=source.source_version_ref,
            content_digest=source.content_digest, locator=json.dumps(source.locator.to_object()))
        views = first.data["evidence_views"]
        assert isinstance(views, list)
        views.append({"citation_id": "C2", "row_cells": [list(cell) for cell in reading.cell_text_ranges]})
        return replace(first, citations=(*first.citations, citation),
                       source_bindings=(EvidenceSourceBinding.from_group(_dependency_group(query, (0, 1))),))

    def select(second: str) -> ModelTurn:
        rows: list[JsonValue] = [{"citation_id": "C1", "columns": ["C2"], "cells": ["A7", "C7"]}]
        if second:
            rows.append({"citation_id": "C2", "columns": [letter + "2" for letter in second],
                         "cells": ["A8", *(letter + "8" for letter in second)]})
        return native_tool_turn(("task.prepare_answer", {"rows": rows}))

    goal = "YS-51 查采样时长，YS-52 " + {"B": "查预计时长", "BCD": "查所有字段", "": "不查"}[reviewed]
    model = ScriptModel(native_tool_turn(("knowledge.search", {})), select(initial),
                        *(select(reviewed) for _ in range(calls - 2)))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read), limits=RuntimeLimits(model_calls=calls))
    task = await runner.run(store._save_run(run.model_copy(update={"goal": goal})))
    assert task.state is TaskState.COMPLETED and task.result and len(model.requests) == calls
    assert ("A8 · YS-52" in task.result.text) is bool(reviewed)


def test_legacy_selection_without_columns_cannot_stand_in_for_initial_review() -> None:
    """历史行的原格可以核验，但不能替代按本轮对象逐项选列。"""
    current = TableSelection("C1", ("A7", "C7"), ("C2",))
    assert needs_table_review((current,), (replace(current, columns=()),), (_record(),))


@pytest.mark.anyio
async def test_partial_selection_cannot_finish_when_review_budget_is_exhausted() -> None:
    """列声明和原格一起遗漏比较项时，不能把尚未复核的选择当作答复。"""
    async def read(_: TaskToolContext) -> TaskObservation:
        return _record(frame=_station_frame())

    model = ScriptModel(native_tool_turn(("knowledge.search", {})), _selection_turn("C"))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read), limits=RuntimeLimits(model_calls=2))
    task = await runner.run(store._save_run(run.model_copy(update={"goal": "YS-51 的采样时长和预计时长都要"})))
    assert len(model.requests) == 2 and task.state is TaskState.WAITING_INPUT and task.result is None


@pytest.mark.anyio
async def test_explicit_table_scope_cannot_turn_inline_text_into_reviewed_cells() -> None:
    """选定单个来源后，手写的原格正文也必须先交选格，再经部分选格复核。"""
    item = _record(frame=_station_frame())
    source = item.citations[0]

    async def read(_: TaskToolContext) -> TaskObservation:
        return item

    quotes = selected_cells((TableSelection("C1", ("A7", "C7")),), (item,))
    model = ScriptModel(native_tool_turn(("knowledge.search", {})), native_assistant_turn(quote_body(quotes)),
                        _selection_turn("C"), _selection_turn("BC"))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    result = await runner.run(store._save_run(run.model_copy(update={
        "source_scope": (source.source_ref,), "goal": "YS-51 的预计时长和采样时长",
        "metadata": {**run.metadata, "space_ref": source.space_ref, "explicit_source_selection": True},
    })))
    assert len(model.requests) == 4
    assert "尚未交付" in model.requests[3].messages[-1].content_text
    assert result.state is TaskState.COMPLETED and result.result and "B7 · 25" in result.result.text


@pytest.mark.anyio
@pytest.mark.parametrize("quotes_only", [True, False])
async def test_new_table_answer_cannot_bypass_row_selection_with_literal_quotes(quotes_only: bool) -> None:
    """普通引文即使逐字等于部分原格，也须重新按原行选列并完成复核。"""
    item = _record(frame=_station_frame())

    async def read(_: TaskToolContext) -> TaskObservation:
        return item

    quotes = selected_cells((TableSelection("C1", ("A7", "C7")),), (item,))
    shortcut = native_tool_turn(("task.prepare_answer", {
        "quotes_only": quotes_only,
        "direct_quotes": [{"citation_id": q.citation_id, "text": q.text} for q in quotes],
    }))
    model = ScriptModel(native_tool_turn(("knowledge.search", {})), shortcut,
                        _selection_turn("C"), _selection_turn("BC"))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    result = await runner.run(store._save_run(run.model_copy(update={"goal": "YS-51 的预计时长和采样时长"})))
    assert len(model.requests) == 4
    assert "table_record_required" in model.requests[2].messages[-1].content_text
    assert "尚未交付" in model.requests[3].messages[-1].content_text
    assert result.state is TaskState.COMPLETED and result.result
    assert "B7 · 25" in result.result.text and "C7 · 18" in result.result.text


@pytest.mark.anyio
async def test_partial_selection_is_not_a_final_answer_or_reusable_prose() -> None:
    """复核前即使复述完全相同的选格摘录，也不能代替核对原问。"""
    item = _record(frame=_station_frame())

    async def read(_: TaskToolContext) -> TaskObservation:
        return item

    body = quote_body(selected_cells((TableSelection("C1", ("A7", "C7")),), (item,)))
    model = ScriptModel(native_tool_turn(("knowledge.search", {})), _selection_turn("C"),
                        native_assistant_turn(body), _selection_turn("BC"))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    task = await runner.run(store._save_run(run.model_copy(update={"goal": "YS-51 的采样时长和预计时长都要"})))
    assert task.state is TaskState.COMPLETED and task.result and len(model.requests) == 4
    assert "B7 · 25" in task.result.text and "C7 · 18" in task.result.text
    assert any("table_review_required" in m.content_text for m in model.requests[3].messages)


@pytest.mark.anyio
@pytest.mark.parametrize("column", ["A", "D"])
async def test_group_rows_can_declare_distinct_subjects_without_repeating_them_in_the_question(column: str) -> None:
    """用户按组提问时，编号或名称均可用于区分原行。旧引文和明确点名的其他对象不能借用该声明。"""
    reader, context, _ = _setup(_workbook([table_row_bytes_v1(_station_frame(row=row)) for row in (7, 8)]))
    observed = (await reader.execute({}, context),)
    refs = tuple(c.citation_id for c in observed[0].citations)
    selections = tuple(TableSelection(ref, (f"{column}{n}", f"C{n}"), ("C2",)) for n, ref in enumerate(refs, 7))
    quotes = selected_cells(selections, observed)
    finish = TaskFinish(answer=quote_body(quotes), citation_ids=refs, direct_quotes=quotes)
    question = "把各测站的采样时长分别列出。"
    result, issues = await validate_task_answer(
        finish, observations=observed, user_statements=(question,), is_root=True, table_selections=selections)
    assert result and not issues and result.partial_reason is None
    assert "C7 · 18" in result.text and "C8 · 21" in result.text
    assert needs_table_review(selections, (), observed)
    for goal, chosen in ((question, ()), (question, tuple(replace(s, columns=()) for s in selections)),
                         ("只核对 C7 的采样时长。", selections),
                         ("只给东站的采样时长。", selections), ("只查 YS-77 的采样时长。", selections)):
        rejected, issues = await validate_task_answer(
            finish, observations=observed, is_root=True, user_statements=(goal,), table_selections=chosen)
        assert not rejected and issues[0].code == "table_subject_mismatch"


@pytest.mark.anyio
@pytest.mark.parametrize("change", [
    "single", "duplicate", "measured", "number", "different_column", "version", "sheet", "renamed", "moved",
])
async def test_group_subjects_require_distinct_original_rows_and_a_common_identifier(change: str) -> None:
    """组内标识须来自同一版本的同一表头区块。读数、重名或单行均不能证明区分了多个对象。"""
    frames = [_station_frame(row=row) for row in (7, 8)]
    if change == "number":
        frames = [_station_frame("预计时长", row=row) for row in (7, 8)]
    if change == "moved":
        headers = frames[1]["headers"]
        assert isinstance(headers, list)
        for letter, header in zip("ABCD", headers, strict=True):
            header[0] = letter + "3"
    if change == "duplicate":
        cells = frames[1]["cells"]
        assert isinstance(cells, list)
        cells[0][1] = "ys-51"
    reader, context, _ = _setup(_workbook([table_row_bytes_v1(frame) for frame in frames]))
    observed = (await reader.execute({}, context),)
    refs = tuple(c.citation_id for c in observed[0].citations)
    if change == "single":
        refs = refs[:1]
    columns = {"measured": "BB", "number": "BB", "different_column": "AD"}.get(change, "AA")
    selections = tuple(TableSelection(ref, (f"{columns[n - 7]}{n}", f"C{n}"),
                                      ("C3",) if change == "moved" and n == 8 else ("C2",))
                       for n, ref in enumerate(refs, 7))
    quotes = selected_cells(selections, observed)
    finish = TaskFinish(answer=quote_body(quotes), citation_ids=refs, direct_quotes=quotes)
    rows = read_rows(observed)
    if change == "renamed":
        # 单次读取已拒绝同址异名，模拟两份回执分别到达核验层。
        row = rows[refs[1]]
        assert row
        rows[refs[1]] = replace(row, headers={k: v.replace("预计", "排班") for k, v in row.headers.items()})
    if change in {"sheet", "version"}:
        row = rows[refs[1]]
        assert row
        source = (replace(row.source, sheet="另表") if change == "sheet"
                  else replace(row.source, source_version_ref="v2"))
        rows[refs[1]] = replace(row, source=source)
    issue, _ = review_table(finish, rows, ("请按测站列出采样时长。",), set(), selections)
    assert issue and issue.code == "table_subject_mismatch"


@pytest.mark.anyio
async def test_other_rows_coordinates_are_not_subject_identifiers() -> None:
    """引用的两行可各按站名和坐标匹配，不能把原问中的其他编号也当成地址略过。"""
    reader, context, _ = _setup(_workbook([table_row_bytes_v1(_station_frame(row=row)) for row in (7, 8)]))
    observed = (await reader.execute({}, context),)
    first, second = (c.citation_id for c in observed[0].citations)
    selections = (TableSelection(first, ("D7", "C7"), ("C2",)), TableSelection(second, ("D8", "B8"), ("B2",)))
    quotes = selected_cells(selections, observed)
    finish = TaskFinish(answer=quote_body(quotes), citation_ids=(first, second), direct_quotes=quotes)
    for rows in (selections, ()):
        result, issues = await validate_task_answer(
            finish, observations=observed, user_statements=("东站查 C7，西站查 B8",),
            is_root=True, table_selections=rows)
        assert result and not issues and result.partial_reason is None
        rejected, issues = await validate_task_answer(
            finish, observations=observed, user_statements=("东站 YS-53 查 C7，西站查 B8",),
            is_root=True, table_selections=rows)
        assert not rejected and issues[0].code == "table_subject_mismatch"


@pytest.mark.anyio
async def test_each_object_uses_its_own_columns_and_footnote() -> None:
    """两个测站各选一项。保留列声明但换掉任一行的数据格时拒绝交付。"""
    reader, context, _ = _setup(_workbook([table_row_bytes_v1(_station_frame(row=row)) for row in (7, 8)]))
    observed = (await reader.execute({}, context),)
    first, second = (c.citation_id for c in observed[0].citations)
    selections = (TableSelection(first, ("A7", "C7"), ("C2",)), TableSelection(second, ("A8", "B8"), ("B2",)))
    quotes = selected_cells(selections, observed)
    finish = TaskFinish(answer=quote_body(quotes), citation_ids=(first, second), direct_quotes=quotes)
    explicit = "YS-51 查 C7，YS-52 查 B8"
    for question in ("YS-51 只查采样时长，YS-52 只查预计时长", explicit):
        result, issues = await validate_task_answer(
            finish, observations=observed, user_statements=(question,), is_root=True, table_selections=selections)
        assert result and not issues and result.partial_reason is None
        assert [(q.citation_id, q.text) for q in result.direct_quotes] == [
            (first, "A2 · 编号"), (first, "A7 · YS-51"), (first, "C2 · 采样时长（秒）"), (first, "C7 · 18"),
            (second, "A2 · 编号"), (second, "A8 · YS-52"), (second, "B2 · 预计时长（秒）"), (second, "B8 · 30"),
        ]
        assert "[^1]" in result.text and "[^2]" in result.text and "B7" not in result.text and "C8" not in result.text
    for index, cells in enumerate((("A7", "B7"), ("A8", "C8"))):
        swapped = list(selections)
        swapped[index] = replace(swapped[index], cells=cells)
        wrong = selected_cells(tuple(swapped), observed)
        rejected, issues = await validate_task_answer(
            replace(finish, answer=quote_body(wrong), direct_quotes=wrong),
            observations=observed, user_statements=(explicit,), is_root=True, table_selections=tuple(swapped))
        assert not rejected and issues[0].code == "table_field_mismatch" and issues[0].index == index
    for invalid in (TableSelection(first, ("A7", "B8")), TableSelection(second, ("A7", "B8"))):
        with pytest.raises(ValueError, match="invalid_table_cell"):
            selected_cells((invalid,), observed)


@pytest.mark.anyio
@pytest.mark.parametrize(("question", "columns"), [
    ("YS-51 的采样时长和预计时长", ("C2", "B2")),
    ("YS-51 的采样时长 C7 和预计时长 B2", ()),
])
async def test_explicit_comparison_requires_both_cells(question: str, columns: tuple[str, ...]) -> None:
    """同轮声明的比较项、无选列声明的旧记录所指的真实地址都必须覆盖。"""
    observed = (_record(frame=_station_frame()),)
    for cells in (("A7", "B7"), ("A7", "C7"), ("A7", "C7", "B7")):
        quotes = selected_cells((TableSelection("C1", cells),), observed)
        finish = TaskFinish(answer=quote_body(quotes), citation_ids=("C1",), direct_quotes=quotes)
        result, issues = await validate_task_answer(
            finish, observations=observed, user_statements=(question,), is_root=True,
            table_selections=(TableSelection("C1", cells, columns),))
        if len(cells) < 3:
            assert not result and issues[0].code == "table_field_mismatch"
        else:
            assert result and not issues and result.partial_reason is None
            assert "C7 · 18" in result.text and "B7 · 25" in result.text


@pytest.mark.anyio
@pytest.mark.parametrize("address", ("C7", "C2"))
async def test_self_consistent_columns_do_not_hide_an_unresolved_address(address: str) -> None:
    """声明和原格同时错列时，不能把与问题无交集的选格交付为已确认的读数。"""
    observed = (_record(frame=_station_frame()),)
    selection = TableSelection("C1", ("A7", "B7"), ("B2",))
    quotes = selected_cells((selection,), observed)
    finish = TaskFinish(answer=quote_body(quotes), citation_ids=("C1",), direct_quotes=quotes)
    for goal, partial in ((f"YS-51 的 {address}", True), (f"YS-51 查预计时长，排除 {address}", False)):
        result, issues = await validate_task_answer(
            finish, observations=observed, user_statements=(goal,), is_root=True, table_selections=(selection,))
        assert result and not issues
        assert result.partial_reason == ("evidence_incomplete" if partial else None)


@pytest.mark.anyio
async def test_addressed_comparison_keeps_text_subjects_and_disambiguates_identical_headers() -> None:
    """明确比较两个地址时，坐标不充当对象编号，原问中的真实编号约束仍须遵守。"""
    observed = (_record(frame=_station_frame("采样时长（秒）")),)
    selection = TableSelection("C1", ("D7", "B7", "C7"), ("B2", "C2"))
    quotes = selected_cells((selection,), observed)
    finish = TaskFinish(answer=quote_body(quotes), citation_ids=("C1",), direct_quotes=quotes)
    partial, issues = await validate_task_answer(
        finish, observations=observed, user_statements=("东站查 C7",), is_root=True, table_selections=(selection,))
    assert partial and not issues and partial.partial_reason == "evidence_incomplete"
    for goal, valid in (("东站对比 B7 和 C7", True), ("东站 YS-52 对比 B7 和 C7", False)):
        result, issues = await validate_task_answer(
            finish, observations=observed, user_statements=(goal,), is_root=True, table_selections=(selection,))
        if valid:
            assert result and not issues and result.partial_reason is None
        else:
            assert not result and issues[0].code == "table_subject_mismatch"


@pytest.mark.anyio
@pytest.mark.parametrize("address", ("C7", "C2"))
@pytest.mark.parametrize("header", (True, False))
async def test_only_a_real_address_resolves_duplicate_or_missing_headers(address: str, header: bool) -> None:
    """相同表头须能按数据格或参考格消歧。缺少表头时不能虚构参考格地址。"""
    frame = _station_frame("采样时长（秒）")
    if not header:
        frame["headers"] = []
    observed = (_record(frame=frame),)
    question = f"YS-51 的 {address} 是多少？"
    for choice in ("C7", "B7"):
        quotes = selected_cells((TableSelection("C1", ("A7", choice)),), observed)
        finish = TaskFinish(answer=quote_body(quotes), citation_ids=("C1",), direct_quotes=quotes)
        result, issues = await validate_task_answer(
            finish, observations=observed, user_statements=(question,), is_root=True)
        if not header and address == "C2":
            assert result and not issues and result.partial_reason == "evidence_incomplete"
            assert "B7" in result.text and "C7" in result.text
        elif choice == "C7":
            assert result and not issues and result.partial_reason is None
            assert "C7 · 18" in result.text and ("C2 · 采样时长（秒）" in result.text) is header
        else:
            assert not result and issues[0].code == "table_field_mismatch"


@pytest.mark.anyio
async def test_original_columns_survive_paraphrases_without_lifting_actual_constraints() -> None:
    """同一摘录允许不同问法。选取全部同名列仍须保留歧义提示。"""
    frame = _station_frame()
    paraphrase = "YS-51 采集了多久，存在哪里？"
    for selection in (("A7", "C7", "D7"), ("A7", "B7", "C7", "D7")):
        observed = (_record(frame=frame),)
        excerpts = selected_cells((TableSelection("C1", selection),), observed)
        finish = TaskFinish(answer=quote_body(excerpts), citation_ids=("C1",), direct_quotes=excerpts)
        for question in (paraphrase, "YS-51 的采样时长及保存位置", "YS-51 采样时长多少秒？另看 D7",
                         "YS-51 采样时长(秒)和保存位置",
                         "YS-51 采样时长（秒）及保存位置"):
            result, issues = await validate_task_answer(
                finish, observations=observed, user_statements=(question,), is_root=True)
            assert result and not issues and result.partial_reason is None
            assert result.direct_quotes == excerpts and any("选列" in note for note in result.limitations)
        for question, code in (("YS-51 的采样时长多少米？", "unit"), ("YS-51 的预计时长 B2", "field")):
            if code == "field" and "B7" in selection:
                continue
            result, issues = await validate_task_answer(
                finish, observations=observed, user_statements=(question,), is_root=True)
            assert not result and issues[0].code == f"table_{code}_mismatch"
        result, issues = await validate_task_answer(
            finish, observations=observed, user_statements=("YS-51 的预计时长",), is_root=True,
            table_selections=(TableSelection("C1", selection, ("B2",)),))
        assert not result and issues[0].code == "table_field_mismatch"
    observed = (_record(frame=_station_frame("采样时长（秒）")),)
    for selection in (("A7", "C7", "D7"), ("A7", "B7", "C7", "D7")):
        excerpts = selected_cells((TableSelection("C1", selection),), observed)
        finish = TaskFinish(answer=quote_body(excerpts), citation_ids=("C1",), direct_quotes=excerpts)
        scope = tuple(cell[0] + "2" for cell in selection[1:])
        for columns in ((), scope):
            result, issues = await validate_task_answer(
                finish, observations=observed, user_statements=(paraphrase,), is_root=True,
                table_selections=(TableSelection("C1", selection, columns),))
            assert result and not issues and result.partial_reason == "evidence_incomplete"
            assert "B2" in result.text and "C2" in result.text


@pytest.mark.anyio
@pytest.mark.parametrize(("ref", "column", "cells", "goal", "code", "path"), [
    ("unknown", "C2", ["A7", "C7"], "高度", "table_selection_invalid", "citation_id"),
    ("C1", "C2", ["A7", "C8"], "高度", "table_cell_invalid", "cells"),
    ("C1", "C2", ["A7", "B7"], "高度", "table_field_mismatch", "cells"),
    ("C1", "C2", ["A7", "B7"], "高度 C7", "table_field_mismatch", "cells"),
    ("C1", "B2", ["A7", "B7"], "宽度是多少克", "table_unit_mismatch", "cells"),
])
async def test_public_row_feedback_only_addresses_writable_parameters(
    ref: str, column: str, cells: list[JsonValue], goal: str, code: str, path: str,
) -> None:
    """在模型可见的下一请求检查参数路径，拒绝把派生引文当成可写输入。"""
    async def read(_: TaskToolContext) -> TaskObservation:
        return _record()

    model = ScriptModel(
        native_tool_turn(("knowledge.search", {})),
        native_tool_turn(("task.prepare_answer", {"rows": [{"citation_id": ref, "columns": [column],
                                                            "cells": cells}]})),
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


@pytest.mark.anyio
async def test_measurement_alone_cannot_identify_an_object() -> None:
    """问题中的计量读数不能取代该行对象，纯数字编号仍可定位原行。"""
    for header, value, goal, valid in (("采样时长（秒）", "18", "西站的预计时长是 18 秒吗？", False),
                                       ("站号", "18", "18 的预计时长是多少秒？", True),
                                       ("站号", "7", "7 的预计时长是多少秒？", True),
                                       ("站号", "7", "17 的预计时长是多少秒？", False),
                                       ("站号", "7", "B7 的预计时长是多少秒？", False)):
        frame = _station_frame()
        headers, cells = frame["headers"], frame["cells"]
        assert isinstance(headers, list) and isinstance(cells, list)
        headers[2][1] = header
        cells[2][1] = value
        observed = (_record(frame=frame),)
        rows = (TableSelection("C1", ("C7", "B7"), ("B2",)),)
        quotes = selected_cells(rows, observed)
        finish = TaskFinish(answer=quote_body(quotes), citation_ids=("C1",), direct_quotes=quotes)
        result, issues = await validate_task_answer(
            finish, observations=observed, is_root=True, table_selections=rows, user_statements=(goal,))
        if valid:
            assert result and not issues
        else:
            assert not result and issues[0].code == "table_subject_mismatch"


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["agent.read", "agent.wait"])
async def test_delegated_sheet_citation_requires_the_original_row(tool: str) -> None:
    """子任务返回的引用不带原行区间。上级不能从整行任意摘值，读回原件后才可选格。"""
    original = _record(frame=_station_frame())
    handoff = replace(original, tool_ref=tool, data={})
    quote = TaskDirectQuote(citation_id="C1", text="D7 · 东站")
    finish = TaskFinish(answer=quote_body((quote,)), citation_ids=("C1",), direct_quotes=(quote,))
    result, issues = await validate_task_answer(
        finish, observations=(handoff,), is_root=True, user_statements=("YS-51 保存位置",))
    assert not result and issues[0].code == "table_context_required"
    assert read_rows((handoff, original)) == read_rows((original, handoff)) == read_rows((original,))


@pytest.mark.anyio
async def test_separately_addressed_rows_do_not_share_units() -> None:
    """两句各指一格时按原格核对单位。共同询问或未定位的单位仍约束各行。"""
    reader, context, _ = _setup(_workbook([table_row_bytes_v1(_station_frame(row=row)) for row in (7, 8)]))
    observed = (await reader.execute({}, context),)
    first, second = (c.citation_id for c in observed[0].citations)
    selection = (TableSelection(first, ("A7", "C7"), ("C2",)), TableSelection(second, ("A8", "D8"), ("D2",)))
    quotes = selected_cells(selection, observed)
    finish = TaskFinish(answer=quote_body(quotes), citation_ids=(first, second), direct_quotes=quotes)
    for rows in (selection, ()):
        result, issues = await validate_task_answer(
            finish, observations=observed, user_statements=("YS-52 的 C7 多少秒？YS-51 的 D8 存在哪里？",),
            is_root=True, table_selections=rows)
        assert not result and issues[0].code == "table_subject_mismatch"
        for question in ("YS-51 的 C7 多少秒？YS-52 的 D8 存在哪里？",
                         "YS-51 的 C7 多少秒；YS-52 的 D8 存在哪里？",
                         "YS-52 的 d8 存在哪里？YS-51 的 c7 多少秒？"):
            result, issues = await validate_task_answer(
                finish, observations=observed, user_statements=(question,), is_root=True, table_selections=rows)
            assert result and not issues and result.partial_reason is None
            assert "C7 · 18" in result.text and "D8 · 西站" in result.text
        for question, index in (
            ("YS-51 的 C7 多少米？YS-52 的 D8 存在哪里？", 0),
            ("YS-51 的 C7 是多少？YS-52 的 D8 多少秒？", 1),
            ("YS-51 的 C7 和 YS-52 的 D8 各多少秒？", 1),
            ("YS-51 的 C7 是多少？YS-52 的 D8 是多少？单位是秒。", 1),
        ):
            result, issues = await validate_task_answer(
                finish, observations=observed, user_statements=(question,), is_root=True, table_selections=rows)
            assert not result and issues[0].code == "table_unit_mismatch" and issues[0].index == index
