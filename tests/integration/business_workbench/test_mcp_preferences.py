"""个人服务选择按当前会话保存；真实 PostgreSQL 验证并发、身份隔离。"""

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import httpx2
import pytest
from fastapi import FastAPI, Request, Response

from app.application.auth.catalog import AuthorizationCatalogState
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.plugin_directory import PluginDirectory, PluginDirectoryItem
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import CSRF_HEADER, SESSION_COOKIE, AccountError, AccountService, AccountStore
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.plugins import register_plugin_routes
from business_workbench.ports import WorkbenchConversationPort
from business_workbench.security import account_error_response, authorize_request, register_account_routes
from business_workbench.transport import BUSINESS_WORKBENCH_PLUGINS_PATH

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


async def test_mcp_defaults_are_independent_current_account_preferences(
    postgres_test_databases: dict[str, PostgresDatabase],
) -> None:
    """两个窗口改不同服务均保留；旧会话、伪造主体和跨组织读取不取得其他偏好。"""
    async with postgres_test_databases["wb_identity"] as database:
        async with database.transaction() as tx:
            for account, role in (("admin", "platform_admin"), ("owner", "member"), ("other", "member")):
                await tx.execute("INSERT INTO account VALUES(%s,%s,'org','dept',%s,1,%s,'unused',1,1,0,0)",
                                 (account, account, role, "space_" + account))
        store = AccountStore(database)
        service = AccountService(store)
        contexts = BusinessWorkbenchRequestContextProvider(store, AuthorizationCatalogState())
        sessions = {name: await store.issue_session(account, 1, 1) for name, account in
                    (("first", "owner"), ("second", "owner"), ("other", "other"), ("admin", "admin"))}
        directory = PluginDirectory(items=tuple(PluginDirectoryItem(
            plugin_id=plugin_id, title=plugin_id, summary="测试服务目录。", category="business",
            integration_kind="mcp", usage="model", state="ready", configured=True, enabled=True,
            published_tool_count=1,
        ) for plugin_id in ("service_alpha", "service_beta")))
        # 仅隔离服务目录边界；不连接外部 MCP，身份库、HTTP 授权和偏好事务均为真实实现。
        catalog = AsyncMock(return_value=directory)
        conversations = SimpleNamespace(plugin_directory=SimpleNamespace(catalog=catalog), plugin_configuration=None)
        app = FastAPI()

        @app.middleware("http")
        async def authenticate(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
            request.state.trace_id = "trc_" + "a" * 32
            try:
                await authorize_request(request, service, "https://workbench.example")
            except AccountError as error:
                return account_error_response(error)
            return await call_next(request)

        register_account_routes(app, service)
        register_plugin_routes(app, cast(WorkbenchConversationPort, conversations), service, contexts)
        path = BUSINESS_WORKBENCH_PLUGINS_PATH + "/mcp/preferences"

        def headers(name: str) -> dict[str, str]:
            token, session = sessions[name]
            return {"Cookie": SESSION_COOKIE + "=" + token, "Origin": "https://workbench.example",
                    CSRF_HEADER: session.csrf_token}

        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app), base_url="https://workbench.example",
        ) as client:
            assert (await client.get(path, headers=headers("first"))).json()["data"] == {"plugin_ids": []}
            assert catalog.await_count == 0
            results = await asyncio.gather(*(
                client.put(path + "/" + plugin_id, json={"selected": True}, headers=headers(name))
                for name, plugin_id in (("first", "service_beta"), ("second", "service_alpha"))
            ))
            assert [result.status_code for result in results] == [200, 200]
            expected = {"plugin_ids": ["service_alpha", "service_beta"]}
            assert (await client.get(path, headers=headers("second"))).json()["data"] == expected
            assert (await client.get(path, headers=headers("other"))).json()["data"] == {"plugin_ids": []}
            forged = await client.put(path + "/service_alpha", json={"selected": False, "account_ref": "owner"},
                                      headers=headers("other"))
            assert forged.status_code == 422
            bad_csrf = {**headers("first"), CSRF_HEADER: "invalid"}
            forbidden = await client.put(path + "/service_alpha", json={"selected": False}, headers=bad_csrf)
            assert forbidden.status_code == 403
            unavailable = await client.put(path + "/unavailable_service", json={"selected": True},
                                           headers=headers("first"))
            assert unavailable.status_code == 400
            assert unavailable.json()["error"]["details"] == {"plugin_id": "当前服务不可选，请刷新服务状态。"}
            await store.revoke(sessions["first"][1].session_ref, all_sessions=True)
            assert (await client.get(path, headers=headers("second"))).status_code == 401
            sessions["first"] = await store.issue_session("owner", 1, 1)
            assert (await client.get(path, headers=headers("first"))).json()["data"] == expected
            conversations.plugin_directory = None
            closed = await client.put(path + "/service_alpha", json={"selected": False}, headers=headers("first"))
            assert closed.status_code == 200 and closed.json()["data"] == {"plugin_ids": ["service_beta"]}
            # 组织变更撤销旧会话；稳定账号键不会把旧组织的偏好带到新组织。
            await store.update_identity(sessions["admin"][1], account_ref="owner", organization_context_ref="other_org",
                                        department_ref="dept", role=AccountRole.MEMBER, enabled=True,
                                        expected_authorization_revision=1)
            with pytest.raises(AccountError, match="login_required"):
                await store.update_mcp_preference(sessions["first"][1], "service_alpha", True)
            sessions["first"] = await store.issue_session("owner", 1, 2)
            assert (await client.get(path, headers=headers("first"))).json()["data"] == {"plugin_ids": []}
            await store.update_identity(sessions["admin"][1], account_ref="owner", organization_context_ref="org",
                                        department_ref="dept", role=AccountRole.MEMBER, enabled=True,
                                        expected_authorization_revision=2)
            sessions["first"] = await store.issue_session("owner", 1, 3)
            assert (await client.get(path, headers=headers("first"))).json()["data"] == {"plugin_ids": ["service_beta"]}
