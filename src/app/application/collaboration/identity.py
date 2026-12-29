"""调度时以原账户有限委托重新取得当前权限，不持久化可用于登录的会话凭据。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.application.agents.directory import AgentError
from app.application.auth.task_identity_models import TaskWorkbenchExecutionGrant, TaskWorkbenchIdentityReference
from app.application.tasks.authorization import task_identity_reference
from app.schemas.context import TrustedContext

_active: ContextVar[TaskWorkbenchExecutionGrant | None] = ContextVar("group_delegation", default=None)


def issue_grant(context: TrustedContext, group: str) -> TaskWorkbenchExecutionGrant:
    """只从已验证的会话上下文取原范围上限，每组委托最多持续一天。"""
    if context.identity_source != "workbench":
        raise AgentError("collaboration_unavailable", 403)
    admission = datetime.now(UTC)
    reference = task_identity_reference(context)
    return TaskWorkbenchExecutionGrant(
        delegation_ref="delegation_" + uuid4().hex, task_ref=group, round_number=1, admitted_at=admission,
        deadline_at=admission + timedelta(days=1), authorization_space_ref=context.authorization_space_ref,
        principal_id=context.identity.principal_id,
        identity_reference=TaskWorkbenchIdentityReference.model_validate(
            {name: reference[name] for name in TaskWorkbenchIdentityReference.model_fields}
        ),
    )


@contextmanager
def delegation(grant: TaskWorkbenchExecutionGrant) -> Iterator[None]:
    """只在调度器已读取的组内启用此路径。不同请求、账号和任务不会共享引用。"""
    token = _active.set(grant)
    try:
        yield
    finally:
        _active.reset(token)


def current_grant(context: TrustedContext) -> TaskWorkbenchExecutionGrant | None:
    """即使回调沿用上下文，也必须命中原委托和账户。"""
    grant = _active.get()
    if (grant and context.credential_ref == grant.delegation_ref == context.auth_session_ref
            and context.identity.principal_id == grant.principal_id
            and context.authorization_space_ref == grant.authorization_space_ref):
        return grant
    return None
