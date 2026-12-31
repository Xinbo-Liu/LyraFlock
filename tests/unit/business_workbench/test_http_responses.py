"""工作台 HTTP 路由的会话失效、就绪投影和故障响应。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from httpx2 import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.application.auth.catalog import AuthorizationCatalogState
from app.application.auth.session import SessionAuthorizationError
from app.application.capabilities import CapabilityCatalogService
from app.application.storage_errors import StorageCommitOutcomeUnknown, StorageUnavailableError
from app.application.tasks.answer_stream import AnswerStreamPage
from app.application.tasks.user import TaskUserUseCases
from app.schemas.health import ReadinessCheck, ReadinessCheckStatus, ReadinessData, ReadinessStatus
from app.schemas.response import ErrorCode
from app.schemas.task_stream import TaskAnswerStreamEvent
from app.schemas.tasks import ToolResultPage
from business_workbench.accounts import CSRF_HEADER, SESSION_COOKIE, AccountError, AccountService, AccountSession
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.ports import WorkbenchApplicationServices, WorkbenchConversationPort
from business_workbench.transport import BUSINESS_WORKBENCH_ACCOUNT_PATH
from lyraflock_server.workbench_http import create_business_workbench_schema_application

_ORIGIN = "https://workbench.example.internal"


def _http_application(tmp_path: Path, accounts: AccountService, services: WorkbenchApplicationServices) -> FastAPI:
    """注册实际路由与账户上下文，只替代业务依赖端口，不启动数据库或模型资源。"""
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<!doctype html>", encoding="utf-8")
    return create_business_workbench_schema_application(
        services=services,
        contexts=BusinessWorkbenchRequestContextProvider(accounts.store, AuthorizationCatalogState()),
        account_store=accounts.store, static_root=tmp_path, base_url=_ORIGIN,
    )


@pytest.mark.anyio
async def test_delayed_account_invalidation_response_preserves_new_login_cookie(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authorized_session: tuple[AccountService, AccountSession, str, AsyncMock],
) -> None:
    """真实账户路由的迟到响应不能删除新登录 Cookie；账户签发与撤销在端口边界替代。"""
    accounts, session, token, reader = authorized_session
    fresh_token = "fresh-session-cookie"
    fresh = replace(session, session_ref="fresh-session", csrf_token="fresh-csrf-token")
    sessions: dict[str, AccountSession]

    def read_session(*, token: str | None = None) -> AccountSession:
        current = sessions.get(token or "")
        if current is None:
            raise AccountError("login_required")
        return current

    async def login(_username: str, _password: str) -> tuple[str, AccountSession]:
        sessions[fresh_token] = fresh
        return fresh_token, fresh

    async def revoke(session_ref: str, *, all_sessions: bool = False) -> None:
        assert session_ref == session.session_ref
        sessions.pop(token, None)

    async def change_password(current: AccountSession, _old: str, _new: str, *, trace_id: str) -> None:
        assert trace_id
        await revoke(current.session_ref, all_sessions=True)

    reader.side_effect = read_session
    monkeypatch.setattr(accounts.store, "revoke", AsyncMock(side_effect=revoke))
    monkeypatch.setattr(AccountService, "login", AsyncMock(side_effect=login))
    monkeypatch.setattr(AccountService, "change_password", AsyncMock(side_effect=change_password))
    app = _http_application(tmp_path, accounts, Mock(spec=WorkbenchApplicationServices))
    path = BUSINESS_WORKBENCH_ACCOUNT_PATH
    body = {"old_password": "original password long enough", "new_password": "replacement password long enough"}
    for action in ("logout", "revoke-sessions", "password"):
        sessions = {token: session}
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url=_ORIGIN) as client,
            AsyncClient(transport=ASGITransport(app=app), base_url=_ORIGIN) as old_window,
        ):
            client.cookies.set(SESSION_COOKIE, token, domain=client.base_url.host, path="/")
            delayed = await old_window.post(
                f"{path}/{action}", json=body if action == "password" else None,
                headers={"Origin": _ORIGIN, CSRF_HEADER: session.csrf_token, "Cookie": f"{SESSION_COOKIE}={token}"},
            )
            assert delayed.status_code == 204, action
            assert (await client.get(f"{path}/session")).status_code == 401, action
            signed_in = await client.post(f"{path}/login", headers={"Origin": _ORIGIN},
                json={"username": session.username, "password": body["new_password"]})
            assert signed_in.status_code == 200, action
            assert client.cookies.get(SESSION_COOKIE) == fresh_token, action
            # 旧窗口的响应晚于新登录到达同一浏览器的 Cookie 容器。
            client.cookies.extract_cookies(delayed)
            assert client.cookies.get(SESSION_COOKIE) == fresh_token, action
            assert (await client.get(f"{path}/session")).status_code == 200, action
            for cookie, status in ((token, 401), (fresh_token, 200)):
                response = await client.get(f"{path}/session", headers={"Cookie": f"{SESSION_COOKIE}={cookie}"})
                assert response.status_code == status, action


@pytest.mark.anyio
@pytest.mark.parametrize("boundary", ("session", "route"))
async def test_database_failure_uses_stable_http_contract_without_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authorized_session: tuple[AccountService, AccountSession, str, AsyncMock],
    boundary: str,
) -> None:
    """正式会话中间件和账户路由保持故障分类、脱敏与单次调用；仅替代存储端口。"""
    accounts, session, token, reader = authorized_session
    listing = AsyncMock()
    monkeypatch.setattr(accounts.store, "list_accounts", listing)
    failing = reader if boundary == "session" else listing
    app = _http_application(tmp_path, accounts, Mock(spec=WorkbenchApplicationServices))
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url=_ORIGIN,
        cookies={SESSION_COOKIE: token},
    ) as client:
        for failure, status, code in (
            (StorageUnavailableError, 503, "SERVICE_NOT_READY"),
            (StorageCommitOutcomeUnknown, 500, "INTERNAL_ERROR"),
        ):
            reader.reset_mock()
            listing.reset_mock()
            failing.side_effect = failure("private database detail")
            response = await client.get(f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/accounts")
            assert response.status_code == status, response.text
            payload = response.json()
            assert payload["error"]["code"] == code
            assert payload["trace_id"] and "private database detail" not in response.text
            reader.assert_awaited_once_with(token=token)
            if boundary == "session":
                listing.assert_not_awaited()
            else:
                listing.assert_awaited_once_with(session, after_ref=None)


@pytest.mark.anyio
async def test_bootstrap_separates_capability_limits_from_runtime_failures(
    tmp_path: Path,
    authorized_session: tuple[AccountService, AccountSession, str, AsyncMock],
) -> None:
    """真实能力目录独立于就绪状态投影；HTTP 会话与账户上下文仍由正式适配器核验。"""
    accounts, session, token, reader = authorized_session
    transport = ReadinessCheck(
        check_ref="transport", status=ReadinessCheckStatus.DEGRADED,
        required=False, reason_code="PLAINTEXT_HTTP",
    )
    probe = AsyncMock(return_value=ReadinessData(status=ReadinessStatus.DEGRADED, checks=(transport,)))
    services = Mock(spec=WorkbenchApplicationServices)
    services.readiness = Mock(check_readiness=probe)
    services.conversation = Mock(spec=WorkbenchConversationPort, model_configuration=None, agent_directory=None)
    services.conversation.parallel_limits.return_value = (0, 0)
    services.conversation.web_capabilities.return_value = None
    services.capabilities = CapabilityCatalogService()
    services.knowledge_ready = Mock(return_value=False)
    app = _http_application(tmp_path, accounts, services)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=_ORIGIN,
        cookies={SESSION_COOKIE: token},
    ) as client:
        path = "/business-workbench-api/v1/bootstrap"
        response = await client.get(path)
        assert response.status_code == 200, response.text
        baseline = response.json()["data"]
        assert baseline["username"] == session.username and baseline["csrf_token"] == session.csrf_token
        assert baseline["status"] == "ready" and baseline["limited_reasons"] == []
        assert baseline["agents_enabled"] is False and baseline["web"] is None
        assert baseline["parallel_task_limit"] == baseline["account_task_limit"] == 0
        assert baseline["readiness"]["checks"] == [transport.model_dump(mode="json")]
        assert not any(item["plugin_id"] for item in baseline["capabilities"]["items"])
        assert any(item["limitation_id"] == "cap_limit_approval_submit"
                   for item in baseline["capabilities"]["limitations"])
        for check_ref, status, required, code, reason in (
            ("storage", ReadinessCheckStatus.NOT_READY, True, "STORAGE_MAINTENANCE_FAILED", "定期清理失败"),
            ("material_model_service", ReadinessCheckStatus.NOT_READY, True,
             "MATERIAL_DOMAIN_NOT_READY", "模型问答不可用"),
            ("model_upstream", ReadinessCheckStatus.DEGRADED, False,
             "OPTIONAL_UPSTREAM_UNAVAILABLE", "问答模型的连接检查未通过"),
            ("unmapped_check", ReadinessCheckStatus.DEGRADED, False, "UNMAPPED_CAUSE", "尚不明确"),
        ):
            failure = ReadinessCheck(check_ref=check_ref, status=status, required=required, reason_code=code)
            aggregate = ReadinessStatus.NOT_READY if required else ReadinessStatus.DEGRADED
            probe.return_value = ReadinessData(status=aggregate, checks=(transport, failure))
            data = (await client.get(path)).json()["data"]
            assert data["status"] == "limited"
            assert len(data["limited_reasons"]) == 1 and reason in data["limited_reasons"][0]
            assert data["capabilities"] == baseline["capabilities"]
        probe.return_value = ReadinessData(status=ReadinessStatus.DEGRADED, checks=(transport,))
        recovered = (await client.get(path)).json()["data"]
        assert recovered["status"] == "ready" and recovered["limited_reasons"] == []
    assert probe.await_count == reader.await_count == 6
    assert all(call.kwargs == {"token": token} for call in reader.await_args_list)


@pytest.mark.anyio
async def test_task_late_account_failure_keeps_authentication_semantics(
    tmp_path: Path,
    authorized_session: tuple[AccountService, AccountSession, str, AsyncMock],
) -> None:
    """入站后明确失效仍要求登录，认证依赖不可用保留服务故障，不读取或重试任务正文。"""
    accounts, session, token, reader = authorized_session
    use_cases = AsyncMock(spec=TaskUserUseCases)
    failures = (
        AccountError("login_required"),
        SessionAuthorizationError(ErrorCode.AUTH_SESSION_REVOKED),
        SessionAuthorizationError(ErrorCode.AUTH_SESSION_BINDING_MISMATCH),
        SessionAuthorizationError(ErrorCode.AUTH_SERVICE_UNAVAILABLE),
    )
    services = Mock(spec=WorkbenchApplicationServices)
    services.conversation = Mock(tasks=use_cases)
    app = _http_application(tmp_path, accounts, services)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=_ORIGIN,
        cookies={SESSION_COOKIE: token},
    ) as client:
        for failure in failures:
            use_cases.result_sources.side_effect = failure
            response = await client.get("/business-workbench-api/v1/tasks/task_workbench/result")
            if isinstance(failure, SessionAuthorizationError) and failure.status_code == 503:
                assert response.status_code == 503
                assert response.json()["error"]["code"] == "AUTH_SERVICE_UNAVAILABLE"
            else:
                assert response.status_code == 401
                assert response.json() == {"reason": "login_required", "next_action": "sign_in"}
    assert reader.await_count == use_cases.result_sources.await_count == len(failures)
    assert all(call.kwargs == {"token": token} for call in reader.await_args_list)
    call = use_cases.result_sources.await_args
    assert call is not None
    trusted, task_ref = call.args
    assert task_ref == "task_workbench"
    assert trusted.identity.principal_id == session.account_ref
    assert trusted.auth_session_ref == session.session_ref and trusted.identity_source == "workbench"


@pytest.mark.anyio
@pytest.mark.parametrize("boundary", ("tool_result", "tool_parameter", "stream_first", "stream_open"))
async def test_task_contract_failures_keep_server_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    authorized_session: tuple[AccountService, AccountSession, str, AsyncMock], boundary: str,
) -> None:
    """内部 DTO 失败进入固定服务端错误；正文流和普通请求均不公开输入，真参数错误保留 400。"""
    accounts, session, token, reader = authorized_session
    marker = "private response contract detail"
    if boundary == "tool_parameter":
        failure: Exception = ValueError(marker)
    else:
        with pytest.raises(ValidationError) as invalid:
            if boundary.startswith("stream"):
                TaskAnswerStreamEvent(event_id="event_test", task_ref="task_test", round_number=1, sequence=1,
                    event_type="answer.delta", draft_ref=None, delta_text=marker,
                    created_at=datetime(2026, 11, 2, tzinfo=UTC))
            else:
                ToolResultPage(result_ref="result_test", contract_ref="contract_test", tool_ref=marker,
                    data_path=[], start=0, end_exclusive=1, total=1, has_more=False, value_json="{}")
        failure = invalid.value
    use_cases = AsyncMock(spec=TaskUserUseCases)
    use_cases.read_tool_result.side_effect = failure
    use_cases.answer_stream.side_effect = (
        [AnswerStreamPage(events=(), terminal=False), failure] if boundary == "stream_open" else failure
    )
    services = Mock(spec=WorkbenchApplicationServices)
    services.conversation = Mock(tasks=use_cases)
    diagnosis = Mock()
    monkeypatch.setattr("business_workbench.application.emit_workbench_failure_v1", diagnosis)
    app = _http_application(tmp_path, accounts, services)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                           base_url=_ORIGIN, cookies={SESSION_COOKIE: token}) as client:
        if boundary.startswith("tool"):
            response = await client.post(
                "/business-workbench-api/v1/conversations/conversation_test/tool-results/result_test/read",
                json={}, headers={"Origin": _ORIGIN, CSRF_HEADER: session.csrf_token},
            )
            use_cases.read_tool_result.assert_awaited_once()
        else:
            response = await client.get("/business-workbench-api/v1/tasks/task_test/rounds/1/stream")
            assert use_cases.answer_stream.await_count == (2 if boundary == "stream_open" else 1)
    expected_status = 200 if boundary == "stream_open" else 400 if boundary == "tool_parameter" else 500
    assert response.status_code == expected_status, response.text
    payload = (json.loads(next(line[6:] for line in response.text.splitlines() if line.startswith("data: ")))
               if boundary == "stream_open" else response.json())
    assert payload["error"]["code"] == ("REQUEST_FIELD_INVALID" if boundary == "tool_parameter" else "INTERNAL_ERROR")
    assert payload["trace_id"] and marker not in response.text
    reader.assert_awaited_once_with(token=token)
    if expected_status == 500:
        diagnosis.assert_called_once()
        assert diagnosis.call_args.args[0] is failure
    else:
        diagnosis.assert_not_called()
