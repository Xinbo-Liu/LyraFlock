"""定义消息受理、原外呼登记、最终计划及幂等身份，纯计算预占、重放、等待和冲突。

本模块保存应用层幂等状态机的纯类型和决策。Store 实现负责原子预占，并只允许未过期 execution
完成绑定、续期与 CAS 提交；
这里不访问数据库、不持有锁，也不生成 execution ref。
"""

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Final, Literal

from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch
from app.application.conversation.errors import ConversationServiceError
from app.domain.message_knowledge import MessageKnowledgeMode
from app.schemas.collaboration_message import CollaborationMessage
from app.schemas.common import now_utc, validate_safe_reference_text
from app.schemas.conversation import (
    ConversationMessageCreate,
    ConversationMessageData,
    NewTaskInteraction,
    WorkbenchMessageCreate,
)
from app.schemas.response import ErrorCode

MESSAGE_SEND_IDEMPOTENCY_OPERATION: Final[str] = "message_send"
MESSAGE_SEND_IDEMPOTENCY_VERSION: Final[str] = "conversation_message_v2"
MESSAGE_SCOPED_IDEMPOTENCY_KEY_VERSION: Final[str] = "conversation_message_scope_v1"
type MessageIdempotencyRecordStatus = Literal["in_progress", "completed", "failed", "unknown", "abandoned"]
MESSAGE_IDEMPOTENCY_STATUS_IN_PROGRESS: Final[MessageIdempotencyRecordStatus] = "in_progress"
MESSAGE_IDEMPOTENCY_STATUS_COMPLETED: Final[MessageIdempotencyRecordStatus] = "completed"
MESSAGE_IDEMPOTENCY_STATUS_FAILED: Final[MessageIdempotencyRecordStatus] = "failed"
type MessageIdempotencyReservationStatus = Literal[
    "reserved",
    "takeover",
    "replay",
    "conflict",
    "in_progress",
    "aborted",
    "prepared",
]
type MessageExecutionSuccessOutcome = Literal[
    "committed",
    "idempotency_replayed",
    "idempotency_takeover",
]
MESSAGE_EXECUTION_REF_MAX_LENGTH: Final[int] = 256
_DISPATCHES = TypeAdapter(tuple[ExternalCallDispatch, ...])


def dump_message_dispatches(calls: tuple[ExternalCallDispatch, ...]) -> str:
    """只保存原调用身份与完整请求摘要，不持久化外呼正文或另一份执行结果。"""
    if not calls or len({item.invocation_ref for item in calls}) != len(calls):
        raise ValueError("消息外呼登记须非空且调用身份唯一")
    return dumps_canonical_json({"schema": "MessageDispatches/v1", "calls": [asdict(item) for item in calls]})


def load_message_dispatches(raw: str) -> tuple[ExternalCallDispatch, ...]:
    """原调用登记按唯一格式严格回读；回读与追加都拒绝坏身份和重复调用。"""
    value = loads_strict_json(raw)
    if not isinstance(value, dict) or set(value) != {"schema", "calls"} or value["schema"] != "MessageDispatches/v1":
        raise ValueError("消息外呼登记格式错误")
    calls = _DISPATCHES.validate_python(value["calls"])
    if dump_message_dispatches(calls) != raw:
        raise ValueError("消息外呼登记字节不规范")
    return calls


def message_execution_storage_key(scope_ref: str, external_key: str | None, execution_ref: str) -> str:
    """有公开键时绑定消息主体分区；无公开键时以执行引用派生内部耐久身份。"""
    return (
        "ideminternal_" + sha256(require_message_execution_ref(execution_ref).encode("utf-8")).hexdigest()[:32]
        if external_key is None
        else message_scoped_idempotency_key_ref(scope_ref, external_key)
    )


@dataclass
class MessageIdempotencyRecord:
    """内存 Store 使用的幂等执行记录。

    字段:
        request_hash（str）表示规范化请求摘要。
        status（MessageIdempotencyRecordStatus）表示当前状态机状态。
        user_message_id（str | None）表示已绑定且接管时必须复用的用户消息引用。
        response（ConversationMessageData | None）表示完成后可重放的公开响应。
        execution_ref（str）表示唯一有权续租和提交终态的执行引用。
        attempt_count（int）表示未派发阶段取得执行权的累计次数；已有外呼登记时禁止整链接管。
        heartbeat_at（datetime）表示最近一次成功预占、接管或续权的逻辑时间高水位。
        expires_at（datetime）表示当前 execution 写权限的严格截止点，以及未派发请求可接管的时间边界；
            续权和接管不得缩短该时间。
        updated_at（datetime）表示最近一次状态转换的逻辑时间高水位，也是终态保留清理的时间基准。
        accepted_at（datetime）表示原受理事务的不可变业务时点。
        dispatches（tuple[ExternalCallDispatch, ...]）表示原调用身份；未知执行不能按普通失败记录清理。
        prepared_finalization_json（str | None）表示唯一已过滤的最终计划，仅允许原本地采用或取消发布。
    """

    request_hash: str
    status: MessageIdempotencyRecordStatus
    user_message_id: str | None
    response: ConversationMessageData | None
    execution_ref: str
    attempt_count: int
    heartbeat_at: datetime
    expires_at: datetime
    updated_at: datetime
    accepted_at: datetime
    dispatches: tuple[ExternalCallDispatch, ...] = ()
    prepared_finalization_json: str | None = None


@dataclass(frozen=True)
class MessageIdempotencyReservation:
    """Store 幂等预占返回给应用协调器的稳定结果。

    字段:
        status（MessageIdempotencyReservationStatus）表示新预占、接管、重放、冲突或处理中。
        response（ConversationMessageData | None）表示完成记录的公开响应。
        user_message_id（str | None）表示失败重试或接管必须复用的用户消息引用。
    """

    status: MessageIdempotencyReservationStatus
    response: ConversationMessageData | None = None
    user_message_id: str | None = None
    accepted_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class MessageSubmission:
    """原消息账本的只读关联，不含响应正文，也不授权重新执行。"""

    status: Literal["in_progress", "completed", "failed", "aborted", "unknown"]
    user_message_id: str | None
    assistant_message_id: str | None
    accepted_at: datetime


def message_projection_recoverable(
    *, status: str, expires_at: datetime | None, logical_at: datetime,
    user_message_id: str | None, dispatched: bool, prepared: bool,
) -> bool:
    """任务投影恢复只采用受理事实；它不接管活动请求或结果未知的消息外呼。"""
    return bool(
        user_message_id is not None and not dispatched and not prepared
        and (status == "failed"
             or (status == "in_progress" and expires_at is not None and expires_at <= logical_at))
    )


def message_idempotency_logical_time(
    observed_at: datetime,
    *,
    updated_at: datetime,
    heartbeat_at: datetime | None,
    created_at: datetime | None = None,
) -> datetime:
    """把当前 wall-clock 观测与记录历史收敛为单调幂等转换时间。

    参数:
        observed_at（datetime）表示本次状态裁决读取到的 wall-clock 时间。
        updated_at（datetime）表示记录已保存的状态转换高水位。
        heartbeat_at（datetime | None）表示已有预占、接管或续权高水位；缺失时不参与裁决。
        created_at（datetime | None）表示持久化记录的创建基准；内存记录未单独保存时可省略。

    返回:
        datetime: 不早于本次观测、创建时间和既有状态高水位的逻辑转换时间。

    时间不变量:
        ``expires_at`` 是权限截止点而非已发生的状态时间，禁止纳入本函数；否则每次普通状态写入都会
        把截止点当作历史高水位，续期时额外平移一个 TTL。
    """

    candidates = [observed_at, updated_at]
    if heartbeat_at is not None:
        candidates.append(heartbeat_at)
    if created_at is not None:
        candidates.append(created_at)
    return max(candidates)


def renewed_message_idempotency_expiry(
    current_expires_at: datetime | None,
    *,
    logical_at: datetime,
    in_progress_ttl_seconds: int,
) -> datetime:
    """从逻辑转换时间续出完整 TTL，同时禁止 execution 截止点倒退。

    参数:
        current_expires_at（datetime | None）表示记录已有截止点；新预占没有历史值时传入 ``None``。
        logical_at（datetime）表示由 :func:`message_idempotency_logical_time` 裁决的本次逻辑时间。
        in_progress_ttl_seconds（int）表示本次预占、接管或续权应获得的完整有效秒数。

    返回:
        datetime: 既有截止点与 ``logical_at + TTL`` 中较晚的时间。
    """

    renewed_expires_at = logical_at + timedelta(seconds=in_progress_ttl_seconds)
    if current_expires_at is None:
        return renewed_expires_at
    return max(current_expires_at, renewed_expires_at)


def require_message_execution_ref(execution_ref: str) -> str:
    """校验并返回消息租约、幂等状态机和最终提交共用的执行引用。

    参数:
        execution_ref（str）表示请求治理租约生成并贯穿预占、续租、失败转换和终态 CAS 的引用。

    返回:
        str: 不含空白、环境信息或凭据形态且长度不超过 256 字符的原执行引用。

    异常:
        ValueError: 引用为空、包含空白或危险文本，或长度超过内部持久化安全上限时抛出。
    """

    normalized = validate_safe_reference_text(execution_ref, "execution_ref")
    if len(normalized) > MESSAGE_EXECUTION_REF_MAX_LENGTH:
        raise ValueError(f"execution_ref 长度不得超过 {MESSAGE_EXECUTION_REF_MAX_LENGTH} 个字符")
    return normalized


def message_scoped_idempotency_key_ref(scope_ref: str, idempotency_key_ref: str) -> str:
    """把公开消息幂等引用与消息主体分区绑定为内部存储键。

    参数:
        scope_ref（str）表示消息主体的非秘密幂等分区：HTTP 使用稳定 owner，评测使用运行及场景分区。
        idempotency_key_ref（str）表示调用方在消息请求中提交的公开幂等引用。

    返回:
        str: ``idems_`` 前缀与 32 位 SHA-256 十六进制摘要组成的内部安全引用。

    异常:
        ValueError: 分区引用或公开幂等引用不是安全、非空且无首尾空白的引用时抛出。

    安全:
        HTTP owner 已包含认证来源及稳定认证分区，换发凭据不产生第二次受理；评测保留原运行与场景
        的独立分区。存储同时限定会话与请求摘要，重放交付前仍检查当前权限。
    """

    normalized_scope_ref = validate_safe_reference_text(scope_ref, "scope_ref")
    normalized_idempotency_ref = validate_safe_reference_text(idempotency_key_ref, "idempotency_key_ref")
    payload = {
        "version": MESSAGE_SCOPED_IDEMPOTENCY_KEY_VERSION,
        "scope_ref": normalized_scope_ref,
        "idempotency_key_ref": normalized_idempotency_ref,
    }
    normalized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "idems_" + sha256(normalized.encode("utf-8")).hexdigest()[:32]


def message_idempotency_binding_required(
    *, operation: str | None, idempotency_key_ref: str | None, request_hash: str | None
) -> bool:
    """判断用户消息提交是否必须同时绑定完整幂等键。

    参数:
        operation（str | None）表示幂等操作名。
        idempotency_key_ref（str | None）表示调用方幂等引用。
        request_hash（str | None）表示规范化请求摘要。

    返回:
        bool: 三项都存在时为 ``True``，都为空时为 ``False``。

    异常:
        ConversationServiceError: 仅部分字段存在时抛出，防止消息写入绕过幂等绑定。
    """

    values = (operation, idempotency_key_ref, request_hash)
    if all(value is None for value in values):
        return False
    if all(value is not None for value in values):
        return True
    raise ConversationServiceError(ErrorCode.INTERNAL_ERROR)


def message_idempotency_completion_required(
    *,
    operation: str | None,
    idempotency_key_ref: str | None,
    request_hash: str | None,
    user_message_id: str | None,
    response: ConversationMessageData | None,
) -> bool:
    """判断助手 final commit 是否必须同时完成幂等记录。

    参数:
        operation（str | None）表示幂等操作名。
        idempotency_key_ref（str | None）表示调用方幂等引用。
        request_hash（str | None）表示规范化请求摘要。
        user_message_id（str | None）表示已经绑定的用户消息引用。
        response（ConversationMessageData | None）表示完成后可重放的公开响应。

    返回:
        bool: 五项都存在时为 ``True``，都为空时为 ``False``。

    异常:
        ConversationServiceError: 仅部分字段存在时抛出，阻止消息与幂等终态分叉。
    """

    values = (operation, idempotency_key_ref, request_hash, user_message_id, response)
    if all(value is None for value in values):
        return False
    if all(value is not None for value in values):
        return True
    raise ConversationServiceError(ErrorCode.INTERNAL_ERROR)


def message_idempotency_request_hash(
    request: ConversationMessageCreate,
) -> str:
    """生成与请求语义绑定的版本化幂等摘要。

    参数:
        request（ConversationMessageCreate）表示消息发送请求体。

    返回:
        str: ``idemh_`` 前缀与 32 位 SHA-256 十六进制摘要。
    """

    payload: dict[str, object] = {
        "version": MESSAGE_SEND_IDEMPOTENCY_VERSION,
        "message_text": request.message_text,
        "model_profile": None if request.model_profile is None else request.model_profile.model_dump(mode="json"),
        "interaction": request.interaction.model_dump(mode="json", exclude_none=True),
    }
    if request.knowledge is not None:
        payload["knowledge"] = request.knowledge.model_dump(mode="json")
        # 省略模式的续答沿用旧摘要。仅显式 auto 与继承模式的序列化结果相同，需单独区分。
        if (not isinstance(request.interaction, NewTaskInteraction)
                and request.knowledge.mode is MessageKnowledgeMode.AUTO
                and "mode" in request.knowledge.model_fields_set):
            payload["explicit_auto_mode"] = True
    if request.attachment_refs:
        payload["attachment_refs"] = request.attachment_refs
    if isinstance(request, WorkbenchMessageCreate):
        if isinstance(request, CollaborationMessage):
            # 执行阶段和缺项必需性由服务端按计划推导，不参与请求身份比较。
            payload["collaboration"] = request.branch.model_dump(mode="json", exclude={"stage", "required_missing"})
        if request.parallel:
            payload["parallel"] = True
        if request.agent is not None:
            payload["agent"] = request.agent.model_dump(mode="json")
        if request.agent_revision is not None:
            payload["agent_revision"] = request.agent_revision
    if isinstance(request, WorkbenchMessageCreate) and request.upload_question is not None:
        payload["upload_question"] = request.upload_question.model_dump(mode="json")
    if request.mcp is not None and request.mcp.plugin_ids:
        payload["mcp"] = request.mcp.model_dump(mode="json")
    normalized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "idemh_" + sha256(normalized.encode("utf-8")).hexdigest()[:32]


def resolve_message_idempotency_precheck(
    reservation: MessageIdempotencyReservation,
) -> ConversationMessageData | None:
    """把幂等预占状态转换为重放响应或稳定业务错误。

    参数:
        reservation（MessageIdempotencyReservation）表示 Store 读取或预占结果。

    返回:
        ConversationMessageData | None: 完成记录返回响应；新预占、接管或失败重试返回 ``None``。

    异常:
        ConversationServiceError: 引用冲突或同请求仍在处理中时抛出。
    """

    if reservation.status == "replay" and reservation.response is not None:
        return reservation.response
    if reservation.status == "conflict":
        raise ConversationServiceError(ErrorCode.IDEMPOTENCY_CONFLICT)
    if reservation.status == "aborted":
        raise ConversationServiceError(ErrorCode.IDEMPOTENCY_CONFLICT)
    if reservation.status in {"in_progress", "prepared"}:
        raise ConversationServiceError(
            ErrorCode.IDEMPOTENCY_IN_PROGRESS,
            details={"retry_after_seconds": "1"},
            headers={"Retry-After": "1"},
        )
    return None


def message_idempotency_record_expired(record: MessageIdempotencyRecord, retention_seconds: int) -> bool:
    """判断内存幂等终态是否超过保留期。

    参数:
        record（MessageIdempotencyRecord）表示待检查内存记录。
        retention_seconds（int）表示完成或失败记录保留秒数。

    返回:
        bool: ``updated_at`` 已早于统一 UTC 截止时间时返回 ``True``。
    """

    return (
        record.status in {"completed", "failed", "abandoned"}
        and record.prepared_finalization_json is None
        and (record.status in {"completed", "abandoned"} or not record.dispatches)
        and record.updated_at <= now_utc() - timedelta(seconds=retention_seconds)
    )
