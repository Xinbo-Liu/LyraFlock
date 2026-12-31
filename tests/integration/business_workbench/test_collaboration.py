"""工作台通过真实登录、消息租约、PostgreSQL 和任务执行器验证协作图。"""

import json
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from agent_contracts.runtime.native_model import MessageRole, ModelRequest, ModelTurn
from agent_contracts.tasks.models import TaskAskUser, TaskFinish
from agent_runtime.errors import ModelNotDispatched, ModelUnavailable
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.message_execution import MessageExecutionCoordinator
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.context import TrustedContext
from app.schemas.conversation import ConversationMessageData
from app.schemas.response import ErrorCode
from tests.integration.business_workbench.parallel_support import ROOT, BrowserSession, WorkbenchRuntime
from tests.integration.business_workbench.workbench_api_support import isolate_task_dependencies
from tests.unit.tasks.support import task_answer_turn, task_ask_user_turn

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("prevalidated_windows_private_acl")]

type View = dict[str, Any]


def _plan(*keys: str) -> View:
    """用多个独立分支和一个汇总步骤检验扇入。"""
    branches: list[View] = [
        {"key": key, "goal": "整理编号" + key, "agent": {"agent_id": "writing", "version": 1}} for key in keys
    ]
    return {"goal": "准备发布", "operation_id": "coop_" + uuid4().hex,
            "steps": [*branches, {"key": "report", "goal": "输出汇总", "needs": list(keys),
                                  "agent": {"agent_id": "report", "version": 1}}]}


def _await(client: BrowserSession, path: str, check: Callable[[View], bool]) -> View:
    """等待可观察的状态转换。失败时只打印步骤及公开原因，不带身份材料。"""
    start = time.monotonic()
    while True:
        view = client.get(path)
        if check(view):
            return view
        state = [(node["key"], node["state"], node["reason"]) for node in view["nodes"]]
        assert time.monotonic() - start < 9, (view["state"], state)
        time.sleep(0.08)


def _done(view: View) -> bool:
    """观察终态或必须介入的阻塞，快速诊断受理失败。"""
    return view["state"] in {"completed", "partial", "waiting", "cancelled"}


def test_fan_in_commit_replay_and_branch_retry(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """三条分支独立，汇总只接收明确前置。重放不创建副本，调整单支保留其他结果。"""
    model = isolate_task_dependencies(monkeypatch)
    observed: list[tuple[str, str]] = []
    delivered: list[str] = []
    original = MessageExecutionCoordinator.execute

    async def lose_receipt(self: MessageExecutionCoordinator[TrustedContext], **kwargs: Any) -> ConversationMessageData:
        """第一次已提交后丢失响应，迫使调度器按数据库事实恢复。"""
        response = await original(self, **kwargs)
        delivered.append(response.message_id)
        if len(delivered) == 1:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        return response

    monkeypatch.setattr(MessageExecutionCoordinator, "execute", lose_receipt)

    async def answer(request: ModelRequest) -> ModelTurn:
        """记录模型实际接到的上下文并返回有识别度的独立答案。"""
        raw = " ".join(message.content_text or "" for message in request.messages)
        goal = str(request.messages[-1].content_text)
        observed.append((goal, raw))
        return await task_answer_turn(request, TaskFinish(answer="已核对编号" + goal[-1] + "。"))

    model.generate_turn.side_effect = answer
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    with runtime.start() as client:
        conversation = client.create()
        path = f"/conversations/{conversation}/collaborations"
        assert client.get("/agents")["collaboration_enabled"]
        plan = _plan("a", "b", "c")
        initial = client.post(path, **plan)
        assert initial["nodes"][-1]["state"] == "pending"
        group = path + "/" + initial["group_ref"]
        assert client.post(path, **plan)["group_ref"] == initial["group_ref"]
        assert client.submit(path, plan | {"goal": "另一目标"}).status_code == 409
        result = _await(client, group, _done)
        assert result["state"] == "completed", result["nodes"]
        assert [v["task_ref"] for v in result["nodes"][-1]["adopted"]] == [
            node["task_ref"] for node in result["nodes"][:-1]
        ]
        assert len(observed) == len(set(delivered)) == len(delivered) == 4
        assert all("已核对编号" not in raw for _, raw in observed[:-1])
        assert all("准备发布" not in raw for _, raw in observed)
        assert all("已核对编号" + key in observed[-1][1] for key in "abc")
        assert client.get(path)["items"] == [result]
        assert client.submit(group + "/control", {"expected_revision": 1, "action": "retry",
                                                   "step_key": "a"}).status_code == 409
        stale = plan["steps"][1] | {"agent": {"agent_id": "writing", "version": 2}}
        rejected = client.submit(group + "/control", {"expected_revision": result["revision"], "action": "revise",
                                                      "step_key": "b", "replacement": stale})
        assert rejected.status_code == 409
        assert rejected.json() == {"reason": "agent_version_changed", "step_number": 2}
        edit = plan["steps"][0] | {"goal": "整理编号d"}
        client.post(group + "/control", expected_revision=result["revision"], action="revise",
                    step_key="a", replacement=edit)
        changed = _await(client, group, _done)
        assert changed["state"] == "completed", changed["nodes"]
        assert [node["attempt"] for node in changed["nodes"]] == [2, 1, 1, 2]
        assert changed["nodes"][1:3] == result["nodes"][1:3]
        assert len(observed) == 6 and "已核对编号d" in observed[-1][1] and "已核对编号a" not in observed[-1][1]
        assert len(client.get(f"/conversations/{conversation}")["messages"]) == 12


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_waiting_branch_survives_restart(
    mode: str, tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实进程资源重建后只续原任务的补答轮，汇总不会提前占用推理。"""
    model = isolate_task_dependencies(monkeypatch)
    calls: Counter[str] = Counter()

    async def ask(request: ModelRequest) -> ModelTurn:
        """首次缺少信息，收到用户补答后才能交付。"""
        # 时钟提示中也会出现“本周”。只有原问题的工具回执可以证明用户已经补答。
        replies = [message for message in request.messages
                   if message.role is MessageRole.TOOL and message.tool_ref == "task.ask_user"]
        if any(message.role is MessageRole.USER and message.content_text == "输出汇总"
               for message in request.messages):
            calls["summary"] += 1
        elif not replies:
            assert any(t.tool_ref == "task.ask_user" for t in request.tools)
            calls["ask"] += 1
            return task_ask_user_turn(TaskAskUser(question="具体的时间范围是什么？"))
        else:
            assert len(replies) == 1
            reply = replies[0]
            assert reply.tool_call_ref == snapshot["question_step_ref"]
            assert json.loads(reply.content_text or "{}") == {
                "question_step_ref": reply.tool_call_ref, "round_number": 1,
                "selected_option_id": None, "answer": "本周",
            }
            if any(tool.tool_ref == "task.prepare_answer" for tool in request.tools):
                calls["prepare"] += 1
            else:
                calls["answer"] += 1
        return await task_answer_turn(request, TaskFinish(answer="整理已完成。"))

    model.generate_turn.side_effect = ask
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    with runtime.start() as client:
        conversation = "/conversations/" + client.create()
        path = conversation + "/collaborations"
        plan = _plan("one") | {"mode": mode}
        group = path + "/" + client.post(path, **plan)["group_ref"]
        waiting = _await(client, group, _done)
        assert waiting["plan"]["mode"] == mode
        assert [node["state"] for node in waiting["nodes"]] == ["waiting", "pending"]
        assert not waiting.get("drafts")
        ref = waiting["nodes"][0]["task_ref"]
        assert calls == {"ask": 1}
    with runtime.start() as client:
        assert client.post(path, **plan)["nodes"][0]["task_ref"] == ref
        snapshot = client.get("/tasks/" + ref)
        client.post(conversation + "/messages", idempotency_key_ref="idem_answer_collaboration", interaction={
            "kind": "answer_task", "task_ref": ref, "round_number": 1,
            "question_step_ref": snapshot["question_step_ref"],
            "expected_revision": snapshot["revision"], "answer": {"text": "本周"},
        })
        result = _await(client, group, lambda view: view["state"] == "completed")
        assert result["nodes"][-1]["adopted"][0]["round_number"] == 2
        assert calls == {"ask": 1, "prepare": 1, "answer": 1, "summary": 1}


@pytest.mark.parametrize("restore_first", [False, True])
def test_role_withdrawal_preserves_the_original_question_until_stop(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
    restore_first: bool,
) -> None:
    """失权期间可停止原分支。先恢复则继续原问题，后恢复不能重新激活已停止的问题。"""
    model = isolate_task_dependencies(monkeypatch)
    model.generate_turn.side_effect = lambda request: task_ask_user_turn(TaskAskUser(question="请确认截止日期。"))
    with WorkbenchRuntime(tmp_path, postgres_test_databases).start() as client:
        conversation = client.create()
        path = f"/conversations/{conversation}/collaborations"
        group = path + "/" + client.post(path, **_plan("one"))["group_ref"]
        waiting = _await(client, group, _done)
        ref = waiting["nodes"][0]["task_ref"]
        assert client.get("/tasks/" + ref)["state"] == "waiting_input"
        role = ROOT + "/agents/writing"
        assert client.http.put(role, headers=client.headers,
                               json={"action": "disable", "expected_revision": 1}).status_code == 200
        denied = _await(client, group, lambda v: v["nodes"][0].get("reason") == "authorization_revoked")
        assert denied["nodes"][0]["state"] == "waiting"

        def restore() -> None:
            assert client.http.put(role, headers=client.headers,
                                   json={"action": "publish", "expected_revision": 2}).status_code == 200

        current = denied
        if restore_first:
            restore()
            current = _await(client, group, lambda v: v["nodes"][0].get("reason") == "user_input")
            assert current["nodes"][0]["task_ref"] == ref and current["nodes"][0]["round_number"] == 1
        client.post(group + "/control", expected_revision=current["revision"], action="stop")
        _await(client, group, lambda v: v["state"] == "cancelled")
        assert not client.get(f"/tasks?conversation_id={conversation}&active_only=true")["items"]
        if not restore_first:
            restore()
        assert client.get("/tasks/" + ref)["state"] == "cancelled"
        assert model.generate_turn.await_count == 1


def test_explicit_sources_scope_version_and_live_revocation(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """前置任务必须同一会话且版本准确。撤销前置角色后，派生结果停止授权，后续也不能采用。"""
    model = isolate_task_dependencies(monkeypatch)
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    with runtime.start() as client:
        path = f"/conversations/{client.create()}"
        original = client.post(path + "/messages", message_text="准备资料", idempotency_key_ref="idem_prior",
                               parallel=True, agent={"agent_id": "writing", "version": 1})
        ref = original["display"]["cards"][0]["task_ref"]
        prior = client.stream(ref)
        assert prior["state"] == "completed"
        version = {"task_ref": ref, "round_number": 1, "revision": prior["revision"]}
        plan = _plan()
        branch = plan["steps"][0]
        branch["sources"] = [version | {"revision": prior["revision"] + 1}]
        path += "/collaborations"
        assert client.submit(path, plan).status_code == 409
        branch["sources"] = [version]
        assert client.submit(f"/conversations/{client.create()}/collaborations", plan).status_code in {403, 409}
        group = path + "/" + client.post(path, **plan)["group_ref"]
        done = _await(client, group, _done)
        assert done["state"] == "completed"
        result = "/tasks/" + done["nodes"][0]["task_ref"] + "/result"
        assert client.get(result)
        response = client.http.put(ROOT + "/agents/writing", headers=client.headers,
                                   json={"action": "disable", "expected_revision": 1})
        assert response.status_code == 200
        assert client.http.get(ROOT + result).status_code in {403, 404, 409}
        assert client.submit(path, plan | {"operation_id": "coop_" + uuid4().hex}).status_code == 403
        assert model.generate_turn.await_count == 2


def test_stop_step_partial_and_whole_group(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停止单支保留其他任务；未确认缩减范围时不执行汇总；停止整组取消未完分支。"""
    model = isolate_task_dependencies(monkeypatch)
    partial: list[bool] = []

    async def ask(request: ModelRequest) -> ModelTurn:
        """只有依赖确已跳过时，汇总模型才能看到明确的缺项说明。"""
        raw = " ".join(message.content_text or "" for message in request.messages)
        if "输出汇总" in raw:
            partial.append("缺失的步骤" in raw and "步骤 1 · 写作助手" in raw)
            return await task_answer_turn(request, TaskFinish(answer="有一项未完成。"))
        return task_ask_user_turn(TaskAskUser(question="采用哪个版本？"))

    model.generate_turn.side_effect = ask
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    with runtime.start() as client:
        path = f"/conversations/{client.create()}/collaborations"
        group = path + "/" + client.post(path, **_plan("a"))["group_ref"]
        waiting = _await(client, group, _done)
        client.post(group + "/control", expected_revision=waiting["revision"], action="stop_step", step_key="a")
        blocked = _await(client, group, _done)
        assert [n["state"] for n in blocked["nodes"]] == ["cancelled", "blocked"]
        assert not blocked.get("drafts")
        action = {"expected_revision": blocked["revision"], "action": "skip", "step_key": "a"}
        assert client.submit(group + "/control", action).status_code in {400, 422}
        client.post(group + "/control", **action, confirm_partial=True)
        done = _await(client, group, _done)
        assert done["state"] == "partial" and done["missing"] == ["a"]
        assert done["nodes"][-1]["partial"] and partial == [True]
        assert not done.get("drafts")
        final = done["nodes"][-1]
        ref = final["task_ref"]
        assert final["state"] == "failed" and final["reason"] == "evidence_incomplete"
        result = client.get("/tasks/" + ref + "/result")
        assert not result["available_formats"]
        output = result["outputs"][0]["output_ref"]
        url = f"{ROOT}/tasks/{ref}/rounds/1/outputs/{output}/download"
        assert client.http.get(url, params={"format": "md"}).status_code == 409
        reuse = _plan()
        reuse["steps"][0]["sources"] = [
            {"task_ref": ref, "round_number": 1, "revision": final["task_revision"]},
        ]
        assert client.submit(path, reuse).status_code == 409
        other = path + "/" + client.post(path, **_plan("b", "c"))["group_ref"]
        active = _await(client, other, _done)
        client.post(other + "/control", expected_revision=active["revision"], action="stop")
        cancelled = _await(client, other, lambda item: item["state"] == "cancelled")
        assert all(node["state"] == "cancelled" for node in cancelled["nodes"])
        assert all(client.get("/tasks/" + node["task_ref"])["state"] == "cancelled"
                   for node in cancelled["nodes"] if node["task_ref"])
        assert partial == [True]

@pytest.mark.parametrize("unknown,required", [(False, False), (False, True), (True, False)])
def test_failed_branch_decisions(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
    unknown: bool, required: bool,
) -> None:
    """通过真实任务暂停验证普通失败、关键分支和未确认派发。部分交付沿消息进度保留缺项。"""
    model = isolate_task_dependencies(monkeypatch)
    calls = Counter[str]()

    async def answer(request: ModelRequest) -> ModelTurn:
        """模拟提供方拒绝发出和派发结果未知，另一个分支不受影响。"""
        raw = " ".join(message.content_text or "" for message in request.messages)
        if "输出汇总" in raw:
            calls["report"] += 1
            if calls["a"] == 1:
                assert "缺失的步骤" in raw and "步骤 1 · 写作助手" in raw
            return await task_answer_turn(request, TaskFinish(answer="已汇总可用结果。"))
        if "整理编号a" in raw:
            calls["a"] += 1
            if calls["a"] == 1:
                if unknown:
                    raise ModelUnavailable("model_result_unknown")
                raise ModelNotDispatched("model_not_dispatched")
        else:
            calls["b"] += 1
        return await task_answer_turn(request, TaskFinish(answer="资料已经整理。"))

    model.generate_turn.side_effect = answer
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    with runtime.start() as client:
        conversation = client.create()
        path = f"/conversations/{conversation}/collaborations"
        plan = _plan("a", "b")
        plan["steps"][0]["required"] = required
        group = path + "/" + client.post(path, **plan)["group_ref"]
        view = _await(client, group, _done)
        node, peer, final = view["nodes"]
        assert peer["state"] == "completed" and calls["b"] == 1
        task_path = "/tasks/" + node["task_ref"]
        failed = client.get(task_path)
        assert failed["state"] == "failed", node
        assert client.submit(task_path + "/continue", {
            "expected_revision": failed["revision"], "round_number": failed["round_number"],
            "idempotency_key_ref": "retry_" + uuid4().hex,
        }).status_code == 409
        assert not client.get("/tasks?conversation_id=" + conversation + "&active_only=true")["items"]
        if unknown or required:
            assert view["state"] == "waiting" and final["state"] == "blocked" and calls["report"] == 0
            if required:
                assert view["drafts"] == [{"key": "report", "sources": {"b": "资料已经整理。"}, "missing": ["a"]}]
            else:
                assert not view.get("drafts")
            assert "drafts" not in client.get(path)["items"][0]
            if unknown:
                assert node["reason"] == "model_result_unknown" and node["actions"] == ["resume"]
                control_path = group + "/control"
                body = {"expected_revision": view["revision"], "step_key": "a"}
                assert client.submit(control_path, body | {"action": "retry"}).status_code == 409
                assert client.submit(control_path, body | {"action": "resume"}).status_code in {400, 422}
                view = client.post(control_path, **body, action="resume", confirm_checked=True)
                assert view["state"] == "waiting" and calls["a"] == 1
            retry = client.post(group + "/control", expected_revision=view["revision"], action="retry", step_key="a")
            assert "drafts" not in retry
            done = _await(client, group, _done)
            assert done["state"] == "completed" and calls == {"a": 2, "b": 1, "report": 1}
            assert not done.get("drafts")
            assert done["nodes"][1]["task_ref"] == peer["task_ref"]
        else:
            assert view["state"] == "partial" and final["partial"] and final["missing"] == ["a"]
            assert not view.get("drafts") and final["state"] == "completed"
            final_path = "/tasks/" + final["task_ref"]
            assert client.get(final_path + "/result")["available_formats"]
            limited = client.get(final_path + "/result")["limitations"]
            assert any("部分交付" in text and "步骤 1 · 写作助手" in text for text in limited)
            for suffix in ("", "/progress"):
                info = client.get(final_path + suffix)["branch"]
                assert info["omissions"] == ["步骤 1 · 写作助手"]
                assert set(info) == {"attempt", "group_ref", "key", "omissions"}
            assert calls == {"a": 1, "b": 1, "report": 1}


@pytest.mark.parametrize("agent", ["writing", "report"])
def test_blocked_draft_rechecks_source_and_receiver(
    agent: str, tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """补答等待不产生草稿。确认停止单步后仅展示直接来源，任一角色撤权立即收回。"""
    model = isolate_task_dependencies(monkeypatch)

    async def answer(request: ModelRequest) -> ModelTurn:
        """非依赖分支有不同内容，便于发现跨分支泄漏。"""
        goal = request.messages[-1].content_text
        if goal == "整理编号a":
            return task_ask_user_turn(TaskAskUser(question="采用哪个版本？"))
        return await task_answer_turn(request, TaskFinish(answer="已核对。" if goal == "整理编号b" else "另一个项目。"))

    model.generate_turn.side_effect = answer
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    with runtime.start() as client:
        path = f"/conversations/{client.create()}/collaborations"
        plan = _plan("a", "b", "c")
        plan["steps"][-1]["needs"] = ["a", "b"]
        group = path + "/" + client.post(path, **plan)["group_ref"]
        waiting = _await(client, group, _done)
        assert not waiting.get("drafts") and waiting["nodes"][1]["state"] == "completed"
        client.post(group + "/control", expected_revision=waiting["revision"], action="stop_step", step_key="a")
        blocked = _await(client, group, _done)
        assert blocked["drafts"] == [{"key": "report", "sources": {"b": "已核对。"}, "missing": ["a"]}]
        assert client.get(group) == blocked and client.get(path)["items"][0]["revision"] == blocked["revision"]
        if agent == "writing":
            client.post(group + "/control", expected_revision=blocked["revision"],
                        action="skip", step_key="a", confirm_partial=True)
            limited = _await(client, group, _done)
            assert limited["state"] == "partial" and limited["drafts"] == blocked["drafts"]
            assert limited["nodes"][-1]["reason"] == "evidence_incomplete"
            blocked = limited
        response = client.http.put(ROOT + "/agents/" + agent, headers=client.headers,
                                   json={"action": "disable", "expected_revision": 1})
        assert response.status_code == 200
        revoked = client.get(group)
        assert not revoked.get("drafts") and revoked["revision"] == blocked["revision"]
        assert model.generate_turn.await_count == (4 if agent == "writing" else 3)
