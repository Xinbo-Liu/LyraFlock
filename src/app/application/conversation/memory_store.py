"""为合同测试和显式内存运行实现 owner 限定的会话、消息、事实与幂等状态。

会话及关联审计、消息和幂等记录由进程内锁保护，状态的生命周期与存储实例一致。
"""

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from heapq import nlargest
from threading import RLock
from typing import Final

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch
from app.application.answers.settings import requested_agreements
from app.application.business_audit import (
    BusinessAuditEventType,
    BusinessAuditRecord,
    BusinessAuditResult,
    require_business_audit_binding,
)
from app.application.conversation.agreements import agreement_candidate, related_agreements, version_fields
from app.application.conversation.contracts import (
    AgreementSource,
    ConversationOperationAdmission,
    MessageFinalizationMetadata,
    MessageProjectionRecovery,
    StoredConversation,
    StoredConversationContext,
    StoredConversationSummary,
    StoredConversationSummaryPage,
    StoredMessage,
    StoredMessagePage,
)
from app.application.conversation.errors import (
    ConversationServiceError,
    conversation_limit_reached_error,
    conversation_not_found_error,
    message_execution_commit_error,
)
from app.application.conversation.idempotency import (
    MESSAGE_IDEMPOTENCY_STATUS_COMPLETED as _MESSAGE_IDEMPOTENCY_STATUS_COMPLETED,
)
from app.application.conversation.idempotency import (
    MESSAGE_IDEMPOTENCY_STATUS_FAILED as _MESSAGE_IDEMPOTENCY_STATUS_FAILED,
)
from app.application.conversation.idempotency import (
    MESSAGE_IDEMPOTENCY_STATUS_IN_PROGRESS as _MESSAGE_IDEMPOTENCY_STATUS_IN_PROGRESS,
)
from app.application.conversation.idempotency import (
    MessageIdempotencyRecord as _MessageIdempotencyRecord,
)
from app.application.conversation.idempotency import (
    MessageIdempotencyReservation,
    MessageSubmission,
    message_idempotency_binding_required,
    message_idempotency_completion_required,
    message_idempotency_logical_time,
    message_projection_recoverable,
    renewed_message_idempotency_expiry,
    require_message_execution_ref,
)
from app.application.conversation.idempotency import (
    message_idempotency_record_expired as _message_idempotency_record_expired,
)
from app.application.conversation.limits import (
    ensure_window_limit,
)
from app.application.conversation.message_finalization import (
    PreparedMessageFinalization,
    read_message_finalization_metadata,
    verify_message_finalization_identity,
)
from app.application.conversation.queries import (
    conversation_summary_sort_key as _conversation_summary_sort_key,
)
from app.application.conversation.queries import (
    last_message_preview as _last_message_preview,
)
from app.application.conversation.recycle_contracts import (
    CONVERSATION_RECYCLE_RETENTION,
    ConversationRecycleConflict,
    require_recoverable,
)
from app.application.conversation.session_facts import ConversationSessionFact
from app.application.conversation.titles import first_question_title, initial_conversation_title
from app.schemas.common import now_utc
from app.schemas.conversation import (
    ConversationMessageData,
    MessageRole,
)
from app.schemas.conversation_recycle import ConversationTrashItem, ConversationTrashPage
from app.schemas.feedback import FeedbackReference
from app.schemas.response import ErrorCode

_DEFAULT_CONVERSATION_MAX_MESSAGES: Final[int] = 2_000


class InMemoryConversationStore:
    """进程内存会话存储。

    职责:
        保存本进程内创建的会话、消息和事实，并提供消息分页读取接口。

    边界:
        只满足进程内会话存储，进程重启后数据丢失；不承担持久化、事务、跨进程同步或真实 DB 适配。
    """

    def __init__(
        self,
        *,
        conversation_max_messages: int = _DEFAULT_CONVERSATION_MAX_MESSAGES,
    ) -> None:
        """初始化内存存储和与 PostgreSQL 一致的单会话硬上限。

        参数:
            conversation_max_messages（int）表示单会话消息上限，测试可传入小值验证边界。

        异常:
            ValueError: 任一上限小于一次完整消息提交所需的最小空间时抛出。
        """

        if conversation_max_messages < 2:
            raise ValueError("conversation_max_messages 不得小于 2")

        self._lock = RLock()
        self._conversation_max_messages = conversation_max_messages
        self._conversations: dict[tuple[str, str], StoredConversation] = {}
        self._business_audits: dict[str, BusinessAuditRecord] = {}
        self._operation_admissions: dict[str, ConversationOperationAdmission] = {}
        self._message_idempotency: dict[tuple[str, str, str, str], _MessageIdempotencyRecord] = {}


    def add_conversation(
        self,
        conversation: StoredConversation,
        creation_audit: BusinessAuditRecord,
    ) -> None:
        """创建会话记录。

        参数:
            conversation（StoredConversation）表示需要保存的内存会话记录。
            creation_audit（BusinessAuditRecord）表示必须与会话原子加入内存状态的成功创建审计。

        返回:
            None: 本方法只修改进程内存状态。

        异常:
            ConversationServiceError: 会话初始化所需消息容量不足时抛出。
            ValueError: 会话引用或同批创建审计引用已经存在时抛出。
        """

        require_business_audit_binding(
            creation_audit,
            event_type=BusinessAuditEventType.CONVERSATION_CREATED,
            result=BusinessAuditResult.SUCCEEDED,
            authorization_space_ref=conversation.authorization_space_ref,
            object_ref=conversation.conversation_id,
            audit_ref=conversation.audit_ref,
        )
        self._store_new_conversation(conversation, creation_audit)

    def add_operation_conversation(
        self,
        conversation: StoredConversation,
        admission: ConversationOperationAdmission,
    ) -> None:
        """以单个内存临界区创建内部作业会话及其非业务审计。"""

        if (type(admission) is not ConversationOperationAdmission
                or admission.audit_ref != conversation.audit_ref
                or admission.original_deadline <= conversation.created_at):
            raise ValueError("作业会话与原受理审计绑定无效")
        self._store_new_conversation(conversation, admission)

    def _store_new_conversation(
        self, conversation: StoredConversation, audit: BusinessAuditRecord | ConversationOperationAdmission,
    ) -> None:
        """在同一次写锁中绑定首问、会话及其创建审计。"""
        with self._lock:
            if len(conversation.messages) > self._conversation_max_messages:
                raise conversation_limit_reached_error()
            conversation_key = (conversation.authorization_space_ref, conversation.conversation_id)
            if conversation_key in self._conversations:
                raise ValueError("内存会话引用不得重复")
            if audit.audit_ref in self._business_audits or audit.audit_ref in self._operation_admissions:
                raise ValueError("内存会话创建审计引用不得重复")
            conversation.title, conversation.title_seed_message_id = initial_conversation_title(conversation)
            if isinstance(audit, ConversationOperationAdmission):
                self._operation_admissions[audit.audit_ref] = audit
            else:
                self._business_audits[audit.audit_ref] = audit
            self._conversations[conversation_key] = conversation

    def append_business_audit(self, record: BusinessAuditRecord) -> None:
        """写入不依赖既有会话对象的内存业务审计。

        参数:
            record（BusinessAuditRecord）表示授权门禁产生的完整脱敏审计记录。

        返回:
            None: 记录成功加入内存状态时不产生额外值。

        异常:
            ValueError: 审计引用重复，或同一授权空间与会话已有生命周期审计时抛出。
        """

        with self._lock:
            if record.audit_ref in self._business_audits or record.audit_ref in self._operation_admissions:
                raise ValueError("内存业务审计引用不得重复")
            if record.event_type in {
                BusinessAuditEventType.CONVERSATION_CREATED,
                BusinessAuditEventType.CONVERSATION_DELETED,
            } and any(
                existing.authorization_space_ref == record.authorization_space_ref
                and existing.event_type is record.event_type
                and existing.object_ref == record.object_ref
                for existing in self._business_audits.values()
            ):
                raise ValueError("同一授权空间与会话只能保存一条生命周期审计")
            self._business_audits[record.audit_ref] = record

    def get_conversation(self, *, authorization_space_ref: str, conversation_id: str) -> StoredConversation | None:
        """按引用读取会话。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示会话引用。

        返回:
            StoredConversation | None: 找到时返回会话记录，否则返回 `None`。
        """

        with self._lock:
            conversation = self._conversations.get((authorization_space_ref, conversation_id))
            if conversation is None or conversation.deleted_at is not None:
                return None
            return conversation

    def get_message(
        self, *, authorization_space_ref: str, conversation_id: str, message_id: str,
    ) -> StoredMessage | None:
        """同一 owner 的可见会话内读取单条消息，隐藏其他会话是否存在。"""
        with self._lock:
            conversation = self._require_conversation(authorization_space_ref=authorization_space_ref,
                                                       conversation_id=conversation_id)
            return next((message for message in conversation.messages if message.message_id == message_id), None)

    def get_conversation_context(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        history_limit: int,
        include_task_inputs: bool = False,
    ) -> StoredConversationContext | None:
        """读取进程内消息处理短窗上下文。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            history_limit（int）表示最多读取的最近消息数量。
            include_task_inputs（bool）表示是否带回短窗中已受理输入的原轮次。

        返回:
            StoredConversationContext | None: 找到时返回短窗会话上下文；不存在时返回 `None`。
        """

        with self._lock:
            conversation = self._conversations.get((authorization_space_ref, conversation_id))
            if conversation is None or conversation.deleted_at is not None:
                return None
            recent = conversation.messages[-history_limit:] if history_limit > 0 else []
            context = replace(
                conversation,
                messages=recent,
                task_inputs={m.message_id: address for m in recent
                             if (address := conversation.task_inputs.get(m.message_id))} if include_task_inputs else {},
                session_facts=dict(conversation.session_facts),
            )
            return StoredConversationContext(conversation=context)

    def list_conversations_page(
        self,
        *,
        authorization_space_ref: str,
        limit: int,
        before_conversation_id: str | None,
        include_preview: bool = True,
    ) -> StoredConversationSummaryPage:
        """在同一次读锁内选取有序窗口，只为返回的会话提取标题和预览。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            limit（int）表示最多返回的会话摘要数量。
            before_conversation_id（str | None）表示读取该会话之前更早摘要的游标。
            include_preview（bool）表示是否提取待授权的预览；关闭时只投影本人首问和导航元数据。

        返回:
            StoredConversationSummaryPage: 当前窗口、更多标记和下一页游标。

        异常:
            ConversationServiceError: 分页游标在当前授权空间内不存在或不可读时抛出。
        """

        ensure_window_limit(limit, "limit")
        with self._lock:
            candidates = (
                conversation for conversation in self._conversations.values()
                if conversation.authorization_space_ref == authorization_space_ref and conversation.deleted_at is None
            )
            if before_conversation_id is not None:
                anchor = self._conversations.get((authorization_space_ref, before_conversation_id))
                if anchor is None or anchor.deleted_at is not None:
                    raise ConversationServiceError(
                        ErrorCode.CONVERSATION_INVALID, details={"before_conversation_id": "未找到会话游标"},
                    )
                cutoff = _conversation_summary_sort_key(anchor)
                candidates = (item for item in candidates if _conversation_summary_sort_key(item) < cutoff)
            selected = nlargest(limit + 1, candidates, key=_conversation_summary_sort_key)
            has_more = len(selected) > limit
            if has_more:
                selected.pop()
            items = [
                StoredConversationSummary(
                    conversation_id=conversation.conversation_id,
                    created_at=conversation.created_at,
                    updated_at=conversation.updated_at,
                    message_count=len(conversation.messages),
                    last_message_preview=_last_message_preview(conversation.messages) if include_preview else "",
                    title=conversation.title if include_preview else first_question_title(next(
                        (message.content_text for message in conversation.messages if message.role is MessageRole.USER),
                        "",
                    ) or ""),
                )
                for conversation in selected
            ]
            next_cursor = items[-1].conversation_id if has_more else None
            return StoredConversationSummaryPage(
                items=items, has_more=has_more, next_before_conversation_id=next_cursor,
            )

    def message_feedback(self, *, authorization_space_ref: str, conversation_id: str,
                          message_id: str) -> FeedbackReference:
        """内存后端只投影同一账户的原提交关联，未保存的旧 trace 不合成。"""
        with self._lock:
            conversation = self._require_conversation(authorization_space_ref=authorization_space_ref,
                                                       conversation_id=conversation_id)
            message = next((item for item in conversation.messages if item.message_id == message_id), None)
            if message is None:
                raise ConversationServiceError(ErrorCode.CONVERSATION_NOT_FOUND)
            response_id = next((record.response.message_id for key, record in self._message_idempotency.items()
                if key[0] == authorization_space_ref and key[1] == conversation_id
                and record.user_message_id == message_id and record.response is not None), message_id)
            response = next((item for item in conversation.messages if item.message_id == response_id), message)
            link = next((card for card in response.display.cards if card.task_ref is not None), None)
            trace = response.trace_id if response is not None else message.trace_id
            return FeedbackReference(
                conversation_id=conversation_id, message_id=message_id, created_at=message.created_at,
                trace_id=trace, task_ref=None if link is None else link.task_ref,
                original_round_number=None if link is None else link.task_round_number)

    def latest_task_message(self, *, authorization_space_ref: str, conversation_id: str,
                            task_ref: str) -> str | None:
        """内存实现同样从完整会话而非当前展示窗口定位最新关联。"""
        with self._lock:
            conversation = self._require_conversation(authorization_space_ref=authorization_space_ref,
                                                       conversation_id=conversation_id)
            return next((message.message_id for message in reversed(conversation.messages)
                         if any(card.task_ref == task_ref for card in message.display.cards)), None)

    def recall_user_agreements(self, *, authorization_space_ref: str, conversation_id: str,
                               query: str) -> tuple[AgreementSource, ...]:
        """测试内存后端只从当前仍可见的原消息重建约定。"""
        with self._lock:
            conversation = self._require_conversation(authorization_space_ref=authorization_space_ref,
                                                      conversation_id=conversation_id)
            sources = [
                (AgreementSource(index, message.message_id, message.content_text), candidate)
                for index, message in enumerate(conversation.messages)
                if message.content_text and (candidate := agreement_candidate(message)) is not None
            ]
            requested = requested_agreements(query)
            return related_agreements(query, sources, requested, version_fields(query, requested))

    def list_messages_page(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        limit: int,
        before_message_id: str | None,
    ) -> StoredMessagePage:
        """分页读取进程内会话消息。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            limit（int）表示最多返回的消息数量。
            before_message_id（str | None）表示读取该消息之前更早消息的游标。

        返回:
            StoredMessagePage: 当前窗口、更多标记和下一页游标。

        异常:
            ConversationServiceError: 消息游标不存在或不属于当前授权空间内的目标会话时抛出。
        """

        ensure_window_limit(limit, "message_limit")
        with self._lock:
            conversation = self._require_conversation(
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
            )
            cursor_index = len(conversation.messages)
            if before_message_id is not None:
                for index, message in enumerate(conversation.messages):
                    if message.message_id == before_message_id:
                        cursor_index = index
                        break
                else:
                    raise ConversationServiceError(
                        ErrorCode.CONVERSATION_INVALID,
                        details={"before_message_id": "未找到消息游标"},
                    )
            start = max(0, cursor_index - limit)
            items = conversation.messages[start:cursor_index]
            return StoredMessagePage(
                items=items, has_more=start > 0, next_before_message_id=items[0].message_id if start else None,
            )

    def append_user_message_and_bind_idempotency(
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
        """原子追加用户消息并绑定消息发送幂等记录。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            message（StoredMessage）表示需要追加的用户消息摘要。
            operation（str | None）表示幂等操作名；为空时只追加用户消息。
            idempotency_key_ref（str | None）表示应用层按消息主体分区派生的内部幂等键；为空时不更新记录。
            request_hash（str | None）表示规范化请求体摘要；为空时不更新幂等记录。
            execution_ref（str）表示当前唯一且仍在有效期内、允许绑定用户消息的 execution 引用。

        返回:
            None: 本方法在同一内存锁内写入用户消息和幂等用户消息引用。

        异常:
            ConversationServiceError: 消息容量不足，或 execution 已过期、失权时抛出。
        """

        execution_ref = require_message_execution_ref(execution_ref)
        with self._lock:
            conversation = self._require_conversation(
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
            )
            if len(conversation.messages) + 2 > self._conversation_max_messages:
                raise conversation_limit_reached_error()
            bind_idempotency = message_idempotency_binding_required(
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=request_hash,
            )
            record: _MessageIdempotencyRecord | None = None
            bind_time: datetime | None = None
            if bind_idempotency:
                assert operation is not None and idempotency_key_ref is not None and request_hash is not None
                observed_at = now_utc()
                record = self._message_idempotency.get(
                    (authorization_space_ref, conversation_id, operation, idempotency_key_ref)
                )
                if (
                    record is None
                    or record.request_hash != request_hash
                    or record.status != _MESSAGE_IDEMPOTENCY_STATUS_IN_PROGRESS
                    or record.execution_ref != execution_ref
                ):
                    raise message_execution_commit_error()
                bind_time = message_idempotency_logical_time(
                    observed_at,
                    updated_at=record.updated_at,
                    heartbeat_at=record.heartbeat_at,
                )
                if record.expires_at <= bind_time:
                    raise message_execution_commit_error()
            conversation.messages.append(message)
            if message.role is MessageRole.USER and conversation.title_seed_message_id is None:
                conversation.title_seed_message_id = message.message_id
                conversation.title = first_question_title(message.content_text or "")
            conversation.updated_at = max(conversation.updated_at, message.created_at)
            if record is None:
                return
            assert bind_time is not None
            record.user_message_id = message.message_id
            record.updated_at = bind_time

    def reserve_message_idempotency(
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
        """预占或读取消息发送幂等记录。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求体摘要。
            retention_seconds（int）表示过期记录保留秒数。
            execution_ref（str）表示本次预占或接管的 execution 引用。
            in_progress_ttl_seconds（int）表示处理中 execution 有效秒数。

        返回:
            MessageIdempotencyReservation: 新预占、已完成复用、冲突或处理中状态。
        """

        execution_ref = require_message_execution_ref(execution_ref)
        with self._lock:
            self._require_conversation(authorization_space_ref=authorization_space_ref, conversation_id=conversation_id)
            self._compact_message_idempotency(retention_seconds)
            key = (authorization_space_ref, conversation_id, operation, idempotency_key_ref)
            record = self._message_idempotency.get(key)
            now = now_utc()
            if record is None:
                self._message_idempotency[key] = _MessageIdempotencyRecord(
                    request_hash=request_hash,
                    status=_MESSAGE_IDEMPOTENCY_STATUS_IN_PROGRESS,
                    user_message_id=None,
                    response=None,
                    execution_ref=execution_ref,
                    attempt_count=1,
                    heartbeat_at=now,
                    expires_at=renewed_message_idempotency_expiry(
                        None,
                        logical_at=now,
                        in_progress_ttl_seconds=in_progress_ttl_seconds,
                    ),
                    updated_at=now,
                    accepted_at=now,
                )
                return MessageIdempotencyReservation(status="reserved", accepted_at=now)
            if record.request_hash != request_hash:
                return MessageIdempotencyReservation(status="conflict")
            status = record.status
            response = record.response
            if status == "abandoned":
                return MessageIdempotencyReservation(status="aborted", accepted_at=record.accepted_at)
            if status == _MESSAGE_IDEMPOTENCY_STATUS_COMPLETED and response is not None:
                return MessageIdempotencyReservation(
                    status="replay",
                    response=response.model_copy(deep=True),
                    user_message_id=record.user_message_id,
                    accepted_at=record.accepted_at,
                )
            logical_at = message_idempotency_logical_time(
                now,
                updated_at=record.updated_at,
                heartbeat_at=record.heartbeat_at,
            )
            if record.prepared_finalization_json is not None:
                return MessageIdempotencyReservation(
                    status="prepared", user_message_id=record.user_message_id, accepted_at=record.accepted_at
                )
            if record.dispatches or (
                status == _MESSAGE_IDEMPOTENCY_STATUS_IN_PROGRESS and record.expires_at > logical_at
            ):
                return MessageIdempotencyReservation(
                    status="in_progress",
                    user_message_id=record.user_message_id,
                    accepted_at=record.accepted_at,
                )
            record.status = _MESSAGE_IDEMPOTENCY_STATUS_IN_PROGRESS
            record.execution_ref = execution_ref
            record.attempt_count += 1
            record.heartbeat_at = logical_at
            record.expires_at = renewed_message_idempotency_expiry(
                record.expires_at,
                logical_at=logical_at,
                in_progress_ttl_seconds=in_progress_ttl_seconds,
            )
            record.updated_at = logical_at
            return MessageIdempotencyReservation(
                status="takeover",
                user_message_id=record.user_message_id,
                accepted_at=record.accepted_at,
            )

    def read_message_submission(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
    ) -> MessageSubmission | None:
        """在原记录上投影精确消息身份，不按文本或时间推断关联。"""
        with self._lock:
            self._require_conversation(authorization_space_ref=authorization_space_ref, conversation_id=conversation_id)
            record = self._message_idempotency.get(
                (authorization_space_ref, conversation_id, operation, idempotency_key_ref)
            )
            if record is None:
                return None
            return MessageSubmission(
                "aborted" if record.status == "abandoned" else record.status,
                record.user_message_id,
                None if record.response is None else record.response.message_id,
                record.accepted_at,
            )

    def read_message_projection_recovery(
        self, *, authorization_space_ref: str, conversation_id: str, idempotency_key_ref: str,
    ) -> MessageProjectionRecovery | None:
        """同一锁内核原消息、失败阶段与顺序；不修改原执行权或期限。"""
        with self._lock:
            conversation = self._require_conversation(
                authorization_space_ref=authorization_space_ref, conversation_id=conversation_id)
            record = self._message_idempotency.get(
                (authorization_space_ref, conversation_id, "message_send", idempotency_key_ref))
            if record is None or not message_projection_recoverable(
                status=record.status, user_message_id=record.user_message_id, expires_at=record.expires_at,
                logical_at=message_idempotency_logical_time(
                    now_utc(), updated_at=record.updated_at, heartbeat_at=record.heartbeat_at),
                dispatched=bool(record.dispatches), prepared=record.prepared_finalization_json is not None,
            ):
                return None
            sequence = next(
                (index for index, message in enumerate(conversation.messages)
                 if message.message_id == record.user_message_id and message.role is MessageRole.USER), None)
            if sequence is None:
                raise message_execution_commit_error()
            if sequence != len(conversation.messages) - 1:
                raise ConversationServiceError(ErrorCode.TASK_CONFLICT)
            assert record.user_message_id is not None
            return MessageProjectionRecovery(
                authorization_space_ref, conversation_id, idempotency_key_ref, record.request_hash,
                record.execution_ref, record.user_message_id, sequence, conversation.next_sequence)

    def prepare_message_projection_finalization(
        self, recovery: MessageProjectionRecovery, prepared_json: str,
    ) -> bool:
        """冻结唯一原任务投影计划，不授予失败请求重新执行或迟到写入权。"""
        plan = PreparedMessageFinalization.from_json(prepared_json)
        plan.verify_projection_recovery(recovery)
        with self._lock:
            current = self.read_message_projection_recovery(
                authorization_space_ref=recovery.authorization_space_ref, conversation_id=recovery.conversation_id,
                idempotency_key_ref=recovery.idempotency_key_ref)
            if current != recovery:
                return False
            if self.get_pending_message_finalization(
                authorization_space_ref=recovery.authorization_space_ref, conversation_id=recovery.conversation_id,
            ) is not None:
                raise ConversationServiceError(ErrorCode.TASK_CONFLICT)
            record = self._message_idempotency[(recovery.authorization_space_ref, recovery.conversation_id,
                                               "message_send", recovery.idempotency_key_ref)]
            record.prepared_finalization_json = prepared_json
            return True

    def get_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        retention_seconds: int,
    ) -> MessageIdempotencyReservation | None:
        """只读读取消息发送幂等记录。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求体摘要。
            retention_seconds（int）表示过期记录保留秒数。

        返回:
            MessageIdempotencyReservation | None: 已有可判定状态；缺失或失败可重试时返回 `None`。
        """

        with self._lock:
            self._require_conversation(authorization_space_ref=authorization_space_ref, conversation_id=conversation_id)
            record = self._message_idempotency.get(
                (authorization_space_ref, conversation_id, operation, idempotency_key_ref)
            )
            if record is None:
                return None
            if _message_idempotency_record_expired(record, retention_seconds):
                return None
            if record.request_hash != request_hash:
                return MessageIdempotencyReservation(status="conflict")
            status = record.status
            response = record.response
            if status == _MESSAGE_IDEMPOTENCY_STATUS_COMPLETED and response is not None:
                return MessageIdempotencyReservation(
                    status="replay",
                    response=response.model_copy(deep=True),
                    user_message_id=record.user_message_id,
                    accepted_at=record.accepted_at,
                )
            if record.prepared_finalization_json is not None:
                return MessageIdempotencyReservation(
                    status="prepared", user_message_id=record.user_message_id, accepted_at=record.accepted_at
                )
            if record.dispatches or (
                status == _MESSAGE_IDEMPOTENCY_STATUS_IN_PROGRESS and record.expires_at > now_utc()
            ):
                return MessageIdempotencyReservation(
                    status="in_progress",
                    user_message_id=record.user_message_id,
                    accepted_at=record.accepted_at,
                )
            return None

    def append_assistant_message_and_complete_idempotency(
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
        """原子追加助手消息、会话事实并完成消息发送幂等记录。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            message（StoredMessage）表示需要追加的助手消息摘要。
            operation（str | None）表示幂等操作名；为空时不更新幂等记录。
            idempotency_key_ref（str | None）表示应用层按消息主体分区派生的内部幂等键；为空时不更新记录。
            request_hash（str | None）表示规范化请求体摘要；为空时不更新幂等记录。
            user_message_id（str | None）表示当前请求对应的用户消息引用；为空时不更新幂等记录。
            response（ConversationMessageData | None）表示可复用的公开成功响应；为空时不更新幂等记录。
            session_fact_updates（Sequence[ConversationSessionFact]）表示消息响应成功后应写入的会话事实。
            execution_ref（str）表示当前唯一且仍在有效期内、允许提交终态的 execution 引用。

        返回:
            None: 本方法在同一内存锁内写入助手消息、会话事实和幂等完成状态。

        异常:
            ConversationServiceError: 存储容量越界，或 execution 已过期、失权时抛出。
        """

        execution_ref = require_message_execution_ref(execution_ref)
        fact_updates = tuple(session_fact_updates)
        with self._lock:
            conversation = self._require_conversation(
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
            )
            if len(conversation.messages) + 1 > self._conversation_max_messages:
                raise conversation_limit_reached_error()
            complete_idempotency = message_idempotency_completion_required(
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=request_hash,
                user_message_id=user_message_id,
                response=response,
            )
            next_sequence = conversation.next_sequence + 1

            commit_time = now_utc()
            idempotency_commit_time: datetime | None = None
            record: _MessageIdempotencyRecord | None = None
            response_copy: ConversationMessageData | None = None
            if complete_idempotency:
                assert operation is not None and idempotency_key_ref is not None and request_hash is not None
                assert user_message_id is not None and response is not None
                record = self._message_idempotency.get(
                    (authorization_space_ref, conversation_id, operation, idempotency_key_ref)
                )
                if (
                    record is not None
                    and record.status == "completed"
                    and prepared_finalization_json is not None
                    and (
                        record.request_hash == request_hash
                        and record.execution_ref == execution_ref
                        and record.user_message_id == user_message_id
                        and record.response is not None
                        and record.response.message_id == message.message_id
                    )
                ):
                    PreparedMessageFinalization.from_json(prepared_finalization_json).verify_submission(
                        authorization_space_ref=authorization_space_ref,
                        conversation_id=conversation_id,
                        idempotency_key_ref=idempotency_key_ref,
                        request_hash=request_hash,
                        execution_ref=execution_ref,
                        user_message_id=user_message_id,
                        message=message,

                        response=response,
                        session_fact_updates=fact_updates,
                    )
                    return
                if (
                    record is None
                    or record.request_hash != request_hash
                    or record.status
                    not in ({"in_progress", "unknown", "failed"} if recover_prepared else {"in_progress"})
                    or record.execution_ref != execution_ref
                ):
                    raise message_execution_commit_error()
                idempotency_commit_time = message_idempotency_logical_time(
                    commit_time,
                    updated_at=record.updated_at,
                    heartbeat_at=record.heartbeat_at,
                )
                if record.prepared_finalization_json != prepared_finalization_json or (
                    recover_prepared and prepared_finalization_json is None
                ):
                    raise message_execution_commit_error()
                if prepared_finalization_json is not None:
                    prepared = PreparedMessageFinalization.from_json(prepared_finalization_json)
                    prepared.verify_submission(
                        authorization_space_ref=authorization_space_ref,
                        conversation_id=conversation_id,
                        idempotency_key_ref=idempotency_key_ref,
                        request_hash=request_hash,
                        execution_ref=execution_ref,
                        user_message_id=user_message_id,
                        message=message,

                        response=response,
                        session_fact_updates=fact_updates,
                    )
                    if conversation.next_sequence != prepared.metadata.expected_next_sequence:
                        raise message_execution_commit_error()
                if not recover_prepared and record.expires_at <= idempotency_commit_time:
                    raise message_execution_commit_error()
                response_copy = response.model_copy(deep=True)
            latest_fact_updated_at = max(
                (fact.updated_at for fact in fact_updates),
                default=commit_time,
            )
            conversation.messages.append(message)
            conversation.updated_at = max(
                conversation.updated_at,
                message.created_at,
                commit_time,
                latest_fact_updated_at,
            )

            conversation.next_sequence = next_sequence
            for fact in fact_updates:
                conversation.session_facts[fact.fact_key] = fact
            if not complete_idempotency:
                return
            assert record is not None
            assert response_copy is not None
            assert idempotency_commit_time is not None
            record.status = _MESSAGE_IDEMPOTENCY_STATUS_COMPLETED
            record.prepared_finalization_json = None
            record.user_message_id = user_message_id
            record.response = response_copy
            record.updated_at = idempotency_commit_time

    def fail_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
    ) -> None:
        """把消息发送幂等记录标记为失败。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求体摘要。
            execution_ref（str）表示仅允许匹配并改写的 execution 引用。

        返回:
            None: 当前处理中 execution 转为失败并保留已绑定用户消息；记录缺失、失权或已是终态时
            幂等返回，不刷新终态保留时间。
        """

        execution_ref = require_message_execution_ref(execution_ref)
        with self._lock:
            self._require_conversation(authorization_space_ref=authorization_space_ref, conversation_id=conversation_id)
            record = self._message_idempotency.get(
                (authorization_space_ref, conversation_id, operation, idempotency_key_ref)
            )
            if (
                record is None
                or record.request_hash != request_hash
                or record.execution_ref != execution_ref
                or record.status != _MESSAGE_IDEMPOTENCY_STATUS_IN_PROGRESS
            ):
                return
            record.status = "unknown" if record.dispatches else _MESSAGE_IDEMPOTENCY_STATUS_FAILED
            record.updated_at = message_idempotency_logical_time(
                now_utc(),
                updated_at=record.updated_at,
                heartbeat_at=record.heartbeat_at,
            )

    def register_message_dispatch(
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
        """在原执行权内冻结调用身份；重复登记不能取得新的外呼许可。"""
        with self._lock:
            record = self._require_message_execution(
                authorization_space_ref, conversation_id, operation, idempotency_key_ref, request_hash, execution_ref
            )
            if any(item.invocation_ref == dispatch.invocation_ref for item in record.dispatches):
                raise message_execution_commit_error()
            record.dispatches = (*record.dispatches, dispatch)

    def prepare_message_finalization(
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
        """最终计划在原执行权内冻结，不能覆盖已有结果。"""
        plan = PreparedMessageFinalization.from_json(prepared_json)
        metadata = plan.metadata
        if (
            metadata.authorization_space_ref != authorization_space_ref
            or metadata.conversation_id != conversation_id
            or metadata.idempotency_key_ref != idempotency_key_ref
            or metadata.request_hash != request_hash
            or metadata.execution_ref != execution_ref
        ):
            raise message_execution_commit_error()
        with self._lock:
            record = self._require_message_execution(
                authorization_space_ref, conversation_id, operation, idempotency_key_ref, request_hash, execution_ref
            )
            conversation = self._require_conversation(
                authorization_space_ref=authorization_space_ref, conversation_id=conversation_id
            )
            if (
                conversation.next_sequence != metadata.expected_next_sequence
                or self.get_pending_message_finalization(
                    authorization_space_ref=authorization_space_ref, conversation_id=conversation_id
                )
                is not None
            ):
                raise message_execution_commit_error()
            record.prepared_finalization_json = prepared_json

    def get_pending_message_finalization(
        self, *, authorization_space_ref: str, conversation_id: str
    ) -> MessageFinalizationMetadata | None:
        """读取会话待采用计划的非正文投影。"""
        with self._lock:
            self._require_conversation(authorization_space_ref=authorization_space_ref, conversation_id=conversation_id)
            for (owner, conv, operation, key), record in self._message_idempotency.items():
                if (
                    owner == authorization_space_ref
                    and conv == conversation_id
                    and record.prepared_finalization_json is not None
                ):
                    if operation != "message_send" or record.status not in {"in_progress", "unknown", "failed"}:
                        raise message_execution_commit_error()
                    document = loads_strict_json(record.prepared_finalization_json)
                    if not isinstance(document, dict) or "metadata" not in document:
                        raise message_execution_commit_error()
                    return read_message_finalization_metadata(
                        json.dumps(document["metadata"]),
                        authorization_space_ref=owner, conversation_id=conv, idempotency_key_ref=key,
                        request_hash=record.request_hash, execution_ref=record.execution_ref,
                        user_message_id=record.user_message_id,
                    )
            return None

    def read_pending_message_finalization(
        self, metadata: MessageFinalizationMetadata
    ) -> str | None:
        """内存后端只恢复普通消息，不假造真实知识授权能力。"""
        with self._lock:
            conversation = self._require_conversation(
                authorization_space_ref=metadata.authorization_space_ref, conversation_id=metadata.conversation_id
            )
            record = self._message_idempotency.get(
                (
                    metadata.authorization_space_ref,
                    metadata.conversation_id,
                    "message_send",
                    metadata.idempotency_key_ref,
                )
            )
            if (
                record is not None
                and record.request_hash == metadata.request_hash
                and (
                    record.execution_ref == metadata.execution_ref
                    and record.user_message_id == metadata.user_message_id
                )
                and (
                    (
                        record.status == "completed"
                        and record.response is not None
                        and record.response.message_id == metadata.expected_assistant_message_id
                    )
                    or (record.status == "abandoned" and record.response is None)
                )
            ):
                return None
            if (
                record is None
                or record.prepared_finalization_json is None
                or record.status not in {"in_progress", "unknown", "failed"}
                or PreparedMessageFinalization.from_json(record.prepared_finalization_json).metadata != metadata
            ):
                raise message_execution_commit_error()
            verify_message_finalization_identity(
                metadata, authorization_space_ref=conversation.authorization_space_ref,
                conversation_id=conversation.conversation_id, idempotency_key_ref=metadata.idempotency_key_ref,
                request_hash=record.request_hash, execution_ref=record.execution_ref,
                user_message_id=record.user_message_id,
            )
            if not any(message.message_id == metadata.user_message_id and message.role is MessageRole.USER
                       for message in conversation.messages):
                raise message_execution_commit_error()
            return record.prepared_finalization_json

    def abandon_pending_message_finalization(self, metadata: MessageFinalizationMetadata) -> None:
        """原准备结果取消发布后保留禁止重发的键。"""
        with self._lock:
            record = self._message_idempotency.get(
                (
                    metadata.authorization_space_ref,
                    metadata.conversation_id,
                    "message_send",
                    metadata.idempotency_key_ref,
                )
            )
            if (
                record is not None
                and record.prepared_finalization_json is not None
                and PreparedMessageFinalization.from_json(record.prepared_finalization_json).metadata == metadata
            ):
                record.prepared_finalization_json = None
                record.status = "abandoned"
                record.updated_at = message_idempotency_logical_time(
                    now_utc(), updated_at=record.updated_at, heartbeat_at=record.heartbeat_at,
                )

    def _require_message_execution(
        self,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
    ) -> _MessageIdempotencyRecord:
        """派发和准备使用相同严格 CAS，不把租约过期视作新外呼许可。"""
        self._require_conversation(authorization_space_ref=authorization_space_ref, conversation_id=conversation_id)
        record = self._message_idempotency.get(
            (authorization_space_ref, conversation_id, operation, idempotency_key_ref)
        )
        if (
            record is None
            or record.request_hash != request_hash
            or record.execution_ref != execution_ref
            or record.status != _MESSAGE_IDEMPOTENCY_STATUS_IN_PROGRESS
            or record.prepared_finalization_json is not None
        ):
            raise message_execution_commit_error()
        logical_at = message_idempotency_logical_time(
            now_utc(), updated_at=record.updated_at, heartbeat_at=record.heartbeat_at
        )
        if record.expires_at <= logical_at:
            raise message_execution_commit_error()
        return record

    def heartbeat_message_idempotency(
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
        """续期仍由当前 execution 持有的内存幂等记录。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求摘要。
            execution_ref（str）表示当前唯一 execution 引用。
            in_progress_ttl_seconds（int）表示续期后的有效秒数。

        返回:
            bool: execution 与处理中状态匹配且原有效期严格晚于记录逻辑高水位时返回 ``True``；
            失权、终态或已到期时零写入并返回 ``False``。
        """

        execution_ref = require_message_execution_ref(execution_ref)
        with self._lock:
            observed_at = now_utc()
            record = self._message_idempotency.get(
                (authorization_space_ref, conversation_id, operation, idempotency_key_ref)
            )
            if (
                record is None
                or record.request_hash != request_hash
                or record.execution_ref != execution_ref
                or record.status != _MESSAGE_IDEMPOTENCY_STATUS_IN_PROGRESS
            ):
                return False
            heartbeat_at = message_idempotency_logical_time(
                observed_at,
                updated_at=record.updated_at,
                heartbeat_at=record.heartbeat_at,
            )
            if record.expires_at <= heartbeat_at:
                return False
            record.heartbeat_at = heartbeat_at
            record.expires_at = renewed_message_idempotency_expiry(
                record.expires_at,
                logical_at=heartbeat_at,
                in_progress_ttl_seconds=in_progress_ttl_seconds,
            )
            record.updated_at = heartbeat_at
            return True


    def list_conversation_trash(
        self, *, authorization_space_ref: str, now: datetime, limit: int, before_conversation_id: str | None,
    ) -> ConversationTrashPage:
        """按删除时间及会话引用倒序分页，只投影当前归属尚可恢复的本页记录。"""
        if not 1 <= limit <= 100:
            raise ValueError("回收目录窗口无效")
        with self._lock:
            before = None
            if before_conversation_id:
                anchor = self._conversations.get((authorization_space_ref, before_conversation_id))
                if anchor is None or anchor.deleted_at is None:
                    raise conversation_not_found_error()
                before = (anchor.deleted_at, before_conversation_id)
            window = nlargest(limit + 1, (
                (item.deleted_at, item.conversation_id, item.title)
                for (owner, _), item in self._conversations.items()
                if owner == authorization_space_ref and item.deleted_at is not None
                and (before is None or (item.deleted_at, item.conversation_id) < before)
                and item.deleted_at + CONVERSATION_RECYCLE_RETENTION > now
            ))
            items = [
                ConversationTrashItem(
                    conversation_id=reference, title=title, deleted_at=deleted,
                    expires_at=deleted + CONVERSATION_RECYCLE_RETENTION,
                )
                for deleted, reference, title in window[:limit]
            ]
            return ConversationTrashPage(
                items=items, limit=limit,
                next_before_conversation_id=items[-1].conversation_id if len(window) > limit else None,
            )

    def restore_conversation(self, *, authorization_space_ref: str, conversation_id: str,
                             now: datetime, audit: BusinessAuditRecord) -> None:
        """恢复记录幂等，任务执行不在内存会话后端职责内。"""
        require_business_audit_binding(
            audit,
            event_type=BusinessAuditEventType.CONVERSATION_RESTORED,
            result=BusinessAuditResult.SUCCEEDED,
            authorization_space_ref=authorization_space_ref,
            object_ref=conversation_id,
        )
        with self._lock:
            conversation = self._conversations.get((authorization_space_ref, conversation_id))
            if conversation is None:
                raise conversation_not_found_error()
            require_recoverable(conversation.deleted_at, now)
            if conversation.deleted_at is None:
                return
            self.append_business_audit(audit)
            conversation.deleted_at = None
            conversation.updated_at = max(conversation.updated_at, now)

    def purge_conversation(
        self, *, authorization_space_ref: str, conversation_id: str, audit: BusinessAuditRecord
    ) -> None:
        """清除回收记录和消息派发状态，保留本次永久删除审计。"""
        require_business_audit_binding(
            audit,
            event_type=BusinessAuditEventType.CONVERSATION_PURGED,
            result=BusinessAuditResult.SUCCEEDED,
            authorization_space_ref=authorization_space_ref,
            object_ref=conversation_id,
        )
        with self._lock:
            identity = (authorization_space_ref, conversation_id)
            conversation = self._conversations.get(identity)
            if conversation is None:
                raise conversation_not_found_error()
            if conversation.deleted_at is None:
                raise ConversationRecycleConflict("conversation_not_recycled")
            records = [(key, value) for key, value in self._message_idempotency.items() if key[:2] == identity]
            if any(value.status not in {"completed", "abandoned"}
                   and (value.dispatches or value.prepared_finalization_json is not None) for _, value in records):
                raise ConversationRecycleConflict("conversation_settlement_pending")
            self.append_business_audit(audit)
            del self._conversations[identity]
            self._operation_admissions.pop(conversation.audit_ref, None)
            for key, _ in records:
                del self._message_idempotency[key]
            for audit_key, value in list(self._business_audits.items()):
                if (value.authorization_space_ref, value.object_ref) == identity and value.event_type in {
                    BusinessAuditEventType.CONVERSATION_CREATED, BusinessAuditEventType.CONVERSATION_DELETED,
                    BusinessAuditEventType.CONVERSATION_RESTORED,
                }:
                    del self._business_audits[audit_key]

    def mark_conversation_deleted(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        deletion_audit: BusinessAuditRecord,
        deleted_at: datetime,
    ) -> datetime:
        """把进程内会话标记为软删除。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            deletion_audit（BusinessAuditRecord）表示首次软删除必须原子保存的完整业务审计。
            deleted_at（datetime）表示服务端观测到的删除候选时间。

        返回:
            datetime: 不早于会话既有更新时间的首次有效删除时间；重复删除时返回已保存时间。

        异常:
            ConversationServiceError: 会话不存在时抛出。
        """

        require_business_audit_binding(
            deletion_audit,
            event_type=BusinessAuditEventType.CONVERSATION_DELETED,
            result=BusinessAuditResult.SUCCEEDED,
            authorization_space_ref=authorization_space_ref,
            object_ref=conversation_id,
        )
        with self._lock:
            conversation = self._conversations.get((authorization_space_ref, conversation_id))
            if conversation is None:
                raise conversation_not_found_error()
            if conversation.deleted_at is not None:
                return conversation.deleted_at
            if (deletion_audit.audit_ref in self._business_audits
                    or deletion_audit.audit_ref in self._operation_admissions):
                raise ValueError("内存业务审计引用不得重复")
            effective_deleted_at = max(conversation.updated_at, deleted_at)
            conversation.deleted_at = effective_deleted_at
            conversation.updated_at = effective_deleted_at
            self._business_audits[deletion_audit.audit_ref] = deletion_audit
            return effective_deleted_at

    def upsert_session_fact(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        fact: ConversationSessionFact,
    ) -> None:
        """写入进程内会话事实。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            fact（ConversationSessionFact）表示需要保存的结构化事实。

        返回:
            None: 本方法只修改当前会话的进程内事实集合。
        """

        with self._lock:
            conversation = self._require_conversation(
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
            )
            conversation.session_facts[fact.fact_key] = fact
            conversation.updated_at = max(conversation.updated_at, fact.updated_at)


    def _compact_message_idempotency(self, retention_seconds: int) -> None:
        """清理进程内过期消息幂等记录。

        参数:
            retention_seconds（int）表示幂等记录保留秒数。

        返回:
            None: 只删除过保留期的已结清终态；未知外呼与冻结计划保留，未派发记录才允许接管。
        """

        cutoff = now_utc() - timedelta(seconds=retention_seconds)
        stale_keys: list[tuple[str, str, str, str]] = []
        for key, record in self._message_idempotency.items():
            if (
                record.status in {"completed", "failed", "abandoned"}
                and record.prepared_finalization_json is None
                and (record.status in {"completed", "abandoned"} or not record.dispatches)
                and record.updated_at < cutoff
            ):
                stale_keys.append(key)
        for key in stale_keys:
            self._message_idempotency.pop(key, None)

    def _require_conversation(self, *, authorization_space_ref: str, conversation_id: str) -> StoredConversation:
        """读取必然存在的会话。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。

        返回:
            StoredConversation: 已存在的会话记录。

        异常:
            ConversationServiceError: 会话不存在时抛出。
        """

        conversation = self._conversations.get((authorization_space_ref, conversation_id))
        if conversation is None or conversation.deleted_at is not None:
            raise conversation_not_found_error()
        return conversation
