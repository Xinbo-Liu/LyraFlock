"""通过真实 HTTP 会话和应用 PostgreSQL 验证新旧任务协议、草稿隔离及切换。"""

import secrets
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.infrastructure.postgres import PostgresDatabase
from tests.integration.business_workbench.workbench_api_support import (
    _application,
    _initialize_accounts,
    _plan,
    _static_root,
    isolate_task_dependencies,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("prevalidated_windows_private_acl")]

_ROOT = "/business-workbench-api/v1"
_ORIGIN = "https://workbench.example.internal"


def test_agent_http_switch_and_replay(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """切换身份不重放旧任务，当前选择、历史显示和真正投递的配置互不串写。"""
    model = isolate_task_dependencies(monkeypatch)
    plan = _plan(Path(__file__).resolve().parents[3], tmp_path / "state", postgres_test_databases)
    password = secrets.token_urlsafe(30)
    accounts = _initialize_accounts(
        postgres_test_databases["wb_identity"], "admin", password,
        organization_context_ref="workbench_test_organization", department_ref="fixture-dept",
    )
    app = _application(plan, accounts, _static_root(tmp_path))
    with TestClient(app, base_url=_ORIGIN) as client:
        path = f"{_ROOT}/agents"
        assert client.get(path).status_code == 401
        login = client.post(f"{_ROOT}/account/login", headers={"Origin": _ORIGIN},
                            json={"username": "admin", "password": password}).json()
        headers = {"Origin": _ORIGIN, login["csrf_header"]: login["csrf_token"]}
        directory = client.get(path)
        assert directory.status_code == 200, directory.text
        assert len(directory.json()["data"]["items"]) == 6
        identity = "agent_" + "2" * 32
        config = {"name": "校对员", "description": "检查文字", "instructions": "核验原文中的计量单位",
                  "tool_refs": [], "knowledge": [], "mcp_ids": [], "budget": {"delegations": 0}}
        creation = {"scope": "personal", "operation_id": identity, "configuration": config}
        assert client.post(path, json=creation, headers={"Origin": _ORIGIN}).status_code == 403
        draft = client.post(path, json=creation, headers=headers)
        assert draft.status_code == 200, draft.text
        assert not draft.json()["data"]["card"]["can_use"]
        created = client.post(f"{_ROOT}/conversations", json={}, headers=headers)
        chat = f"{_ROOT}/conversations/{created.json()['data']['conversation_id']}"
        choice = {"agent_id": identity, "version": 1, "preview": True}
        first = client.put(chat + "/agent", json={"expected_revision": 0, "choice": choice}, headers=headers)
        assert first.status_code == 200, first.text
        assert first.json()["data"]["revision"] == 1
        payload = {"message_text": "请校对这句话", "idempotency_key_ref": "idem_agent_alpha",
                   "agent": choice, "agent_revision": 1}
        sent = client.post(chat + "/messages", json=payload, headers=headers)
        assert sent.status_code == 200, sent.text
        ref = sent.json()["data"]["display"]["cards"][0]["task_ref"]
        task = f"{_ROOT}/tasks/{ref}"
        assert client.get(task + "/rounds/1/stream").status_code == 200
        assert client.get(task + "/progress").json()["data"]["agent"]["name"] == "校对员"
        assert client.get(task).json()["data"]["agent"]["preview"] is True
        assert any("核验原文中的计量单位" in message.content_text
                   for call in model.generate_turn.call_args_list for message in call.args[0].messages
                   if message.content_text)
        published = client.put(path + "/" + identity, headers=headers,
                               json={"expected_revision": 1, "action": "publish"})
        assert published.status_code == 200
        other = {"agent_id": "writing", "version": 1}
        changed = client.put(chat + "/agent", json={"expected_revision": 1, "choice": other}, headers=headers)
        assert changed.json()["data"]["revision"] == 2
        assert client.get(chat + "/agent").json()["data"]["choice"]["agent_id"] == other["agent_id"]
        replay = client.post(chat + "/messages", json=payload, headers=headers)
        assert replay.json()["data"]["display"]["cards"][0]["task_ref"] == ref
        stale = client.post(chat + "/messages", headers=headers,
                            json={**payload, "idempotency_key_ref": "idem_agent_stale"})
        assert stale.status_code == 409, stale.text
        changed_payload = {**payload, "agent": other, "agent_revision": 2, "message_text": "延续上文撰写摘要"}
        rejected = client.post(chat + "/messages", headers=headers, json=changed_payload)
        assert rejected.status_code == 409, rejected.text
        result = client.post(chat + "/messages", headers=headers,
                             json={**changed_payload, "idempotency_key_ref": "idem_agent_beta"})
        assert result.status_code == 200, result.text
        second = result.json()["data"]["display"]["cards"][0]["task_ref"]
        assert client.get(f"{_ROOT}/tasks/{second}/rounds/1/stream").status_code == 200
        assert second != ref
        tasks = client.get(f"{_ROOT}/tasks").json()["data"]["items"]
        assert {item["task_ref"]: item["agent"]["name"] for item in tasks} == {ref: "校对员", second: "写作助手"}
        assert all("instructions" not in item["agent"] for item in tasks)
        assert any("校对这句话" in str(message.content_text)
                   for message in model.generate_turn.call_args.args[0].messages)
        used = next(item for item in client.get(path).json()["data"]["items"] if item["agent_id"] == "writing")
        assert used["last_used_at"] is not None

        # 首页首次发送会同步保存选择，失败、并发和重放均不得污染账号的会话选择。
        blank = client.post(f"{_ROOT}/conversations", json={}, headers=headers).json()["data"]["conversation_id"]
        new_chat = f"{_ROOT}/conversations/{blank}"
        initial = {"message_text": "生成简短通知", "idempotency_key_ref": "idem_agent_create",
                   "agent": other, "agent_revision": 0}
        invalid = {**initial, "agent": {"agent_id": "writing", "version": 99}}
        assert client.post(new_chat + "/messages", json=invalid, headers=headers).status_code == 409
        assert client.get(new_chat + "/agent").json()["data"]["revision"] == 0
        conflict = client.post(new_chat + "/messages", json=initial, headers=headers)
        assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
        initial["idempotency_key_ref"] = "idem_agent_corrected"
        first_send = client.post(new_chat + "/messages", json=initial, headers=headers)
        assert first_send.status_code == 200, first_send.text
        original = first_send.json()["data"]["display"]["cards"][0]["task_ref"]
        assert client.get(f"{_ROOT}/tasks/{original}/rounds/1/stream").status_code == 200
        assert client.get(new_chat + "/agent").json()["data"]["revision"] == 1
        replay = client.post(new_chat + "/messages", json=initial, headers=headers)
        assert replay.json()["data"]["display"]["cards"][0]["task_ref"] == original
        assert client.get(new_chat + "/agent").json()["data"]["revision"] == 1
        after = {**initial, "agent_revision": 1, "idempotency_key_ref": "idem_agent_revoked"}
        revoked = client.put(path + "/writing", headers=headers, json={"action": "disable", "expected_revision": 1})
        assert revoked.status_code == 200, revoked.text
        assert client.get(new_chat + "/agent").json()["data"]["unavailable"]
        assert client.post(new_chat + "/messages", json=after, headers=headers).status_code in {403, 404, 409}
        assert client.put(new_chat + "/agent", json={"expected_revision": 1, "choice": None},
                          headers=headers).json()["data"]["revision"] == 2
