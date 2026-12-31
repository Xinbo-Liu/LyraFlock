"""自动规划和任务调度共同使用真实会话、工作台成员及持久化操作记录。"""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from agent_contracts.runtime.execution_dispatch import (
    ExternalCallDispatch,
    ExternalCallKind,
    record_external_dispatch,
    record_model_usage,
)
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn, ModelUsage, StructuredModelRequest
from agent_contracts.tasks.models import TaskFinish
from app.infrastructure.postgres import PostgresDatabase
from tests.integration.business_workbench.parallel_support import ROOT, WorkbenchRuntime
from tests.integration.business_workbench.test_collaboration import _await, _done
from tests.integration.business_workbench.workbench_api_support import isolate_task_dependencies
from tests.unit.tasks.support import native_assistant_turn, task_answer_turn

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("prevalidated_windows_private_acl")]


def _request() -> dict[str, Any]:
    """显式选择两个已发布角色，不允许目录中其他条目参与。"""
    return {"operation_id": "coop_" + uuid4().hex, "goal": "整理春季活动的准备清单，汇总为团队简报。",
            "participants": [{"agent_id": key, "version": 1} for key in ("writing", "report")]}


async def _respond(content: str) -> ModelTurn:
    """模拟网关的派发和用量回执，验证账号、合同和幂等状态均已登记。"""
    invocation = "model_" + uuid4().hex
    await record_external_dispatch(ExternalCallDispatch(ExternalCallKind.MODEL, invocation, "a" * 64))
    await record_model_usage(invocation, ModelUsage(input_tokens=21, output_tokens=40))
    return native_assistant_turn(content)


def test_large_directory_requires_explicit_participants_before_dispatch(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超过模型能引用的候选数时先缩小范围，重放不派发，明确指定后可正常预览。"""
    model = isolate_task_dependencies(monkeypatch)
    with WorkbenchRuntime(tmp_path, postgres_test_databases).start() as client:
        path = f"/conversations/{client.create()}/collaborations"
        for i in range(25):
            agent = "agent_" + uuid4().hex
            client.post("/agents", operation_id=agent, scope="platform", configuration={
                "name": f"审校员{i}", "description": f"负责领域{i}的核对", "instructions": "核对简报",
                "collaboration": "auto",
            })
            response = client.http.put(ROOT + "/agents/" + agent, headers=client.headers,
                                       json={"expected_revision": 1, "action": "publish"})
            assert response.status_code == 200

        command = _request() | {"participants": [], "goal": "不用审校员1，请核对领域24的简报。"}
        result = client.post(path + "/plan", **command)
        assert result["status"] == "manual" and result["reason"] == "plan_too_large"
        assert client.post(path + "/plan", **command) == result
        assert model.generate_turn.await_count == 0

        async def answer(request: ModelRequest) -> ModelTurn:
            """显式指定后只有该角色进入规划请求。"""
            assert [c["名称"] for c in json.loads(request.messages[1].content_text)["候选人"]] == ["审校员24"]
            return await _respond('{"decision":{"steps":[{"agent":1,"goal":"核对简报"}]}}')

        model.generate_turn.side_effect = answer
        chosen = _request() | {"execute": False, "participants": [{"agent_id": agent, "version": 1}]}
        assert client.post(path + "/plan", **chosen)["status"] == "planned"
        assert not client.get(path)["items"] and not client.get("/tasks")["items"]


def test_automatic_goal_matches_selected_agents_and_replays_once(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一次目标自动规划和汇总，重传不派发模型，重启后仍只读取原组。"""
    model = isolate_task_dependencies(monkeypatch)
    calls: list[str] = []

    async def answer(request: ModelRequest) -> ModelTurn:
        """规划模型只获得当前公开专长；执行模型仍走独立受理与任务来源核验。"""
        if "拆解用户目标" in request.messages[0].content_text:
            calls.append("plan")
            assert not request.tools
            payload = json.loads(request.messages[1].content_text)
            assert [item["名称"] for item in payload["候选人"]] == ["写作助手", "报告撰写助手"]
            assert payload["可交付成果"] == ["会话正文", "工作台文件"]
            assert payload["附件"] == [] and payload["已选前置结果数"] == 0 and payload["执行时须全部参与"]
            assert "permitted_accounts" not in str(payload) and "instructions" not in str(payload)
            return await _respond(json.dumps({"decision": {"steps": [
                {"agent": 1, "goal": "列出活动清单"}, {"agent": 2, "goal": "整理简报", "needs": [1]},
            ]}}))
        # 规划使用结构化结果。执行中每个步骤均可直接追问，不需用空正文换取工具。
        assert not isinstance(request, StructuredModelRequest)
        assert any(t.tool_ref == "task.ask_user" for t in request.tools)
        if "整理简报" in request.messages[-1].content_text:
            calls.append("report")
            assert "交付步骤" in request.messages[0].content_text
            assert any(command["goal"] in item.content_text for item in request.messages)
            materials = [item for item in request.messages if item.tool_ref == "collaboration_inputs"]
            assert len(materials) == 1
            assert json.loads(materials[0].content_text) == {"drafts": [{"ordinal": 1, "text": "备好材料。"}]}
            assert all("备好材料" not in m.content_text for m in request.messages if m.role == "assistant")
            return await _respond("请团队成员按时备好材料。")
        assert "中间步骤" in request.messages[0].content_text
        objective, step = [m.content_text for m in request.messages if m.role == "user"]
        assert command["goal"] in objective and step == "列出活动清单"
        assert not any(m.tool_ref == "collaboration_inputs" for m in request.messages)
        calls.append("draft")
        return await _respond("备好材料。")

    model.generate_turn.side_effect = answer
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    quota = replace(runtime.plan.request_governance, message_account_rate_limit_per_minute=2,
                    message_conversation_rate_limit_per_minute=2)
    runtime.plan = replace(runtime.plan, request_governance=quota)
    with runtime.start() as client:
        path = f"/conversations/{client.create()}/collaborations"
        command = _request()
        response = client.post(path + "/plan", **command)
        assert response["status"] == "planned", response
        group = response["group"]["group_ref"]
        assert client.post(path + "/plan", **command)["group"]["group_ref"] == group
        result = _await(client, path + "/" + group, _done)
        assert result["state"] == "completed", result["nodes"]
        assert result["plan"]["mode"] == "auto"
        assert client.submit(path + "/plan", command | {"goal": "已改动"}).status_code == 409
    with runtime.start() as client:
        assert client.post(path + "/plan", **command)["group"]["state"] == "completed"
        # 已完成的两个分支用完本分钟账号额度。重新登录后可以重放，另开会话不能多发一条。
        denied = client.submit(f"/conversations/{client.create()}/messages", {
            "message_text": "不应派发", "idempotency_key_ref": "idem_account_limit", "parallel": True,
        })
        assert denied.status_code == 429 and 0 < int(denied.headers["retry-after"]) <= 60
        assert calls == ["plan", "draft", "report"]


def test_question_and_malformed_proposal_do_not_start_tasks(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """追问、未授权角色、无效结构和未知结果均不启动执行任务，重传也不会第二次派发。"""
    model = isolate_task_dependencies(monkeypatch)
    replies = iter([
        '{"question":"简报的目标读者是谁？"}',
        '{"steps":[{"agent":6,"goal":"越权"}]}',
        '{"steps":[{"agent":1,"goal":"读取","mcp":{"plugin_ids":["new"]}}]}',
        '{"steps":[{"agent":1,"goal":"整理"},{"agent":2,"goal":"归纳","needs":[1]}]}',
    ])

    async def answer(request: ModelRequest) -> ModelTurn:
        """响应四次不同的显式请求。"""
        return await _respond('{"decision":' + next(replies) + '}')

    model.generate_turn.side_effect = answer
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    with runtime.start() as client:
        path = f"/conversations/{client.create()}/collaborations"
        forged = _request() | {"participants": [{"agent_id": "writing", "version": 77}]}
        assert client.submit(path + "/plan", forged).status_code == 403
        for expected in ("clarification", "manual", "manual", "planned"):
            payload = _request() | {"execute": False}
            reply = client.post(path + "/plan", **payload)
            assert reply["status"] == expected, reply
            assert client.post(path + "/plan", **payload) == reply
            if expected == "clarification":
                assert reply["question"] == "简报的目标读者是谁？"
        assert client.get(path)["items"] == [] and not client.get("/tasks")["items"]
        assert model.generate_turn.await_count == 4


def test_knowledge_scope_conflict_and_revocation_have_distinct_step_diagnostics(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """初始选材冲突不能建组或泄露角色绑定，原计划遇到版本变化或撤权也不能启动第一步。"""
    model = isolate_task_dependencies(monkeypatch)
    space = "019540a3-13ab-76ef-ba53-ea8ffc832971"
    selected = "019540a3-13ab-76ef-ba53-ea8ffc832972"
    private = "019540a3-13ab-76ef-ba53-ea8ffc832973"

    async def answer(request: ModelRequest) -> ModelTurn:
        """步骤顺序与指定参与者相反，汇总步骤也须核对本次选材。"""
        assert all(ref not in request.messages[1].content_text for ref in (space, private, selected))
        return await _respond('{"decision":{"steps":['
                              '{"agent":2,"goal":"核对手册"},{"agent":1,"goal":"汇总草稿","needs":[1]}]}}')

    model.generate_turn.side_effect = answer
    with WorkbenchRuntime(tmp_path, postgres_test_databases).start() as client:
        path = f"/conversations/{client.create()}/collaborations"

        def change(agent: str, revision: int, **options: Any) -> None:
            """通过目录接口修改权限或发布当前草稿。"""
            response = client.http.put(ROOT + "/agents/" + agent, headers=client.headers,
                                       json={"expected_revision": revision, **options})
            assert response.status_code == 200

        def publish(name: str, source: str) -> dict[str, Any]:
            """同名汇总员只有可用资料范围不同。"""
            identity = "agent_" + uuid4().hex
            client.post("/agents", operation_id=identity, scope="platform", configuration={
                "name": name, "description": name, "instructions": "核对所选资料", "collaboration": "auto",
                "knowledge": [{"space_ref": space, "source_refs": [source]}],
            })
            change(identity, 1, action="publish")
            return {"agent_id": identity, "version": 1}

        reviewer = publish("审阅员", selected)
        reporter = publish("汇总员", selected)
        limited = publish("汇总员", private)
        choice = {"space_ref": space, "source_refs": [selected]}
        command = _request() | {"goal": "核对手册并汇总", "execute": False, "knowledge": choice,
                                "participants": [reporter, reviewer]}
        preview = client.post(path + "/plan", **command)
        assert preview["status"] == "planned" and preview["group"] is None
        steps = preview["plan"]["steps"]
        assert steps[1]["needs"] == [steps[0]["key"]]
        assert all(step["knowledge"]["source_refs"] == [selected] for step in steps)

        for execute in (False, True):
            denied = command | {"operation_id": "coop_" + uuid4().hex, "participants": [limited, reviewer],
                                "execute": execute}
            result = client.post(path + "/plan", **denied)
            assert {key: value for key, value in result.items() if value is not None} == {
                "status": "manual", "reason": "agent_knowledge_denied", "step_number": 2, "participant_number": 1,
            }
            assert client.post(path + "/plan", **denied) == result
            assert client.submit(path + "/plan", denied | {"goal": "改目标"}).status_code == 409

        conflict = [steps[0], steps[1] | {"agent": limited}]
        fixed = denied | {"operation_id": "coop_" + uuid4().hex, "fixed": conflict}
        manual = {"goal": command["goal"], "operation_id": "coop_" + uuid4().hex, "steps": conflict}
        for response in (client.submit(path + "/plan", fixed), client.submit(path, manual)):
            assert response.status_code == 403
            assert response.json() == {"reason": "agent_knowledge_denied", "step_number": 2}

        identity = reporter["agent_id"]
        config = client.get("/agents/" + identity)["configuration"]
        for revision, update, status, reason in (
            (2, {"description": "汇总说明"}, 409, "agent_version_changed"),
            (4, {"permitted_accounts": ["other_account"]}, 404, "agent_unavailable"),
        ):
            change(identity, revision, action="save", configuration=config | update)
            change(identity, revision + 1, action="publish")
            for target, body in ((path, manual | {"steps": steps}), (path + "/plan", command | {"fixed": steps})):
                response = client.submit(target, body | {"operation_id": "coop_" + uuid4().hex})
                assert response.status_code == status
                assert response.json() == {"reason": reason, "step_number": 2}
        assert model.generate_turn.await_count == 3
        assert not client.get(path)["items"] and not client.get("/tasks")["items"]


def test_rollout_limits_reject_new_requests_but_keep_history(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """收紧新任务入口后，既有组可查可收束，目录关闭仍按原授权读取先前结果。"""
    model = isolate_task_dependencies(monkeypatch)

    async def answer(request: ModelRequest) -> ModelTurn:
        """不允许关闭自动规划后发生任何实际的模型规划。"""
        assert "拆解用户目标" not in request.messages[0].content_text
        return await task_answer_turn(request, TaskFinish(answer="按约定完成。"))

    model.generate_turn.side_effect = answer
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    original = runtime.plan
    runtime.plan = replace(original, conversation=replace(original.conversation, workbench_collaboration_mode="manual"))
    command = {"operation_id": "coop_" + uuid4().hex, "goal": "安排活动",
               "steps": [{"key": "a", "goal": "确认活动", "agent": {"agent_id": "writing", "version": 1}}]}
    with runtime.start() as client:
        chat = "/conversations/" + client.create()
        path = chat + "/collaborations"
        assert client.get("/agents")["collaboration_mode"] == "manual"
        assert client.submit(path + "/plan", _request()).status_code == 409
        assert client.submit(path, command | {"mode": "auto"}).status_code == 409
        assert not client.get(path)["items"] and not model.generate_turn.called
        group = client.post(path, **command)["group_ref"]
        view = _await(client, path + "/" + group, _done)
        assert view["state"] == "completed"
        task = "/tasks/" + view["nodes"][0]["task_ref"]
        assert client.get(task + "/progress")["branch"]["key"] == "a"
    runtime.plan = replace(original, conversation=replace(original.conversation, workbench_collaboration_mode="paused"))
    with runtime.start() as client:
        assert client.get("/agents")["collaboration_mode"] == "paused"
        assert client.post(path, **command)["group_ref"] == group
        another = command | {"operation_id": "coop_" + uuid4().hex}
        assert client.submit(path, another).status_code == 409
        assert client.submit(path + "/plan", _request()).status_code == 409
        assert client.get(path + "/" + group) == view
        assert model.generate_turn.await_count == 1
    runtime.plan = replace(original, conversation=replace(original.conversation, workbench_agents_enabled=False))
    with runtime.start() as client:
        boot = client.get("/bootstrap")
        assert not boot["agents_enabled"] and boot["parallel_task_limit"] == 0
        assert client.http.get(ROOT + "/agents").status_code == 503
        assert client.submit(path, another).status_code == 503
        assert client.submit(chat + "/messages", {
            "message_text": "请回答", "idempotency_key_ref": "idempotent_paused",
            "agent": {"agent_id": "writing", "version": 1},
        }).status_code == 503
        assert client.submit(chat + "/messages", {
            "message_text": "请回答", "idempotency_key_ref": "idempotent_parallel_paused", "parallel": True,
        }).status_code == 403
        assert client.get(task)["agent"]["name"] == "写作助手"
        assert "按约定完成" in str(client.get(task + "/result")["outputs"])
        assert model.generate_turn.await_count == 1
        ordinary = client.post(chat + "/messages", message_text="普通对话", idempotency_key_ref="idempotent_plain")
        assert client.stream(ordinary["display"]["cards"][0]["task_ref"])["state"] == "completed"
        assert model.generate_turn.await_count == 2
