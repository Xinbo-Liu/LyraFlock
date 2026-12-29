"""记录工作台会话写操作和权限范围裁决。

审计关联追踪标识、非秘密凭据引用、主体、组织、权限版本和对象引用。
只记录范围比较结果，排除展示名、会话密钥和权限快照正文。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from agent_contracts.observability.audit import (
    AUDIT_RETENTION_SECONDS,
    has_exact_audit_retention_window,
)
from agent_contracts.observability.audit import (
    BusinessAuditEventType as BusinessAuditEventType,
)
from agent_contracts.observability.audit import (
    BusinessAuditResult as BusinessAuditResult,
)
from agent_contracts.observability.audit import (
    RequestedScopeComparison as RequestedScopeComparison,
)
from agent_contracts.workbench_operations import (
    WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
    WORKBENCH_DELETE_CONVERSATION_OPERATION_ID,
    WORKBENCH_PURGE_CONVERSATION_OPERATION_ID,
    WORKBENCH_RESTORE_CONVERSATION_OPERATION_ID,
)
from app.application.error_registry import error_spec
from app.schemas.common import now_utc, validate_safe_reference_text
from app.schemas.context import IdentitySource, TrustedContext, conversation_owner_partition_ref
from app.schemas.response import ErrorCode
from app.schemas.window import ConversationCreateRequest


def conversation_audit_operation_id(identity_source: IdentitySource, event_type: BusinessAuditEventType) -> str:
    """把站内会话操作映射到不可混用的审计标识。"""
    if identity_source != "workbench":
        raise ValueError("会话审计来源无效")
    match event_type:
        case BusinessAuditEventType.CONVERSATION_CREATED | BusinessAuditEventType.CONVERSATION_CREATE_DENIED:
            return WORKBENCH_CREATE_CONVERSATION_OPERATION_ID
        case BusinessAuditEventType.CONVERSATION_DELETED:
            return WORKBENCH_DELETE_CONVERSATION_OPERATION_ID
        case BusinessAuditEventType.CONVERSATION_RESTORED:
            return WORKBENCH_RESTORE_CONVERSATION_OPERATION_ID
        case BusinessAuditEventType.CONVERSATION_PURGED:
            return WORKBENCH_PURGE_CONVERSATION_OPERATION_ID
    raise ValueError("会话审计事件无效")


@dataclass(frozen=True, slots=True)
class BusinessAuditRecord:
    """可持久化且不含凭据原文的业务审计记录。

    属性:
        audit_ref（str）表示服务端生成的不可预测审计引用。
        event_type（BusinessAuditEventType）表示闭集业务事件类型。
        result（BusinessAuditResult）表示事件成功或被授权门禁拒绝。
        operation_id（str）表示单一运行时操作目录中的稳定 operationId，不保存 URL 或路由原文。
        authorization_space_ref（str）表示来源绑定的共享会话归属分区。
        trace_id（str）表示入站层验证或生成的关联 Trace。
        identity_source（IdentitySource）表示实际完成认证的入口，固定为 workbench。
        identity_partition_ref（str）表示原认证分区，不作为共享会话 owner 直接使用。
        credential_ref（str）表示已认证凭据的非秘密引用，不保存凭据原文。
        auth_session_ref（str）表示原认证会话引用。
        principal_id（str）表示原认证源确认的主体引用。
        org_context_ref（str）表示原认证源确认的组织上下文引用。
        department_id（str）表示当前权威部门引用。
        permission_epoch（str）表示当前不透明权限版本引用。
        object_ref（str）表示本事件关联的会话或拒绝尝试对象引用。
        error_code（ErrorCode | None）表示业务拒绝的稳定错误码；成功事件必须为空。
        http_status（int | None）表示业务拒绝最终公开状态；成功事件必须为空。
        requested_scope_state（RequestedScopeComparison | None）表示会话创建专属的权限范围比较。
        created_at（datetime）表示事件发生的有时区绝对时间。
        retention_expires_at（datetime）表示与事件时刻恰好相差固定七天的物理清理下界。

    安全不变量:
        记录不包含 token/Cookie 原文、窗口原值、权限快照正文、展示名、消息正文或页面数据。
    """

    audit_ref: str
    event_type: BusinessAuditEventType
    result: BusinessAuditResult
    operation_id: str
    authorization_space_ref: str
    trace_id: str
    identity_source: IdentitySource
    identity_partition_ref: str
    credential_ref: str
    auth_session_ref: str
    principal_id: str
    org_context_ref: str
    department_id: str
    permission_epoch: str
    object_ref: str
    error_code: ErrorCode | None
    http_status: int | None
    requested_scope_state: RequestedScopeComparison | None
    created_at: datetime
    retention_expires_at: datetime

    def __post_init__(self) -> None:
        """校验引用、时间和事件结果组合，不允许构造半归因记录。

        异常:
            ValueError: 任一引用不安全、时间无时区/逆序，或事件、结果和权限范围比较组合不合法时抛出。
        """

        for field_name in (
            "audit_ref",
            "operation_id",
            "authorization_space_ref",
            "trace_id",
            "identity_source",
            "identity_partition_ref",
            "credential_ref",
            "auth_session_ref",
            "principal_id",
            "org_context_ref",
            "department_id",
            "permission_epoch",
            "object_ref",
        ):
            validate_safe_reference_text(getattr(self, field_name), field_name)
        if self.identity_source != "workbench":
            raise ValueError("业务审计认证来源无效")
        if self.authorization_space_ref != conversation_owner_partition_ref(
            self.identity_source, self.identity_partition_ref,
        ):
            raise ValueError("业务审计会话归属分区与认证来源或原分区不一致")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("业务审计 created_at 必须携带时区")
        if self.retention_expires_at.tzinfo is None or self.retention_expires_at.utcoffset() is None:
            raise ValueError("业务审计 retention_expires_at 必须携带时区")
        if not has_exact_audit_retention_window(
            self.created_at,
            self.retention_expires_at,
        ):
            raise ValueError("业务审计保留窗口必须精确为固定七天")
        if self.operation_id not in {
            WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
            WORKBENCH_DELETE_CONVERSATION_OPERATION_ID,
            WORKBENCH_RESTORE_CONVERSATION_OPERATION_ID,
            WORKBENCH_PURGE_CONVERSATION_OPERATION_ID,
        }:
            raise ValueError("工作台业务审计 operation_id 必须属于工作台会话操作闭集")
        if self.event_type in {
            BusinessAuditEventType.CONVERSATION_CREATED,
            BusinessAuditEventType.CONVERSATION_CREATE_DENIED,
            BusinessAuditEventType.CONVERSATION_DELETED,
            BusinessAuditEventType.CONVERSATION_RESTORED,
            BusinessAuditEventType.CONVERSATION_PURGED,
        }:
            expected_operation_id = conversation_audit_operation_id(self.identity_source, self.event_type)
            if self.operation_id != expected_operation_id:
                raise ValueError("会话审计操作与认证来源或事件不匹配")
        else:
            raise ValueError("工作台不接受未知会话事件")
        create_event = self.event_type in {
            BusinessAuditEventType.CONVERSATION_CREATED,
            BusinessAuditEventType.CONVERSATION_CREATE_DENIED,
        }
        if create_event != (self.requested_scope_state is not None):
            raise ValueError("只有会话创建审计必须携带权限范围比较")
        if (self.requested_scope_state is not None
                and not isinstance(self.requested_scope_state, RequestedScopeComparison)):
            raise ValueError("权限范围比较结果无效")
        if self.event_type is BusinessAuditEventType.CONVERSATION_CREATE_DENIED:
            if self.result is not BusinessAuditResult.DENIED:
                raise ValueError("会话创建拒绝事件必须使用 denied 结果")
            if self.requested_scope_state is RequestedScopeComparison.EXPANDED:
                if self.error_code is not ErrorCode.SCOPE_DENIED:
                    raise ValueError("会话创建 Scope 扩大拒绝必须记录 SCOPE_DENIED")
            elif self.error_code is not ErrorCode.SERVICE_NOT_READY:
                raise ValueError("未扩大范围时只允许记录知识服务未就绪")
        elif self.result is not BusinessAuditResult.SUCCEEDED:
            raise ValueError("成功业务事件必须使用 succeeded 结果")
        if self.result is BusinessAuditResult.DENIED:
            if self.error_code is None or self.http_status is None:
                raise ValueError("业务拒绝必须同时记录稳定错误码和 HTTP 状态")
            if isinstance(self.http_status, bool) or not 400 <= self.http_status <= 599:
                raise ValueError("业务拒绝 HTTP 状态必须位于 400 至 599")
            if error_spec(self.error_code).http_status != self.http_status:
                raise ValueError("工作台业务拒绝状态与稳定错误码不一致")
        elif self.error_code is not None or self.http_status is not None:
            raise ValueError("成功业务事件不得记录错误码或错误状态")
        if (self.event_type is BusinessAuditEventType.CONVERSATION_CREATED
                and self.requested_scope_state is RequestedScopeComparison.EXPANDED):
            raise ValueError("成功创建事件不得携带 Scope 扩大摘要")


def compare_requested_scope(
    request: ConversationCreateRequest,
    context: TrustedContext,
) -> RequestedScopeComparison:
    """比较会话权限上限和账号当前的有效权限。

    参数:
        request（ConversationCreateRequest）表示已通过严格 Schema 的会话创建请求。
        context（TrustedContext）表示入口认证并完成来源投影的不可变权威上下文。

    返回:
        RequestedScopeComparison: 请求缺省、权限相同、主动收窄或越界。
    """

    if request.requested_scope is None:
        return RequestedScopeComparison.ABSENT
    requested = frozenset(request.requested_scope.scope_refs)
    allowed = frozenset(context.effective_scope.scope_refs)
    if not requested.issubset(allowed):
        return RequestedScopeComparison.EXPANDED
    return RequestedScopeComparison.EQUAL if requested == allowed else RequestedScopeComparison.NARROWED


def build_business_audit_record(
    *,
    audit_ref: str,
    event_type: BusinessAuditEventType,
    result: BusinessAuditResult,
    operation_id: str,
    object_ref: str,
    context: TrustedContext,
    retention_seconds: int,
    error_code: ErrorCode | None = None,
    http_status: int | None = None,
    requested_scope_state: RequestedScopeComparison | None = None,
    created_at: datetime | None = None,
) -> BusinessAuditRecord:
    """从单一授权上下文构造完整业务审计归因记录。

    参数:
        audit_ref（str）表示服务端随机审计引用。
        event_type（BusinessAuditEventType）表示闭集业务事件类型。
        result（BusinessAuditResult）表示事件成功或拒绝结果。
        operation_id（str）表示从单一运行时操作目录取得的稳定 operationId。
        object_ref（str）表示会话或拒绝尝试的安全对象引用。
        context（TrustedContext）表示本次请求唯一的来源绑定权威上下文。
        retention_seconds（int）表示审计记录固定七天保留秒数。
        error_code（ErrorCode | None）表示业务拒绝的稳定错误码；成功事件必须为空。
        http_status（int | None）表示业务拒绝最终公开的 HTTP 状态；成功事件必须为空。
        requested_scope_state（RequestedScopeComparison | None）表示创建事件的权限范围比较。
        created_at（datetime | None）表示可注入的事件绝对时间；为空时读取统一服务端时钟。

    返回:
        BusinessAuditRecord: 字段完整、不含用户声明原文且可直接持久化的审计记录。

    异常:
        ValueError: 保留秒数不是固定七天，或构造后的记录违反安全组合约束时抛出。
    """

    if retention_seconds != AUDIT_RETENTION_SECONDS:
        raise ValueError("业务审计保留秒数必须精确为固定七天")
    event_time = now_utc() if created_at is None else created_at
    return BusinessAuditRecord(
        audit_ref=audit_ref,
        event_type=event_type,
        result=result,
        operation_id=operation_id,
        authorization_space_ref=context.authorization_space_ref,
        trace_id=context.trace_id,
        identity_source=context.identity_source,
        identity_partition_ref=context.identity_partition_ref,
        credential_ref=context.credential_ref,
        auth_session_ref=context.auth_session_ref,
        principal_id=context.identity.principal_id,
        org_context_ref=context.org_context_ref,
        department_id=context.organization.department_id,
        permission_epoch=context.permission_epoch,
        object_ref=object_ref,
        error_code=error_code,
        http_status=http_status,
        requested_scope_state=requested_scope_state,
        created_at=event_time,
        retention_expires_at=event_time + timedelta(seconds=retention_seconds),
    )


def require_business_audit_binding(
    record: BusinessAuditRecord,
    *,
    event_type: BusinessAuditEventType,
    result: BusinessAuditResult,
    authorization_space_ref: str,
    object_ref: str,
    audit_ref: str | None = None,
) -> None:
    """要求审计记录与调用方即将提交的业务对象和事件完全一致。

    参数:
        record（BusinessAuditRecord）表示待写入的完整业务审计记录。
        event_type（BusinessAuditEventType）表示当前工作单元唯一允许的事件类型。
        result（BusinessAuditResult）表示当前工作单元唯一允许的结果。
        authorization_space_ref（str）表示当前工作单元已验证的授权空间。
        object_ref（str）表示当前工作单元操作的业务对象引用。
        audit_ref（str | None）表示对象本身保存的创建审计引用；不适用时为空。

    返回:
        None: 事件、结果、授权空间、对象及可选审计引用全部一致时不产生额外值。

    异常:
        ValueError: 任一绑定字段不一致时抛出，调用方必须在开始事务前保持零写入。
    """

    if (
        record.event_type is not event_type
        or record.result is not result
        or record.authorization_space_ref != authorization_space_ref
        or record.object_ref != object_ref
        or (audit_ref is not None and record.audit_ref != audit_ref)
    ):
        raise ValueError("业务审计与当前事件、授权空间或对象绑定不一致")


class BusinessAuditWritePort(Protocol):
    """通用业务拒绝服务依赖的最小异步持久化端口。"""

    async def append_business_audit(self, record: BusinessAuditRecord) -> None:
        """持久化一条已完成脱敏和归因的业务审计。

        参数:
            record（BusinessAuditRecord）表示待作为单一工作单元提交的审计记录。
        """
