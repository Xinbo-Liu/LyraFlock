"""定义 owner 限定的会话持久化 DTO、分页结果、同步内存契约和应用异步窄端口。

本模块只声明 owner 限定的持久化记录、分页结果、同步内存契约和应用异步窄端口。它不保存内存数据、
不编排消息、模型或工具调用，也不依赖基础设施；具体内存实现和会话服务分别位于
``app.application.conversation.memory_store`` 与 ``app.application.conversation.service``。
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch
from app.application.business_audit import BusinessAuditRecord
from app.application.conversation.idempotency import MessageIdempotencyReservation, MessageSubmission
from app.application.conversation.recycle_contracts import AsyncConversationRecyclePort, ConversationRecycleBackend
from app.application.conversation.session_facts import ConversationSessionFact
from app.schemas.common import now_utc, validate_safe_reference_text
from app.schemas.context import IdentitySource
from app.schemas.conversation import (
    ConversationMessageData,
    ConversationMessageDisplay,
    MessageFinishReason,
    MessageRole,
    QuestionReplyReference,
)
from app.schemas.feedback import FeedbackReference


@dataclass(frozen=True)
class StoredMessage:
    """会话消息存储记录。

    ``content_hash`` 只保存摘要；``content_text`` 保存用户可见文本，供短窗上下文和历史恢复。
    ``display`` 记录用户附送的原件或已授权回答的展示卡片。
    """

    message_id: str
    role: MessageRole
    created_at: datetime
    finish_reason: MessageFinishReason
    citation_count: int = 0
    task_count: int = 0
    content_hash: str | None = None
    content_text: str | None = None
    display: ConversationMessageDisplay = field(default_factory=ConversationMessageDisplay)
    trace_id: str | None = None
    # 查询时由原补答回执投影，不重复写入 messages。
    reply_to_question: QuestionReplyReference | None = None


@dataclass(frozen=True, slots=True)
class AgreementSource:
    """同一可见会话的用户原话、提交顺序与关联任务。"""

    sequence: int
    message_id: str
    text: str
    task_ref: str | None = None


@dataclass(frozen=True, slots=True)
class MessageFinalizationMetadata:
    """原待采用计划的非正文身份；完整计划读取与发布分别复核原归属和当前权限。"""

    authorization_space_ref: str
    conversation_id: str
    idempotency_key_ref: str
    request_hash: str
    execution_ref: str
    user_message_id: str
    expected_next_sequence: int
    expected_assistant_message_id: str
    plan_digest: str


@dataclass(frozen=True)
class MessageProjectionRecovery:
    """已受理消息的投影恢复身份；不授予执行、续租或重新派发权限。"""

    authorization_space_ref: str
    conversation_id: str
    idempotency_key_ref: str
    request_hash: str
    execution_ref: str
    user_message_id: str
    user_message_sequence: int
    expected_next_sequence: int


@dataclass(frozen=True)
class StoredConversationSummary:
    """会话历史可读摘要。

    完整摘要使用保存的标题，并提取最近一条可读消息的预览。仅导航时，标题取自首条用户消息，
    预览为空。空会话显示“新对话”。
    """

    conversation_id: str
    created_at: datetime
    updated_at: datetime
    message_count: int
    last_message_preview: str
    title: str = "新对话"


@dataclass(frozen=True)
class StoredConversationSummaryPage:
    """按更新时间、创建时间和会话引用倒序排列的摘要窗口。

    ``has_more`` 表示仍有更早会话；续页游标指向本页末项，读完时为 ``None``。
    """

    items: list[StoredConversationSummary]
    has_more: bool
    next_before_conversation_id: str | None


@dataclass(frozen=True)
class StoredMessagePage:
    """窗口内按原消息顺序排列的会话消息。

    ``has_more`` 表示窗口前方仍有更早消息；续页游标指向本页首项，读完时为 ``None``。
    """

    items: list[StoredMessage]
    has_more: bool
    next_before_message_id: str | None


@dataclass(frozen=True, slots=True)
class StoredModelHistory:
    """本条消息允许消费的模型短窗；依赖来自实际读取的回答，受限内容从未取出。"""

    messages: tuple[StoredMessage, ...]
    dependencies: tuple[KnowledgeDependencyGroupV1, ...]
    excluded_message_ids: tuple[str, ...]


@dataclass(frozen=True)
class StoredConversationContext:
    """消息处理所需的会话上下文，历史消息限定为请求的最近短窗。"""

    conversation: "StoredConversation"


@dataclass
class StoredConversation:
    """会话存储记录。

    ``authorization_space_ref`` 是认证来源与原分区投影后唯一拥有该会话的分区。
    ``scope_ceiling_refs`` 保存创建时显式 requested Scope 的规范候选上限：``None`` 表示未声明，
    空元组表示显式空范围。``knowledge_scope`` 在创建时由服务端固定，空值只用于普通聊天。
    ``deleted_at`` 为空时会话对默认读取可见；``session_facts`` 仅在当前会话内生效。

    ``next_sequence`` 是助手消息提交的递增版本，供冻结计划比较更新使用，不是消息排序号。
    ``title`` 是独立于任务日志的首问短标题，``title_seed_message_id`` 记录首次受理用户消息的归属。
    ``audit_ref`` 指向创建审计，trace 由响应体和服务端记录关联。
    """

    conversation_id: str
    authorization_space_ref: str
    context_snapshot_ref: str
    context_snapshot_hash: str
    audit_ref: str
    scope_ceiling_refs: tuple[str, ...] | None = None
    knowledge_scope: KnowledgeScopeV1 | None = None
    created_at: datetime = field(default_factory=now_utc)
    updated_at: datetime = field(default_factory=now_utc)
    deleted_at: datetime | None = None
    messages: list[StoredMessage] = field(default_factory=list)

    next_sequence: int = 0
    session_facts: dict[str, ConversationSessionFact] = field(default_factory=dict)
    title: str = "新对话"
    title_seed_message_id: str | None = None
    # 短窗内已受理用户消息的原任务、原轮次由请求键或补答回执投影。
    task_inputs: dict[str, tuple[str, int]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ConversationOperationAdmission:
    """已受理内部作业创建会话所需的最小脱敏审计事实。"""

    audit_ref: str
    run_ref: str
    target_digest: str
    scenario_ref: str
    identity_source: IdentitySource
    principal_id: str
    auth_session_ref: str
    organization_context_ref: str
    original_deadline: datetime

    def __post_init__(self) -> None:
        """验证作业、候选、场景、原主体及截止身份，不接受凭据或权限快照。"""
        for field_name in ("audit_ref", "principal_id", "auth_session_ref", "organization_context_ref"):
            value = getattr(self, field_name)
            if type(value) is not str:
                raise ValueError("作业会话受理身份字段无效")
            validate_safe_reference_text(value, field_name)
        for field_name in ("run_ref", "scenario_ref"):
            require_uuidv7_v1(getattr(self, field_name), field_name=field_name)
        if (
            type(self.target_digest) is not str
            or len(self.target_digest) != 71
            or not self.target_digest.startswith("sha256:")
            or any(character not in "0123456789abcdef" for character in self.target_digest[7:])
        ):
            raise ValueError("作业会话受理目标摘要无效")
        identity_source: object = self.identity_source
        if type(identity_source) is not str or identity_source != "workbench":
            raise ValueError("作业会话受理认证来源无效")
        original_deadline: object = self.original_deadline
        if type(original_deadline) is not datetime:
            raise ValueError("作业会话受理原截止必须为 UTC")
        if original_deadline.tzinfo is None or original_deadline.utcoffset() != timedelta(0):
            raise ValueError("作业会话受理原截止必须为 UTC")


class ConversationStoreBackend(ConversationRecycleBackend, Protocol):
    """同步内存会话存储端口。

    职责:
        为确定性内存实现和契约测试定义完整的同步状态操作。

    边界:
        HTTP 应用请求链通过显式异步适配器消费每个完整内存方法；正式 PostgreSQL 仓储直接实现
        异步应用端口，不通过本同步契约执行数据库操作。

    实现约束:
        内存实现必须在同一个临界区完成需要原子的状态变更；应用服务只依赖
        ``AsyncConversationStorePort``。
    """

    def get_message(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        message_id: str,
    ) -> StoredMessage | None:
        """按当前可见会话和消息身份读取正文及任务轮次引用，应用在交付前重新授权。"""
        ...

    def get_pending_message_finalization(
        self, *, authorization_space_ref: str, conversation_id: str
    ) -> MessageFinalizationMetadata | None:
        """读取待采用消息的非正文身份；同会话先对账再受理新消息。"""

    def read_pending_message_finalization(self, metadata: MessageFinalizationMetadata) -> str | None:
        """核对原 ledger 身份后读取原计划；调用方在发布或交付正文前重新授权。"""

    def abandon_pending_message_finalization(self, metadata: MessageFinalizationMetadata) -> None:
        """原计划已不可发布时清除准备正文，保留原键的禁止重发结论。"""

    def add_conversation(
        self,
        conversation: StoredConversation,
        creation_audit: BusinessAuditRecord,
    ) -> None:
        """创建会话记录。

        参数:
            conversation（StoredConversation）表示需要保存的会话记录。
            creation_audit（BusinessAuditRecord）表示与会话在同一原子状态变更中保存的完整成功创建审计。

        返回:
            None: 本方法只负责写入会话存储。
        """

    def add_operation_conversation(
        self,
        conversation: StoredConversation,
        admission: ConversationOperationAdmission,
    ) -> None:
        """与已受理内部作业审计原子创建会话，不要求或伪造用户凭据审计。"""

    def append_business_audit(self, record: BusinessAuditRecord) -> None:
        """写入不依赖已存在会话对象的业务审计记录。

        参数:
            record（BusinessAuditRecord）表示授权门禁产生的完整脱敏审计记录。

        返回:
            None: 记录成功提交时不产生额外值。
        """

    def get_conversation_context(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        history_limit: int,
        include_task_inputs: bool = False,
    ) -> StoredConversationContext | None:
        """按可信 owner 与会话引用读取最近 ``history_limit`` 条消息的上下文。

        模型历史可按需读取已受理输入的原轮次。会话不可见时返回 ``None``，零条短窗仅取会话信息。
        """

    def recall_user_agreements(self, *, authorization_space_ref: str, conversation_id: str,
                               query: str) -> tuple[AgreementSource, ...]:
        """在可见会话上取得按原顺序排列的相关用户约定来源。"""

    def list_conversations_page(
        self,
        *,
        authorization_space_ref: str,
        limit: int,
        before_conversation_id: str | None,
        include_preview: bool = True,
    ) -> StoredConversationSummaryPage:
        """读取可信 owner 可见的至多 ``limit`` 个会话摘要，游标限定更早记录。

        ``include_preview`` 允许提取待授权的消息预览；关闭时仅取本人首问标题和导航元数据。
        游标不存在或不可读时抛出 ``ConversationServiceError``。
        """

    def message_feedback(self, *, authorization_space_ref: str, conversation_id: str,
                          message_id: str) -> FeedbackReference:
        """只读原消息的安全关联，缺失或跨账户引用按不可见处理。"""

    def latest_task_message(self, *, authorization_space_ref: str, conversation_id: str,
                            task_ref: str) -> str | None:
        """从完整会话关联定位同一任务最新卡片，不受消息展示分页影响。"""

    def list_messages_page(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        limit: int,
        before_message_id: str | None,
    ) -> StoredMessagePage:
        """按可信 owner 与会话引用读取至多 ``limit`` 条消息，游标限定更早消息。

        会话或游标不存在、不可见或不属于同一会话时抛出 ``ConversationServiceError``。
        """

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
            authorization_space_ref（str）表示可信 owner 标识，写入必须与会话引用同时限定。
            conversation_id（str）表示目标会话引用。
            message（StoredMessage）表示需要保存的用户消息摘要。
            operation（str | None）表示幂等操作名；为空时只写入用户消息。
            idempotency_key_ref（str | None）表示应用层按消息主体分区派生的内部幂等键；为空时不更新记录。
            request_hash（str | None）表示规范化请求体摘要；为空时不更新幂等记录。
            execution_ref（str）表示当前唯一且记录逻辑高水位仍早于截止点、有权绑定用户消息的执行引用。

        返回:
            None: 用户消息和幂等用户消息引用在同一存储提交边界内写入。
        """

    def read_message_submission(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
    ) -> MessageSubmission | None:
        """只读精确消息关联；缺失不证明原请求没有执行。"""

    def read_message_projection_recovery(
        self, *, authorization_space_ref: str, conversation_id: str, idempotency_key_ref: str,
    ) -> MessageProjectionRecovery | None:
        """只读原受理后未投影的消息身份；活动执行和已派发旧消息不可恢复投影。"""

    def prepare_message_projection_finalization(
        self, recovery: MessageProjectionRecovery, prepared_json: str,
    ) -> bool:
        """原身份与顺序 CAS 冻结投影计划，竞争者只能读取胜出的原计划。"""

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
            authorization_space_ref（str）表示可信 owner 标识，幂等键必须限定在该主体内。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名，当前消息入口固定为 `message_send`。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求体摘要。
            retention_seconds（int）表示过期记录保留秒数。
            execution_ref（str）表示本次预占或 stale takeover 的唯一执行引用。
            in_progress_ttl_seconds（int）表示接管从记录逻辑高水位取得的完整有效秒数；已有截止点不得缩短。

        返回:
            MessageIdempotencyReservation: 新预占、已完成复用、冲突或处理中状态。

        异常:
            ConversationServiceError: 会话不存在或不可读时抛出。
        """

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
            authorization_space_ref（str）表示可信 owner 标识，幂等读取必须限定在该主体内。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名，当前消息入口固定为 `message_send`。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求体摘要。
            retention_seconds（int）表示过期记录保留秒数。

        返回:
            MessageIdempotencyReservation | None: 已完成、冲突或处理中时返回状态；缺失或失败可重试时返回 `None`。

        异常:
            ConversationServiceError: 会话不存在或不可读时抛出。
        """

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
            authorization_space_ref（str）表示可信 owner 标识，最终提交必须与会话引用同时限定。
            conversation_id（str）表示目标会话引用。
            message（StoredMessage）表示需要保存的助手消息摘要。
            operation（str | None）表示幂等操作名；为空时不更新幂等记录。
            idempotency_key_ref（str | None）表示应用层按消息主体分区派生的内部幂等键；为空时不更新记录。
            request_hash（str | None）表示规范化请求体摘要；为空时不更新幂等记录。
            user_message_id（str | None）表示当前请求对应的用户消息引用；为空时不更新幂等记录。
            response（ConversationMessageData | None）表示可重放的成功响应数据；为空时不更新幂等记录。
            session_fact_updates（Sequence[ConversationSessionFact]）表示消息响应成功后应写入的会话事实。
            execution_ref（str）表示当前唯一且记录逻辑高水位仍早于截止点、允许提交幂等终态的执行引用。

        返回:
            None: 助手消息、会话事实和幂等完成状态在同一存储提交边界内写入。
        """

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
            authorization_space_ref（str）表示可信 owner 标识，失败终态必须限定在该主体内。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求体摘要。
            execution_ref（str）表示当前执行引用，仅匹配该引用时允许改写终态。

        返回:
            None: 当前处理中 execution 转为失败并保留请求哈希与用户消息；失权或已是终态时幂等无操作。
        """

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
        """以仍有效的 execution CAS 耐久登记原派发，提交未知时禁止外呼。"""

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
        """冻结最终安全计划；原记录不能被另一份内容覆盖。"""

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
        """以 CAS 方式续期当前消息幂等执行权。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求摘要。
            execution_ref（str）表示当前唯一执行引用。
            in_progress_ttl_seconds（int）表示从记录逻辑高水位续出的完整有效秒数；已有截止点不得缩短。

        返回:
            bool: execution ref、请求摘要和处理中状态匹配，且原有效期严格晚于记录逻辑高水位时返回 `True`。
        """


    def mark_conversation_deleted(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        deletion_audit: BusinessAuditRecord,
        deleted_at: datetime,
    ) -> datetime:
        """把会话标记为软删除。

        参数:
            authorization_space_ref（str）表示可信 owner 标识，删除必须与会话引用同时限定。
            conversation_id（str）表示目标会话引用。
            deletion_audit（BusinessAuditRecord）表示首次软删除必须原子保存的完整归因审计。
            deleted_at（datetime）表示服务端观测到的删除候选时间。

        返回:
            datetime: 不早于会话既有更新时间的首次有效删除时间；重复删除时返回该保存值。

        异常:
            ConversationServiceError: 会话不存在时抛出。
        """

    def upsert_session_fact(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        fact: ConversationSessionFact,
    ) -> None:
        """写入当前会话结构化事实。

        参数:
            authorization_space_ref（str）表示可信 owner 标识，事实写入必须限定在该主体内。
            conversation_id（str）表示目标会话引用。
            fact（ConversationSessionFact）表示需要新增或覆盖的会话级事实。

        返回:
            None: 本方法只更新当前会话范围内的事实记录。
        """


class AsyncConversationCreateCommandPort(Protocol):
    """异步会话创建命令端口。

    职责:
        只负责创建一条完整会话记录。

    边界:
        不承担查询、消息执行或幂等提交；正式实现使用原生异步事务，内存实现经完整方法适配。

    实现约束:
        会话创建及其审计必须原子完成；PostgreSQL 使用同一连接上的异步事务。
    """

    async def add_conversation(
        self,
        conversation: StoredConversation,
        creation_audit: BusinessAuditRecord,
    ) -> None:
        """异步创建会话。

        参数:
            conversation（StoredConversation）表示需要完整持久化的新会话记录。
            creation_audit（BusinessAuditRecord）表示必须与会话同工作单元提交的完整创建审计。
        """


class AsyncConversationOperationAdmissionPort(Protocol):
    """为内部已受理作业原子创建 PostgreSQL 会话及原身份审计；内存实现保留同一业务合同。"""

    async def add_operation_conversation(
        self,
        conversation: StoredConversation,
        admission: ConversationOperationAdmission,
    ) -> None:
        """在同一原生异步事务中提交会话主体及 operation admission；内存实现保持相同原子性。"""


class AsyncBusinessAuditPort(Protocol):
    """业务对象创建前拒绝事件使用的异步审计写入端口。

    职责:
        保存尚无会话对象可绑定的完整业务审计记录。

    边界:
        不创建、读取或修改会话；成功会话创建和删除使用各自原子命令端口写审计。
    """

    async def append_business_audit(self, record: BusinessAuditRecord) -> None:
        """异步写入一条独立业务审计记录。

        参数:
            record（BusinessAuditRecord）表示已脱敏且完成全字段归因的审计记录。
        """


class AsyncConversationQueryPort(Protocol):
    """异步会话查询端口。

    职责:
        提供 owner 限定的消息上下文、会话摘要和消息分页读取。

    边界:
        只读查询不得修改幂等或事实状态，也不得暴露数据库连接或内存存储细节。

    实现约束:
        查询始终同时限定 owner 与 conversation id；需要组合读取时，PostgreSQL 使用同一只读快照。
    """

    async def get_message(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        message_id: str,
    ) -> StoredMessage | None:
        """按当前可见会话和消息身份读取正文及任务轮次引用，应用在交付前重新授权。"""
        ...

    async def get_conversation_context(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        history_limit: int,
        include_task_inputs: bool = False,
    ) -> StoredConversationContext | None:
        """按可信 owner 与会话引用读取最近 ``history_limit`` 条消息的上下文。

        模型历史可按需读取已受理输入的原轮次。会话不可见时返回 ``None``，零条短窗仅取会话信息。
        """

    async def recall_user_agreements(self, *, authorization_space_ref: str, conversation_id: str,
                                    query: str) -> tuple[AgreementSource, ...]:
        """按原用户消息定位陈述，索引分批追平后才交付完整候选。"""

    async def list_conversations_page(
        self,
        *,
        authorization_space_ref: str,
        limit: int,
        before_conversation_id: str | None,
        include_preview: bool = True,
    ) -> StoredConversationSummaryPage:
        """读取可信 owner 可见的至多 ``limit`` 个会话摘要，游标限定更早记录。

        ``include_preview`` 允许提取待授权的消息预览；关闭时仅取本人首问标题和导航元数据。
        游标不存在或不可读时抛出 ``ConversationServiceError``。
        """

    async def message_feedback(self, *, authorization_space_ref: str, conversation_id: str,
                                message_id: str) -> FeedbackReference:
        """异步读取原消息安全引用，不加载消息正文或诊断日志。"""

    async def latest_task_message(self, *, authorization_space_ref: str, conversation_id: str,
                                  task_ref: str) -> str | None:
        """读取同一账户会话内任务的最新关联消息。"""

    async def list_messages_page(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        limit: int,
        before_message_id: str | None,
    ) -> StoredMessagePage:
        """按可信 owner 与会话引用读取至多 ``limit`` 条消息，游标限定更早消息。

        会话或游标不存在、不可见或不属于同一会话时抛出 ``ConversationServiceError``。
        """


class AsyncConversationUserMessageUnitOfWorkPort(Protocol):
    """用户消息与幂等绑定的异步事务端口。

    职责:
        原子追加唯一用户消息并把它绑定到当前幂等 execution。

    边界:
        不执行模型或工具调用，不提交助手消息和幂等终态。

    实现约束:
        后端必须在同一连接和事务中完成全部写入，并按 execution ref 与单调逻辑高水位执行严格有效期 CAS。

    安全不变量:
        用户消息追加和 execution 绑定必须在同一事务中提交，禁止拆成可部分成功的两个调用。
    """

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
        """异步原子追加用户消息并绑定幂等执行。

        参数:
            authorization_space_ref（str）表示服务端可信会话归属主体。
            conversation_id（str）表示目标会话引用。
            message（StoredMessage）表示待追加的唯一用户消息。
            operation（str | None）表示幂等操作名；为空时只追加消息。
            idempotency_key_ref（str | None）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str | None）表示规范化请求摘要。
            execution_ref（str）表示当前唯一且在裁决时仍未过期、有权绑定消息的执行引用。
        """


class AsyncConversationIdempotencyReservationPort(Protocol):
    """消息幂等预占与回放查询端口。

    职责:
        原子预占或接管 execution，并读取可回放、冲突或处理中状态。

    边界:
        本端口不追加消息，不提交助手终态。

    实现约束:
        预占、冲突裁决和 stale takeover 必须在一个原子事务中完成；接管续出的截止点不得早于已有值。
    """

    async def read_message_submission(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
    ) -> MessageSubmission | None:
        """异步读取原消息的状态与精确关联，不返回响应正文。"""

    async def read_message_projection_recovery(
        self, *, authorization_space_ref: str, conversation_id: str, idempotency_key_ref: str,
    ) -> MessageProjectionRecovery | None:
        """异步读取已受理但尚未形成冻结计划的原消息恢复身份。"""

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
        """异步预占幂等执行权。

        参数:
            authorization_space_ref（str）表示服务端可信会话归属主体。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求摘要。
            retention_seconds（int）表示终态记录保留秒数。
            execution_ref（str）表示本次预占或接管的执行引用。
            in_progress_ttl_seconds（int）表示接管从记录逻辑高水位取得的完整有效秒数。

        返回:
            MessageIdempotencyReservation: 返回预占、回放、冲突或处理中原子裁决。
        """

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
        """异步读取幂等记录。

        参数:
            authorization_space_ref（str）表示服务端可信会话归属主体。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求摘要。
            retention_seconds（int）表示终态记录保留秒数。

        返回:
            MessageIdempotencyReservation | None: 返回可判定状态；缺失或失败可重试时返回 ``None``。
        """


class AsyncConversationFinalizationUnitOfWorkPort(Protocol):
    """助手响应最终提交的异步事务端口。

    职责:
        原子提交助手消息、事实和幂等终态。

    边界:
        不重新执行上游调用，也不接受未绑定当前 execution 的延迟提交。

    实现约束:
        所有状态必须在同一连接和事务中写入，任一校验失败时整体回滚。

    安全不变量:
        助手消息、事实和幂等终态必须按 execution ref 与单调逻辑高水位对应的严格有效期
        在一个事务中完成 CAS。
    """

    async def prepare_message_projection_finalization(
        self, recovery: MessageProjectionRecovery, prepared_json: str,
    ) -> bool:
        """仅冻结原任务投影；不修改执行权、期限、派发记录或原用户消息。"""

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
        """在原有效执行权内冻结最终安全结果。"""

    async def get_pending_message_finalization(
        self, *, authorization_space_ref: str, conversation_id: str
    ) -> MessageFinalizationMetadata | None:
        """异步读取原待采用消息的非正文身份。"""

    async def read_pending_message_finalization(self, metadata: MessageFinalizationMetadata) -> str | None:
        """异步核对原 ledger 身份并读取原规范计划；发布或交付前仍须重新授权。"""

    async def abandon_pending_message_finalization(self, metadata: MessageFinalizationMetadata) -> None:
        """异步清除不能发布的原准备正文，不授权重发外呼。"""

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
        """异步原子提交助手消息、状态和幂等终态。

        参数:
            authorization_space_ref（str）表示服务端可信会话归属主体。
            conversation_id（str）表示目标会话引用。
            message（StoredMessage）表示待提交的助手消息。
            operation（str | None）表示需要完成的幂等操作名。
            idempotency_key_ref（str | None）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str | None）表示规范化请求摘要。
            user_message_id（str | None）表示本次执行绑定的用户消息引用。
            response（ConversationMessageData | None）表示后续可重放的公开响应。
            session_fact_updates（Sequence[ConversationSessionFact]）表示同批写入的会话事实。
            execution_ref（str）表示唯一且在裁决时仍未过期、允许提交终态的执行引用。
        """


class AsyncConversationIdempotencyLifecyclePort(Protocol):
    """消息幂等失败转换与心跳续权端口。

    职责:
        按原派发阶段结清失败或保留未知义务，或以 CAS 续期仍有效的执行权。

    边界:
        只允许匹配当前 execution ref 的处理中记录修改状态；旧执行或已有终态不得延长、刷新或覆盖新执行。

    实现约束:
        失败转换和心跳必须同时限定 owner、会话、请求摘要与 execution ref；wall clock 回拨时以记录内
        逻辑高水位裁决，续期不得缩短已有截止点。
    """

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
        """异步按原 execution 的派发阶段保留失败、未知或待采用结果。

        参数:
            authorization_space_ref（str）表示服务端可信会话归属主体。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求摘要。
            execution_ref（str）表示只允许改写自身记录的执行引用。
        """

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
        """异步确认原调用耐久登记；取消不得授权派发。"""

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
        """异步冻结最终计划，不重新取得外呼预算。"""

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
        """异步续期幂等执行权。

        参数:
            authorization_space_ref（str）表示服务端可信会话归属主体。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求摘要。
            execution_ref（str）表示声称持有记录的执行引用。
            in_progress_ttl_seconds（int）表示从记录逻辑高水位续出的完整有效秒数。

        返回:
            bool: 当前执行匹配记录且原有效期严格晚于记录逻辑高水位并完成不缩短截止点的 CAS 续期时
            返回 ``True``。
        """




class AsyncConversationDeleteCommandPort(Protocol):
    """owner 限定的异步会话软删除命令端口。

    职责:
        记录首次软删除时间并立即从默认读取中隐藏会话。

    边界:
        不执行七天后的物理清理，不泄露其他 owner 会话是否存在。

    实现约束:
        删除必须 owner-qualified 且保持幂等；首次有效删除时间不得早于会话既有更新时间，重复调用返回
        已保存的首次有效删除时间。
    """

    async def mark_conversation_deleted(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        deletion_audit: BusinessAuditRecord,
        deleted_at: datetime,
    ) -> datetime:
        """异步软删除 owner 限定会话。

        参数:
            authorization_space_ref（str）表示服务端可信会话归属主体。
            conversation_id（str）表示目标会话引用。
            deletion_audit（BusinessAuditRecord）表示首次删除必须原子持久化的完整业务审计。
            deleted_at（datetime）表示服务端生成的删除候选时间。

        返回:
            datetime: 返回不早于既有会话更新时间的首次有效软删除时间，重复删除保持不变。
        """


class AsyncConversationFactsPort(Protocol):
    """owner 限定的异步会话结构化事实写入端口。

    职责:
        在单个会话范围新增或覆盖结构化事实。

    边界:
        不把事实扩散到其他 owner 或会话，也不替代最终消息事务中的批量事实提交。

    实现约束:
        写入必须同时限定 owner 与 conversation id，并保持事实键级幂等。
    """

    async def upsert_session_fact(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        fact: ConversationSessionFact,
    ) -> None:
        """异步写入 owner 限定的会话事实。

        参数:
            authorization_space_ref（str）表示服务端可信会话归属主体。
            conversation_id（str）表示目标会话引用。
            fact（ConversationSessionFact）表示需要新增或覆盖的结构化事实。
        """


class AsyncConversationCommandPort(
    AsyncConversationCreateCommandPort,
    AsyncConversationDeleteCommandPort,
    AsyncBusinessAuditPort,
    Protocol,
):
    """组合会话创建与软删除命令。

    职责:
        为需要完整生命周期命令的用例提供一个窄组合类型。

    边界:
        不包含消息事务、查询或事实能力。

    实现约束:
        实现必须同时满足创建与删除两个子 Protocol 的安全不变量。
    """


class AsyncConversationUnitOfWorkPort(
    AsyncConversationUserMessageUnitOfWorkPort,
    AsyncConversationFinalizationUnitOfWorkPort,
    Protocol,
):
    """组合两种必须保持原子性的消息事务端口。

    职责:
        聚合用户消息绑定与助手最终提交两个事务能力。

    边界:
        不包含分页查询或独立维护操作。

    实现约束:
        每个工作单元均保持独立原子边界；PostgreSQL 在同一异步连接中完成校验、写入与提交。
    """


class AsyncConversationIdempotencyPort(
    AsyncConversationIdempotencyReservationPort,
    AsyncConversationIdempotencyLifecyclePort,
    Protocol,
):
    """组合消息幂等预占、回放、失败和心跳续权能力。

    职责:
        为执行协调器提供完整的幂等生命周期状态操作。

    边界:
        不追加用户或助手消息，不直接占用请求治理租约。

    实现约束:
        所有状态变更必须 owner-qualified，并以 execution ref 防止旧执行提交。
    """


class AsyncConversationStorePort(
    AsyncConversationRecyclePort,
    AsyncConversationQueryPort,
    AsyncConversationCommandPort,
    AsyncConversationUnitOfWorkPort,
    AsyncConversationIdempotencyPort,
    AsyncConversationFactsPort,
    Protocol,
):
    """会话用例所需窄异步端口的组合契约。

    职责:
        只为需要完整会话能力的 facade 聚合查询、命令、事务、幂等和事实子端口。

    边界:
        该组合只用于需要完整会话能力的 facade；子用例应优先声明最窄端口。同步内存实现通过
        基础设施适配器逐个完整方法转换，禁止在应用层暴露线程池或同步方法。

    实现约束:
        正式 PostgreSQL 实现直接使用异步连接池和事务，不经过阻塞 runner；内存适配器保持相同业务合同。
    """
