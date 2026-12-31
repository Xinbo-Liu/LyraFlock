"""通过任务执行器和公开投影核对多问补正、撤回与分支交付。"""

from dataclasses import replace

import pytest
from pydantic import JsonValue

from agent_contracts.tasks.models import SourceCitation, TaskObservation, TaskUserInput
from app.application.tasks.models import TaskState
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.user import task_result
from app.schemas.collaboration_message import BranchAddress, BranchReceipt, BranchStage
from tests.unit.tasks.support import CITATION, ScriptModel, Tool, native_tool_turn, setup_run, source_binding

_QUESTION = "北岸大学的距离是多少米？湿度呢？"
_DISTANCE = "北岸大学的距离为25米。"
_HUMIDITY = "北岸大学的湿度为60%。"


@pytest.mark.anyio
@pytest.mark.parametrize("resolution", ["missing", "declared", "corrected", "withdrawn", "restored"])
async def test_task_checks_current_scope_before_final_delivery(resolution: str) -> None:
    """模型少报一项时先给出纠错机会。无依据保留已核原句，不能生成追问或下载。"""
    async def read(_: TaskToolContext) -> TaskObservation:
        citations: tuple[SourceCitation, ...] = (replace(CITATION, quote=_DISTANCE),)
        if resolution == "corrected":
            citations += (replace(CITATION, citation_id="C2", quote=_HUMIDITY),)
        return TaskObservation(tool_ref="knowledge.search", status="success", text="已读取原文",
                               citations=citations, source_bindings=(source_binding(),))

    distance: JsonValue = {"name": "北岸大学的距离", "quotes": [0]}
    quote: JsonValue = {"citation_id": "C1", "text": _DISTANCE}
    first: dict[str, JsonValue] = {
        "direct_quotes": [quote], "checks": [distance, {"name": "湿度", "quotes": []}]
        if resolution == "declared" else [distance],
    }
    corrected: dict[str, JsonValue] = {
        "direct_quotes": [quote, {"citation_id": "C2", "text": _HUMIDITY}],
        "checks": [distance, {"name": "湿度", "quotes": [1]}],
    }
    model = ScriptModel(native_tool_turn(("knowledge.search", {"query": _QUESTION})),
                        native_tool_turn(("task.prepare_answer", first)),
                        native_tool_turn(("task.prepare_answer", corrected if resolution == "corrected" else first)))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    changes = {"withdrawn": ("撤回湿度这一项，只核实北岸大学的距离",),
               "restored": ("撤回湿度这一项", "重新核实湿度。")}
    inputs = tuple(TaskUserInput(round_number=1, question_step_ref=None, question=None, answer=s)
                   for s in changes.get(resolution, ()))
    run = store._save_run(run.model_copy(update={"goal": _QUESTION, "user_inputs": inputs}))
    result = await runner.run(run)
    assert result.result and not result.question and _DISTANCE in result.result.text
    if resolution not in {"withdrawn", "declared"}:
        assert len(model.requests) == 3
        assert any("answer_item_missing" in m.content_text for m in model.requests[-1].messages)
    if resolution in {"corrected", "withdrawn"}:
        assert result.state is TaskState.COMPLETED and task_result(result).available_formats
        assert ("湿度" in result.result.text) == (resolution == "corrected")
        assert not result.result.limitations
    else:
        assert result.state is TaskState.WAITING_INPUT and result.reason == "evidence_incomplete"
        assert "尚未核实湿度" in result.result.text and not task_result(result).available_formats


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["manual", "intermediate", "delivery"])
async def test_only_final_automatic_delivery_inherits_overall_questions(stage: BranchStage) -> None:
    async def read(_: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="knowledge.search", status="success", text="已读",
                               citations=(replace(CITATION, quote=_DISTANCE),), source_bindings=(source_binding(),))

    model = ScriptModel(native_tool_turn(("knowledge.search", {})), *(
        native_tool_turn(("task.prepare_answer", {"quotes_only": True, "citation_ids": ["C1"]})) for _ in range(2)))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    address = BranchAddress(group_ref="group_" + "1" * 32, key="summary", attempt=1, stage=stage,
                            objective=_QUESTION if stage != "manual" else None)
    receipt = BranchReceipt(branch=address, adopted=[], lineage=[]).model_dump(mode="json")
    run = store._save_run(run.model_copy(update={"goal": "核实北岸大学的距离。",
                                                "metadata": {"collaboration": receipt}}))
    result = await runner.run(run)
    assert result.result and _DISTANCE in result.result.text
    if stage == "delivery":
        assert result.state is TaskState.FAILED and result.reason == "evidence_incomplete"
        assert "湿度" in result.result.text and not task_result(result).available_formats
    else:
        assert result.state is TaskState.COMPLETED and "湿度" not in result.result.text
