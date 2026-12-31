"""将工作台账户会话转换为 TrustedContext，并回读当前知识访问状态。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from agent_contracts.foundation.context import PrincipalType
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.plugins.ocr import OCR_SCOPE
from agent_contracts.plugins.web import WEB_AUTO_SCOPE, WEB_SCOPE
from agent_contracts.workbench_operations import MEMBER_CONVERSATION_SCOPES, WORKBENCH_OPERATION_SCOPES
from app.application.agents.directory import ORGANIZATION_SCOPE, PLATFORM_SCOPE
from app.application.auth.catalog import AuthorizationCatalogSnapshot, AuthorizationCatalogState
from app.application.auth.session import SessionAuthorizationError
from app.application.auth.task_identity_models import (
    CurrentTaskIdentity,
    TaskIdentityDenied,
    TaskIdentityUnavailable,
    TaskWorkbenchExecutionGrant,
    TaskWorkbenchUploadGrant,
)
from app.application.collaboration.identity import current_grant
from app.infrastructure.postgres import PostgresError
from app.observability.tracing import create_trace_id
from app.schemas.context import (
    EffectiveScope,
    TrustedContext,
    TrustedIdentityContext,
    TrustedOrganizationContext,
    conversation_owner_partition_ref,
)
from app.schemas.response import ErrorCode
from business_workbench.accounts import AccountError, AccountIdentity, AccountSession, AccountStore
from knowledge_base.domain.governance.management_access_context import ManagementRoleV1, management_scope_refs_v1


def workbench_scope_refs(role: ManagementRoleV1 = ManagementRoleV1.MEMBER) -> frozenset[str]:
    """将基础会话权限与当前角色明确获准的知识、识别和管理能力一起交付给核心。"""
    if not isinstance(role, ManagementRoleV1):
        raise SessionAuthorizationError(ErrorCode.SCOPE_DENIED)
    agents: set[str] = set()
    if role in {ManagementRoleV1.ORGANIZATION_ADMIN, ManagementRoleV1.PLATFORM_ADMIN}:
        agents.update((ORGANIZATION_SCOPE, WEB_AUTO_SCOPE))
    if role is ManagementRoleV1.PLATFORM_ADMIN:
        agents.add(PLATFORM_SCOPE)
    return MEMBER_CONVERSATION_SCOPES | management_scope_refs_v1(role) | {OCR_SCOPE, WEB_SCOPE} | agents


def require_workbench_operation(context: TrustedContext, operation_id: str) -> None:
    """仅接受登记的服务端操作标识，按本次会话授权校验操作范围。"""
    required = WORKBENCH_OPERATION_SCOPES.get(operation_id)
    if required is None or required not in context.effective_scope.scope_refs:
        raise SessionAuthorizationError(ErrorCode.SCOPE_DENIED)


class BusinessWorkbenchRequestContextProvider:
    """前台核当前登录，后台核持久任务委托；两个入口共用账户事实投影。"""

    def __init__(self, accounts: AccountStore, tool_catalog: AuthorizationCatalogState) -> None:
        """绑定账户库和工具目录；组织、部门只取已认证账号事实。"""
        self._accounts = accounts
        self._tool_catalog = tool_catalog

    def contexts(self, session: AccountSession, *, trace_id: str | None = None) -> TrustedContext:
        """根据服务端已验证的账号会话建立可信上下文。"""
        checked_at = datetime.fromtimestamp(self._accounts.clock(), UTC)
        if checked_at.timestamp() >= min(session.expires_at, session.idle_expires_at):
            raise AccountError("login_required")
        catalog = self._tool_catalog.snapshot()
        granted = workbench_scope_refs(session.role)
        return _account_context(
            session, catalog, reference=session.session_ref, trace_id=trace_id or create_trace_id(),
            authorization_space_ref=conversation_owner_partition_ref("workbench", session.authorization_space_ref),
            scope_refs=sorted(granted),
            tool_refs=catalog.visible_tools(granted),
        )

    async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
        """前台资料和历史读取核当前登录；退出和改密后旧请求上下文失效。"""
        if context.identity_source != "workbench":
            raise SessionAuthorizationError(ErrorCode.AUTH_SESSION_BINDING_MISMATCH)
        if grant := current_grant(context):
            try:
                identity = await self.current_task_identity(grant, context.trace_id)
            except TaskIdentityDenied as error:
                raise SessionAuthorizationError(ErrorCode.AUTH_SESSION_REVOKED) from error
            except TaskIdentityUnavailable as error:
                raise SessionAuthorizationError(ErrorCode.AUTH_SERVICE_UNAVAILABLE) from error
            current = identity.context
            scopes = set(context.effective_scope.scope_refs)
            if (context.identity != current.identity or context.identity_partition_ref != current.identity_partition_ref
                    or context.org_context_ref != current.org_context_ref
                    or context.organization != current.organization
                    or context.permission_epoch != current.permission_epoch
                    or not scopes.issubset(current.effective_scope.scope_refs)
                    or not set(context.visible_tool_refs).issubset(current.visible_tool_refs)):
                raise SessionAuthorizationError(ErrorCode.AUTH_SESSION_BINDING_MISMATCH)
            return replace(identity.snapshot, effective_scope_refs=tuple(sorted(scopes)))
        try:
            session = await self._accounts.read_authorization_session(
                ref=context.credential_ref,
                account_ref=context.identity.principal_id,
                authorization_space_ref=context.identity_partition_ref,
                permission_epoch=context.permission_epoch,
            )
        except AccountError as error:
            code = {"session_revoked": ErrorCode.AUTH_SESSION_REVOKED,
                    "session_context_changed": ErrorCode.AUTH_SESSION_BINDING_MISMATCH}.get(
                        error.reason, ErrorCode.AUTH_SERVICE_UNAVAILABLE)
            raise SessionAuthorizationError(code) from error
        except (PostgresError, OSError) as error:
            raise SessionAuthorizationError(ErrorCode.AUTH_SERVICE_UNAVAILABLE) from error
        if (session.account_ref != context.identity.principal_id
                or session.authorization_space_ref != context.identity_partition_ref
                or context.authorization_space_ref != conversation_owner_partition_ref(
                    "workbench", session.authorization_space_ref,
                )
                or context.auth_session_ref != session.session_ref
                or session.organization_context_ref != context.org_context_ref
                or session.department_ref != context.organization.department_id
                or context.permission_epoch != str(session.authorization_revision)
                or not set(context.effective_scope.scope_refs) <= workbench_scope_refs(session.role)
                or not set(context.visible_tool_refs).issubset(self._tool_catalog.snapshot().visible_tools(
                    frozenset(context.effective_scope.scope_refs),
                ))):
            raise SessionAuthorizationError(ErrorCode.AUTH_SESSION_BINDING_MISMATCH)
        now = datetime.fromtimestamp(self._accounts.clock(), UTC)
        return CurrentUserAccessSnapshotV1(
            identity_source="workbench",
            user_account_ref=session.account_ref, organization_context_ref=session.organization_context_ref,
            department_refs=(session.department_ref,) if session.department_ref is not None else (), position_refs=(),
            effective_scope_refs=tuple(sorted(context.effective_scope.scope_refs)),
            auth_session_ref=session.session_ref, created_at=now,
            expires_at=min(now+timedelta(seconds=60),
                           datetime.fromtimestamp(min(session.expires_at, session.idle_expires_at), UTC)),
        )

    async def current_task_identity(
        self, grant: TaskWorkbenchExecutionGrant, trace_id: str,
    ) -> CurrentTaskIdentity:
        """按已持久化原轮读取当前账户；退出登录不撤销任务，账户和权限变更仍实时生效。"""
        if isinstance(grant, TaskWorkbenchUploadGrant) and grant.kind == "waiting_for_uploads":
            raise TaskIdentityDenied("task_upload_not_dispatched")
        return await self._task_membership(grant, trace_id, until=grant.deadline_at)

    async def current_upload_membership(self, grant: TaskWorkbenchUploadGrant, trace_id: str) -> CurrentTaskIdentity:
        """等待资料时只签发一次短时成员观察，沿用原会话冻结的账户、组织与范围上限。"""
        if grant.kind != "waiting_for_uploads":
            raise TaskIdentityDenied("task_upload_wait_identity_invalid")
        return await self._task_membership(grant, trace_id, until=None)

    async def _task_membership(
        self, grant: TaskWorkbenchExecutionGrant, trace_id: str, *, until: datetime | None,
    ) -> CurrentTaskIdentity:
        """根据当前账户裁剪原范围，执行身份额外受已开始的执行轮截止约束。"""
        reference = grant.identity_reference
        started = datetime.fromtimestamp(self._accounts.clock(), UTC)
        if started < grant.admitted_at or (until is not None and started >= until):
            raise TaskIdentityUnavailable("task_execution_deadline_invalid")
        try:
            async with self._accounts.current_account_checkpoint(
                account_ref=grant.principal_id,
                organization_context_ref=reference.organization_ref,
                authorization_space_ref=reference.partition,
            ) as account:
                now = datetime.fromtimestamp(self._accounts.clock(), UTC)
                if now < started or (until is not None and now >= until):
                    raise TaskIdentityUnavailable("task_execution_deadline_invalid")
                scopes = workbench_scope_refs(account.role)
                if (account.department_ref != reference.department_ref
                        or reference.position_ref is not None):
                    raise TaskIdentityDenied("task_current_scope_revoked")
                catalog = self._tool_catalog.snapshot()
                # 目录新增能力不使原任务失效，也不授予新权限；实际操作仍核原轮冻结合同。
                current_scopes = sorted(set(reference.scope_refs) & scopes)
                visible = catalog.visible_tools(frozenset(current_scopes))
                tools = tuple(ref for ref in visible if ref in reference.tool_refs)
                context = _account_context(
                    account, catalog, reference=grant.delegation_ref, trace_id=trace_id,
                    authorization_space_ref=grant.authorization_space_ref,
                    scope_refs=current_scopes, tool_refs=tools,
                )
                snapshot = CurrentUserAccessSnapshotV1(
                    identity_source="workbench", user_account_ref=account.account_ref,
                    organization_context_ref=account.organization_context_ref,
                    department_refs=(account.department_ref,), position_refs=(),
                    effective_scope_refs=tuple(current_scopes),
                    auth_session_ref=grant.delegation_ref, created_at=now,
                    expires_at=min(now + timedelta(seconds=60), until) if until else now + timedelta(seconds=60),
                )
                return CurrentTaskIdentity(context, snapshot)
        except AccountError as error:
            raise TaskIdentityDenied("task_current_account_revoked") from error
        except (PostgresError, OSError) as error:
            raise TaskIdentityUnavailable("task_current_account_unavailable") from error


def _account_context(
    account: AccountSession | AccountIdentity, catalog: AuthorizationCatalogSnapshot, *,
    reference: str, trace_id: str, authorization_space_ref: str,
    scope_refs: list[str], tool_refs: tuple[str, ...],
) -> TrustedContext:
    """仅投影已由调用入口核定的账户事实、授权通道与范围，不读取或延长登录状态。"""
    return TrustedContext(
        identity_source="workbench", identity_partition_ref=account.authorization_space_ref,
        authorization_space_ref=authorization_space_ref, trace_id=trace_id,
        credential_ref=reference, auth_session_ref=reference,
        org_context_ref=account.organization_context_ref,
        permission_snapshot_ref=f"workbench_permissions_{account.authorization_revision}",
        permission_epoch=str(account.authorization_revision), visible_tool_refs=tool_refs,
        tool_catalog_version=catalog.tool_catalog_version, tool_catalog_hash=catalog.tool_catalog_hash,
        identity=TrustedIdentityContext(principal_id=account.account_ref, principal_type=PrincipalType.USER),
        organization=TrustedOrganizationContext(department_id=account.department_ref),
        effective_scope=EffectiveScope(scope_refs=scope_refs),
    )
