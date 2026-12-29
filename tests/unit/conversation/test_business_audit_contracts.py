"""业务审计纯模型、请求范围裁决与响应前写入配置的不变量测试。

本模块不访问数据库或网络，专门验证错误事件组合、无时区时间、授权扩大和审计绑定漂移均在进入
持久化端口前失败。测试只断言稳定闭集状态和公开错误归属，不保存客户端原值。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import cast

import pytest

from agent_contracts.observability.audit import AUDIT_RETENTION_SECONDS
from agent_contracts.workbench_operations import (
    WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
    WORKBENCH_DELETE_CONVERSATION_OPERATION_ID,
)
from app.application.business_audit import (
    BusinessAuditEventType,
    BusinessAuditRecord,
    BusinessAuditResult,
    RequestedScopeComparison,
    build_business_audit_record,
    compare_requested_scope,
    require_business_audit_binding,
)
from app.application.conversation.commands import ConversationCommandService, ReferenceFactory
from app.application.conversation.contracts import AsyncConversationCommandPort, StoredConversation
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.limits import ConversationServiceLimits
from app.schemas.context import (
    RequestedScope,
    conversation_owner_partition_ref,
)
from app.schemas.response import ErrorCode
from app.schemas.window import ConversationCreateRequest
from tests.identity_access_test_support import build_test_trusted_context

_NOW = datetime(2026, 7, 22, 8, 0, tzinfo=UTC)
_RETENTION_SECONDS = AUDIT_RETENTION_SECONDS


def _successful_creation_record() -> BusinessAuditRecord:
    """构造一条字段完整且组合合法的成功创建审计。

    返回:
        BusinessAuditRecord: 可作为各失败关闭反例起点的不可变记录。
    """

    return build_business_audit_record(
        audit_ref="aud_contract_created",
        event_type=BusinessAuditEventType.CONVERSATION_CREATED,
        result=BusinessAuditResult.SUCCEEDED,
        operation_id=WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
        object_ref="conv_contract_created",
        context=build_test_trusted_context(trace_id="trace_audit_contract", scope_refs=("ai.conversations.write",)),
        retention_seconds=_RETENTION_SECONDS,
        requested_scope_state=RequestedScopeComparison.ABSENT,
        created_at=_NOW,
    )


def _scope_denial_record() -> BusinessAuditRecord:
    """构造一次在用户请求扩大授权范围时拒绝创建会话的记录。"""
    return build_business_audit_record(
        audit_ref="aud_contract_denied",
        event_type=BusinessAuditEventType.CONVERSATION_CREATE_DENIED,
        result=BusinessAuditResult.DENIED,
        operation_id=WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
        object_ref=WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
        context=build_test_trusted_context(
            trace_id="trace_audit_denial_contract", scope_refs=("ai.conversations.read",)
        ),
        retention_seconds=_RETENTION_SECONDS,
        requested_scope_state=RequestedScopeComparison.EXPANDED,
        error_code=ErrorCode.SCOPE_DENIED,
        http_status=403,
        created_at=_NOW,
    )


def test_business_audit_rejects_invalid_time_and_operation_attribution() -> None:
    """审计窗口必须按瞬时精确为七天，且事件只能归属于匹配业务 operationId。"""

    record = _successful_creation_record()
    with pytest.raises(ValueError, match="created_at 必须携带时区"):
        replace(record, created_at=_NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match="retention_expires_at 必须携带时区"):
        replace(record, retention_expires_at=record.retention_expires_at.replace(tzinfo=None))
    with pytest.raises(ValueError, match="保留窗口必须精确为固定七天"):
        replace(record, retention_expires_at=record.created_at)
    for drift_seconds in (-1, 1):
        with pytest.raises(ValueError, match="保留窗口必须精确为固定七天"):
            replace(
                record,
                retention_expires_at=record.created_at + timedelta(seconds=_RETENTION_SECONDS + drift_seconds),
            )
    equivalent_timezone_record = replace(
        record,
        retention_expires_at=record.retention_expires_at.astimezone(timezone(timedelta(hours=8))),
    )
    assert equivalent_timezone_record.retention_expires_at.utcoffset() == timedelta(hours=8)
    with pytest.raises(ValueError, match="必须属于工作台会话操作闭集"):
        replace(record, operation_id="unknownOperation")
    with pytest.raises(ValueError, match="会话审计操作与认证来源或事件不匹配"):
        replace(record, operation_id=WORKBENCH_DELETE_CONVERSATION_OPERATION_ID)
    with pytest.raises(ValueError, match="会话审计操作与认证来源或事件不匹配"):
        replace(
            record,
            event_type=BusinessAuditEventType.CONVERSATION_DELETED,
            operation_id=WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
        )


def test_create_audit_uses_actual_identity_source_and_original_partition() -> None:
    """两个入口同一原分区创建会话时，归属与审计操作均按实际认证来源区分。"""

    workbench = build_test_trusted_context(scope_refs=("ai.conversations.write",), authorization_space_ref="S" * 22)

    class CapturingStore:
        def __init__(self) -> None:
            self.records: list[BusinessAuditRecord] = []

        async def add_conversation(self, conversation: StoredConversation, creation_audit: BusinessAuditRecord) -> None:
            del conversation
            self.records.append(creation_audit)

        async def append_business_audit(self, record: BusinessAuditRecord) -> None:
            self.records.append(record)

        async def mark_conversation_deleted(
            self,
            *,
            authorization_space_ref: str,
            conversation_id: str,
            deletion_audit: BusinessAuditRecord,
            deleted_at: datetime,
        ) -> datetime:
            del authorization_space_ref, conversation_id, deletion_audit, deleted_at
            raise AssertionError("本测试不应调用会话删除端口")

    class Refs:
        def new_ref(self, prefix: str) -> str:
            return f"{prefix}_source_audit"

    for context in (workbench, workbench.model_copy(update={"auth_session_ref": "new_session"})):
        store = CapturingStore()
        command = ConversationCommandService(
            store,
            Refs(),
            audit_retention_seconds=_RETENTION_SECONDS,
        )
        asyncio.run(command.create(ConversationCreateRequest(), trusted_context=context))
        assert store.records[0].operation_id == WORKBENCH_CREATE_CONVERSATION_OPERATION_ID
        assert store.records[0].identity_source == context.identity_source
        assert store.records[0].identity_partition_ref == "S" * 22
        assert store.records[0].authorization_space_ref == context.authorization_space_ref
    assert store.records[0].auth_session_ref == "new_session"
    denied_store = CapturingStore()
    denied_command = ConversationCommandService(
        denied_store,
        Refs(),
        audit_retention_seconds=_RETENTION_SECONDS,
    )
    with pytest.raises(ConversationServiceError):
        asyncio.run(
            denied_command.create(
                ConversationCreateRequest(requested_scope=RequestedScope(scope_refs=["ungranted_scope"])),
                trusted_context=workbench,
            )
        )
    assert denied_store.records[0].operation_id == WORKBENCH_CREATE_CONVERSATION_OPERATION_ID
    assert denied_store.records[0].event_type is BusinessAuditEventType.CONVERSATION_CREATE_DENIED


def test_business_audit_rejects_source_partition_mismatch_at_construction() -> None:
    """审计字段各自合法时，仍不得把原分区或来源绑定到另一会话 owner。"""

    record = _successful_creation_record()
    with pytest.raises(ValueError, match="会话归属分区与认证来源或原分区不一致"):
        replace(record, identity_partition_ref="different_authority_partition")
    with pytest.raises(ValueError, match="会话归属分区与认证来源或原分区不一致"):
        replace(
            record,
            authorization_space_ref=conversation_owner_partition_ref(
                "workbench",
                "other_partition",
            ),
        )


def test_business_audit_rejects_inconsistent_event_result_and_scope_combinations() -> None:
    """创建、删除和通用拒绝事件必须使用各自唯一的结果与权限范围组合。"""

    created = _successful_creation_record()
    with pytest.raises(ValueError, match="只有会话创建审计"):
        replace(created, requested_scope_state=None)
    with pytest.raises(ValueError, match="创建拒绝事件必须使用 denied"):
        replace(created, event_type=BusinessAuditEventType.CONVERSATION_CREATE_DENIED)
    with pytest.raises(ValueError, match="未扩大范围时只允许记录知识服务未就绪"):
        replace(
            created,
            event_type=BusinessAuditEventType.CONVERSATION_CREATE_DENIED,
            result=BusinessAuditResult.DENIED,
            error_code=ErrorCode.SCOPE_DENIED,
            http_status=403,
        )
    with pytest.raises(ValueError, match="必须记录 SCOPE_DENIED"):
        replace(
            created,
            event_type=BusinessAuditEventType.CONVERSATION_CREATE_DENIED,
            result=BusinessAuditResult.DENIED,
            requested_scope_state=RequestedScopeComparison.EXPANDED,
            error_code=ErrorCode.REQUEST_FIELD_INVALID,
            http_status=400,
        )
    unavailable = replace(created, event_type=BusinessAuditEventType.CONVERSATION_CREATE_DENIED,
                          result=BusinessAuditResult.DENIED, error_code=ErrorCode.SERVICE_NOT_READY, http_status=503)
    with pytest.raises(ValueError, match="状态与稳定错误码不一致"):
        replace(unavailable, http_status=403)
    with pytest.raises(ValueError, match="成功业务事件必须使用 succeeded"):
        replace(
            created,
            event_type=BusinessAuditEventType.CONVERSATION_DELETED,
            operation_id=WORKBENCH_DELETE_CONVERSATION_OPERATION_ID,
            result=BusinessAuditResult.DENIED,
            requested_scope_state=None,
            error_code=ErrorCode.CONVERSATION_NOT_FOUND,
            http_status=404,
        )
    with pytest.raises(ValueError, match="成功创建事件不得携带 Scope 扩大"):
        replace(created, requested_scope_state=RequestedScopeComparison.EXPANDED)


def test_business_audit_rejects_partial_or_polluted_error_attribution() -> None:
    """拒绝必须同时含合法错误码和 4xx/5xx，成功事件则不得夹带错误字段。"""

    denied = _scope_denial_record()
    with pytest.raises(ValueError, match="必须记录 SCOPE_DENIED"):
        replace(denied, error_code=None)
    with pytest.raises(ValueError, match="必须同时记录"):
        replace(denied, http_status=None)
    with pytest.raises(ValueError, match="HTTP 状态必须位于"):
        replace(denied, http_status=True)
    with pytest.raises(ValueError, match="HTTP 状态必须位于"):
        replace(denied, http_status=399)
    with pytest.raises(ValueError, match="成功业务事件不得记录错误"):
        replace(_successful_creation_record(), error_code=ErrorCode.SCOPE_DENIED, http_status=403)


def test_creation_compares_the_requested_scope_with_account_authority() -> None:
    """创建时区分请求缺省、与当前权限一致、主动收窄及超出权限四种情形。"""
    context = build_test_trusted_context(
        trace_id="trace_claim_contract",
        scope_refs=("scope.alpha", "scope.beta"),
        principal_id="principal_claim_contract",
    )
    empty = compare_requested_scope(ConversationCreateRequest(), context)
    matched = compare_requested_scope(
        ConversationCreateRequest(requested_scope=RequestedScope(scope_refs=["scope.alpha", "scope.beta"])),
        context,
    )
    narrower = compare_requested_scope(
        ConversationCreateRequest(requested_scope=RequestedScope(scope_refs=["scope.alpha"])), context,
    )
    expanded = compare_requested_scope(
        ConversationCreateRequest(requested_scope=RequestedScope(scope_refs=["scope.other"])), context,
    )
    assert empty is RequestedScopeComparison.ABSENT
    assert matched is RequestedScopeComparison.EQUAL
    assert narrower is RequestedScopeComparison.NARROWED
    assert expanded is RequestedScopeComparison.EXPANDED


def test_business_audit_binding_and_retention_fail_before_store_write() -> None:
    """对象绑定漂移及非固定七天保留期必须在调用审计持久化端口前失败。"""

    record = _successful_creation_record()
    with pytest.raises(ValueError, match="绑定不一致"):
        require_business_audit_binding(
            record,
            event_type=BusinessAuditEventType.CONVERSATION_CREATED,
            result=BusinessAuditResult.SUCCEEDED,
            authorization_space_ref=record.authorization_space_ref,
            object_ref="conv_other",
            audit_ref=record.audit_ref,
        )
    with pytest.raises(ValueError, match="必须精确为固定七天"):
        build_business_audit_record(
            audit_ref="aud_invalid_retention",
            event_type=BusinessAuditEventType.CONVERSATION_CREATED,
            result=BusinessAuditResult.SUCCEEDED,
            operation_id=WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
            object_ref="conv_invalid_retention",
            context=build_test_trusted_context(
                trace_id="trace_invalid_retention", scope_refs=("ai.conversations.write",)
            ),
            # 负向类型测试：数字字符串不能冒充业务审计保留秒数。
            retention_seconds=cast(int, "604800"),
            requested_scope_state=RequestedScopeComparison.ABSENT,
            created_at=_NOW,
        )
    # 负向类型测试：数字字符串、布尔值及七天前后偏移一秒都不能冒充固定审计窗口。
    for invalid_retention in (
        True,
        # 负向类型测试：数字字符串不能冒充固定审计保留秒数。
        cast(int, "604800"),
        AUDIT_RETENTION_SECONDS - 1,
        AUDIT_RETENTION_SECONDS + 1,
    ):
        with pytest.raises(ValueError, match="必须精确为固定七天"):
            ConversationCommandService(
                # 故障注入替身：构造期保留窗口校验必须先于命令端口访问。
                cast(AsyncConversationCommandPort, object()),
                # 故障注入替身：构造期保留窗口校验必须先于引用工厂访问。
                cast(ReferenceFactory, object()),
                audit_retention_seconds=invalid_retention,
            )
        with pytest.raises(ValueError, match="必须精确为固定七天"):
            ConversationServiceLimits(
                audit_retention_seconds=invalid_retention,
            )
