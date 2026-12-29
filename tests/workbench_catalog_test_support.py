"""工作台测试使用的知识目录页、会话与当前权限快照。"""

from datetime import UTC, datetime, timedelta
from typing import TypedDict
from unittest.mock import create_autospec

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from business_workbench.accounts import AccountSession, AccountStore
from business_workbench.context import BusinessWorkbenchRequestContextProvider, workbench_scope_refs
from knowledge_base.adapters.postgres.management_catalog import decode_management_page_v1
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.management_catalog import ManagementCatalogV1


def catalog_page(query: ManagementQueryV1, value: dict[str, object]) -> ManagementCatalogV1:
    """补齐用例不关注的空间/资料 fixture，再经过真实严格解码器。"""
    rows: list[tuple[object, object]] = []
    items = value["items"]
    assert isinstance(items, list)
    for item in items:
        assert isinstance(item, dict)
        if query.view in {ManagementViewV1.SPACE, ManagementViewV1.SPACES}:
            row = {
                "audience_kind": "organization_private",
                "organization_context_ref": (None if item.get("audience_kind") == "platform_public"
                                             else query.organization_context_ref),
                "state": "active",
                "access_revision": "1",
                "pending_access_revision": None,
                "active_knowledge_version_ref": None,
                "use_context": "general_assistance",
                "usage_rule_revision": "0",
                "usage_rule": None,
                "needs_refresh": None if query.view is ManagementViewV1.SPACES else False,
                **item,
            }
            reference = row["space_ref"]
        elif query.view in {ManagementViewV1.SOURCE, ManagementViewV1.CONTENT_MATCH}:
            row = {
                "source_label": "内部资料",
                "classification": "internal",
                "state": "readable",
                "version_label": "v1",
                "rights_expires_at": None,
                "rights_state": "pending_confirmation",
                "content_retention_state": "retained",
                "recycled_at": None,
                "purge_after": None,
                "recycle_operation_ref": None,
                "restore_reason": None,
                "version_count": 1,
                "size_bytes": 1,
                "owner": {"identity_source": "workbench", "ref": "fixture-owner"},
                "visibility": "owner_only",
                "owned": True,
                "content_visible": True,
                **item,
            }
            reference = row["source_ref"]
            row.setdefault("current_source_version_ref", reference)
        else:
            row = dict(item)
            reference = row.pop("ref")
        row.pop("ref", None)
        rows.append((reference, row))
    return decode_management_page_v1(query, rows)


class RouteAuthorityFixtures(TypedDict):
    """路由行为用例只替代账户和当前权限快照端口，不宣称验证了真实会话存储。"""

    accounts: AccountStore
    contexts: BusinessWorkbenchRequestContextProvider


def route_identity_access_fixtures() -> RouteAuthorityFixtures:
    """精确规格替身维持路由输入绑定；账户撤权和组织隔离另由真实存储用例覆盖。"""
    contexts = create_autospec(BusinessWorkbenchRequestContextProvider, instance=True)
    contexts.contexts.side_effect = lambda session: session

    async def snapshot(session: AccountSession) -> CurrentUserAccessSnapshotV1:
        now = datetime.now(UTC)
        return CurrentUserAccessSnapshotV1(
            identity_source="workbench", user_account_ref=session.account_ref,
            organization_context_ref=session.organization_context_ref, department_refs=(session.department_ref,),
            position_refs=(), effective_scope_refs=tuple(sorted(workbench_scope_refs(session.role))),
            auth_session_ref=session.session_ref, created_at=now, expires_at=now+timedelta(seconds=60),
        )

    contexts.current_knowledge_access_snapshot.side_effect = snapshot
    return {"contexts": contexts, "accounts": create_autospec(AccountStore, instance=True)}


def space_page(space_ref: str, *, audience: str = "organization_private", visible: bool = True,
               active_knowledge_version_ref: str | None = None) -> ManagementCatalogV1:
    """Mock 端口返回带活动版本的可见空间或明确空页。"""
    query = ManagementQueryV1(ManagementViewV1.SPACE, "fixture-organization", space_ref)
    return catalog_page(query, {"items": [{"space_ref": space_ref, "audience_kind": audience,
        "active_knowledge_version_ref": active_knowledge_version_ref}] if visible else []})
