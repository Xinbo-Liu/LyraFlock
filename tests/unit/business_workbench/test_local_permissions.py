"""账户授权独立于插件的权限声明，工具目录只能按已有角色权限裁剪。"""

from dataclasses import replace
from unittest.mock import Mock

from app.application.agents.directory import ORGANIZATION_SCOPE, PLATFORM_SCOPE
from app.application.auth.catalog import AuthorizationCatalogState
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountSession, AccountStore
from business_workbench.context import BusinessWorkbenchRequestContextProvider, workbench_scope_refs


def test_plugin_registration_cannot_give_members_administrator_scopes() -> None:
    """插件要求管理员权限时只对相符的账户可见，不得给普通成员或组织管理员提权。"""
    catalog = AuthorizationCatalogState()
    catalog.replace_plugin_permissions("documents", {
        "documents.read": ("ai.conversations.read",),
        "documents.manage": ("ai.conversations.write", ORGANIZATION_SCOPE),
        "documents.publish": (PLATFORM_SCOPE,),
        "documents.unknown": ("unassigned.secret",),
    })
    accounts = Mock(spec=AccountStore)
    accounts.clock = lambda: 100.0
    provider = BusinessWorkbenchRequestContextProvider(accounts, catalog)
    session = AccountSession(
        session_ref="session_test", account_ref="member_test", username="reader",
        authorization_space_ref="partition_test", credential_revision=1, authorization_revision=1,
        organization_context_ref="organization_test", department_ref="department_test",
        role=AccountRole.MEMBER, csrf_token="only_used_for_tests", expires_at=200, idle_expires_at=150,
    )
    for role, expected in (
        (AccountRole.MEMBER, {"documents.read"}),
        (AccountRole.ORGANIZATION_ADMIN, {"documents.read", "documents.manage"}),
        (AccountRole.PLATFORM_ADMIN, {"documents.read", "documents.manage", "documents.publish"}),
    ):
        context = provider.contexts(replace(session, role=role))
        assert set(context.effective_scope.scope_refs) == workbench_scope_refs(role)
        assert set(context.visible_tool_refs) == expected

    catalog.replace_plugin_permissions("documents", {"documents.read": (PLATFORM_SCOPE,)})
    assert not provider.contexts(session).visible_tool_refs
