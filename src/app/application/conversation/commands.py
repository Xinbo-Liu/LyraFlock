"""校验知识范围后通过 owner 限定端口创建或软删除会话，并生成所需的脱敏引用。

本模块拥有会话生命周期写命令。可信上下文由认证入口投影后经 facade 显式传入；命令只通过
owner 限定的异步端口写入，不读取环境、HTTP 或具体存储实现。消息与幂等事务不属于本边界。
"""

from typing import Protocol
from uuid import uuid4

from agent_contracts.observability.audit import AUDIT_RETENTION_SECONDS
from app.application.authorized_request_context import narrow_trusted_context_to_conversation_scope
from app.application.business_audit import (
    BusinessAuditEventType,
    BusinessAuditResult,
    RequestedScopeComparison,
    build_business_audit_record,
    compare_requested_scope,
    conversation_audit_operation_id,
)
from app.application.conversation.contracts import AsyncConversationCommandPort, StoredConversation
from app.application.conversation.errors import ConversationServiceError, translate_task_errors
from app.application.conversation.finalization import conversation_context_snapshot_payload, snapshot_hash
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.conversation.knowledge_selection import resolve_conversation_knowledge_scope
from app.schemas.common import now_utc
from app.schemas.context import TrustedContext
from app.schemas.conversation import ConversationCreateData, ConversationDeleteData
from app.schemas.response import ErrorCode
from app.schemas.window import ConversationCreateRequest


class ReferenceFactory(Protocol):
    """为会话写用例生成脱敏引用的端口。

    职责:
        生成会话、消息、审计与快照使用的不可预测引用。

    边界:
        不保存对象、不读取环境，也不裁决 owner、Scope 或材料权限。

    实现约束:
        返回值不得包含 URL、IP、文件路径、连接串、空白或可预测连续编号。
    """

    def new_ref(self, prefix: str) -> str:
        """生成带稳定业务前缀的不可预测引用。

        参数:
            prefix（str）表示组合根内固定的引用前缀，例如 ``conv`` 或 ``msg``。

        返回:
            str: 不含 URL、路径、IP、连接串或空白的脱敏引用。
        """


class UuidReferenceFactory:
    """使用 UUID4 提供运行时脱敏引用。"""

    @staticmethod
    def new_ref(prefix: str) -> str:
        """生成 UUID4 十六进制引用。

        参数:
            prefix（str）表示内部固定业务前缀。

        返回:
            str: ``prefix_uuidhex`` 格式的不可预测引用。
        """

        return f"{prefix}_{uuid4().hex}"


class ConversationCommandService:
    """执行 owner 限定的会话创建与软删除命令。

    职责:
        根据已解析可信上下文创建会话，或幂等软删除当前 owner 可见的会话。

    边界:
        不解析可信身份，不查询会话详情，不处理消息、工具、模型或物理清理。

    事务与安全不变量:
        owner 只来自 ``TrustedContext``；删除命令由 Store 在同一 owner 与 conversation id 条件下执行。
    """

    def __init__(
        self,
        store: AsyncConversationCommandPort,
        references: ReferenceFactory,
        *,
        audit_retention_seconds: int,
        knowledge_runtime: KnowledgeConversationRuntime | None = None,
    ) -> None:
        """保存会话写端口、引用工厂和指定知识范围的解析能力。

        参数:
            store（AsyncConversationCommandPort）表示 owner 限定的会话创建与软删除异步端口。
            references（ReferenceFactory）表示会话、快照和审计引用的生成端口。
            audit_retention_seconds（int）表示业务审计固定保留秒数，由统一 Settings 投影。
            knowledge_runtime（KnowledgeConversationRuntime | None）表示指定知识范围的当前空间解析能力。

        副作用:
            构造过程不访问存储；实际写入只发生在命令方法内。
        """

        if audit_retention_seconds != AUDIT_RETENTION_SECONDS:
            raise ValueError("业务审计保留秒数必须精确为固定七天")
        self._store = store
        self._references = references
        self._audit_retention_seconds = audit_retention_seconds
        self._knowledge_runtime = knowledge_runtime

    async def create(
        self,
        request: ConversationCreateRequest,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationCreateData:
        """创建归属于可信主体的新会话。

        参数:
            request（ConversationCreateRequest）表示已通过 HTTP Schema 校验的会话创建请求。
            trusted_context（TrustedContext）表示入口认证并投影的来源绑定上下文。

        返回:
            ConversationCreateData: 新会话、上下文快照与审计的公开脱敏引用。

        副作用:
            通过 ``AsyncConversationCommandPort`` 写入一条 owner 不可变的会话记录。

        异常:
            ConversationServiceError: 请求 Scope 越权、指定知识空间无法唯一解析或底层写入拒绝创建时抛出。
        """

        requested_scope_state = compare_requested_scope(request, trusted_context)
        audit_ref = self._references.new_ref("aud")
        try:
            if requested_scope_state is RequestedScopeComparison.EXPANDED:
                raise ConversationServiceError(ErrorCode.SCOPE_DENIED)
            requested_scopes = (
                None if request.requested_scope is None else frozenset(request.requested_scope.scope_refs)
            )
            trusted_context = narrow_trusted_context_to_conversation_scope(
                trusted_context, None if requested_scopes is None else tuple(sorted(requested_scopes)),
            )
            with translate_task_errors():
                knowledge_scope = await resolve_conversation_knowledge_scope(
                    self._knowledge_runtime, request.knowledge_audience_kind, context=trusted_context,
                )
        except ConversationServiceError as error:
            if error.code not in {ErrorCode.SCOPE_DENIED, ErrorCode.SERVICE_NOT_READY}:
                raise
            denied_audit = build_business_audit_record(
                audit_ref=audit_ref,
                event_type=BusinessAuditEventType.CONVERSATION_CREATE_DENIED,
                result=BusinessAuditResult.DENIED,
                operation_id=conversation_audit_operation_id(
                    trusted_context.identity_source, BusinessAuditEventType.CONVERSATION_CREATE_DENIED,
                ),
                object_ref=self._references.new_ref("attempt"),
                context=trusted_context,
                retention_seconds=self._audit_retention_seconds,
                error_code=error.code,
                http_status=error.status_code,
                requested_scope_state=requested_scope_state,
            )
            await self._store.append_business_audit(denied_audit)
            error.business_audit_recorded = True
            raise
        conversation_id = self._references.new_ref("conv")
        context_snapshot_ref = self._references.new_ref("ctxs")
        context_snapshot_hash = snapshot_hash(conversation_context_snapshot_payload(request, trusted_context))
        creation_audit = build_business_audit_record(
            audit_ref=audit_ref,
            event_type=BusinessAuditEventType.CONVERSATION_CREATED,
            result=BusinessAuditResult.SUCCEEDED,
            operation_id=conversation_audit_operation_id(
                trusted_context.identity_source, BusinessAuditEventType.CONVERSATION_CREATED,
            ),
            object_ref=conversation_id,
            context=trusted_context,
            retention_seconds=self._audit_retention_seconds,
            requested_scope_state=requested_scope_state,
            created_at=now_utc(),
        )
        await self._store.add_conversation(
            StoredConversation(
                conversation_id=conversation_id,
                authorization_space_ref=trusted_context.authorization_space_ref,
                context_snapshot_ref=context_snapshot_ref,
                context_snapshot_hash=context_snapshot_hash,
                audit_ref=audit_ref,
                created_at=creation_audit.created_at,
                updated_at=creation_audit.created_at,
                scope_ceiling_refs=(
                    None if request.requested_scope is None else tuple(sorted(request.requested_scope.scope_refs))
                ),
                knowledge_scope=knowledge_scope,
            ),
            creation_audit,
        )
        return ConversationCreateData(
            conversation_id=conversation_id,
            context_snapshot_ref=context_snapshot_ref,
            context_snapshot_hash=context_snapshot_hash,
            audit_ref=audit_ref,
        )

    async def delete(
        self,
        conversation_id: str,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationDeleteData:
        """将当前授权空间中的会话移入回收站，返回首次有效删除时间。

        首次删除的业务审计使用请求时刻。存储取请求时刻与会话最近更新时间中的较晚者作为删除时间，
        在同一事务保存删除记录和审计。重复请求返回已存的删除时间。
        """
        observed_deleted_at = now_utc()
        deletion_audit = build_business_audit_record(
            audit_ref=self._references.new_ref("aud"),
            event_type=BusinessAuditEventType.CONVERSATION_DELETED,
            result=BusinessAuditResult.SUCCEEDED,
            operation_id=conversation_audit_operation_id(
                trusted_context.identity_source, BusinessAuditEventType.CONVERSATION_DELETED,
            ),
            object_ref=conversation_id,
            context=trusted_context,
            retention_seconds=self._audit_retention_seconds,
            created_at=observed_deleted_at,
        )
        deleted_at = await self._store.mark_conversation_deleted(
            authorization_space_ref=trusted_context.authorization_space_ref,
            conversation_id=conversation_id,
            deletion_audit=deletion_audit,
            deleted_at=observed_deleted_at,
        )
        return ConversationDeleteData(conversation_id=conversation_id, deleted=True, deleted_at=deleted_at)
