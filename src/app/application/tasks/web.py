"""工作台联网的能力投影、受理及审批。网络调用只由任务执行端发起。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from pydantic import JsonValue

from agent_contracts.plugins.web import (
    WEB_AUTO_SCOPE,
    WEB_PROVIDER,
    WEB_SCOPE,
    WEB_TOOL_REF,
    WebDeployment,
    web_site_conflicts,
)
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskAuthorizationUnavailable,
    TaskConflict,
    TaskNotFound,
)
from app.application.tasks.models import TaskOwner, TaskRun, TaskState
from app.application.tasks.ports import TaskStorePort
from app.application.tasks.web_authorization import WebGrant, WebSelection, require_web_store
from app.schemas.context import TrustedContext
from app.schemas.web import TaskWeb, WebCapabilities, WebChoice, WebDecision, WebSite, WebStop


@dataclass(frozen=True, slots=True)
class WebPolicy:
    """实例正在服务的绑定及持久启用修订。相同配置重新启用也产生新许可身份。"""

    revision: int
    binding: str
    deployment: WebDeployment

    @property
    def reference(self) -> str:
        """只把身份摘要交给浏览器，策略语义升级时主动换版。"""
        return self.reference_for(self.revision, self.binding)

    @staticmethod
    def reference_for(revision: int, binding: str) -> str:
        """受理时由原轮工具目录的真实执行身份独立重算。"""
        return "wp_" + sha256(f"1/{revision}/{binding}".encode()).hexdigest()

    def matches(self, selection: WebSelection) -> bool:
        """只承认已受理的服务和精确站点，变更时不回退不限站。"""
        return (selection.policy_ref == self.reference and selection.plugin_revision == self.revision
                and selection.provider == WEB_PROVIDER and (selection.mode != "auto" or self.deployment.auto)
                and (selection.site_ref is None or self.deployment.sites.get(selection.site_ref) == selection.host))


type WebPolicyReader = Callable[[], Awaitable[WebPolicy | None]]


class WebControl:
    """任务服务共用授权与调度，不引入第二条消息、队列或用户问题。"""

    def __init__(self, store: TaskStorePort, policy: WebPolicyReader | None,
                 read: Callable[[TaskOwner, str], Awaitable[TaskRun]], schedule: Callable[[TaskRun], None]) -> None:
        self._store = store
        self._policy = policy
        self._read = read
        self._schedule = schedule

    async def capabilities(self, context: TrustedContext) -> WebCapabilities | None:
        """未装配、未就绪或账号无权时不显示入口。"""
        scopes = context.effective_scope.scope_refs
        if (self._policy is None or context.identity_source != "workbench"
                or WEB_TOOL_REF not in context.visible_tool_refs or WEB_SCOPE not in scopes):
            return None
        policy = await self._policy()
        if policy is None:
            return None
        return WebCapabilities(
            policy_ref=policy.reference, provider=WEB_PROVIDER, review=True,
            auto=policy.deployment.auto and WEB_AUTO_SCOPE in scopes,
            sites=[WebSite(site_ref=key, host=value) for key, value in sorted(policy.deployment.sites.items())],
            notice="搜索服务商可能留存查询，关闭页面不会停止任务。",
        )

    async def freeze(self, metadata: dict[str, JsonValue], *, goal: str) -> None:
        """原键回放之后才冻结选择。目录捕获还会核对智能体、工具叶和作用域。"""
        raw = metadata.pop("web_choice", None)
        if "web_selection_v1" in metadata:
            raise TaskConflict("web_selection_invalid")
        if raw is None:
            return
        choice = WebChoice.model_validate(raw)
        policy = None if self._policy is None else await self._policy()
        if (policy is None or metadata.get("parallel") or metadata.get("collaboration")
                or metadata.get("upload_question") or metadata.get("mcp_plugin_ids")):
            raise TaskConflict("web_selection_unavailable")
        selection = WebSelection(
            grant_ref="web_" + uuid4().hex, mode=choice.mode, policy_ref=choice.policy_ref, provider=WEB_PROVIDER,
            site_ref=choice.site_ref, host=policy.deployment.sites.get(choice.site_ref or ""),
            plugin_revision=policy.revision,
        ) if choice.site_ref is None or choice.site_ref in policy.deployment.sites else None
        if selection is None or not policy.matches(selection):
            raise TaskConflict("web_policy_changed")
        if web_site_conflicts(goal, selection.host):
            raise TaskConflict("web_site_conflict")
        metadata["web_selection_v1"] = selection.model_dump(mode="json")

    async def command(self, owner: TaskOwner, task_ref: str, context: TrustedContext,
                      request: WebStop | WebDecision | None = None) -> TaskWeb:
        """停止先于读权核验。未授权回执不含关键词、站点、用户选择及操作键。"""
        store = require_web_store(self._store)
        grant: WebGrant | None
        if request is not None and not isinstance(request, WebDecision):
            grant = await store.web_stop(owner, task_ref, request_key=request.idempotency_key_ref,
                                           grant_ref=request.grant_ref)
        else:
            grant = await store.web_status(owner, task_ref)
        if grant is None:
            raise TaskNotFound("web_selection_missing")
        try:
            run = await self._read(owner, task_ref)
        except (TaskAuthorizationDenied, TaskAuthorizationUnavailable):
            if isinstance(request, WebDecision):
                raise
            return _project(task_ref, grant, None, False)
        choice = grant.selection
        check_approval = request is None or isinstance(request, WebDecision) and request.action == "approve"
        effective = await self.capabilities(context) if grant.phase == "review" and check_approval else None
        identity = run.origin.identity
        available = (effective is not None and effective.policy_ref == choice.policy_ref
                     and identity is not None and identity.get("permission_epoch") == context.permission_epoch)
        if isinstance(request, WebDecision):
            queued = await store.web_decide(
                owner, task_ref, request_key=request.idempotency_key_ref, grant_ref=request.grant_ref,
                approval_available=available, review_ref=request.approval_ref,
                expected_web_revision=request.expected_web_revision,
                round_number=request.round_number, policy_ref=request.policy_ref, site_ref=request.site_ref,
                queries=None if request.queries is None else tuple(request.queries),
                expected_revision=request.expected_revision,
            )
            if queued is not None:
                self._schedule(queued)
            return await self.command(owner, task_ref, context)
        return _project(task_ref, grant, run, available)


def _project(task_ref: str, grant: WebGrant, run: TaskRun | None, available: bool) -> TaskWeb:
    """显示读时有效的动作，最终状态和版本由写事务再次核验。"""
    choice = grant.selection
    readable = run is not None
    waiting = (run is not None and run.state == TaskState.WAITING_INPUT
               and run.reason == "web_review_required" and run.revision == grant.revision)
    review = waiting and grant.phase == "review"
    return TaskWeb(
        task_ref=task_ref, revision=grant.revision, round_number=grant.round_number, grant_ref=choice.grant_ref,
        web_revision=grant.web_revision, policy_ref=choice.policy_ref if readable else "",
        provider=choice.provider if readable else "", mode=choice.mode if readable else "review", phase=grant.phase,
        site_ref=choice.site_ref if readable else None, host=choice.host if readable else None,
        approval_ref=grant.review_ref if readable else None, expires_at=grant.expires_at if readable else None,
        queries=list(grant.queries) if readable else [], sent_queries=list(grant.sent_queries) if readable else [],
        requests=grant.requests if readable else 0, pages=grant.pages if readable else 0,
        reason=grant.reason if readable else "web_control_only",
        decision_key=grant.decision_key if readable else None, stop_key=grant.stop_key if readable else None,
        can_approve=review and available, can_skip=review, can_stop=grant.phase != "closed",
        can_continue_local=waiting and grant.phase == "closed",
    )
