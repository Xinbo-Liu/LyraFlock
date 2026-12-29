"""隔离测试中区分浏览器会话与持续生效的账号授权。"""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from app.application.auth.session import SessionAuthorizationError
from app.application.auth.task_identity_models import (
    CurrentTaskIdentity,
    TaskIdentityDenied,
    TaskWorkbenchExecutionGrant,
    TaskWorkbenchUploadGrant,
)
from app.application.knowledge_access import CurrentKnowledgeAccessReaderPort
from app.application.tasks.authorization import task_identity_reference, task_owner
from app.application.tasks.models import ExecutionRound, TaskRun
from app.schemas.context import TrustedContext
from app.schemas.response import ErrorCode
from app.schemas.time_calibration import TimeCalibrationSnapshot
from tests.identity_access_test_support import build_test_trusted_context
from tests.unit.tasks.support import Clock


def snapshot_for(context: TrustedContext, now: datetime, expires_at: datetime) -> CurrentUserAccessSnapshotV1:
    """从测试账号生成短时权限快照。"""
    position = context.organization.position_ref
    return CurrentUserAccessSnapshotV1(
        identity_source="workbench",
        user_account_ref=context.identity.principal_id,
        organization_context_ref=context.org_context_ref,
        department_refs=(context.organization.department_id,),
        position_refs=(position,) if position else (),
        effective_scope_refs=tuple(sorted(context.effective_scope.scope_refs)),
        auth_session_ref=context.auth_session_ref,
        created_at=now,
        expires_at=expires_at,
    )


class CredentialReader:
    """控制本站登录有效期，不隐式改变已受理任务的授权。"""

    def __init__(self, clock: Callable[[], datetime], *, scopes: tuple[str, ...] = ("business.read",),
                 tools: tuple[str, ...] = ("Recognition",), principal_id: str = "principal_unit",
                 context: TrustedContext | None = None) -> None:
        self.clock = clock
        self.context = context or build_test_trusted_context(
            scope_refs=scopes, visible_tool_refs=tools, principal_id=principal_id)
        self.sessions = {self.context.credential_ref: clock() + timedelta(seconds=60)}
        self.frontend_calls: list[str] = []

    async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
        """只在交互动作中要求有效的当前登录。"""
        self.frontend_calls.append(context.credential_ref)
        expiry = self.sessions.get(context.credential_ref)
        if expiry is None:
            raise SessionAuthorizationError(ErrorCode.AUTH_SESSION_REVOKED)
        if self.clock() >= expiry:
            raise SessionAuthorizationError(ErrorCode.AUTH_SESSION_EXPIRED)
        return snapshot_for(context, self.clock(), min(expiry, self.clock() + timedelta(seconds=60)))

    def login_again(self) -> TrustedContext:
        """保留主体，发起独立的后续登录。"""
        self.sessions["new_session"] = self.clock() + timedelta(seconds=60)
        return self.context.model_copy(update={"credential_ref": "new_session", "auth_session_ref": "K" * 43})


class WorkbenchTaskAuthority:
    """工作台任务测试的当前权威端口；场景提供 ACL 状态，实际受理和轮次校验由任务应用执行。"""

    def __init__(self, context: TrustedContext, reader: CurrentKnowledgeAccessReaderPort) -> None:
        self.context, self.reader = context, reader

    async def current_task_identity(
        self, grant: TaskWorkbenchExecutionGrant, trace_id: str,
    ) -> CurrentTaskIdentity:
        """每次重取场景权限；登录引用不进入执行快照，撤权按源端明确拒绝表达。"""
        if isinstance(grant, TaskWorkbenchUploadGrant) and grant.kind == "waiting_for_uploads":
            raise TaskIdentityDenied("task_upload_not_dispatched")
        return await self._current_membership(grant, trace_id)

    async def current_upload_membership(self, grant: TaskWorkbenchUploadGrant, trace_id: str) -> CurrentTaskIdentity:
        """等待资料只重核当前成员，不授予模型执行身份。"""
        if grant.kind != "waiting_for_uploads":
            raise TaskIdentityDenied("task_upload_wait_identity_invalid")
        return await self._current_membership(grant, trace_id)

    async def _current_membership(self, grant: TaskWorkbenchExecutionGrant, trace_id: str) -> CurrentTaskIdentity:
        """两个观察入口共用当前权限源，保留原委托引用。"""
        try:
            snapshot = await self.reader.current_knowledge_access_snapshot(self.context)
        except PermissionError as error:
            raise TaskIdentityDenied("task_current_authority_revoked") from error
        context = self.context.model_copy(update={
            "credential_ref": grant.delegation_ref, "auth_session_ref": grant.delegation_ref, "trace_id": trace_id,
        })
        return CurrentTaskIdentity(context, replace(snapshot, auth_session_ref=grant.delegation_ref))


class TaskAuthority:
    """模拟管理员在任务运行中撤销账号、变更权限或调整工具。"""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self.clock = clock
        self.calls: list[TaskWorkbenchExecutionGrant] = []
        self.revoked = False
        self.snapshot_ttl = timedelta(seconds=45)
        self.scopes = ["business.read"]
        self.tools = ["Recognition"]
        self.context: TrustedContext | None = None

    async def current_task_identity(self, grant: TaskWorkbenchExecutionGrant, trace_id: str) -> CurrentTaskIdentity:
        """使用原始账号和当前授权交集重新检查执行委托。"""
        self.calls.append(grant)
        now = self.clock()
        context = self.context
        if (self.revoked or context is None or grant.principal_id != context.identity.principal_id
                or grant.authorization_space_ref != context.authorization_space_ref
                or grant.identity_reference.organization_ref != context.org_context_ref):
            raise TaskIdentityDenied("task_current_authority_revoked")
        if now >= grant.deadline_at:
            from app.application.auth.task_identity_models import TaskIdentityUnavailable

            raise TaskIdentityUnavailable("task_execution_deadline_invalid")
        scopes = sorted(set(self.scopes) & set(grant.identity_reference.scope_refs))
        current = context.model_copy(
            update={
                "credential_ref": grant.delegation_ref,
                "auth_session_ref": grant.delegation_ref,
                "trace_id": trace_id,
                "visible_tool_refs": tuple(sorted(set(self.tools) & set(grant.identity_reference.tool_refs))),
                "effective_scope": context.effective_scope.model_copy(update={"scope_refs": scopes}),
            }
        )
        return CurrentTaskIdentity(current, snapshot_for(current, now, min(grant.deadline_at, now + self.snapshot_ttl)))

    async def current_upload_membership(self, grant: TaskWorkbenchUploadGrant, trace_id: str) -> CurrentTaskIdentity:
        return await self.current_task_identity(grant, trace_id)


def identity_service(clock: Clock, reader: CredentialReader, source: TaskAuthority) -> TaskAuthority:
    """绑定成员状态，后台复核不使用交互会话。"""
    assert source.clock is clock
    source.context = reader.context
    return source


def identity_run(clock: Clock, context: TrustedContext) -> TaskRun:
    """构造原分区任务，持久化只含白名单非秘密引用。"""
    return TaskRun(task_ref="task_identity", owner=task_owner(context), request_key="identity_test",
        input_digest="a" * 64,
        goal="解释这次任务的结果。", created_at=clock(), updated_at=clock(),
        round=ExecutionRound(
            time_calibration=TimeCalibrationSnapshot(),
            number=1, started_at=clock(), deadline_at=clock() + timedelta(seconds=600)),
        metadata={"identity_ref": task_identity_reference(context), "trace_id": context.trace_id})
