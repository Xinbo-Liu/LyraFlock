"""会话创建摘要、任务受理回执与消息终态的事务提交器。

消息流提交固定受理提示和任务轮次引用，纯函数负责公开文本安全投影与摘要。
``AssistantResponseFinalizer`` 通过窄事务端口原子提交消息、事实和幂等终态。
任务自然回答、原文引用和结构化结果由应用任务层验证与保存，通过任务结果用例重新授权读取。
"""

from __future__ import annotations

import asyncio
import json
from base64 import urlsafe_b64encode
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Final

from app.application.conversation.contracts import (
    AsyncConversationFinalizationUnitOfWorkPort,
    MessageFinalizationMetadata,
    MessageProjectionRecovery,
    StoredMessage,
)
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.idempotency import (
    MESSAGE_SEND_IDEMPOTENCY_OPERATION,
    message_idempotency_completion_required,
)
from app.application.conversation.message_finalization import (
    PreparedMessageFinalization,
)
from app.application.conversation.session_facts import ConversationSessionFact
from app.policies.assistant_output import validate_public_assistant_markdown_security
from app.schemas.common import now_utc
from app.schemas.context import TrustedContext
from app.schemas.conversation import (
    ConversationMessageData,
    ConversationMessageDisplay,
    MessageFinishReason,
    MessageRole,
)
from app.schemas.limits import enforce_public_answer_text_limit
from app.schemas.response import ErrorCode
from app.schemas.window import ConversationCreateRequest

PUBLIC_ANSWER_BLOCKED_TEXT: Final[str] = (
    "当前回答包含不能公开的内部或环境信息，已被拦截；请换一种问法或补充业务上下文后重试。"
)


@dataclass(frozen=True)
class PublicAssistantText:
    """经过统一出口治理的助手文本投影。

    字段:
        text（str）表示可进入公开响应和持久化历史的文本。
        finish_reason（MessageFinishReason）表示与最终文本一致的结束原因。
    """

    text: str
    finish_reason: MessageFinishReason


@dataclass(frozen=True, slots=True)
class AssistantResponsePlan:
    """上游业务流交给唯一 finalizer 的候选助手响应计划。

    字段:
        answer_text（str）表示尚未通过最终公开出口复核的候选回答。
        citation_count（int）表示已准入且可公开计数的引用数量。
        tool_calls（tuple[str, ...]）表示只用于公开任务计数的脱敏工具调用引用。
        display（ConversationMessageDisplay）表示前端可恢复展示模型。
        finish_reason（MessageFinishReason）表示候选业务流的结束原因。
        session_fact_updates（tuple[ConversationSessionFact, ...]）表示与助手响应原子提交的会话事实。
    """

    answer_text: str
    citation_count: int = 0
    tool_calls: tuple[str, ...] = ()
    display: ConversationMessageDisplay = field(default_factory=ConversationMessageDisplay)
    finish_reason: MessageFinishReason = MessageFinishReason.COMPLETED

    session_fact_updates: tuple[ConversationSessionFact, ...] = ()


@dataclass(slots=True)
class DurableMessageCommitReceipt:
    """在请求内传递已确认原子提交的公开响应。

    职责:
        最终提交工作单元正常结束后记录响应；消息协调器在执行任务结束后读取，
        避免请求取消覆盖已经确认的提交结果。

    边界:
        仅存在于单次内部调用链，不持久化、不跨请求复用，也不改变公开幂等语义。

    字段:
        response（ConversationMessageData | None）表示已确认原子提交的公开响应；未获确认时为空，
            空值不能证明事务未提交。
    """

    response: ConversationMessageData | None = field(default=None, init=False)

    def record(self, response: ConversationMessageData) -> None:
        """记录 Store 已确认提交的唯一公开响应。

        参数:
            response（ConversationMessageData）表示与助手消息、事实和可选幂等终态同批
                提交的公开结果。

        异常:
            RuntimeError: 同一收据被重复用于不同提交时抛出，避免把其他事务结果交给当前协调器。
        """

        if self.response is not None and self.response != response:
            raise RuntimeError("消息提交收据不能记录不同响应")
        self.response = response


class AssistantResponseFinalizer:
    """唯一提交助手消息、事实与幂等终态的应用服务。

    职责:
        对所有业务流候选文本执行统一安全过滤，创建助手消息及其公开回执，并通过一个 Store 工作单元原子提交。

    边界:
        不调用工具、知识查询或模型，不决定业务回答，也不提前写事实或幂等终态。

    事务与安全不变量:
        公开响应、持久化消息与公开回执 使用同一个过滤后文本；带幂等上下文时所有终态按 execution ref
        在同一事务 CAS 完成，旧 execution 不得提交任何助手结果。Store 工作单元一旦开始，即使等待者
        取消也必须收口；成功结果通过请求内收据交给协调器，且不依赖公开幂等键是否存在。
    """

    def __init__(
        self,
        store: AsyncConversationFinalizationUnitOfWorkPort,
        new_ref: Callable[[str], str],
        *,
        authorize_projection: Callable[[str, str, ConversationMessageDisplay], Awaitable[None]] | None = None,
    ) -> None:
        """保存最终事务端口和脱敏引用生成函数。

        参数:
            store（AsyncConversationFinalizationUnitOfWorkPort）表示助手终态原子提交端口。
            new_ref（Callable[[str], str]）表示按内部稳定前缀生成不可预测引用的函数。
        """

        self._store = store
        self._new_ref = new_ref
        self._authorize_projection = authorize_projection

    async def _authorize(self, owner: str, conversation_id: str, display: ConversationMessageDisplay) -> None:
        """最终提交及冻结计划恢复均重新核本次来源权限，普通消息无需任务授权。"""
        if self._authorize_projection is not None:
            await self._authorize_projection(owner, conversation_id, display)


    def _response_parts(
        self, conversation_id: str, trace_id: str, plan: AssistantResponsePlan,
    ) -> tuple[StoredMessage, ConversationMessageData]:
        """普通提交和原任务投影恢复共用相同公开文本、消息构造。"""
        public_answer = prepare_public_assistant_text(plan.answer_text, plan.finish_reason)
        assistant_message_id = self._new_ref("msg")
        assistant_message = StoredMessage(
            message_id=assistant_message_id,
            role=MessageRole.ASSISTANT,
            created_at=now_utc(),
            finish_reason=public_answer.finish_reason,
            citation_count=plan.citation_count,
            task_count=len(plan.tool_calls),
            content_hash=content_hash(public_answer.text),
            content_text=public_answer.text,
            display=plan.display,
            trace_id=trace_id,
        )
        response = ConversationMessageData(
            conversation_id=conversation_id,
            message_id=assistant_message_id,
            answer=public_answer.text,
            finish_reason=public_answer.finish_reason,
            display=plan.display,
        )
        return assistant_message, response

    async def commit(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        trace_id: str,
        plan: AssistantResponsePlan,
        execution_ref: str,
        user_message_id: str | None = None,
        idempotency_key_ref: str | None = None,
        idempotency_request_hash: str | None = None,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        expected_next_sequence: int | None = None,
    ) -> ConversationMessageData:
        """安全复核并原子提交一份助手响应计划。

        参数:
            authorization_space_ref（str）表示本次请求可信主体引用，Store 必须以 keyword-only 条件限定。
            conversation_id（str）表示目标会话脱敏引用。
            trace_id（str）表示当前服务端请求关联标识。
            plan（AssistantResponsePlan）表示会话用例准备的候选响应计划；任务受理时包含固定提示和原轮次引用。
            execution_ref（str）表示唯一有权完成当前幂等记录和助手终态的执行引用。
            user_message_id（str | None）表示当前 execution 已绑定的唯一用户消息引用。
            idempotency_key_ref（str | None）表示已绑定消息主体分区的内部幂等键；为空时按非幂等请求提交。
            idempotency_request_hash（str | None）表示规范化请求摘要；必须与幂等引用成对存在。
            commit_receipt（DurableMessageCommitReceipt | None）表示可选的请求内 durable 结果收据；只在
                Store 工作单元确认成功后写入，供外层在取消收口后裁决真实提交结果。
            expected_next_sequence（int | None）表示受理上下文的原会话序号；幂等提交必须明确提供。

        返回:
            ConversationMessageData: 与持久化正文、结束原因和展示模型完全一致的公开响应。

        异常:
            ConversationServiceError: 幂等参数不完整、execution 已转移、容量不足或原子事务失败时抛出。
            asyncio.CancelledError: 等待者取消时先收口 Store 工作单元；提交成功则写入请求内收据，再传播
                最先到达的取消。

        副作用:
            在一个 Store 工作单元内写入助手消息、会话事实和可选幂等完成态。
        """

        await self._authorize(authorization_space_ref, conversation_id, plan.display)
        assistant_message, response = self._response_parts(conversation_id, trace_id, plan)
        idempotency_context_present = idempotency_key_ref is not None or idempotency_request_hash is not None
        complete_idempotency = message_idempotency_completion_required(
            operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION if idempotency_context_present else None,
            idempotency_key_ref=idempotency_key_ref,
            request_hash=idempotency_request_hash,
            user_message_id=user_message_id if idempotency_context_present else None,
            response=response if idempotency_context_present else None,
        )
        if commit_receipt is not None and not isinstance(
            commit_receipt,
            DurableMessageCommitReceipt,
        ):
            raise TypeError("commit_receipt 必须是 DurableMessageCommitReceipt")
        if commit_receipt is not None and commit_receipt.response is not None:
            raise RuntimeError("commit_receipt 不得跨 final transaction 复用")
        prepared_json = None
        if complete_idempotency:
            if (
                type(expected_next_sequence) is not int
                or expected_next_sequence < 0
                or user_message_id is None
                or idempotency_key_ref is None
                or idempotency_request_hash is None
            ):
                raise RuntimeError("消息最终计划缺少原受理上下文")
            prepared = PreparedMessageFinalization(
                MessageFinalizationMetadata(
                    authorization_space_ref,
                    conversation_id,
                    idempotency_key_ref,
                    idempotency_request_hash,
                    execution_ref,
                    user_message_id,
                    expected_next_sequence,
                    assistant_message.message_id,
                    "",
                ),
                assistant_message,
                response,
                tuple(plan.session_fact_updates),
            ).seal()
            prepared_json = prepared.canonical_json()
            await self._store.prepare_message_finalization(
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=idempotency_request_hash,
                execution_ref=execution_ref,
                prepared_json=prepared_json,
            )

        async def submit() -> None:
            await self._store.append_assistant_message_and_complete_idempotency(
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                message=assistant_message,

                operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION if complete_idempotency else None,
                idempotency_key_ref=idempotency_key_ref if complete_idempotency else None,
                request_hash=idempotency_request_hash if complete_idempotency else None,
                user_message_id=user_message_id if complete_idempotency else None,
                response=response if complete_idempotency else None,
                session_fact_updates=plan.session_fact_updates,
                execution_ref=execution_ref,
                prepared_finalization_json=prepared_json,
            )

        submission = submit()
        try:
            commit_task = asyncio.create_task(submission)
        except BaseException:
            submission.close()
            raise
        cancellation: asyncio.CancelledError | None = None
        while not commit_task.done():
            try:
                # 最终提交是不可拆分的事务；shield 保留存储适配器的真实结果，
                # 避免父任务取消后只收到延后传播的 CancelledError。
                await asyncio.shield(commit_task)
            except asyncio.CancelledError as error:
                if cancellation is None:
                    cancellation = error
            except BaseException:
                break
        if cancellation is not None:
            try:
                commit_task.result()
            except BaseException:
                # 父任务取消仍优先向外传播；提交未获确认时不登记请求内收据，
                # 外层仍会复核持久完成态。
                pass
            else:
                if commit_receipt is not None:
                    commit_receipt.record(response)
            raise cancellation from None
        commit_task.result()
        if commit_receipt is not None:
            commit_receipt.record(response)
        return response

    async def recover_task_projection(
        self, recovery: MessageProjectionRecovery, plan: AssistantResponsePlan, *, trace_id: str,
    ) -> None:
        """只冻结并采用原已受理轮的投影；并发者采用同一赢家计划，不重建执行。"""
        await self._authorize(recovery.authorization_space_ref, recovery.conversation_id, plan.display)
        message, response = self._response_parts(recovery.conversation_id, trace_id, plan)
        prepared = PreparedMessageFinalization(
            MessageFinalizationMetadata(
                recovery.authorization_space_ref, recovery.conversation_id, recovery.idempotency_key_ref,
                recovery.request_hash, recovery.execution_ref, recovery.user_message_id,
                recovery.expected_next_sequence, message.message_id, ""),
            message, response, tuple(plan.session_fact_updates),
        ).seal()
        await self._store.prepare_message_projection_finalization(recovery, prepared.canonical_json())
        # CAS 未获胜时也只读取原键已经冻结的计划，绝不提交本地落败者生成的消息身份。
        await self.recover_submission(
            authorization_space_ref=recovery.authorization_space_ref, conversation_id=recovery.conversation_id,
            storage_key_ref=recovery.idempotency_key_ref)

    async def recover_submission(
        self, *, authorization_space_ref: str, conversation_id: str, storage_key_ref: str
    ) -> None:
        """状态读取仅采用同业务归属或操作分区原键已冻结的结果，不恢复其他请求，也不取得外呼权限。"""
        metadata = await self._store.get_pending_message_finalization(
            authorization_space_ref=authorization_space_ref, conversation_id=conversation_id
        )
        if metadata is None or metadata.idempotency_key_ref != storage_key_ref:
            return
        await self.recover_pending_message_finalization(
            authorization_space_ref=authorization_space_ref, conversation_id=conversation_id,
            idempotency_key_ref=storage_key_ref, request_hash=metadata.request_hash,
            expected_plan_digest=metadata.plan_digest,
        )

    async def recover_pending_message_finalization(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        idempotency_key_ref: str | None,
        request_hash: str,
        expected_plan_digest: str | None = None,
    ) -> tuple[bool, ConversationMessageData | None]:
        """先核原元数据与当前依赖，再仅采用原计划；恢复不重新调用模型或工具。"""
        metadata = await self._store.get_pending_message_finalization(
            authorization_space_ref=authorization_space_ref, conversation_id=conversation_id
        )
        if metadata is None:
            return False, None
        if expected_plan_digest is not None and (
            metadata.idempotency_key_ref != idempotency_key_ref or metadata.plan_digest != expected_plan_digest
        ):
            return False, None
        same_request = metadata.idempotency_key_ref == idempotency_key_ref
        if same_request and metadata.request_hash != request_hash:
            raise ConversationServiceError(ErrorCode.IDEMPOTENCY_CONFLICT)
        raw = await self._store.read_pending_message_finalization(metadata)
        if raw is None:
            return True, None
        prepared = PreparedMessageFinalization.from_json(raw)
        await self._authorize(metadata.authorization_space_ref, metadata.conversation_id, prepared.message.display)
        await self._store.append_assistant_message_and_complete_idempotency(
            authorization_space_ref=metadata.authorization_space_ref,
            conversation_id=metadata.conversation_id,
            message=prepared.message,

            operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION,
            idempotency_key_ref=metadata.idempotency_key_ref,
            request_hash=metadata.request_hash,
            user_message_id=metadata.user_message_id,
            response=prepared.response,
            session_fact_updates=prepared.session_fact_updates,
            execution_ref=metadata.execution_ref,
            prepared_finalization_json=raw,
            recover_prepared=True,
        )
        return True, prepared.response if same_request else None


def prepare_public_assistant_text(answer_text: str, finish_reason: MessageFinishReason) -> PublicAssistantText:
    """校验并限制候选助手文本，生成唯一公开投影。

    参数:
        answer_text（str）表示模型、工具或确定性链路产生的候选回答。
        finish_reason（MessageFinishReason）表示候选链路给出的结束原因。

    返回:
        PublicAssistantText: 原文及实际截断结果校验后的文本与结束原因。

    安全:
        原文或截断结果任一校验失败都返回固定拦截文案，调用方不得继续传播 ``answer_text``。
    """

    try:
        validate_public_assistant_markdown_security(answer_text, "answer")
    except ValueError:
        return PublicAssistantText(PUBLIC_ANSWER_BLOCKED_TEXT, MessageFinishReason.CONTENT_FILTERED)
    limit_result = enforce_public_answer_text_limit(answer_text)
    if limit_result.text != answer_text:
        try:
            validate_public_assistant_markdown_security(limit_result.text, "answer")
        except ValueError:
            return PublicAssistantText(PUBLIC_ANSWER_BLOCKED_TEXT, MessageFinishReason.CONTENT_FILTERED)
    return PublicAssistantText(
        text=limit_result.text,
        finish_reason=MessageFinishReason.LENGTH_LIMIT if limit_result.length_limited else finish_reason,
    )


def conversation_context_snapshot_payload(
    request: ConversationCreateRequest,
    trusted_context: TrustedContext,
) -> dict[str, object]:
    """构造会话上下文摘要输入。

    参数:
        request（ConversationCreateRequest）提供默认受众和权限数量。
        trusted_context（TrustedContext）表示服务端已经解析完成的可信上下文。

    返回:
        dict[str, object]: 去除追踪标识的可信上下文和会话选项。
    """

    requested_scope_count = len(request.requested_scope.scope_refs) if request.requested_scope is not None else 0
    return {
        "trusted_context": trusted_context.model_dump(mode="json", exclude_none=True, exclude={"trace_id"}),
        "knowledge_audience_kind": request.knowledge_audience_kind,
        "requested_scope_count": requested_scope_count,
    }


def snapshot_hash(payload: object) -> str:
    """生成确定性的上下文快照摘要引用。

    参数:
        payload（object）表示可稳定 JSON 序列化的上下文对象。

    返回:
        str: ``ctxh_`` 前缀与完整 SHA-256 的无填充 Base64URL，满足公开 Digest 合同。
    """

    normalized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "ctxh_" + urlsafe_b64encode(sha256(normalized.encode("utf-8")).digest()).decode("ascii").rstrip("=")


def content_hash(text: str) -> str:
    """生成不暴露消息原文的内容摘要引用。

    参数:
        text（str）表示只参与本地哈希计算的用户或助手文本。

    返回:
        str: ``inh_`` 前缀与 24 位 SHA-256 十六进制摘要。
    """

    return "inh_" + sha256(text.encode("utf-8")).hexdigest()[:24]
