"""会话 owner 查询用例、公开投影、稳定排序和历史摘要规则。

查询用例接收请求入口唯一解析的可信上下文，通过异步窄端口执行 owner 限定读取；下方纯投影函数
继续保证内存与 PostgreSQL Store 共享同一展示语义。本模块不写会话、不调用工具、模型或具体数据库。
"""

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Final, Protocol

from app.application.conversation.contracts import (
    AsyncConversationQueryPort,
    StoredMessage,
)
from app.application.conversation.errors import ConversationServiceError, conversation_not_found_error
from app.application.conversation.finalization import PUBLIC_ANSWER_BLOCKED_TEXT, prepare_public_assistant_text
from app.application.conversation.limits import ConversationServiceLimits, ensure_window_limit
from app.application.tasks.policy import TASK_POLICY
from app.policies.assistant_output import validate_public_assistant_content_security
from app.schemas.context import TrustedContext
from app.schemas.conversation import (
    ConversationDetailData,
    ConversationListData,
    ConversationMessageDisplay,
    ConversationMessageHistoryItem,
    ConversationSummaryData,
    MessageFinishReason,
    MessageRefSummary,
    MessageRole,
    QuestionReplyReference,
)
from app.schemas.feedback import FeedbackReference
from app.schemas.limits import (
    CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT,
    CONVERSATION_LIST_DEFAULT_LIMIT,
)
from app.schemas.response import ErrorCode

HISTORY_PREVIEW_MAX_LENGTH: Final[int] = 80
_HISTORY_PREVIEW_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_HISTORY_PREVIEW_READABLE_RE = re.compile(r"[^\W_]", re.UNICODE)
_HISTORY_PREVIEW_EDGE_DECORATORS = " \t\r\n-_=*|·•─━—–~`"


class StoredMessageView(Protocol):
    """查询投影所需的最小消息只读视图。

    职责:
        提供详情、历史和摘要投影需要的公开消息字段。

    边界:
        不暴露 owner、幂等执行状态、内部上下文或原始上游载荷。

    实现约束:
        属性读取必须无 I/O；助手正文必须允许 finalizer 再次安全复核。
    """

    @property
    def reply_to_question(self) -> QuestionReplyReference | None:
        """返回原受理回执确认的问题关联，不包含问题正文。"""

    @property
    def message_id(self) -> str:
        """返回消息引用。

        返回:
            str: 当前授权空间内的消息安全引用。
        """

    @property
    def role(self) -> MessageRole:
        """返回消息发言方。

        返回:
            MessageRole: 消息在公开会话流中的角色枚举。
        """

    @property
    def created_at(self) -> datetime:
        """返回消息创建时间。

        返回:
            datetime: 带时区的消息创建时刻。
        """

    @property
    def finish_reason(self) -> MessageFinishReason:
        """返回公开结束原因。

        返回:
            MessageFinishReason: 公开消息结束原因。
        """

    @property
    def citation_count(self) -> int:
        """返回公开引用数量。

        返回:
            int: 消息关联且允许公开的引用条目数。
        """

    @property
    def task_count(self) -> int:
        """返回公开任务数量。

        返回:
            int: 消息关联且允许公开的任务条目数。
        """

    @property
    def content_text(self) -> str | None:
        """返回持久化公开正文。

        返回:
            str | None: 可公开正文；仅含结构化展示时为空。
        """

    @property
    def display(self) -> ConversationMessageDisplay:
        """返回可恢复展示卡片。

        返回:
            ConversationMessageDisplay: 已持久化并可重新投影的公开展示结构。
        """


class StoredConversationView(Protocol):
    """详情投影所需的最小会话只读视图。

    职责:
        提供 owner 已验证会话的公开引用、快照摘要和审计引用。

    边界:
        不提供 owner、软删除状态、事实或诊断日志集合。

    实现约束:
        调用本协议前必须由用例完成 owner 可见性检查，属性读取不得产生 I/O。
    """

    @property
    def conversation_id(self) -> str:
        """返回会话引用。

        返回:
            str: 已通过授权空间过滤的会话安全引用。
        """

    @property
    def context_snapshot_ref(self) -> str:
        """返回上下文快照引用。

        返回:
            str: 创建会话时绑定的上下文快照安全引用。
        """

    @property
    def context_snapshot_hash(self) -> str:
        """返回上下文快照摘要。

        返回:
            str: 用于差异审计而不公开快照内容的稳定摘要。
        """

    @property
    def audit_ref(self) -> str:
        """返回创建审计引用。

        返回:
            str: 与会话创建事实关联的脱敏审计引用。
        """


class StoredConversationSummaryView(Protocol):
    """稳定分页排序所需的最小摘要视图。

    职责:
        提供更新时间、创建时间和会话引用组成的稳定排序键。

    边界:
        不读取 Store、不判断分页游标，也不包含正文或 owner。

    实现约束:
        三个属性必须来自同一不可变查询快照，避免排序期间状态漂移。
    """

    @property
    def updated_at(self) -> datetime:
        """返回最近更新时间。

        返回:
            datetime: 用于稳定倒序分页的带时区更新时间。
        """

    @property
    def created_at(self) -> datetime:
        """返回创建时间。

        返回:
            datetime: 用于相同更新时间下稳定排序的带时区创建时刻。
        """

    @property
    def conversation_id(self) -> str:
        """返回会话引用。

        返回:
            str: 用于完成分页排序键的会话安全引用。
        """


class ConversationQueryService:
    """执行 owner 限定的会话详情、历史查询。

    职责:
        校验查询窗口，使用可信 owner 读取会话数据，并转换为不含 owner 与内部状态的公开 Schema。

    边界:
        不解析可信上下文，不创建或删除会话，不修改事实或幂等。

    安全不变量:
        每个 Store 调用都显式传入 ``authorization_space_ref``；不存在、已删除和跨 owner 状态统一为 404。
    """

    def __init__(
        self,
        query_store: AsyncConversationQueryPort,
        limits: ConversationServiceLimits,
        *,
        authorize_projection: (
            Callable[[TrustedContext, str, ConversationMessageDisplay], Awaitable[None]] | None
        ) = None,
        read_task_message: Callable[[TrustedContext, str, StoredMessage], Awaitable[StoredMessage]] | None = None,
    ) -> None:
        """保存只读端口和统一窗口上限。

        参数:
            query_store（AsyncConversationQueryPort）表示会话、摘要与消息分页查询端口。
            limits（ConversationServiceLimits）表示详情和列表窗口的运行时上限。
        """

        self._query_store = query_store
        self._limits = limits
        self._authorize_projection = authorize_projection
        self._read_task_message = read_task_message

    async def _read_message(self, context: TrustedContext, conversation_id: str,
                            message: StoredMessage) -> StoredMessage:
        """有任务服务时授权读取原轮结果；普通会话只执行现有公开校验。"""
        if self._read_task_message is not None:
            return await self._read_task_message(context, conversation_id, message)
        await self._authorize(context, conversation_id, message.display)
        return message

    async def _authorize(self, context: TrustedContext, conversation_id: str,
                         display: ConversationMessageDisplay) -> None:
        """正文投影先核当前来源权限，存储的公开文本不等于永久读取许可。"""
        if self._authorize_projection is not None:
            await self._authorize_projection(context, conversation_id, display)

    async def message_feedback(self, conversation_id: str, message_id: str, *,
                                trusted_context: TrustedContext) -> FeedbackReference:
        """只核消息归属；来源撤权不妨碍反馈定位，也不授予任何正文许可。"""
        return await self._query_store.message_feedback(
            authorization_space_ref=trusted_context.authorization_space_ref,
            conversation_id=conversation_id, message_id=message_id)

    async def latest_task_message(self, conversation_id: str, task_ref: str, *,
                                  trusted_context: TrustedContext) -> str | None:
        """安全关联不授予正文权限；只消费入口认证的原账户归属。"""
        return await self._query_store.latest_task_message(
            authorization_space_ref=trusted_context.authorization_space_ref,
            conversation_id=conversation_id, task_ref=task_ref)

    async def message_task_round(
        self, conversation_id: str, message_id: str, *, trusted_context: TrustedContext
    ) -> tuple[str, int] | None:
        """核验消息的访问权限后，从首张关联完整的任务卡片中读取任务标识和轮次。

        消息未关联任务轮次时返回 None。重试可能已开启新一轮，读取原消息引用时仍以卡片为准。
        """
        message = await self._query_store.get_message(
            authorization_space_ref=trusted_context.authorization_space_ref,
            conversation_id=conversation_id,
            message_id=message_id,
        )
        if message is None:
            raise conversation_not_found_error()
        await self._authorize(trusted_context, conversation_id, message.display)
        return next(
            (
                (card.task_ref, card.task_round_number)
                for card in message.display.cards
                if card.task_ref is not None and card.task_round_number is not None
            ),
            None,
        )

    async def get(
        self,
        conversation_id: str,
        *,
        trusted_context: TrustedContext,
        message_limit: int = CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT,
        before_message_id: str | None = None,
        unavailable_placeholders: bool = False,
    ) -> ConversationDetailData:
        """读取当前可信主体可见的会话详情窗口。

        参数:
            conversation_id（str）表示目标会话脱敏引用。
            trusted_context（TrustedContext）表示请求入口唯一解析的可信主体上下文。
            message_limit（int）表示本次最多返回的可恢复消息数量。
            before_message_id（str | None）用于读取指定消息之前的历史，仅限当前用户的会话。
            unavailable_placeholders（bool）控制单条回答因权限不足或任务不存在而无法读取时的处理方式。
                为 True 时用提示替换正文，清空引用数和任务卡。为 False 时向调用方报告错误。

        返回:
            ConversationDetailData: 会话和当前页的可见消息，不包含内部归属信息或幂等记录。

        异常:
            ConversationServiceError: 窗口非法、会话不可见或消息游标不可读时抛出。
        """

        ensure_window_limit(message_limit, "message_limit", self._limits.conversation_detail_max_message_limit)
        authorization_space_ref = trusted_context.authorization_space_ref
        context = await self._query_store.get_conversation_context(
            authorization_space_ref=authorization_space_ref,
            conversation_id=conversation_id,
            history_limit=0,
        )
        if context is None:
            raise conversation_not_found_error()
        message_page = await self._query_store.list_messages_page(
            authorization_space_ref=authorization_space_ref,
            conversation_id=conversation_id,
            limit=message_limit,
            before_message_id=before_message_id,
        )
        # 工作台恢复历史时逐条标记不可用回答；绝不回退到未经当前授权的持久正文。
        messages = []
        for message in message_page.items:
            try:
                message = await self._read_message(trusted_context, conversation_id, message)
            except ConversationServiceError as error:
                if not unavailable_placeholders or error.code not in {
                    ErrorCode.PERMISSION_DENIED,
                    ErrorCode.TASK_NOT_FOUND,
                }:
                    raise
                message = replace(
                    message,
                    content_text="该回答的资料权限已变更或结果已清理，当前不可用。可以重新提问。",
                    content_hash=None,
                    citation_count=0,
                    task_count=0,
                    finish_reason=MessageFinishReason.CONTENT_FILTERED,
                    display=ConversationMessageDisplay(),
                )
            messages.append(message)
        return conversation_detail(
            context.conversation,
            messages,
            messages_has_more=message_page.has_more,
            next_before_message_id=message_page.next_before_message_id,
            message_limit=message_limit,
        )

    async def list_conversations(
        self,
        *,
        trusted_context: TrustedContext,
        limit: int = CONVERSATION_LIST_DEFAULT_LIMIT,
        before_conversation_id: str | None = None,
        include_preview: bool = True,
    ) -> ConversationListData:
        """读取当前可信主体的会话摘要窗口。

        参数:
            trusted_context（TrustedContext）表示请求入口唯一解析的可信主体上下文。
            limit（int）表示本次最多返回的会话摘要数量。
            before_conversation_id（str | None）表示继续读取更早摘要的 owner 限定游标。
            include_preview（bool）表示是否交付实时授权的消息预览；关闭时只返回本人首问标题和导航元数据。

        返回:
            ConversationListData: 按 Store 稳定顺序返回的公开摘要与下一页游标。

        异常:
            ConversationServiceError: 窗口非法或游标不属于当前 owner 时抛出。
        """

        ensure_window_limit(limit, "limit", self._limits.conversation_list_max_limit)
        page = await self._query_store.list_conversations_page(
            authorization_space_ref=trusted_context.authorization_space_ref,
            limit=limit,
            before_conversation_id=before_conversation_id,
            include_preview=False,
        )
        if not include_preview:
            return ConversationListData(
                conversations=[ConversationSummaryData(
                    conversation_id=item.conversation_id, created_at=item.created_at, updated_at=item.updated_at,
                    message_count=item.message_count, last_message_preview="", title=item.title,
                ) for item in page.items],
                has_more=page.has_more, next_before_conversation_id=page.next_before_conversation_id, limit=limit,
            )
        summaries = []
        for item in page.items:
            context = await self._query_store.get_conversation_context(
                authorization_space_ref=trusted_context.authorization_space_ref,
                conversation_id=item.conversation_id, history_limit=TASK_POLICY.history_messages)
            if context is None:
                continue
            preview, title = "", context.conversation.title
            try:
                for message in reversed(context.conversation.messages):
                    message = await self._read_message(trusted_context, item.conversation_id, message)
                    candidate = normalize_conversation_message_history_preview_text(
                        role=message.role, content_text=message.content_text, finish_reason=message.finish_reason)
                    if candidate:
                        preview = candidate
                        break
            except ConversationServiceError as error:
                if error.code not in {ErrorCode.PERMISSION_DENIED, ErrorCode.TASK_NOT_FOUND}:
                    raise
                preview, title = "", "资料不可访问"
            summaries.append(ConversationSummaryData(
                conversation_id=item.conversation_id, created_at=item.created_at, updated_at=item.updated_at,
                message_count=item.message_count, last_message_preview=preview, title=title))
        return ConversationListData(
            conversations=summaries,
            has_more=page.has_more,
            next_before_conversation_id=page.next_before_conversation_id,
            limit=limit,
        )



def normalize_conversation_history_preview_text(message_text: str | None) -> str:
    """把单条公开消息整理为可读的单行摘要候选。

    参数:
        message_text（str | None）表示用户可见消息正文。

    返回:
        str: 控制字符替为空格并折叠空白后的文本；纯装饰符或标点返回空字符串。
    """

    if message_text is None:
        return ""
    readable_lines = [
        line
        for line in (_normalize_history_preview_line(raw_line) for raw_line in message_text.splitlines())
        if _is_readable_history_preview_line(line)
    ]
    if not readable_lines:
        normalized = _normalize_history_preview_line(message_text)
        if not _is_readable_history_preview_line(normalized):
            return ""
        readable_lines = [normalized]
    return " ".join(readable_lines).strip()


def normalize_conversation_message_history_preview_text(
    *, role: MessageRole, content_text: str | None, finish_reason: MessageFinishReason
) -> str:
    """把消息视图投影为历史列表摘要候选。

    参数:
        role（MessageRole）表示消息发言方。
        content_text（str | None）表示持久化公开正文。
        finish_reason（MessageFinishReason）表示公开结束原因。

    返回:
        str: 助手正文及整理后的纯文本摘要经安全校验，最多 80 字符；不可读时为空字符串。
    """

    if role is MessageRole.ASSISTANT and content_text:
        content_text = prepare_public_assistant_text(content_text, finish_reason).text
    preview = normalize_conversation_history_preview_text(content_text)[:HISTORY_PREVIEW_MAX_LENGTH]
    if role is MessageRole.ASSISTANT and preview and preview != content_text:
        try:
            validate_public_assistant_content_security(preview, "last_message_preview")
        except ValueError:
            return PUBLIC_ANSWER_BLOCKED_TEXT[:HISTORY_PREVIEW_MAX_LENGTH]
    return preview


def conversation_summary_sort_key(item: StoredConversationSummaryView) -> tuple[datetime, datetime, str]:
    """生成与 PostgreSQL 历史分页一致的稳定排序键。

    参数:
        item（StoredConversationSummaryView）表示待排序摘要。

    返回:
        tuple[datetime, datetime, str]: 更新时间、创建时间、会话引用组成的排序键。
    """

    return item.updated_at, item.created_at, item.conversation_id


def conversation_detail(
    conversation: StoredConversationView,
    messages: Sequence[StoredMessageView],
    *,
    messages_has_more: bool,
    next_before_message_id: str | None,
    message_limit: int,
) -> ConversationDetailData:
    """把 owner 已验证的会话和消息窗口转换为公开详情。

    参数:
        conversation（StoredConversationView）表示当前 owner 可见的会话只读视图。
        messages（Sequence[StoredMessageView]）表示当前窗口内按时间正序排列的消息。
        messages_has_more（bool）表示窗口前方是否还有更早消息。
        next_before_message_id（str | None）表示继续向前分页的游标。
        message_limit（int）表示当前窗口上限。

    返回:
        ConversationDetailData: 不含 owner、内部状态或原始上游数据的公开详情。
    """

    message_refs: list[MessageRefSummary] = []
    history_messages: list[ConversationMessageHistoryItem] = []
    for message in messages:
        public_text = message.content_text or ""
        public_finish_reason = message.finish_reason
        if message.role is MessageRole.ASSISTANT and public_text:
            projection = prepare_public_assistant_text(public_text, message.finish_reason)
            public_text = projection.text
            public_finish_reason = projection.finish_reason
        message_refs.append(
            MessageRefSummary(
                message_id=message.message_id,
                role=message.role,
                created_at=message.created_at,
                finish_reason=public_finish_reason,
                citation_count=message.citation_count,
                task_count=message.task_count,
            )
        )
        history_messages.append(
            ConversationMessageHistoryItem(
                message_id=message.message_id,
                role=message.role,
                created_at=message.created_at,
                finish_reason=public_finish_reason,
                citation_count=message.citation_count,
                task_count=message.task_count,
                text=public_text,
                display=message.display,
                reply_to_question=message.reply_to_question,
            )
        )
    return ConversationDetailData(
        conversation_id=conversation.conversation_id,
        context_snapshot_ref=conversation.context_snapshot_ref,
        context_snapshot_hash=conversation.context_snapshot_hash,
        message_refs=message_refs,
        messages=history_messages,
        audit_ref=conversation.audit_ref,
        messages_has_more=messages_has_more,
        next_before_message_id=next_before_message_id,
        message_limit=message_limit,
    )


def last_message_preview(messages: Sequence[StoredMessageView]) -> str:
    """提取最近一条可读消息摘要。

    参数:
        messages（Sequence[StoredMessageView]）表示按时间正序排列的消息视图。

    返回:
        str: 最近可读摘要；没有可读正文时为空字符串。
    """

    for message in reversed(messages):
        preview = normalize_conversation_message_history_preview_text(
            role=message.role,
            content_text=message.content_text,
            finish_reason=message.finish_reason,
        )
        if preview:
            return preview
    return ""


def _normalize_history_preview_line(raw_line: str) -> str:
    """把控制字符替为空格并折叠单行摘要空白。

    参数:
        raw_line（str）表示一行候选公开文本。

    返回:
        str: 去除边界装饰符后的单行文本。
    """

    spaced = _HISTORY_PREVIEW_CONTROL_RE.sub(" ", raw_line)
    collapsed = " ".join(spaced.split())
    return collapsed.strip(_HISTORY_PREVIEW_EDGE_DECORATORS)


def _is_readable_history_preview_line(line: str) -> bool:
    """判断摘要候选是否至少含一个 Unicode 字母或数字。

    参数:
        line（str）表示已标准化候选行。

    返回:
        bool: 含可读字母或数字时为 ``True``，纯标点与分隔符为 ``False``。
    """

    return bool(_HISTORY_PREVIEW_READABLE_RE.search(line))
