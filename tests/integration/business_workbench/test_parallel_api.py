"""验证同会话四任务、跨窗口幂等、逆序归位、单项取消及多项待答跨重启恢复。"""

import asyncio
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from agent_contracts.tasks.models import TaskAskUser, TaskFinish
from app.infrastructure.postgres import PostgresDatabase
from tests.integration.business_workbench.parallel_support import BrowserSession, WorkbenchRuntime
from tests.integration.business_workbench.workbench_api_support import isolate_task_dependencies
from tests.unit.tasks.support import task_answer_turn, task_ask_user_turn

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("prevalidated_windows_private_acl")]


def _submit(client: BrowserSession, conversation: str, marker: str) -> str:
    """一个自然需求使用一个稳定键，卡片明确返回本任务引用。"""
    response = client.post(f"/conversations/{conversation}/messages", message_text="任务代号" + marker,
                           idempotency_key_ref="idem_parallel_" + marker, parallel=True)
    return str(response["display"]["cards"][0]["task_ref"])


def _active(client: BrowserSession, conversation: str) -> set[str]:
    """按公开活动任务列表验证归属。"""
    page = client.get(f"/tasks?conversation_id={conversation}&active_only=true")
    return {item["task_ref"] for item in page["items"]}


@pytest.mark.parametrize("slots", [1, 4])
def test_four_independent_parallel_tasks(
    slots: int,
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """四个模型入口用事件保持活动，逆序放行并停止其中一个。"""
    model = isolate_task_dependencies(monkeypatch)
    started, release = ({name: Event() for name in "ABCD"} for _ in range(2))
    calls: Counter[str] = Counter()
    inputs: list[list[str]] = []

    async def answer(request: ModelRequest) -> ModelTurn:
        """屏障只作用于测试上游，既不模拟数据库也不替代调度。"""
        raw = " ".join(message.content_text or "" for message in request.messages)
        markers = sorted(set(re.findall("任务代号([A-D])", raw)))
        inputs.append(markers)
        marker, = markers
        calls[marker] += 1
        started[marker].set()
        assert await asyncio.to_thread(release[marker].wait, 10)
        return await task_answer_turn(request, TaskFinish(answer=f"已完成对应工作，编号为{marker}。"))

    model.generate_turn.side_effect = answer
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    runtime.plan = replace(runtime.plan, upstreams=replace(runtime.plan.upstreams, model_gateway_max_concurrency=slots))
    with runtime.start() as client:
        conversation = client.create()
        path = f"/conversations/{conversation}"
        try:
            tasks = {"A": _submit(client, conversation, "A")}
            assert started["A"].wait(3)
            tasks.update({name: _submit(client, conversation, name) for name in "BCD"})
            if slots == 4:
                assert all(item.wait(3) for item in started.values()), (inputs, client.get("/tasks"))
            else:
                assert inputs == [["A"]]
            assert len(set(tasks.values())) == 4
            assert _active(client, conversation) == set(tasks.values())
            assert _submit(client, conversation, "A") == tasks["A"] and calls["A"] == 1
            exceeded = client.submit(path + "/messages", {
                "message_text": "超额请求", "idempotency_key_ref": "idem_parallel_limit", "parallel": True,
            })
            assert exceeded.status_code == 409 and "parallel_conversation_full" in exceeded.text, exceeded.text
            assert len(client.get(path)["messages"]) == 8
            cancelled = "/tasks/" + tasks["B"]
            before = client.get(cancelled)
            assert client.post(cancelled + "/cancel", expected_revision=before["revision"])["state"] == "cancelled"
            assert _active(client, conversation) == {tasks[name] for name in "ACD"}
            if slots == 1:
                for event in release.values():
                    event.set()
            for name in "DCA":
                release[name].set()
                assert client.stream(tasks[name])["state"] == "completed"
                result = client.get("/tasks/" + tasks[name] + "/result")
                assert f"编号为{name}" in str(result)
            assert client.get(cancelled)["state"] == "cancelled"
            assert _active(client, conversation) == set()
            history = client.get(path)["messages"]
            assert [row["display"]["cards"][0]["task_ref"] for row in history
                    if row["role"] == "assistant"] == list(tasks.values())
            assert all(len(group) == 1 for group in inputs)
            assert calls["B"] == (0 if slots == 1 else 1)
        finally:
            for event in release.values():
                event.set()


def test_multiple_questions_survive_restart_and_control_checks(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跨两会话达到账号容量，重启仍能分别补答、继续、拒绝旧问题提交。"""
    model = isolate_task_dependencies(monkeypatch)

    async def ask(request: ModelRequest) -> ModelTurn:
        """每个目标先询问，收到本轮补答后才完成。"""
        raw = " ".join(message.content_text or "" for message in request.messages)
        if "范围确认" not in raw:
            return task_ask_user_turn(TaskAskUser(question="请确认时间范围。"))
        return await task_answer_turn(request, TaskFinish(answer="已按确认范围处理。"))

    model.generate_turn.side_effect = ask
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    with runtime.start() as client:
        first, other = client.create(), client.create()
        tasks = [_submit(client, first if code < "D" else other, code) for code in "ABCDEF"]
        for task in tasks:
            assert client.stream(task)["state"] == "waiting_input"
        limit = client.submit(f"/conversations/{other}/messages", {
            "message_text": "超出账号容量", "idempotency_key_ref": "idem_parallel_account", "parallel": True,
        })
        assert limit.status_code == 409 and "parallel_account_full" in limit.text, limit.text
        assert len(client.get(f"/conversations/{first}")["messages"]) == 6
        assert _active(client, first) == set(tasks[:3])
    with runtime.start() as client:
        assert _active(client, first) == set(tasks[:3])
        assert _active(client, other) == set(tasks[3:])
        for index, ref in enumerate(tasks[:2]):
            snapshot = client.get("/tasks/" + ref)
            payload = {
                "idempotency_key_ref": f"idem_reply_parallel_{index}",
                "interaction": {"kind": "answer_task", "task_ref": ref, "round_number": 1,
                                "question_step_ref": snapshot["question_step_ref"],
                                "expected_revision": snapshot["revision"], "answer": {"text": "范围确认，采用今年"}},
            }
            path = f"/conversations/{first}/messages"
            response = client.post(path, **payload)
            assert response["display"]["cards"][0]["task_ref"] == ref
            assert client.stream(ref, 2)["state"] == "completed"
            assert client.post(path, **payload)["message_id"] == response["message_id"]
            payload["idempotency_key_ref"] = f"idem_second_window_{index}"
            assert client.submit(path, payload).status_code == 409
        assert _active(client, first) == {tasks[2]}
        assert _active(client, other) == set(tasks[3:])


def test_mixed_clients_preserve_independent_tasks_and_agent(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧客户端只替换自身前台，原有并行助手仍以受理时身份补充和提交。"""
    model = isolate_task_dependencies(monkeypatch)
    barrier, entered = Event(), Event()

    async def generate(request: ModelRequest) -> ModelTurn:
        """保持第一个目标在途，补充后另开轮次，其他任务待用户确认。"""
        raw = " ".join(message.content_text or "" for message in request.messages)
        if "只整理附录" in raw:
            return await task_answer_turn(request, TaskFinish(answer="已补充为只整理附录。"))
        if "单独的目标" in raw:
            entered.set()
            await asyncio.to_thread(barrier.wait, 10)
            return await task_answer_turn(request, TaskFinish(answer="原轮迟到的内容。"))
        return task_ask_user_turn(TaskAskUser(question="需要什么范围？"))

    model.generate_turn.side_effect = generate
    runtime = WorkbenchRuntime(tmp_path, postgres_test_databases)
    with runtime.start() as client:
        conversation = client.create()
        path = f"/conversations/{conversation}"
        old = client.post(path + "/messages", message_text="原问题", idempotency_key_ref="idem_older")
        old_ref = old["display"]["cards"][0]["task_ref"]
        assert client.stream(old_ref)["state"] == "waiting_input"
        first = client.post(path + "/messages", message_text="单独的目标", idempotency_key_ref="idem_specific",
                            parallel=True, agent={"agent_id": "report", "version": 1}, agent_revision=0)
        ref = first["display"]["cards"][0]["task_ref"]
        try:
            assert entered.wait(3)
            assert client.get(f"/tasks/{ref}/progress")["parallel"]
            assert _active(client, conversation) == {ref, old_ref}
            foreground = client.get(path)["task_control"]
            assert foreground["current_task"]["task_ref"] == old_ref
            replacement = client.post(path + "/messages", message_text="更新问题", idempotency_key_ref="idem_replaced",
                                      interaction={"kind": "new_task", "selected_task_ref": old_ref,
                                                   "expected_control_version": foreground["version"]})
            new_ref = replacement["display"]["cards"][0]["task_ref"]
            assert _active(client, conversation) == {ref, new_ref}
            assert client.get("/tasks/" + old_ref)["state"] == "cancelled"
            update = {"message_text": "只整理附录", "idempotency_key_ref": "idem_specific_amend",
                      "interaction": {"kind": "amend_task", "task_ref": ref, "round_number": 1}}
            receipt = client.post(path + "/messages", **update)
            assert receipt["display"]["cards"][0]["task_round_number"] == 2
        finally:
            barrier.set()
        result = client.stream(ref, 2)
        assert result["agent"]["name"] == "报告撰写助手" and result["parallel"] and result["state"] == "completed"
        assert client.post(path + "/messages", **update)["message_id"] == receipt["message_id"]
        assert "只整理附录" in str(client.get(f"/tasks/{ref}/result"))
        assert client.stream(new_ref)["state"] == "waiting_input"
        assert _active(client, conversation) == {new_ref}
