"""消息提交计划的规范字节与原身份校验，恢复复用原消息、回执与会话事实。"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Literal

from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.knowledge.primitives import KnowledgeContractError
from app.application.conversation.contracts import (
    MessageFinalizationMetadata,
    MessageProjectionRecovery,
    StoredMessage,
)
from app.application.conversation.session_facts import ConversationSessionFact
from app.policies.assistant_output import validate_public_assistant_content_security
from app.schemas.conversation import ConversationMessageData, MessageRole


@dataclass(frozen=True, slots=True, repr=False)
class PreparedMessageFinalization:
    """唯一已过滤的最终计划；它不授予外呼权限，也不缓存当前授权结论。"""

    metadata: MessageFinalizationMetadata
    message: StoredMessage

    response: ConversationMessageData
    session_fact_updates: tuple[ConversationSessionFact, ...]
    schema: Literal["conversation_message_finalization/v1"] = "conversation_message_finalization/v1"

    def canonical_json(self) -> str:
        """所有恢复消费者使用同一份字节，不另存响应或状态的平行副本。"""
        return dumps_canonical_json(_PLAN_ADAPTER.dump_python(self, mode="json"))

    def seal(self) -> "PreparedMessageFinalization":
        """身份绑定完整最终计划；摘要字段自身使用空值参与一次确定计算。"""
        unsigned = replace(self, metadata=replace(self.metadata, plan_digest=""))
        return replace(
            self,
            metadata=replace(
                self.metadata, plan_digest="sha256:" + sha256(unsigned.canonical_json().encode("utf-8")).hexdigest()
            ),
        )

    def verify_submission(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        idempotency_key_ref: str | None,
        request_hash: str | None,
        execution_ref: str,
        user_message_id: str | None,
        message: StoredMessage,

        response: ConversationMessageData | None,
        session_fact_updates: Sequence[ConversationSessionFact],
    ) -> None:
        """Store 独立核原完整计划，不能复用计划摘要提交另一份正文或状态。"""
        verify_message_finalization_identity(
            self.metadata, authorization_space_ref=authorization_space_ref, conversation_id=conversation_id,
            idempotency_key_ref=idempotency_key_ref, request_hash=request_hash,
            execution_ref=execution_ref, user_message_id=user_message_id,
        )
        if (
            self.message != message
            or self.response != response
            or self.session_fact_updates != tuple(session_fact_updates)
        ):
            raise KnowledgeContractError("message_finalization_submission_mismatch")

    def verify_projection_recovery(self, recovery: MessageProjectionRecovery) -> None:
        """恢复计划必须绑定原消息且仅投影一个固定任务轮，不能附带新的会话事实。"""
        fields = ("authorization_space_ref", "conversation_id", "idempotency_key_ref", "request_hash",
                  "execution_ref", "user_message_id", "expected_next_sequence")
        cards = self.message.display.cards
        if (any(getattr(self.metadata, name) != getattr(recovery, name) for name in fields)
                or len(cards) != 1 or cards[0].task_ref is None or cards[0].task_round_number is None
                or self.session_fact_updates):
            raise KnowledgeContractError("message_projection_recovery_binding_invalid")

    @classmethod
    def from_json(cls, text: str) -> "PreparedMessageFinalization":
        """严格回读原规范字节，拒绝多余字段、变更内容或不一致的原消息身份。"""
        plan = _PLAN_ADAPTER.validate_json(text)
        if plan.canonical_json() != text or plan.seal() != plan:
            raise KnowledgeContractError("message_finalization_plan_digest_invalid")
        metadata = plan.metadata
        if (
            plan.message.role is not MessageRole.ASSISTANT
            or plan.message.message_id != metadata.expected_assistant_message_id
            or plan.response.message_id != plan.message.message_id
            or plan.response.conversation_id != metadata.conversation_id
            or plan.response.answer != plan.message.content_text
            or plan.response.display != plan.message.display
            or plan.response.finish_reason != plan.message.finish_reason
        ):
            raise KnowledgeContractError("message_finalization_plan_binding_invalid")
        if plan.response.answer is None:
            validate_public_assistant_content_security("", "answer")
        return plan


_PLAN_ADAPTER = TypeAdapter(PreparedMessageFinalization)
_METADATA_ADAPTER = TypeAdapter(MessageFinalizationMetadata)


def verify_message_finalization_identity(
    metadata: MessageFinalizationMetadata, *, authorization_space_ref: str, conversation_id: str,
    idempotency_key_ref: str | None, request_hash: str | None, execution_ref: str | None, user_message_id: str | None,
) -> None:
    """窄投影与完整计划共用原 ledger 归属；计划内的身份不能重定向读取或提交。"""
    if (metadata.authorization_space_ref, metadata.conversation_id, metadata.idempotency_key_ref,
            metadata.request_hash, metadata.execution_ref, metadata.user_message_id) != (
            authorization_space_ref, conversation_id, idempotency_key_ref, request_hash,
            execution_ref, user_message_id):
        raise KnowledgeContractError("message_finalization_submission_mismatch")


def read_message_finalization_metadata(
    raw: str, *, authorization_space_ref: str, conversation_id: str, idempotency_key_ref: str,
    request_hash: str, execution_ref: str | None, user_message_id: str | None,
) -> MessageFinalizationMetadata:
    """严格解析独立元数据并核对原行身份，不读取计划正文或信任其自报归属。"""
    document = loads_strict_json(raw)
    metadata = _METADATA_ADAPTER.validate_json(raw, strict=True)
    if document != _METADATA_ADAPTER.dump_python(metadata, mode="json"):
        raise KnowledgeContractError("message_finalization_metadata_invalid")
    verify_message_finalization_identity(
        metadata, authorization_space_ref=authorization_space_ref, conversation_id=conversation_id,
        idempotency_key_ref=idempotency_key_ref, request_hash=request_hash,
        execution_ref=execution_ref, user_message_id=user_message_id,
    )
    return metadata
