"""模型建议不具有工具、授权、任务身份和关键性控制权。"""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from jsonschema import Draft202012Validator

from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind, record_external_dispatch
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn, StructuredModelRequest
from app.application.agents.directory import AgentError
from app.application.collaboration.access import CollaborationAccess
from app.application.collaboration.planner import AutomaticPlanner
from app.application.collaboration.planning_model import PlanningModel
from app.application.collaboration.proposal import Candidate, build_request, to_plan
from app.schemas.agents import AgentChoice, AgentConfiguration, AgentProfile
from app.schemas.collaboration import CollaborationStep
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.planning import PlanningRequest, PlanningResult
from tests.identity_access_test_support import build_test_trusted_context
from tests.unit.tasks.support import native_assistant_turn

pytestmark = pytest.mark.unit

_WRITER = AgentChoice(agent_id="writing", version=2)
_REPORT = AgentChoice(agent_id="report", version=3)
_CANDIDATES = [
    Candidate(_WRITER, AgentProfile(name="写作助手", description="审阅、归纳"), True),
    Candidate(_REPORT, AgentProfile(name="报告助手", description="汇总报告"), False),
]


def _request(**options: Any) -> PlanningRequest:
    """每个测试独立构造经过前端和服务端共同约束的用户请求。"""
    return PlanningRequest(goal="排练通知", operation_id="coop_" + "0" * 32, **options)


@pytest.mark.parametrize("body", [
    "", "{}", '[]', '说明\\n{"question":"时间？"}', '{"question":"时间？","question":"场所？"}',
    '{"question":"时间？","steps":[{"agent":1,"goal":"通知"}]}',
    '{"question":"何时？","tools":[]}', '{"question":" "}',
    '{"steps":[{"agent":true,"goal":"编写"}]}', '{"steps":[{"agent":0,"goal":"编写"}]}',
    '{"steps":[{"agent":3,"goal":"编写"}]}', '{"steps":[{"agent":1,"goal":"建议","required":false}]}',
    '{"steps":[{"agent":1,"goal":"编写","needs":[1]}]}', '{"steps":[{"agent":1,"goal":"编写","files":[1]}]}',
    '{"steps":[{"agent":1,"goal":"编写"},{"agent":2,"goal":"违规前置","needs":[0]}]}',
    '{"steps":[{"agent":1,"goal":"编写"},{"agent":2,"goal":"漏汇总"}]}',
    '{"steps":[{"agent":1,"goal":"编写"},{"agent":2,"goal":"汇总","needs":[1,1]}]}',
    '{"steps":[{"agent":1,"goal":"编写","tool_refs":["all"]}]}',
    '{"steps":[{"agent":1,"goal":"编写","model_profile":{}}]}',
])
def test_reject_invalid_and_privileged_proposal(body: str) -> None:
    """混合文本、重复键、未授权、图引用异常和夹带配置均不能进入执行链。"""
    with pytest.raises(ValueError):
        to_plan(_request(), _CANDIDATES, native_assistant_turn('{"decision":' + body + '}'))


def test_truncated_turn_cannot_create_plan() -> None:
    """即使截断输出恰好是完整 JSON 也无法确认模型确已完成。"""
    turn = replace(native_assistant_turn('{"decision":{"steps":[{"agent":1,"goal":"通知"}]}}'),
                   finish_reason="length_limit")
    with pytest.raises(ValueError):
        to_plan(_request(), _CANDIDATES, turn)


@pytest.mark.parametrize(("has_space", "selected"), [(False, False), (True, False), (True, True)])
def test_planning_distinguishes_selected_knowledge_from_attachments(has_space: bool, selected: bool) -> None:
    """规划可分配已选资料的查阅工作，不能获得资料标识或把资料当作附件。"""
    space = "019540a3-13ab-76ef-ba53-ea8ffc832971"
    source = "019540a3-13ab-76ef-ba53-ea8ffc832972"
    knowledge = ConversationMessageKnowledge(space_ref=space if has_space else None,
                                            source_refs=[source] if selected else [])
    text = build_request(_request(knowledge=knowledge), _CANDIDATES, [], "trc_planning").messages[1].content_text
    payload = json.loads(text)
    assert payload["已指定知识范围"] is has_space
    assert payload["已选知识资料数"] == int(selected)
    assert payload["附件"] == [] and space not in text and source not in text


def test_fixed_step_and_explicit_candidates_come_only_from_user() -> None:
    """保留原版角色、前置及附件归属，模型既不能覆盖原键也不能增加执行能力。"""
    first = CollaborationStep(key="auto_2", agent=_WRITER, goal="确认排练安排", attachment_refs=["att_original"])
    command = _request(fixed=[first], participants=[_WRITER, _REPORT])
    request = build_request(command, _CANDIDATES, [], "trc_planning")
    text = request.messages[1].content_text
    assert "att_original" not in text and not request.tools
    assert json.loads(text)["保留步骤"] == [{"序号": 1, "agent": 1, "goal": first.goal, "needs": []}]
    plan = to_plan(command, _CANDIDATES, native_assistant_turn(
        '```json\n{"decision":{"steps":[{"agent":2,"goal":"整理通知","needs":[1]}]}}\n```',
    )).plan
    assert plan is not None and plan.mode == "auto"
    assert plan.steps[0] == first and plan.steps[1].key == "auto_2_"
    assert plan.steps[1].needs == [first.key] and plan.steps[1].agent == _REPORT and not plan.steps[1].attachment_refs
    with pytest.raises(ValueError):
        to_plan(command, _CANDIDATES, native_assistant_turn(
            '{"decision":{"steps":[{"agent":1,"goal":"替代报告","needs":[1]}]}}',
        ))


@pytest.mark.parametrize(("agent", "files"), [(2, [1]), (1, []), (1, [0]), (1, [2]), (1, [1, 1]), (1, [True])])
def test_selected_files_are_required_and_scoped(agent: int, files: list[int]) -> None:
    """明确选中的每份材料都要在获准使用原件的步骤出现。"""
    command = _request(attachment_refs=["att_one"])
    body = json.dumps({"steps": [{"agent": agent, "goal": "阅读", "files": files}]})
    with pytest.raises(ValueError):
        to_plan(command, _CANDIDATES, native_assistant_turn('{"decision":' + body + '}'))


@pytest.mark.parametrize("structured", [True, False])
def test_planning_respects_bound_output_capability(structured: bool) -> None:
    """同一规划按模型能力选择输出协议，保留工具禁用与服务端候选检查。"""
    command = _request()
    request = build_request(command, _CANDIDATES, [], "trc_planning")
    gateway = Mock()
    gateway.generate_turn = AsyncMock(return_value=native_assistant_turn(
        '{"decision":{"steps":[{"agent":3,"goal":"编写","needs":[],"files":[]}]}}',
    ))
    config = Mock(bind=Mock(return_value=gateway))
    config.resolve = AsyncMock(return_value=SimpleNamespace(timeout_seconds=15, structured_output=structured))
    planner = PlanningModel(Mock(), config, asyncio.Semaphore(1), 10)
    turn = asyncio.run(planner.propose(request, None, AsyncMock(), AsyncMock()))
    submitted = gateway.generate_turn.await_args.args[0]
    gateway.validate_request.assert_called_once_with(submitted)
    assert isinstance(submitted, StructuredModelRequest) == structured
    assert not submitted.tools and submitted.messages == request.messages
    if structured:
        validator = Draft202012Validator(json.loads(submitted.response_schema_json))
        steps = [{"agent": 1, "goal": "编写", "needs": [], "files": []}]
        for value in ({"question": "何时开始？"}, {"steps": steps}):
            validator.validate({"decision": value})
        invalid: object
        for invalid in ({"question": "何时开始？", "steps": steps}, {"steps": []}, {"steps": steps * 7}, {}):
            assert not validator.is_valid({"decision": invalid})
    with pytest.raises(ValueError):
        to_plan(command, _CANDIDATES, turn)


@pytest.mark.parametrize("body", [
    '{"question":"时间？","steps":[]}', '{"steps":[]}', '{"question":null}', '{"steps":null}',
    '{"steps":[{"agent":1,"goal":"写作"}],"question":null}',
])
def test_plan_decision_never_mixes_questions_and_steps(body: str) -> None:
    """网关没有结构约束时也不能同时采纳问题与执行步骤。"""
    with pytest.raises(ValueError):
        to_plan(_request(), _CANDIDATES, native_assistant_turn('{"decision":' + body + '}'))


@pytest.mark.anyio
@pytest.mark.parametrize(("fixed", "denial", "expected"), [
    (True, "agent_knowledge_denied", "agent_knowledge_denied"),
    (True, "agent_version_changed", "agent_changed"),
    (False, "agent_unavailable", "agent_changed"),
])
async def test_planning_rechecks_preserve_step_denial(fixed: bool, denial: str, expected: str) -> None:
    """保留步骤在派发前复核，自动匹配的步骤在提案后复核。两者都不能回显目录或未经授权的计划。"""
    config = AgentConfiguration(name="核对员", description="核对手册", instructions="确认版本", collaboration="auto")
    card = SimpleNamespace(agent_id=_WRITER.agent_id, published_version=_WRITER.version, can_use=True,
                           published_profile=config.profile(), published_usage=None)
    refreshed = [] if fixed and denial == "agent_version_changed" else [card]
    directory = Mock(catalog=AsyncMock(side_effect=[[card], refreshed]))
    failure = config.model_copy(update={"knowledge": []}) if denial == "agent_knowledge_denied" else AgentError(denial)
    directory.resolve = AsyncMock(side_effect=[config, failure] if fixed else [failure])
    access = CollaborationAccess(Mock(agent_directory=directory), Mock(), Mock(snapshot=AsyncMock()))
    journal = AsyncMock(begin=AsyncMock(return_value=None))

    async def answer(request: ModelRequest) -> ModelTurn:
        """若派发前被拒，网关不能登记调用或返回提案。"""
        await record_external_dispatch(ExternalCallDispatch(ExternalCallKind.MODEL, "model_test", "a" * 64))
        return native_assistant_turn('{"decision":{"steps":[{"agent":1,"goal":"核对"}]}}')

    model = PlanningModel(Mock(generate_turn=AsyncMock(side_effect=answer)), None, asyncio.Semaphore(1), 10)
    step = CollaborationStep(key="first", agent=_WRITER, goal="核对",
                             knowledge=ConversationMessageKnowledge(space_ref="019540a3-13ab-76ef-ba53-ea8ffc832971"))
    command = _request(fixed=[step] if fixed else [])
    planner = AutomaticPlanner(journal, access, model)
    result = await planner.propose(build_test_trusted_context(scope_refs=()), "c", command)
    assert result.model_dump(exclude_none=True) == {"status": "manual", "reason": expected, "step_number": 1}
    assert journal.dispatch.await_count == (0 if fixed else 1)
    journal.finish.assert_awaited_once()


def test_step_diagnostics_read_old_replies_and_reject_invalid_positions() -> None:
    """旧台账不含步骤号，不能用当前目录推断历史故障位置。"""
    reply = PlanningResult.model_validate_json('{"status":"manual","reason":"agent_changed"}')
    assert reply.step_number is None and reply.participant_number is None
    for location in ({}, {"step_number": 0}, {"step_number": 7}, {"step_number": 2, "participant_number": 7}):
        with pytest.raises(ValueError):
            PlanningResult.model_validate({"status": "manual", "reason": "agent_knowledge_denied", **location})
