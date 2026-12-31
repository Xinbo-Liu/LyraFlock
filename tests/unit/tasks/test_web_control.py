"""工作台检索选择、重放身份、审批卡读权与故障收窄。"""

from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import JsonValue, ValidationError

from agent_contracts.plugins.web import WEB_AUTO_SCOPE, WEB_SCOPE, WEB_TOOL_REF, WebDeployment
from app.application.conversation.idempotency import message_idempotency_request_hash
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskConflict
from app.application.tasks.models import TaskOwner
from app.application.tasks.web import WebControl, WebPolicy
from app.application.tasks.web_authorization import WebGrant, WebSelection, WebTaskStore
from app.schemas.conversation import ConversationMessageCreate, WorkbenchMessageCreate
from app.schemas.tasks import TaskContinue
from app.schemas.web import WebDecision, WebStop
from business_workbench.context import workbench_scope_refs
from knowledge_base.domain.governance.management_access_context import ManagementRoleV1
from tests.identity_access_test_support import build_test_trusted_context

pytestmark = pytest.mark.anyio

_CHOICE = {"mode": "review", "policy_ref": "wp_example"}
_MESSAGE = {"message_text": "请核对公开规格", "interaction": {"kind": "new_task", "expected_control_version": "empty"},
            "idempotency_key_ref": "key_search"}
_OWNER = TaskOwner(source="workbench", namespace="account", principal_id="member")
_POLICY = WebPolicy(1, "binding", WebDeployment(False, {"docs": "docs.example.com"}, ()))
_DECISION = {"grant_ref": "web_grant", "approval_ref": "wr_card", "policy_ref": "wp_example", "round_number": 1,
             "expected_web_revision": 1, "expected_revision": 2, "idempotency_key_ref": "action_1"}


def test_optional_choice_preserves_non_web_digest_and_binds_each_web_option() -> None:
    """缺省和显式空值保留旧身份。换站、换模式或新政策必须重新取得许可。"""
    def digest(**args: object) -> str:
        return message_idempotency_request_hash(WorkbenchMessageCreate.model_validate({**_MESSAGE, **args}))

    assert digest() == digest(web=None) == message_idempotency_request_hash(
        ConversationMessageCreate.model_validate(_MESSAGE))
    assert len({digest(), digest(web=_CHOICE), digest(web={**_CHOICE, "mode": "auto"}),
                digest(web={**_CHOICE, "site_ref": "docs"}), digest(web={**_CHOICE, "policy_ref": "other"})}) == 5
    with pytest.raises(ValidationError):
        ConversationMessageCreate.model_validate({**_MESSAGE, "web": _CHOICE})


@pytest.mark.parametrize("mutation", [
    {"mcp": {"plugin_ids": []}}, {"parallel": True}, {"idempotency_key_ref": None},
    {"interaction": {"kind": "new_task"}}, {"web": {**_CHOICE, "host": "docs.example.com"}},
    {"web": {**_CHOICE, "auto": True}}, {"agent": {"agent_id": "agent_test", "version": 1, "preview": True}},
])
def test_web_choice_requires_controlled_foreground(mutation: dict[str, object]) -> None:
    """不能通过普通消息混合其他外部服务、模拟授权或跳过前台版本检查。"""
    with pytest.raises(ValidationError):
        WorkbenchMessageCreate.model_validate({**_MESSAGE, "web": _CHOICE, **mutation})


@pytest.mark.parametrize(("action", "queries"), [
    ("skip", ["公开规格"]), ("approve", None), ("approve", []), ("approve", ["规格", "规格"]),
    ("approve", ["site:docs.example.com 规格"]), ("approve", ["https://example.com/a"]),
])
def test_approval_never_substitutes_original_terms(action: str, queries: list[str] | None) -> None:
    with pytest.raises(ValidationError):
        WebDecision.model_validate({**_DECISION, "action": action, "queries": queries})


def test_manual_reconciliation_and_local_continuation_are_distinct() -> None:
    with pytest.raises(ValidationError):
        TaskContinue.model_validate({"round_number": 1, "idempotency_key_ref": "continue", "expected_revision": 5,
                                     "confirm_checked": True, "web_local_only": {
                                         "grant_ref": "web_grant", "expected_web_revision": 2}})


async def test_freeze_requires_live_policy_and_does_not_change_scope() -> None:
    """未选择不读取策略，缺配置或站点均拒绝。"""
    policy = AsyncMock(return_value=_POLICY)
    control = WebControl(Mock(), policy, AsyncMock(), Mock())
    await control.freeze({}, goal="site:docs.example.com")
    policy.assert_not_awaited()
    choice = {**_CHOICE, "policy_ref": _POLICY.reference, "site_ref": "docs"}
    for alteration in ({"site_ref": "unknown"}, {"policy_ref": "other"}, {"mode": "auto"}):
        with pytest.raises(TaskConflict):
            await control.freeze({"web_choice": {**choice, **alteration}}, goal="查资料")
    metadata: dict[str, JsonValue] = {"web_choice": dict(choice)}
    await control.freeze(metadata, goal="只在 docs.example.com 查资料")
    assert set(metadata) == {"web_selection_v1"}
    bound = WebSelection.model_validate(metadata["web_selection_v1"])
    assert bound.host == "docs.example.com" and _POLICY.matches(bound)
    assert not WebPolicy(2, _POLICY.binding, _POLICY.deployment).matches(bound)
    with pytest.raises(TaskConflict):
        await control.freeze(metadata, goal="只在 docs.example.com 查资料")


async def test_site_constraints_are_checked_before_freezing_the_request() -> None:
    """输入中写出的站名不能自动批准、改变或扩大用户明确选定的范围。"""
    control = WebControl(Mock(), AsyncMock(return_value=_POLICY), AsyncMock(), Mock())
    unrestricted = {**_CHOICE, "policy_ref": _POLICY.reference}
    docs = {**unrestricted, "site_ref": "docs"}
    for choice, goal in (
        (unrestricted, "请只在 docs.example.com 查找"),
        (unrestricted, "ＳＩＴＥ：docs.example.com 最新版"),
        (unrestricted, "- 只在 docs.example.com 查找"),
        (unrestricted, "只在 `docs.example.com` 查找"),
        (docs, "仅从 https://sub.docs.example.com 取证"),
        (docs, "仅限 docs.example.com 和 other.example.org"),
        (docs, "site:docs.example.com site:other.example.org"),
    ):
        metadata: dict[str, JsonValue] = {"web_choice": dict(choice)}
        with pytest.raises(TaskConflict, match="web_site_conflict"):
            await control.freeze(metadata, goal=goal)
        assert "web_selection_v1" not in metadata
    for goal in (
        "优先参考 https://docs.example.com", "不限于 docs.example.com", "解释 `site:example.com`",
        "这个问题是否只在 Node.js 22 出现？", "仅在 README.md 里出现的选项", "排除 -site:example.com",
    ):
        await control.freeze({"web_choice": dict(unrestricted)}, goal=goal)


async def test_auto_requires_both_deployment_and_trusted_scope() -> None:
    policy = AsyncMock(return_value=_POLICY)
    control = WebControl(Mock(), policy, AsyncMock(), Mock())
    review = build_test_trusted_context(scope_refs=(WEB_SCOPE,), visible_tool_refs=(WEB_TOOL_REF,))
    full = build_test_trusted_context(scope_refs=(WEB_SCOPE, WEB_AUTO_SCOPE), visible_tool_refs=(WEB_TOOL_REF,))
    assert await control.capabilities(build_test_trusted_context(scope_refs=("ai.conversations.write",))) is None
    capabilities = await control.capabilities(full)
    assert capabilities and not capabilities.auto and capabilities.sites[0].site_ref == "docs"
    policy.return_value = WebPolicy(2, "other", WebDeployment(True, {}, ()))
    capabilities = await control.capabilities(review)
    assert capabilities and not capabilities.auto
    capabilities = await control.capabilities(full)
    assert capabilities and capabilities.auto and not capabilities.sites


@pytest.mark.parametrize("error", [TaskAuthorizationDenied, TaskAuthorizationUnavailable])
async def test_stop_survives_lost_read_access_and_does_not_wake_worker(
    error: type[TaskAuthorizationDenied | TaskAuthorizationUnavailable],
) -> None:
    """保留停止引用，卡片隐藏关键词、站点和操作键。"""
    selection = WebSelection(grant_ref="web_grant", policy_ref=_POLICY.reference, provider="test",
                             plugin_revision=1, mode="review", site_ref="docs", host="docs.example.com")
    grant = WebGrant(selection=selection, phase="claimed", revision=2, round_number=1, web_revision=1,
                     queries=("资料规格",), sent_queries=("资料规格",), decision_key="action_1", requests=1, pages=0)
    store, policy, schedule = Mock(spec=WebTaskStore), AsyncMock(), Mock()
    store.web_status.return_value = grant
    store.web_stop.return_value = grant.model_copy(update={"phase": "closed", "web_revision": 2})
    control = WebControl(store, policy, AsyncMock(side_effect=error("unavailable")), schedule)
    context = build_test_trusted_context(scope_refs=("ai.conversations.write",))
    status = await control.command(_OWNER, "task_test", context)
    assert status.can_stop and status.grant_ref == "web_grant" and not status.can_approve
    assert not status.queries and not status.sent_queries and not status.host and not status.decision_key
    result = await control.command(_OWNER, "task_test", context,
                                   WebStop(grant_ref=status.grant_ref, idempotency_key_ref="stop_1"))
    assert not result.can_stop and result.phase == "closed"
    store.web_stop.assert_awaited_once()
    policy.assert_not_awaited()
    schedule.assert_not_called()


def test_web_role_ceiling_is_distinct_from_deployment() -> None:
    """部署允许自主时仍须具备附加权限。"""
    assert WEB_SCOPE in workbench_scope_refs()
    assert WEB_AUTO_SCOPE not in workbench_scope_refs()
    for role in (ManagementRoleV1.ORGANIZATION_ADMIN, ManagementRoleV1.PLATFORM_ADMIN):
        assert {WEB_SCOPE, WEB_AUTO_SCOPE} <= workbench_scope_refs(role)
