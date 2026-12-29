"""测试直接写会话 Store 时使用的完整业务审计构造器。

生产会话创建由应用命令记录真实请求归因。本模块为直接调用 Store 的存储、恢复和治理测试
构造绑定工作台会话归属和认证分区的合成审计，仅用于测试。
"""

from __future__ import annotations

from datetime import timedelta

from agent_contracts.workbench_operations import (
    WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
    WORKBENCH_DELETE_CONVERSATION_OPERATION_ID,
)
from app.application.business_audit import (
    BusinessAuditEventType,
    BusinessAuditRecord,
    BusinessAuditResult,
    RequestedScopeComparison,
)
from app.application.conversation.contracts import ConversationStoreBackend, StoredConversation
from app.schemas.common import now_utc
from app.schemas.context import conversation_owner_partition_ref


class WorkbenchConversationOwner(str):
    """让直接写存储的测试会话保留构造其来源分区的原认证引用。"""

    __slots__ = ("identity_partition_ref",)
    identity_partition_ref: str

    def __new__(cls, identity_partition_ref: str) -> WorkbenchConversationOwner:
        """构造 43 字符的会话归属标识，保留测试分区。"""
        owner = conversation_owner_partition_ref("workbench", identity_partition_ref)
        value = super().__new__(cls, owner)
        value.identity_partition_ref = identity_partition_ref
        return value

    def __getnewargs__(self) -> tuple[str]:
        """复制夹具或序列化测试参数时，仍从原认证分区重建同一会话归属。"""
        return (self.identity_partition_ref,)


def _original_partition(owner: str) -> str:
    """直接写入夹具必须显式使用真实来源分区，避免测试制造伪造审计。"""
    if not isinstance(owner, WorkbenchConversationOwner):
        raise AssertionError("直接写入测试须用 WorkbenchConversationOwner 构造会话归属")
    return owner.identity_partition_ref


def build_test_creation_audit(conversation: StoredConversation) -> BusinessAuditRecord:
    """为 ``conversation`` 构造成功创建审计，沿用其会话、审计引用及创建时间。

    会话归属须由 ``WorkbenchConversationOwner`` 构造，以取回原认证分区；普通字符串会触发
    ``AssertionError``。其余归因字段使用合成测试值。
    """

    return BusinessAuditRecord(
        audit_ref=conversation.audit_ref,
        event_type=BusinessAuditEventType.CONVERSATION_CREATED,
        result=BusinessAuditResult.SUCCEEDED,
        operation_id=WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
        authorization_space_ref=conversation.authorization_space_ref,
        trace_id=f"trace_{conversation.conversation_id}",
        identity_source="workbench",
        identity_partition_ref=_original_partition(conversation.authorization_space_ref),
        credential_ref=f"session_{conversation.audit_ref}",
        auth_session_ref="J" * 43,
        principal_id="principal_test_store",
        org_context_ref="org_context_test_store",
        department_id="department_test_store",
        permission_epoch="permission_epoch_test_store",
        object_ref=conversation.conversation_id,
        error_code=None,
        http_status=None,
        requested_scope_state=RequestedScopeComparison.ABSENT,
        created_at=conversation.created_at,
        retention_expires_at=conversation.created_at + timedelta(days=7),
    )


def build_test_deletion_audit(
    *,
    authorization_space_ref: str,
    conversation_id: str,
    trace_id: str,
) -> BusinessAuditRecord:
    """为 ``conversation_id`` 构造成功软删除审计，以 ``trace_id`` 关联测试请求。

    ``authorization_space_ref`` 须为保留原认证分区的 ``WorkbenchConversationOwner``，普通字符串会
    触发 ``AssertionError``。审计时间取当前 UTC，其余归因字段使用合成测试值。
    """

    created_at = now_utc()
    return BusinessAuditRecord(
        audit_ref=f"aud_delete_{conversation_id}",
        event_type=BusinessAuditEventType.CONVERSATION_DELETED,
        result=BusinessAuditResult.SUCCEEDED,
        operation_id=WORKBENCH_DELETE_CONVERSATION_OPERATION_ID,
        authorization_space_ref=authorization_space_ref,
        trace_id=trace_id,
        identity_source="workbench",
        identity_partition_ref=_original_partition(authorization_space_ref),
        credential_ref=f"session_delete_{conversation_id}",
        auth_session_ref="J" * 43,
        principal_id="principal_test_store",
        org_context_ref="org_context_test_store",
        department_id="department_test_store",
        permission_epoch="permission_epoch_test_store",
        object_ref=conversation_id,
        error_code=None,
        http_status=None,
        requested_scope_state=None,
        created_at=created_at,
        retention_expires_at=created_at + timedelta(days=7),
    )


def add_test_conversation(
    store: ConversationStoreBackend,
    conversation: StoredConversation,
) -> None:
    """向同步 ``store`` 原子写入 ``conversation`` 及匹配的创建审计。

    会话归属遵循 ``build_test_creation_audit`` 的要求，构造或存储失败原样传播。
    """

    store.add_conversation(conversation, build_test_creation_audit(conversation))


__all__ = [
    "WorkbenchConversationOwner",
    "add_test_conversation",
    "build_test_creation_audit",
    "build_test_deletion_audit",
]
