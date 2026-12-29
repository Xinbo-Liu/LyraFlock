"""将内存会话和请求治理后端的完整操作交由执行器运行，提供异步存储端口。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from functools import partial

from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch
from app.application.business_audit import BusinessAuditRecord
from app.application.conversation.contracts import (
    AgreementSource,
    AsyncConversationOperationAdmissionPort,
    AsyncConversationStorePort,
    ConversationOperationAdmission,
    ConversationStoreBackend,
    MessageFinalizationMetadata,
    MessageProjectionRecovery,
    StoredConversation,
    StoredConversationContext,
    StoredConversationSummaryPage,
    StoredMessage,
    StoredMessagePage,
)
from app.application.conversation.idempotency import (
    MessageIdempotencyReservation,
    MessageSubmission,
    require_message_execution_ref,
)
from app.application.conversation.session_facts import ConversationSessionFact
from app.application.request_governance import (
    AsyncRequestGovernanceStorePort,
    LocalRequestGovernanceConfig,
    RateLimitRejection,
    RequestGovernanceLease,
    RequestGovernanceStoreBackend,
)
from app.infrastructure.async_io import BlockingIoRunnerPort
from app.schemas.conversation import ConversationMessageData
from app.schemas.conversation_recycle import ConversationTrashPage
from app.schemas.feedback import FeedbackReference


class AsyncConversationStoreAdapter(AsyncConversationStorePort, AsyncConversationOperationAdmissionPort):
    """为会话用例异步执行内存存储操作。每次调用完整交给同一执行器，归属、顺序和原子更新由后端核对。"""
    def __init__(
        self,
        backend: ConversationStoreBackend,
        runner: BlockingIoRunnerPort,
    ) -> None:
        """绑定会话后端和负责运行其同步方法的执行器。"""
        self._backend = backend
        self._runner = runner

    async def add_conversation(
        self,
        conversation: StoredConversation,
        creation_audit: BusinessAuditRecord,
    ) -> None:
        """将新会话和创建审计一并交给后端保存。"""
        await self._runner.run(partial(self._backend.add_conversation, conversation, creation_audit))

    async def add_operation_conversation(
        self,
        conversation: StoredConversation,
        admission: ConversationOperationAdmission,
    ) -> None:
        """把内部作业会话与 admission 审计作为单一后端工作单元提交。"""

        await self._runner.run(partial(self._backend.add_operation_conversation, conversation, admission))

    async def append_business_audit(self, record: BusinessAuditRecord) -> None:
        """保存业务对象创建前已产生的脱敏审计记录。"""
        await self._runner.run(partial(self._backend.append_business_audit, record))

    async def get_message(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        message_id: str,
    ) -> StoredMessage | None:
        """通过同一有界工作单元回读 owner 限定消息。"""
        return await self._runner.run(
            partial(
                self._backend.get_message,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                message_id=message_id,
            )
        )

    async def get_conversation_context(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        history_limit: int,
        include_task_inputs: bool = False,
    ) -> StoredConversationContext | None:
        """按归属读取最近至多 history_limit 条消息，可选读取任务原轮次映射。会话不可见时返回 None。"""
        return await self._runner.run(
            partial(
                self._backend.get_conversation_context,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                history_limit=history_limit,
                include_task_inputs=include_task_inputs,
            )
        )

    async def recall_user_agreements(self, *, authorization_space_ref: str, conversation_id: str,
                                    query: str) -> tuple[AgreementSource, ...]:
        """委托同步存储锁内按归属回读，避免在线程之间共享可变索引。"""
        return await self._runner.run(partial(self._backend.recall_user_agreements,
            authorization_space_ref=authorization_space_ref, conversation_id=conversation_id, query=query))

    async def list_conversations_page(
        self,
        *,
        authorization_space_ref: str,
        limit: int,
        before_conversation_id: str | None,
        include_preview: bool = True,
    ) -> StoredConversationSummaryPage:
        """按归属从游标向前读取至多 limit 条会话摘要和下一页游标。关闭预览时仅返回导航信息。"""
        return await self._runner.run(
            partial(
                self._backend.list_conversations_page,
                authorization_space_ref=authorization_space_ref,
                limit=limit,
                before_conversation_id=before_conversation_id,
                include_preview=include_preview,
            )
        )

    async def message_feedback(self, *, authorization_space_ref: str, conversation_id: str,
                                message_id: str) -> FeedbackReference:
        """通过内存后端工作单元读取消息安全元数据。"""
        return await self._runner.run(partial(self._backend.message_feedback,
            authorization_space_ref=authorization_space_ref, conversation_id=conversation_id, message_id=message_id))

    async def latest_task_message(self, *, authorization_space_ref: str, conversation_id: str,
                                  task_ref: str) -> str | None:
        """消息关联查询沿原会话 I/O runner 执行。"""
        return await self._runner.run(partial(self._backend.latest_task_message,
            authorization_space_ref=authorization_space_ref, conversation_id=conversation_id, task_ref=task_ref))

    async def list_messages_page(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        limit: int,
        before_message_id: str | None,
    ) -> StoredMessagePage:
        """按归属从 before_message_id 向前读取至多 limit 条消息，并返回下一页游标。"""
        return await self._runner.run(
            partial(
                self._backend.list_messages_page,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                limit=limit,
                before_message_id=before_message_id,
            )
        )

    async def append_user_message_and_bind_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        message: StoredMessage,
        operation: str | None,
        idempotency_key_ref: str | None,
        request_hash: str | None,
        execution_ref: str,
    ) -> None:
        """追加用户消息。有幂等操作时，后端在同一写入中核对有效执行引用并绑定消息。"""
        execution_ref = require_message_execution_ref(execution_ref)
        await self._runner.run(
            partial(
                self._backend.append_user_message_and_bind_idempotency,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                message=message,
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=request_hash,
                execution_ref=execution_ref,
            )
        )

    async def reserve_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        retention_seconds: int,
        execution_ref: str,
        in_progress_ttl_seconds: int = 180,
    ) -> MessageIdempotencyReservation:
        """按会话归属、操作、内部幂等键和请求摘要预占执行权。后端依原记录决定回放、冲突、处理中或接管。

        处理中记录按 in_progress_ttl_seconds 到期，终态记录使用 retention_seconds 保留期。
        """
        execution_ref = require_message_execution_ref(execution_ref)
        return await self._runner.run(
            partial(
                self._backend.reserve_message_idempotency,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=request_hash,
                retention_seconds=retention_seconds,
                execution_ref=execution_ref,
                in_progress_ttl_seconds=in_progress_ttl_seconds,
            )
        )

    async def read_message_submission(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
    ) -> MessageSubmission | None:
        """通过内存后端工作单元读取原消息的窄关联。"""
        return await self._runner.run(
            partial(
                self._backend.read_message_submission,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
            )
        )

    async def read_message_projection_recovery(
        self, *, authorization_space_ref: str, conversation_id: str, idempotency_key_ref: str,
    ) -> MessageProjectionRecovery | None:
        """恢复元数据和顺序检查共享一次完整内存读取。"""
        return await self._runner.run(partial(
            self._backend.read_message_projection_recovery, authorization_space_ref=authorization_space_ref,
            conversation_id=conversation_id, idempotency_key_ref=idempotency_key_ref))

    async def prepare_message_projection_finalization(
        self, recovery: MessageProjectionRecovery, prepared_json: str,
    ) -> bool:
        """整个投影准备 CAS 是一个工作单元，不在外层拼接读写。"""
        return await self._runner.run(partial(
            self._backend.prepare_message_projection_finalization, recovery, prepared_json))

    async def get_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        retention_seconds: int,
    ) -> MessageIdempotencyReservation | None:
        """按会话归属和请求摘要读取已有幂等裁决。原键缺失或可重新受理时返回 None。"""
        return await self._runner.run(
            partial(
                self._backend.get_message_idempotency,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=request_hash,
                retention_seconds=retention_seconds,
            )
        )

    async def append_assistant_message_and_complete_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        message: StoredMessage,

        operation: str | None,
        idempotency_key_ref: str | None,
        request_hash: str | None,
        user_message_id: str | None,
        response: ConversationMessageData | None,
        session_fact_updates: Sequence[ConversationSessionFact] = (),
        execution_ref: str,
        prepared_finalization_json: str | None = None,
        recover_prepared: bool = False,
    ) -> None:
        """在同一次写入中提交助手消息、会话版本和事实，并完成关联的幂等操作。

        常规提交核对当前执行权。恢复已准备的结果时，后端核对原执行、用户消息、可重放响应与准备计划。
        """
        execution_ref = require_message_execution_ref(execution_ref)
        await self._runner.run(
            partial(
                self._backend.append_assistant_message_and_complete_idempotency,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                message=message,
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=request_hash,
                user_message_id=user_message_id,
                response=response,
                session_fact_updates=session_fact_updates,
                execution_ref=execution_ref,
                prepared_finalization_json=prepared_finalization_json,
                recover_prepared=recover_prepared,
            )
        )

    async def fail_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
    ) -> None:
        """将与请求摘要及当前执行引用相符的幂等记录标为失败，供后续重试。"""
        execution_ref = require_message_execution_ref(execution_ref)
        await self._runner.run(
            partial(
                self._backend.fail_message_idempotency,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=request_hash,
                execution_ref=execution_ref,
            )
        )

    async def register_message_dispatch(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
        dispatch: ExternalCallDispatch,
    ) -> None:
        """等待内存派发登记完成后才返回；取消不转化成派发许可。"""
        await self._runner.run(
            partial(
                self._backend.register_message_dispatch,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=request_hash,
                execution_ref=execution_ref,
                dispatch=dispatch,
            )
        )

    async def prepare_message_finalization(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
        prepared_json: str,
    ) -> None:
        """冻结最终结果，不增加调用轮次。"""
        await self._runner.run(
            partial(
                self._backend.prepare_message_finalization,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=request_hash,
                execution_ref=execution_ref,
                prepared_json=prepared_json,
            )
        )

    async def get_pending_message_finalization(
        self, *, authorization_space_ref: str, conversation_id: str
    ) -> MessageFinalizationMetadata | None:
        """只取得非正文身份，用于先授权后回读原计划。"""
        return await self._runner.run(
            partial(
                self._backend.get_pending_message_finalization,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
            )
        )

    async def read_pending_message_finalization(self, metadata: MessageFinalizationMetadata) -> str | None:
        """当前依赖核验与计划回读在同一 Store 工作单元收口。"""
        return await self._runner.run(partial(self._backend.read_pending_message_finalization, metadata))

    async def abandon_pending_message_finalization(self, metadata: MessageFinalizationMetadata) -> None:
        """清除不能发布的原准备结果，不删除原键。"""
        await self._runner.run(partial(self._backend.abandon_pending_message_finalization, metadata))

    async def heartbeat_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
        in_progress_ttl_seconds: int,
    ) -> bool:
        """按逻辑心跳时间和 in_progress_ttl_seconds 续期，原执行仍匹配且未到期才返回 True。"""
        execution_ref = require_message_execution_ref(execution_ref)
        return await self._runner.run(
            partial(
                self._backend.heartbeat_message_idempotency,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=request_hash,
                execution_ref=execution_ref,
                in_progress_ttl_seconds=in_progress_ttl_seconds,
            )
        )


    async def list_conversation_trash(self, *, authorization_space_ref: str, now: datetime,
                                      limit: int, before_conversation_id: str | None) -> ConversationTrashPage:
        """回收分页作为完整读取工作单元执行。"""
        return await self._runner.run(partial(self._backend.list_conversation_trash,
            authorization_space_ref=authorization_space_ref, now=now, limit=limit,
            before_conversation_id=before_conversation_id))

    async def restore_conversation(self, *, authorization_space_ref: str, conversation_id: str,
                                   now: datetime, audit: BusinessAuditRecord) -> None:
        """确认审计归属后，由后端在同一操作中恢复回收站会话。"""
        await self._runner.run(partial(self._backend.restore_conversation,
            authorization_space_ref=authorization_space_ref, conversation_id=conversation_id, now=now, audit=audit))

    async def purge_conversation(self, *, authorization_space_ref: str, conversation_id: str,
                                 audit: BusinessAuditRecord) -> None:
        """把永久删除作为完整原子内存工作单元执行。"""
        await self._runner.run(partial(self._backend.purge_conversation,
            authorization_space_ref=authorization_space_ref, conversation_id=conversation_id, audit=audit))

    async def mark_conversation_deleted(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        deletion_audit: BusinessAuditRecord,
        deleted_at: datetime,
    ) -> datetime:
        """原子保存软删除标记和首次删除审计。生效时间不早于会话更新时间，重复删除返回首次生效时间。"""
        return await self._runner.run(
            partial(
                self._backend.mark_conversation_deleted,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                deletion_audit=deletion_audit,
                deleted_at=deleted_at,
            )
        )

    async def upsert_session_fact(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        fact: ConversationSessionFact,
    ) -> None:
        """按会话归属新增或更新指定的结构化事实。"""
        await self._runner.run(
            partial(
                self._backend.upsert_session_fact,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                fact=fact,
            )
        )


class AsyncRequestGovernanceStoreAdapter(AsyncRequestGovernanceStorePort):
    """在执行器中调用内存请求治理后端，由后端在同一临界区核对频率窗口和并发租约。"""
    def __init__(self, backend: RequestGovernanceStoreBackend, runner: BlockingIoRunnerPort) -> None:
        """绑定请求治理后端及其执行器。"""
        self._backend = backend
        self._runner = runner

    async def acquire_message_send(
        self,
        *,
        config: LocalRequestGovernanceConfig,
        account_key: str,
        conversation_id: str,
        now_seconds: float,
        lease_id: str,
    ) -> RequestGovernanceLease | RateLimitRejection:
        """后端按非秘密令牌键、会话键和冻结限额一次核对频率与并发，返回租约或脱敏拒绝结果。

        now_seconds 是观测到的 Unix 秒数，各键的有效时间还受后端记录的时间高水位约束。
        """

        return await self._runner.run(
            partial(
                self._backend.acquire_message_send,
                config=config,
                account_key=account_key,
                conversation_id=conversation_id,
                now_seconds=now_seconds,
                lease_id=lease_id,
            )
        )

    async def release_message_send(self, lease_id: str) -> None:
        """按租约引用一并释放全局和会话槽位，重复释放保持幂等。"""
        await self._runner.run(partial(self._backend.release_message_send, lease_id))

    async def renew_message_send(self, *, lease_id: str, now_seconds: float, lease_seconds: int) -> bool:
        """从逻辑时间计算 lease_seconds 对应的到期时间。全局和会话槽位均有效且完成单调续期才返回 True。"""
        return await self._runner.run(
            partial(
                self._backend.renew_message_send,
                lease_id=lease_id,
                now_seconds=now_seconds,
                lease_seconds=lease_seconds,
            )
        )
