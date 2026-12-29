"""任务轮次的非秘密执行委托与当前身份端口；不保存前台 token 或旧允许结论。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from pydantic import ConfigDict, Field, TypeAdapter, field_validator

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from app.schemas.common import WireDateTime
from app.schemas.context import TrustedContext
from app.schemas.identity import Digest, IdentitySchema, PermissionEpoch, RandomRef, SafeRef, ScopeRef

_WIRE_TIME: TypeAdapter[datetime] = TypeAdapter(WireDateTime)


class TaskWorkbenchIdentityReference(IdentitySchema):
    """工作台受理时的稳定账户分区和权限上限，不持有登录会话或凭据。"""

    model_config = ConfigDict(frozen=True)
    partition: RandomRef
    organization_ref: SafeRef
    department_ref: SafeRef
    position_ref: SafeRef | None
    scope_refs: list[ScopeRef]
    tool_refs: list[SafeRef]
    catalog_version: PermissionEpoch
    catalog_hash: Digest


class TaskWorkbenchExecutionGrant(IdentitySchema):
    """已认证工作台账户受理的原轮委托；后台核当前账户，不依赖原登录存活。"""

    model_config = ConfigDict(frozen=True)
    delegation_ref: SafeRef
    task_ref: SafeRef
    round_number: int = Field(ge=1)
    admitted_at: WireDateTime
    deadline_at: WireDateTime
    authorization_space_ref: RandomRef
    principal_id: SafeRef
    identity_reference: TaskWorkbenchIdentityReference

    @field_validator("admitted_at", "deadline_at", mode="before")
    @classmethod
    def durable_wire_time(cls, value: object) -> datetime:
        """采用同一个时间合同解码 journal 中的原轮引用。"""
        return _WIRE_TIME.validate_python(value)


class TaskWorkbenchUploadGrant(TaskWorkbenchExecutionGrant):
    """一次有条件的上传提问委托；等待态仅能读成员状态，启用后才开始固定时长的执行轮。"""

    kind: Literal["waiting_for_uploads", "active_uploads"]
    selection_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class TaskOperationExecutionGrant(IdentitySchema):
    """已受理评测作业的窄委托；不是浏览器凭据，也不续期原作业截止。"""

    model_config = ConfigDict(frozen=True)
    kind: Literal["evaluation_operation"] = "evaluation_operation"
    task_ref: SafeRef
    round_number: int = Field(ge=1)
    admitted_at: WireDateTime
    deadline_at: WireDateTime
    authorization_space_ref: SafeRef
    principal_id: SafeRef
    identity_source: Literal["workbench"]
    run_ref: SafeRef
    target_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    scenario_ref: SafeRef
    auth_session_ref: SafeRef
    organization_context_ref: SafeRef
    scope_refs: tuple[SafeRef, ...]
    source_refs: tuple[SafeRef, ...]
    knowledge_scope_json: str = Field(min_length=1, max_length=4096)

    @field_validator("admitted_at", "deadline_at", mode="before")
    @classmethod
    def durable_wire_time(cls, value: object) -> datetime:
        """持久化轮次仍使用同一 UTC 时间合同。"""
        return _WIRE_TIME.validate_python(value)


type TaskExecutionIdentity = (
    TaskWorkbenchUploadGrant | TaskWorkbenchExecutionGrant | TaskOperationExecutionGrant
)


def task_execution_source(grant: TaskExecutionIdentity) -> Literal["workbench"]:
    """执行载体与认证来源是两种事实；operation 不伪装成工作台登录会话。"""
    if isinstance(grant, TaskOperationExecutionGrant):
        return grant.identity_source
    if not isinstance(grant, TaskWorkbenchExecutionGrant):
        raise ValueError("task_identity_unknown")
    return "workbench"


@dataclass(frozen=True, slots=True)
class CurrentTaskIdentity:
    """仅在当前调用栈使用的源端实时身份，不回写成持久允许事实。"""

    context: TrustedContext
    snapshot: CurrentUserAccessSnapshotV1


class TaskIdentityDenied(RuntimeError):
    """原委托明确撤回、账户停用或当前必要权限撤销。"""


class TaskIdentityUnavailable(RuntimeError):
    """当前身份无法可靠重核，暂停执行但不冒称永久撤权。"""


class TaskWorkbenchIdentityPort(Protocol):
    """只有真实任务存储核定的工作台委托，才可读取脱离登录会话的当前账户身份。"""

    async def current_task_identity(
        self, grant: TaskWorkbenchExecutionGrant, trace_id: str,
    ) -> CurrentTaskIdentity:
        """保留原轮截止和权限上限；停用、组织变化与必要权限撤销仍拒绝执行。"""

    async def current_upload_membership(self, grant: TaskWorkbenchUploadGrant, trace_id: str) -> CurrentTaskIdentity:
        """等待期间仅对原任务读取当前成员身份，用于核对资料是否已启用。"""
