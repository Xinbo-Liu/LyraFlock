"""通过工作台 HTTP 和 PostgreSQL 核验业务定义的审批、版本与当前授权。"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from unittest.mock import create_autospec

import httpx2
import pytest
from fastapi import FastAPI, Request, Response

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeScopeV1
from agent_contracts.knowledge.sources import ActiveSourceSnapshotV1, VisibleSourceVersionV1
from app.application.auth.catalog import AuthorizationCatalogState
from app.infrastructure.domain_definitions import PostgresDefinitionDirectory
from app.infrastructure.postgres import PostgresDatabase
from business_workbench.accounts import CSRF_HEADER, SESSION_COOKIE, AccountError, AccountService, AccountStore
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.knowledge import register_knowledge_routes
from business_workbench.management_contracts import KnowledgeManagementPort
from business_workbench.security import account_error_response, authorize_request
from business_workbench.transport import BUSINESS_WORKBENCH_KNOWLEDGE_PATH
from business_workbench.upload_contracts import new_reference
from knowledge_base.domain.governance.management import ManagementQueryV1
from knowledge_base.domain.governance.management_catalog import ManagementCatalogV1
from tests.workbench_catalog_test_support import catalog_page


@pytest.mark.anyio
async def test_definition_routes_recheck_membership_source_and_approval(
    workbench_identity_database: PostgresDatabase, postgres_core_database: PostgresDatabase,
) -> None:
    """仅隔离知识目录与活动资料快照，实际执行会话、角色、CSRF、请求解码和定义事务。"""
    accounts = AccountStore(workbench_identity_database)
    service = AccountService(accounts)
    roles = {"owner": "member", "peer": "member", "reviewer": "organization_admin", "platform": "platform_admin"}
    async with workbench_identity_database.transaction() as tx:
        for account, role in roles.items():
            await tx.execute("INSERT INTO account VALUES(%s,%s,'org','dept',%s,1,%s,'unused',1,1,0,0)",
                             (account, account, role, "space_" + account))
    sessions = {account: await accounts.issue_session(account, 1, 1) for account in roles}
    origin = "https://workbench.example"

    def headers(actor: str) -> dict[str, str]:
        token, session = sessions[actor]
        return {"Cookie": SESSION_COOKIE + "=" + token, "Origin": origin, CSRF_HEADER: session.csrf_token}

    app = FastAPI()

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.trace_id = "trc_" + "a" * 32
        try:
            await authorize_request(request, service, origin)
        except AccountError as error:
            return account_error_response(error)
        return await call_next(request)

    space, source, version, active = (new_reference() for _ in range(4))
    audience = "organization_private"
    visible = VisibleSourceVersionV1(source, version, "confirmed", True)

    async def page(query: ManagementQueryV1) -> ManagementCatalogV1:
        assert query.organization_context_ref == "org"
        return catalog_page(query, {"items": [{"space_ref": space, "audience_kind": audience,
                             "active_knowledge_version_ref": active}] if query.space_ref == space else []})

    async def inspect(
        scope: KnowledgeScopeV1, selected_refs: tuple[str, ...] = (), *, snapshot: CurrentUserAccessSnapshotV1,
    ) -> ActiveSourceSnapshotV1:
        assert selected_refs == (source,) and scope.audience_kind.value == audience
        assert snapshot.auth_session_ref == sessions[snapshot.user_account_ref][1].session_ref
        return ActiveSourceSnapshotV1(space, active, datetime.now(UTC), (visible,))

    management = create_autospec(KnowledgeManagementPort, instance=True)
    management.page.side_effect = page
    directory = PostgresDefinitionDirectory(postgres_core_database)
    register_knowledge_routes(app, management=management, accounts=accounts, inspect_active_sources=inspect,
        contexts=BusinessWorkbenchRequestContextProvider(accounts, AuthorizationCatalogState()),
        definitions=lambda: directory)
    path = f"{BUSINESS_WORKBENCH_KNOWLEDGE_PATH}/spaces/{space}/definitions/{source}/{version}"
    submit = {"action": "submit", "origin": "agent", "operation_ref": new_reference(), "expected_revision": 0,
              "definition": {"term": "实际采集用时", "column": "采样时长（秒）", "sheet": "测站",
                             "basis": "测站手册", "excluded": ["预计时长（秒）"], "valid_from": "2026-01-01"}}
    publish = {"action": "publish", "entry_id": 1, "operation_ref": new_reference(), "expected_revision": 1}
    enable = {"action": "enable", "operation_ref": new_reference(), "expected_revision": 2}
    transport = httpx2.ASGITransport(app)
    async with postgres_core_database, httpx2.AsyncClient(transport=transport, base_url=origin) as client:
        owner, peer, reviewer, platform = (headers(actor) for actor in ("owner", "peer", "reviewer", "platform"))
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path.replace(space, new_reference()), headers=owner)).status_code == 404
        assert (await client.post(path, headers={**owner, CSRF_HEADER: "invalid"}, json=submit)).status_code == 403
        forged = await client.post(path, headers=owner, json={**submit, "administrator": True})
        assert forged.status_code == 422
        created = await client.post(path, headers=owner, json=submit)
        assert created.status_code == 200, created.text
        pending = created.json()
        assert pending["revision"] == 1 and not pending["enabled"] and pending["entries"][0]["mine"]
        assert pending["entries"][0]["state"] == "pending" and not pending["events"]
        assert (await client.post(path, headers=owner, json=submit)).json() == pending
        hidden = await client.get(path, headers=peer)
        assert not hidden.json()["entries"] and "测站手册" not in hidden.text
        assert (await client.post(path, headers=peer, json=publish)).status_code == 403
        withdraw = {**publish, "action": "withdraw", "operation_ref": new_reference()}
        assert (await client.post(path, headers=peer, json=withdraw)).status_code == 409
        audience = "platform_public"
        assert (await client.post(path, headers=reviewer, json=publish)).status_code == 403
        audience = "organization_private"
        published = await client.post(path, headers=reviewer, json=publish)
        assert published.status_code == 200 and published.json()["entries"][0]["state"] == "published"
        stale = await client.post(path, headers=reviewer, json=withdraw)
        assert stale.status_code == 409 and stale.json()["reason"] == "definition_conflict"
        entry = (await client.get(path, headers=peer)).json()["entries"][0]
        assert not entry["mine"] and entry["definition"]["column"] == "采样时长（秒）"
        assert (await client.post(path, headers=reviewer, json=enable)).status_code == 403
        enabled = await client.post(path, headers=platform, json=enable)
        assert enabled.status_code == 200 and enabled.json()["enabled"]
        assert [item["action"] for item in enabled.json()["events"]] == ["enable", "publish", "submit"]

        # 资料换版、使用条件撤回和登录失效均须先拒绝，旧操作的幂等回执也不能绕过授权。
        visible = VisibleSourceVersionV1(source, new_reference(), "confirmed", True)
        assert (await client.get(path, headers=owner)).status_code == 409
        changed = await client.get(path.replace(version, visible.source_version_ref), headers=owner)
        assert changed.status_code == 200 and not changed.json()["entries"]
        visible = VisibleSourceVersionV1(source, version, "expired", False)
        for response in (await client.get(path, headers=owner), await client.post(path, headers=owner, json=submit)):
            assert response.status_code == 409 and response.json()["reason"] == "knowledge_version_changed"
            assert "测站手册" not in response.text
        visible = VisibleSourceVersionV1(source, version, "confirmed", True)
        await accounts.revoke(sessions["reviewer"][1].session_ref)
        assert (await client.get(path, headers=reviewer)).status_code == 401
        assert (await client.post(path, headers=reviewer, json=publish)).status_code == 401
        assert (await client.get(path, headers=platform)).json() == enabled.json()
