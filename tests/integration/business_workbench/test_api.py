"""业务工作台同源传输边界与 PostgreSQL 会话闭环集成测试。"""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_contracts.tasks.outputs import markdown_output
from app.application.conversation.errors import ConversationServiceError
from app.application.tasks.authorization import task_owner
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskAuthorizationUnavailable,
    TaskConflict,
    TaskContinuationNotAdmitted,
)
from app.application.tasks.history_views import TaskHistoryEvents
from app.application.tasks.user import TaskUserUseCases
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.health import ReadinessCheck, ReadinessCheckStatus, ReadinessData, ReadinessStatus
from app.schemas.response import ErrorCode
from app.schemas.tasks import (
    TaskContinuationData,
    TaskPageData,
    TaskResultData,
    TaskRoundData,
    WorkbenchTaskSummaryData,
)
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountService, AccountStore
from lyraflock_server.origin_dispatch import OriginDispatch
from tests.integration.business_workbench.workbench_api_support import (
    _application,
    _initialize_accounts,
    _plan,
    _static_root,
    isolate_task_dependencies,
)
from tests.ocr_test_support import png


@pytest.fixture(autouse=True)
def isolated_task_dependencies(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """测试运行共享业务核心，所有上游执行在组合边界隔离。"""
    return isolate_task_dependencies(monkeypatch)


pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("prevalidated_windows_private_acl")]


def test_workbench_session_boundary_and_existing_conversation_flow(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
    monkeypatch: pytest.MonkeyPatch,
    isolated_task_dependencies: AsyncMock,
) -> None:
    """独立登录后复用真实 PostgreSQL 会话服务，退出阻断旧 Cookie，重登仍读取原会话。"""
    repository_root = Path(__file__).resolve().parents[3]
    state_root = tmp_path / "workbench-state"
    plan = _plan(repository_root, state_root, postgres_test_databases)
    accounts = _initialize_accounts(
        postgres_test_databases["wb_identity"],
        "admin",
        "independent password for test",
        organization_context_ref="workbench_test_organization",
        department_ref="fixture-dept",
    )
    static_root = _static_root(tmp_path)
    origin = "https://workbench.example.internal"
    app = _application(plan, accounts, static_root)
    dispatch = OriginDispatch(
        lifecycle=FastAPI(),
        workbench=app,
        workbench_host="workbench.example.internal",
    )
    with TestClient(dispatch, base_url=origin) as client:
        frame = client.get("/assets/document-frame.html")
        assert frame.status_code == 200 and "Word preview" in frame.text
        assert frame.headers["X-Frame-Options"] == "SAMEORIGIN"
        assert "connect-src 'none'" in frame.headers["Content-Security-Policy"]
        assert "style-src 'self' 'unsafe-inline'" in frame.headers["Content-Security-Policy"]
        page_policy = client.get("/").headers["Content-Security-Policy"]
        assert "img-src 'self' blob: data:;" in page_policy
        assert "script-src 'self';" in page_policy and "unsafe-inline" not in page_policy
    with TestClient(app, base_url=origin) as client:
        runtime = app.state.runtime_container
        sent_messages = AsyncMock(wraps=runtime.conversation_service.send_message)
        monkeypatch.setattr(runtime.conversation_service, "send_message", sent_messages)
        assert client.get("/").status_code == 200
        assert client.get("/business-workbench-api/v1/bootstrap").status_code == 401
        for endpoint in ("overview", "events", "export"):
            assert client.get("/business-workbench-api/v1/diagnostics/" + endpoint).status_code == 401
        login = client.post(
            "/business-workbench-api/v1/account/login",
            headers={"Origin": origin},
            json={"username": "admin", "password": "independent password for test"},
        )
        assert login.status_code == 200
        assert all(value in login.headers["set-cookie"] for value in ("Secure", "HttpOnly", "SameSite=strict"))
        token = client.cookies.get("__Host-lyraflock-workbench")
        session = login.json()
        headers = {"Origin": origin, session["csrf_header"]: session["csrf_token"]}
        checks = (
            ReadinessCheck(
                check_ref="source_exposure",
                status=ReadinessCheckStatus.DEGRADED,
                required=False,
                reason_code="NON_LOOPBACK_SOURCE_CIDR",
            ),
            ReadinessCheck(
                check_ref="storage",
                status=ReadinessCheckStatus.DEGRADED,
                required=True,
                reason_code="STORAGE_DISK_SOFT_LIMIT",
            ),
            ReadinessCheck(
                check_ref="material_model_service",
                status=ReadinessCheckStatus.NOT_READY,
                required=True,
                reason_code="MATERIAL_DOMAIN_NOT_READY",
            ),
            ReadinessCheck(
                check_ref="model_grpc_primary",
                status=ReadinessCheckStatus.DEGRADED,
                required=False,
                reason_code="OPTIONAL_UPSTREAM_UNAVAILABLE",
            ),
            ReadinessCheck(
                check_ref="unmapped_check",
                status=ReadinessCheckStatus.DEGRADED,
                required=False,
                reason_code="UNMAPPED_CAUSE",
            ),
        )
        with monkeypatch.context() as readiness_patch:
            readiness_patch.setattr(
                runtime.readiness_service,
                "check_readiness",
                AsyncMock(return_value=ReadinessData(status=ReadinessStatus.NOT_READY, checks=checks)),
            )
            bootstrap_response = client.get("/business-workbench-api/v1/bootstrap")
        assert bootstrap_response.status_code == 200
        bootstrap = bootstrap_response.json()["data"]
        assert bootstrap["display_timezone"] == "Asia/Shanghai"
        assert bootstrap["web"] is None
        assert bootstrap["readiness"]["checks"] == [check.model_dump(mode="json") for check in checks]
        reasons = bootstrap["limited_reasons"]
        assert all(isinstance(reason, str) and reason.strip() for reason in reasons)
        assert any("应用数据所在磁盘" in reason and "接近警戒线" in reason for reason in reasons)
        assert any("问答模型所需材料" in reason and "模型问答不可用" in reason for reason in reasons)
        assert any("问答模型的连接检查未通过" in reason for reason in reasons)
        assert any("当前功能是否受影响尚不明确" in reason for reason in reasons)
        assert all(" · " not in reason and "UNMAPPED_CAUSE" not in reason for reason in reasons)
        assert (
            client.get(
                "/business-workbench-api/v1/conversations",
                headers={"Host": "wrong.internal"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/business-workbench-api/v1/conversations",
                json={},
                headers={"Origin": origin},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/business-workbench-api/v1/conversations",
                json={},
                headers={**headers, "Origin": "https://wrong.internal"},
            ).status_code
            == 403
        )
        created = client.post("/business-workbench-api/v1/conversations", json={}, headers=headers)
        assert created.status_code == 200, created.json()
        conversation_id = created.json()["data"]["conversation_id"]
        message_path = f"/business-workbench-api/v1/conversations/{conversation_id}/messages"
        # 未部署网页插件时，旧页面提交的联网选择也不能降级成普通任务。
        unavailable_web = client.post(message_path, headers=headers, json={
            "message_text": "请核对公开规格。",
            "idempotency_key_ref": "idem_web_unavailable",
            "interaction": {"kind": "new_task", "expected_control_version": "empty"},
            "web": {"mode": "review", "policy_ref": "wp_example"},
        })
        assert unavailable_web.status_code == 409, unavailable_web.json()
        assert unavailable_web.json()["error"]["code"] == "TASK_CONFLICT"
        tasks = client.get("/business-workbench-api/v1/tasks", params={"conversation_id": conversation_id})
        assert tasks.status_code == 200 and tasks.json()["data"]["items"] == []
        originals = f"/business-workbench-api/v1/conversations/{conversation_id}/attachments"
        image = png()
        registration = client.post(
            originals,
            headers=headers,
            json={
                "request_key": "private_image",
                "filename": "私有图片.png",
                "media_type": "image/png",
                "size_bytes": len(image),
            },
        )
        assert registration.status_code == 200, registration.text
        ref = registration.json()["data"]["attachment_ref"]
        for query, status, code in (("unknown=value", 400, "CONVERSATION_INVALID"),
                                    ("scope=value", 403, "SCOPE_DENIED")):
            rejected = client.get(f"{originals}/{ref}?{query}")
            assert rejected.status_code == status and rejected.json()["error"]["code"] == code
        download = f"{originals}/{ref}/content"
        received = client.post(download, headers={**headers, "Content-Type": "application/octet-stream"}, content=image)
        assert received.status_code == 200 and received.json()["data"]["state"] == "ready"
        message_payload = {
            "attachment_refs": [ref],
            "message_text": "你能做什么",
            "idempotency_key_ref": "idem_workbench_integration",
        }
        sent = client.post(message_path, headers=headers, json=message_payload)
        assert sent.status_code == 200, sent.json()
        assert sent.json()["data"]["display"]["cards"]
        task_ref = sent.json()["data"]["display"]["cards"][0]["task_ref"]
        replayed = client.post(message_path, headers=headers, json=message_payload)
        assert replayed.status_code == 200, replayed.json()
        assert replayed.json()["data"]["message_id"] == sent.json()["data"]["message_id"]
        assert replayed.json()["data"]["display"]["cards"][0]["task_ref"] == task_ref
        stream = client.get(f"/business-workbench-api/v1/tasks/{task_ref}/rounds/1/stream")
        assert stream.status_code == 200 and "round.finished" in stream.text
        result = client.get(f"/business-workbench-api/v1/tasks/{task_ref}/result")
        assert result.status_code == 200, result.json()
        assert result.json()["data"]["state"] == "completed"
        published = result.json()["data"]
        output, = published["outputs"]
        assert output["markdown"] == "已由共享任务核心完成本次回答。"
        output_path = f"/business-workbench-api/v1/tasks/{task_ref}/rounds/1/outputs/{output['output_ref']}/download"
        file = client.get(output_path, params={"format": "md"})
        assert file.status_code == 200 and file.content.startswith(output["markdown"].encode("utf-8"))
        assert file.headers["content-disposition"].startswith("attachment; filename*=UTF-8''")
        assert client.get(output_path, params={"format": "pdf"}).status_code == 400
        assert isolated_task_dependencies.generate_turn.await_count == 1
        deadline = sent_messages.call_args.kwargs["caller_deadline"]
        assert deadline is None
        detail = client.get(f"/business-workbench-api/v1/conversations/{conversation_id}").json()["data"]
        assert len(detail["messages"]) == 2
        replay = client.get(f"/business-workbench-api/v1/tasks/{task_ref}/rounds/1/stream")
        assert replay.status_code == 200 and "round.finished" in replay.text
        _verify_operation_limits(client, headers, conversation_id, task_ref, monkeypatch)
        assert isolated_task_dependencies.generate_turn.await_count == 1
        failed_execution = AsyncMock(side_effect=ConversationServiceError(ErrorCode.SERVICE_NOT_READY))
        with monkeypatch.context() as failure_patch:
            recorded_failure = Mock()
            failure_patch.setattr("business_workbench.diagnostic_events.emit_internal_failure", recorded_failure)
            failure_patch.setattr(
                "app.application.conversation.message_execution.MessageExecutionCoordinator.execute",
                failed_execution,
            )
            failed = client.post(
                f"/business-workbench-api/v1/conversations/{conversation_id}/messages",
                headers=headers,
                json={"message_text": "failure boundary"},
            )
        assert failed.status_code == 503
        assert failed.json()["trace_id"] == failed_execution.call_args.kwargs["trace_id"]
        assert recorded_failure.call_args.kwargs["trace_id"] == failed.json()["trace_id"]
        assert recorded_failure.call_args.kwargs["context"] == {"error_code": "SERVICE_NOT_READY"}
        assert client.post("/business-workbench-api/v1/account/logout", headers=headers).status_code == 204
        assert (
            client.get(
                "/business-workbench-api/v1/conversations", headers={"Cookie": f"__Host-lyraflock-workbench={token}"}
            ).status_code
            == 401
        )

    with TestClient(_application(plan, accounts, static_root), base_url=origin) as client:
        login = client.post(
            "/business-workbench-api/v1/account/login",
            headers={"Origin": origin},
            json={"username": "admin", "password": "independent password for test"},
        )
        assert login.status_code == 200
        restored = client.get(f"/business-workbench-api/v1/conversations/{conversation_id}")
        assert restored.status_code == 200, restored.json()
        assert client.get(download).content == image
        assert len(restored.json()["data"]["messages"]) == 2
        restored_result = client.get(f"/business-workbench-api/v1/tasks/{task_ref}/result")
        assert restored_result.status_code == 200, restored_result.json()
        assert restored_result.json()["data"]["outputs"] == result.json()["data"]["outputs"]
        detailed_progress = client.get(f"/business-workbench-api/v1/tasks/{task_ref}/progress")
        compact_progress = client.get(f"/business-workbench-api/v1/tasks/{task_ref}/progress?include_events=false")
        assert detailed_progress.status_code == compact_progress.status_code == 200
        assert compact_progress.json()["data"]["events"] == []
        assert compact_progress.json()["data"]["revision"] == detailed_progress.json()["data"]["revision"]
        unavailable_knowledge = client.post(
            f"/business-workbench-api/v1/conversations/{conversation_id}/messages",
            headers={"Origin": origin, login.json()["csrf_header"]: login.json()["csrf_token"]},
            json={
                "message_text": "依据所选资料回答。",
                "knowledge": {
                    "mode": "required",
                    "space_ref": "01940000-0000-7000-8000-000000000001",
                    "source_refs": ["01940000-0000-7000-8000-000000000002"],
                },
            },
        )
        assert unavailable_knowledge.status_code == 503, unavailable_knowledge.json()
        assert unavailable_knowledge.json()["error"]["code"] == "SERVICE_NOT_READY"
        assert isolated_task_dependencies.generate_turn.await_count == 1
        # 同一真实 HTTP+PostgreSQL 环境下，删除会话后不能通过已知 task_ref 绕过列表隐藏。
        removed = client.delete(
            f"/business-workbench-api/v1/conversations/{conversation_id}",
            headers={"Origin": origin, login.json()["csrf_header"]: login.json()["csrf_token"]},
        )
        assert removed.status_code == 200, removed.text
        assert client.get(output_path, params={"format": "md"}).status_code == 404
        assert client.get(download).status_code == 404
        for suffix in ("", "/progress", "/result", "/rounds/1", "/rounds", "/rounds/1/events", "/feedback-reference"):
            hidden = client.get(f"/business-workbench-api/v1/tasks/{task_ref}{suffix}")
            assert hidden.status_code == 404, (suffix, hidden.text)
        # 同一会话恢复后保留原任务结果，重复恢复不重派；再次回收必须能写新的删除审计。
        headers = {"Origin": origin, login.json()["csrf_header"]: login.json()["csrf_token"]}
        trash = client.get("/business-workbench-api/v1/conversations/trash")
        assert trash.status_code == 200, trash.text
        assert trash.json()["data"]["items"][0]["conversation_id"] == conversation_id
        for _ in range(2):
            resumed = client.post(
                f"/business-workbench-api/v1/conversations/{conversation_id}/restore", headers=headers
            )
            assert resumed.status_code == 200, resumed.text
            assert client.get(download).content == image
        assert (
            client.get(f"/business-workbench-api/v1/tasks/{task_ref}/result").json()["data"]["outputs"][0]["markdown"]
            == result.json()["data"]["outputs"][0]["markdown"]
        )
        assert (
            client.delete(
                f"/business-workbench-api/v1/conversations/trash/{conversation_id}", headers=headers
            ).status_code
            == 409
        )
        assert (
            client.delete(f"/business-workbench-api/v1/conversations/{conversation_id}", headers=headers).status_code
            == 200
        )
        purged = client.delete(f"/business-workbench-api/v1/conversations/trash/{conversation_id}", headers=headers)
        assert purged.status_code == 200, purged.text
        assert client.get(download).status_code == 404
        assert client.get("/business-workbench-api/v1/conversations/trash").json()["data"]["items"] == []
        assert (
            client.post(
                f"/business-workbench-api/v1/conversations/{conversation_id}/restore", headers=headers
            ).status_code
            == 404
        )
        assert isolated_task_dependencies.generate_turn.await_count == 1


def test_task_routes_use_current_account_scopes_and_revision_controls(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工作台按当前账户读取任务和原轮，并保护控制请求；重登后的任务 owner 保持稳定。"""
    plan = _plan(Path(__file__).resolve().parents[3], tmp_path / "state", postgres_test_databases)
    accounts = _initialize_accounts(
        postgres_test_databases["wb_identity"],
        "admin",
        "independent password for test",
        organization_context_ref="workbench_test_organization",
        department_ref="fixture-dept",
    )
    app = _application(plan, accounts, _static_root(tmp_path))
    origin, root_path = "https://workbench.example.internal", "/business-workbench-api/v1/tasks"
    task_ref = "task_workbench"
    detail = WorkbenchTaskSummaryData.model_validate(
        {
            "task_ref": task_ref,
            "conversation_id": "conversation_test",
            "goal": "说明选定资料",
            "state": "waiting_input",
            "revision": 3,
            "created_at": "2026-10-08T02:37:00Z",
            "updated_at": "2026-10-08T02:38:00Z",
            "round_number": 1,
            "model_calls": 1,
            "tool_calls": 0,
            "question": "请提供决算原件。",
        }
    )
    use_cases = AsyncMock(spec=TaskUserUseCases)
    use_cases.list.return_value = TaskPageData(items=[detail])
    use_cases.detail.return_value = detail
    report = TaskResultData(task_ref=task_ref, state="waiting_input", outputs=(markdown_output("预算为120万元。"),),
                            limitations=["决算原件尚缺。"])
    use_cases.result_sources.return_value = (report, {})
    use_cases.history_events.return_value = TaskHistoryEvents(task_ref=task_ref, round_number=1, revision=3, items=())
    use_cases.round_sources.return_value = (
        TaskRoundData(
            task_ref=task_ref,
            round_number=1,
            revision=3,
            state="waiting_input",
            is_current=True,
            question=detail.question,
            question_step_ref="step_question_workbench",
            result=report,
        ),
        {},
    )
    use_cases.cancel_task.return_value = detail
    use_cases.continue_task.return_value = TaskContinuationData(
        task_ref=task_ref, previous_round_number=1, accepted_round_number=2, accepted_revision=4)
    with TestClient(app, base_url=origin) as client:
        monkeypatch.setattr(
            type(app.state.runtime_container.conversation_service), "tasks", property(lambda _: use_cases)
        )
        assert client.get(root_path).status_code == 401
        use_cases.list.assert_not_called()
        login = client.post(
            "/business-workbench-api/v1/account/login",
            headers={"Origin": origin},
            json={"username": "admin", "password": "independent password for test"},
        )
        headers = {"Origin": origin, login.json()["csrf_header"]: login.json()["csrf_token"]}
        assert client.get(root_path).status_code == 200
        original = use_cases.list.call_args.args[0]
        assert original.identity_source == "workbench" and not hasattr(original, "service_client_ref")
        assert {"ai.conversations.read", "ai.conversations.write"} <= set(original.effective_scope.scope_refs)
        assert client.get(f"{root_path}/{task_ref}").json()["data"]["state"] == "waiting_input"
        current_report = client.get(f"{root_path}/{task_ref}/result").json()["data"]
        assert current_report["outputs"][0]["markdown"] == report.text
        assert current_report["limitations"] == report.limitations
        assert client.get(f"{root_path}/{task_ref}/rounds/1/events").status_code == 200
        round_response = client.get(f"{root_path}/{task_ref}/rounds/1")
        assert round_response.status_code == 200
        record = round_response.json()["data"]
        assert record["round_number"] == 1 and record["question"] == detail.question
        assert record["result"] == current_report
        assert use_cases.round_sources.call_args.args[1:] == (task_ref, 1)
        assert (
            client.post(
                f"{root_path}/{task_ref}/continue", json={"expected_revision": 3}, headers={"Origin": origin}
            ).status_code
            == 403
        )
        use_cases.continue_task.assert_not_called()
        use_cases.cancel_task.assert_not_called()
        removed_route = client.post(
            f"{root_path}/{task_ref}/answer-input",
            json={"expected_revision": 3, "answer": "2026年"},
            headers=headers,
        )
        assert removed_route.status_code == 404
        use_cases.continue_task.assert_not_called()
        use_cases.cancel_task.assert_not_called()
        for action in ("continue", "cancel"):
            body: dict[str, int | str] = {"expected_revision": 3}
            if action == "continue":
                body.update(round_number=1, idempotency_key_ref="retry_workbench")
            assert client.post(f"{root_path}/{task_ref}/{action}", json=body, headers=headers).status_code == 200
            call = getattr(use_cases, "continue_task" if action == "continue" else "cancel_task").call_args
            assert call.args[1] == task_ref
            assert call.args[2].expected_revision == 3
        use_cases.cancel_task.side_effect = TaskConflict("private transaction detail")
        conflict = client.post(f"{root_path}/{task_ref}/cancel", json={"expected_revision": 3}, headers=headers)
        assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "TASK_CONFLICT"
        assert "private transaction" not in conflict.text
        retry_body = {"expected_revision": 3, "round_number": 1, "idempotency_key_ref": "retry_workbench"}
        for error in (TaskContinuationNotAdmitted("private stale revision"), TaskConflict("private unknown conflict")):
            use_cases.continue_task.side_effect = error
            response = client.post(f"{root_path}/{task_ref}/continue", json=retry_body, headers=headers)
            assert response.status_code == 409 and response.json()["error"]["code"] == "TASK_CONFLICT"
            assert response.json()["error"].get("details") == (
                {"submission_state": "not_written"} if isinstance(error, TaskContinuationNotAdmitted) else None)
            assert "private" not in response.text
        use_cases.result_sources.side_effect = TaskAuthorizationUnavailable("private authority detail")
        rejected = client.get(f"{root_path}/{task_ref}/result")
        assert rejected.status_code == 503 and rejected.json()["error"]["code"] == "SERVICE_NOT_READY"
        assert "private authority" not in rejected.text
        assert client.post("/business-workbench-api/v1/account/logout", headers=headers).status_code == 204
        assert (
            client.post(
                "/business-workbench-api/v1/account/login",
                headers={"Origin": origin},
                json={"username": "admin", "password": "independent password for test"},
            ).status_code
            == 200
        )
        assert client.get(root_path).status_code == 200
        current = use_cases.list.call_args.args[0]
        assert current.credential_ref != original.credential_ref and task_owner(current) == task_owner(original)


def test_feedback_references_preserve_owner_boundary_for_all_account_roles(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """三类账户可引用本人消息与任务，撤权不开放正文；换账户后原引用不再可查询。"""
    state = tmp_path / "state"
    plan = _plan(Path(__file__).resolve().parents[3], state, postgres_test_databases)
    password = secrets.token_urlsafe(24)
    accounts = _initialize_accounts(
        postgres_test_databases["wb_identity"],
        "admin",
        password,
        organization_context_ref="org_admin",
        department_ref="ops",
    )

    async def seed_roles() -> None:
        """引导连接只在自己的循环内使用，HTTP 连接由随后的 lifespan 单独创建。"""
        database = PostgresDatabase(accounts.database.profile)
        await database.astart()
        try:
            service = AccountService(AccountStore(database))
            _, actor = await service.login("admin", password)
            for username, role in (("orgadmin", AccountRole.ORGANIZATION_ADMIN), ("member", AccountRole.MEMBER)):
                await service.create_account(
                    actor,
                    username=username,
                    password=password,
                    organization_context_ref="org_" + username,
                    department_ref="research",
                    role=role,
                )
        finally:
            await database.aclose()

    asyncio.run(seed_roles())
    origin, api = "https://workbench.example.internal", "/business-workbench-api/v1"
    previous: tuple[str, str, str] | None = None
    with TestClient(_application(plan, accounts, _static_root(tmp_path)), base_url=origin) as client:
        for username in ("admin", "orgadmin", "member"):
            login = client.post(
                api + "/account/login", headers={"Origin": origin}, json={"username": username, "password": password}
            )
            assert login.status_code == 200
            headers = {"Origin": origin, login.json()["csrf_header"]: login.json()["csrf_token"]}
            if previous:
                old_conversation, old_message, old_task = previous
                old_reference = client.get(
                    f"{api}/conversations/{old_conversation}/messages/{old_message}/feedback-reference"
                )
                assert old_reference.status_code == 404
                assert client.get(f"{api}/tasks/{old_task}/feedback-reference").status_code == 404
            created = client.post(api + "/conversations", json={}, headers=headers)
            conversation = created.json()["data"]["conversation_id"]
            sent = client.post(
                f"{api}/conversations/{conversation}/messages",
                headers=headers,
                json={"message_text": "private feedback question", "idempotency_key_ref": "idem_feedback_" + username},
            )
            assert sent.status_code == 200, sent.text
            task = sent.json()["data"]["display"]["cards"][0]["task_ref"]
            messages = client.get(f"{api}/conversations/{conversation}").json()["data"]["messages"]
            for message in messages:
                reference = client.get(
                    f"{api}/conversations/{conversation}/messages/{message['message_id']}/feedback-reference"
                )
                assert reference.status_code == 200, reference.text
                data = reference.json()["data"]
                assert data["task_ref"] == task and data["original_round_number"] == 1
                assert data["trace_id"] == sent.json()["trace_id"]
                assert "private feedback question" not in reference.text
            with monkeypatch.context() as denied:
                denied.setattr(
                    "app.application.tasks.authorization.TaskKnowledgeAuthorization.authorize",
                    AsyncMock(side_effect=TaskAuthorizationDenied("source_revoked")),
                )
                assert client.get(f"{api}/tasks/{task}/result").status_code == 403
                reference = client.get(f"{api}/tasks/{task}/feedback-reference?viewed_round=1")
                assert reference.status_code == 200, reference.text
                assert reference.json()["data"]["viewed_round_number"] == 1
                assert reference.json()["data"]["task_revision"] >= 1
                assert client.get(f"{api}/tasks/{task}/rounds/1/events").status_code == 200
            previous = conversation, messages[-1]["message_id"], task


def _verify_operation_limits(
    client: TestClient, headers: dict[str, str], conversation_id: str, task_ref: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模拟接口目录提升所需权限。既有账号不能获得新授权，拒绝前不产生会话或任务。"""
    from agent_contracts.workbench_operations import WORKBENCH_OPERATION_SCOPES

    root = "/business-workbench-api/v1"
    conversations = root + "/conversations"
    conversation = f"{conversations}/{conversation_id}"
    stream = f"{root}/tasks/{task_ref}/rounds/1/stream"
    checks: tuple[tuple[str, str, str, dict[str, str] | None], ...] = (
        ("businessWorkbenchBootstrap", "GET", root + "/bootstrap", None),
        ("businessWorkbenchListConversations", "GET", conversations, None),
        ("businessWorkbenchReadConversation", "GET", conversation, None),
        ("businessWorkbenchReadTaskAnswerStream", "GET", stream, None),
        ("businessWorkbenchCreateConversation", "POST", conversations, {}),
        ("businessWorkbenchSendMessage", "POST", conversation + "/messages",
         {"message_text": "不应派发", "idempotency_key_ref": "idem_not_granted"}),
        ("businessWorkbenchDeleteConversation", "DELETE", conversation, None),
    )
    assert {op for op, *_ in checks} == set(WORKBENCH_OPERATION_SCOPES)
    initial = client.get(conversations).json()["data"]
    for operation, method, path, body in checks:
        with monkeypatch.context() as restriction:
            restriction.setattr("business_workbench.context.WORKBENCH_OPERATION_SCOPES", {
                **WORKBENCH_OPERATION_SCOPES, operation: "reserved.not_granted",
            })
            response = client.request(method, path, headers=headers, json=body)
            assert response.status_code == 403, operation
            assert response.json()["error"]["code"] == "SCOPE_DENIED"
            if path != conversations or method != "GET":
                assert client.get(conversations).status_code == 200
    assert client.get(conversations).json()["data"] == initial
    assert len(client.get(conversation).json()["data"]["messages"]) == 2
