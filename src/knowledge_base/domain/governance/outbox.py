"""一次性外部任务的领取身份与数据库完成建议。"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from types import MappingProxyType
from typing import Final

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1

_SHA256_TEXT: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_UINT64_DECIMAL_TEXT: Final[re.Pattern[str]] = re.compile(r"(?:0|[1-9][0-9]{0,19})")
_MAX_UINT64: Final[int] = (1 << 64) - 1
ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1: Final[int] = 300
QDRANT_SNAPSHOT_TASK_UID_V1: Final[int] = 10023
QDRANT_SNAPSHOT_TASK_GID_V1: Final[int] = 10023


class KnowledgeOutboxContractError(ValueError):
    """外部任务身份、状态或完成建议不符合冻结合同。"""


class OutboxClaimActionV1(StrEnum):
    """受控领取函数允许的领取、同行锁预检与扫描动作。"""

    CLAIM_NEXT = "claim_next"
    INSPECT_NEXT = "inspect_next"
    CLAIM_INSPECTED = "claim_inspected"
    INSPECT_RECONCILE_DUE = "inspect_reconcile_due"
    RECONCILE_NEXT = "reconcile_next"
    SCAN_DUE = "scan_due"


class QdrantControlActionV1(StrEnum):
    """Qdrant 控制任务唯一动作闭集；执行、观察与制品驱动共用。"""

    BUILD_COLLECTION_CREATE = "build_collection_create"
    COLLECTION_DELETE = "collection_delete"
    SNAPSHOT_CREDENTIAL_ISSUE = "snapshot_credential_issue"
    WRITER_CREDENTIAL_ISSUE = "writer_credential_issue"
    WRITER_CREDENTIAL_REVOKE = "writer_credential_revoke"


QDRANT_BUILD_SETUP_ACTION_CODES_V1: Final[frozenset[str]] = frozenset(
    {
        QdrantControlActionV1.BUILD_COLLECTION_CREATE.value,
        QdrantControlActionV1.WRITER_CREDENTIAL_ISSUE.value,
    }
)


class OutboxTaskStateV1(StrEnum):
    """outbox 表允许的五种状态。"""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RESULT_UNKNOWN = "result_unknown"


class OutboxTaskTypeV1(StrEnum):
    """数据库机器身份登记的十二类外部任务。"""

    ACCESS_CHANGE_PUBLISH = "kb-access-change-publish-once"
    BACKUP = "kb-backup-once"
    BACKUP_RETENTION = "kb-backup-retention-once"
    DELETION = "kb-deletion-once"
    POSTGRES_BACKUP = "kb-postgres-backup-once"
    POSTGRES_RESTORE_VERIFY = "kb-postgres-restore-verify-once"
    QDRANT_CONTROL = "kb-qdrant-control-once"
    QDRANT_RESTORE_VERIFY = "kb-qdrant-restore-verify-once"
    QDRANT_SNAPSHOT = "kb-qdrant-snapshot-once"
    RECOVERY_VERIFY = "kb-recovery-verify-once"
    RELEASE_EVALUATION = "kb-release-evaluation-once"
    RESTIC_RESTORE = "kb-restic-restore-once"


class DueScanTypeV1(StrEnum):
    """`scan_due` 明确允许的五种服务器选择类型。"""

    SOURCE_RIGHTS_EXPIRY = "source.rights_expire.internal.v1"
    BACKUP_RETENTION = OutboxTaskTypeV1.BACKUP_RETENTION.value
    BACKUP_VERIFY = OutboxTaskTypeV1.RESTIC_RESTORE.value
    RELEASE_EVALUATION = OutboxTaskTypeV1.RELEASE_EVALUATION.value
    DELETION = OutboxTaskTypeV1.DELETION.value


_TASK_PROFILE_RUNTIME_SECONDS_V1: Final[Mapping[OutboxTaskTypeV1, int]] = MappingProxyType(
    {
        OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH: 900,
        OutboxTaskTypeV1.BACKUP: 14_400,
        OutboxTaskTypeV1.BACKUP_RETENTION: 7_200,
        OutboxTaskTypeV1.DELETION: 7_200,
        OutboxTaskTypeV1.POSTGRES_BACKUP: 7_200,
        OutboxTaskTypeV1.POSTGRES_RESTORE_VERIFY: 3_600,
        OutboxTaskTypeV1.QDRANT_CONTROL: 900,
        OutboxTaskTypeV1.QDRANT_RESTORE_VERIFY: 3_600,
        OutboxTaskTypeV1.QDRANT_SNAPSHOT: 7_200,
        OutboxTaskTypeV1.RECOVERY_VERIFY: 3_600,
        OutboxTaskTypeV1.RELEASE_EVALUATION: 21_600,
        OutboxTaskTypeV1.RESTIC_RESTORE: 14_400,
    }
)


def task_profile_runtime_seconds_v1(task_type: OutboxTaskTypeV1) -> int:
    """返回机器锁为十二类一次性任务登记的最长运行秒数。

    参数:
        task_type（OutboxTaskTypeV1）表示限定启动器和工作者职责的封闭任务类型。

    返回:
        int: 返回指定任务画像在机器锁中登记的最长运行秒数。
    """

    if not isinstance(task_type, OutboxTaskTypeV1):
        raise KnowledgeOutboxContractError("task_type 不在运行时允许任务列表中")
    try:
        return _TASK_PROFILE_RUNTIME_SECONDS_V1[task_type]
    except KeyError:
        raise KnowledgeOutboxContractError("task_type 缺少运行时登记") from None


@dataclass(frozen=True, slots=True, init=False)
class OutboxTaskV1:
    """从 `claim_outbox_task_v1` 精确恢复的一行不可变任务。"""

    outbox_ref: str
    space_ref: str | None
    operation_ref: str
    task_type: OutboxTaskTypeV1
    state: OutboxTaskStateV1
    attempt_count: int
    next_attempt_at: datetime | None
    external_result_digest: bytes | None
    created_at: datetime
    completed_at: datetime | None
    payload_canonical_bytes: bytes | None
    payload_digest: bytes | None
    database_claimed_at: datetime | None
    _payload_bytes: bytes = field(repr=False)

    def __init__(
        self,
        *,
        outbox_ref: str,
        space_ref: str | None,
        operation_ref: str,
        task_type: OutboxTaskTypeV1,
        payload: Mapping[str, object],
        payload_canonical_bytes: bytes | None,
        payload_digest: bytes | None,
        state: OutboxTaskStateV1,
        attempt_count: int,
        next_attempt_at: datetime | None,
        external_result_digest: bytes | None,
        created_at: datetime,
        completed_at: datetime | None,
    ) -> None:
        """恢复并交叉校验一项已由数据库权威函数认领的不可变任务。

        参数:
            outbox_ref（str）表示待恢复任务的 UUIDv7 唯一引用。
            space_ref（str | None）表示任务所属空间引用；系统级任务使用空值。
            operation_ref（str）表示产生该任务的管理操作 UUIDv7 引用。
            task_type（OutboxTaskTypeV1）表示冻结清单中的任务执行类型。
            payload（Mapping[str, object]）表示数据库返回且待规范编码的任务载荷对象。
            payload_canonical_bytes（bytes | None）表示数据库保存的规范载荷字节证明。
            payload_digest（bytes | None）表示数据库保存的载荷 SHA-256 摘要证明。
            state（OutboxTaskStateV1）表示认领完成后的权威任务状态。
            attempt_count（int）表示包含本次认领在内的非负尝试次数。
            next_attempt_at（datetime | None）表示失败退避后的最早重试时刻；无需重试时为空。
            external_result_digest（bytes | None）表示已知外部结果的 SHA-256 摘要；尚无结果时为空。
            created_at（datetime）表示任务进入 outbox 的带时区创建时刻。
            completed_at（datetime | None）表示任务进入终态的带时区时刻；未完成时为空。
        """
        _require_uuidv7(outbox_ref, field_name="outbox_ref")
        _require_uuidv7(operation_ref, field_name="operation_ref")
        if space_ref is not None:
            _require_uuidv7(space_ref, field_name="space_ref")
        if not isinstance(task_type, OutboxTaskTypeV1):
            raise KnowledgeOutboxContractError("task_type 不在冻结任务类型列表中")
        if not isinstance(state, OutboxTaskStateV1):
            raise KnowledgeOutboxContractError("outbox state 不在冻结状态列表中")
        if type(attempt_count) is not int or attempt_count < 0:
            raise KnowledgeOutboxContractError("attempt_count 必须为非负整数")
        payload_bytes = canonical_json_bytes_v1(payload)
        database_claimed_at = _validate_reconciliation_identity(
            payload,
            attempt_count=attempt_count,
            state=state,
        )
        _validate_payload_identity(
            task_type=task_type,
            task_space_ref=space_ref,
            state=state,
            payload=payload,
            canonical_bytes=payload_canonical_bytes,
            digest=payload_digest,
        )
        _require_digest(external_result_digest, field_name="external_result_digest", optional=True)
        created_at = _require_utc(created_at, field_name="created_at")
        if next_attempt_at is not None:
            next_attempt_at = _require_utc(next_attempt_at, field_name="next_attempt_at")
        if completed_at is not None:
            completed_at = _require_utc(completed_at, field_name="completed_at")
        if (state in {OutboxTaskStateV1.SUCCEEDED, OutboxTaskStateV1.FAILED}) is not (completed_at is not None):
            raise KnowledgeOutboxContractError("outbox 的 succeeded/failed 状态与 completed_at 不一致")
        if next_attempt_at is not None and state is not OutboxTaskStateV1.FAILED:
            raise KnowledgeOutboxContractError("next_attempt_at 只允许 failed 状态")

        object.__setattr__(self, "outbox_ref", outbox_ref)
        object.__setattr__(self, "space_ref", space_ref)
        object.__setattr__(self, "operation_ref", operation_ref)
        object.__setattr__(self, "task_type", task_type)
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "attempt_count", attempt_count)
        object.__setattr__(self, "next_attempt_at", next_attempt_at)
        object.__setattr__(self, "external_result_digest", external_result_digest)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "completed_at", completed_at)
        object.__setattr__(self, "payload_canonical_bytes", payload_canonical_bytes)
        object.__setattr__(self, "payload_digest", payload_digest)
        object.__setattr__(self, "database_claimed_at", database_claimed_at)
        object.__setattr__(self, "_payload_bytes", payload_bytes)

    def payload_object(self) -> dict[str, object]:
        """返回全新 payload 对象，避免工作器修改已领取身份。

        返回:
            dict[str, object]: 返回允许进入任务载荷的闭合字段对象。
        """

        value = json.loads(self._payload_bytes)
        if not isinstance(value, dict):
            raise KnowledgeOutboxContractError("outbox payload 不是对象")
        return {str(key): nested for key, nested in value.items()}

    @property
    def reconcile_only(self) -> bool:
        """确认数据库本次领取只允许只读对账。

        返回:
            bool: 载荷显式登记 ``reconciliation.reconcile_only=true`` 时返回真，否则返回假。
        """

        reconciliation = self.payload_object().get("reconciliation")
        return isinstance(reconciliation, dict) and reconciliation.get("reconcile_only") is True


class OneShotWorkerPhaseV1(StrEnum):
    """任务身份验证后，工作器可能失败的执行或结果发布阶段。"""

    EXECUTION = "execution"
    RESULT_PUBLICATION = "result_publication"


class OneShotWorkerFailureCodeV1(StrEnum):
    """执行陈述的固定原因码，不表示外部副作用不存在。"""

    EXECUTION_FAILED = "worker_execution_failed"
    RESULT_PUBLICATION_FAILED = "worker_result_publication_failed"


@dataclass(frozen=True, slots=True)
class OneShotWorkerFailureV1:
    """任务结果记录中的最小失败陈述；关联身份由完整结果记录和密封任务输入共同验证。"""

    phase: OneShotWorkerPhaseV1
    attempt_count: int

    def __post_init__(self) -> None:
        """限制阶段和尝试号，禁止自由文本进入诊断。"""
        if not isinstance(self.phase, OneShotWorkerPhaseV1):
            raise KnowledgeOutboxContractError("worker failure phase invalid")
        _require_uint64(self.attempt_count, field_name="attempt_count")
        if self.attempt_count == 0:
            raise KnowledgeOutboxContractError("worker failure attempt invalid")

    def to_json_object(self) -> dict[str, object]:
        """由阶段推导唯一原因码，不接受调用方自定义信息。"""
        code = (
            OneShotWorkerFailureCodeV1.EXECUTION_FAILED
            if self.phase is OneShotWorkerPhaseV1.EXECUTION
            else OneShotWorkerFailureCodeV1.RESULT_PUBLICATION_FAILED
        )
        return {"phase": self.phase.value, "failure_code": code.value, "attempt_count": self.attempt_count}

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> OneShotWorkerFailureV1:
        """严格核验字段、类型以及阶段与原因码的一致性。"""
        phase, attempt = value.get("phase"), value.get("attempt_count")
        if not isinstance(phase, str) or type(attempt) is not int:
            raise KnowledgeOutboxContractError("worker failure invalid")
        result = cls(OneShotWorkerPhaseV1(phase), attempt)
        if canonical_json_bytes_v1(value) != canonical_json_bytes_v1(result.to_json_object()):
            raise KnowledgeOutboxContractError("worker failure invalid")
        return result


@dataclass(frozen=True, slots=True, init=False)
class OutboxTaskCompletionV1:
    """独立验证后交给 `complete_outbox_task_v1` 的最小建议。"""

    terminal_state: OutboxTaskStateV1
    external_result_digest: bytes | None
    verified_persistence_bytes: bytes | None
    worker_failure: OneShotWorkerFailureV1 | None
    _verified_result_bytes: bytes = field(repr=False)

    def __init__(
        self,
        *,
        terminal_state: OutboxTaskStateV1,
        external_result_digest: bytes | None,
        verified_result: Mapping[str, object],
        verified_persistence_bytes: bytes | None = None,
        worker_failure: OneShotWorkerFailureV1 | None = None,
    ) -> None:
        """验证外部结果与终态组合，形成可提交给数据库的完成建议。

        参数:
            terminal_state（OutboxTaskStateV1）表示允许写入的成功、失败或结果未知终态。
            external_result_digest（bytes | None）表示已验证外部结果的 SHA-256 摘要；结果未知时必须为空。
            verified_result（Mapping[str, object]）表示经适配器复核且待规范编码的外部结果字段。
            verified_persistence_bytes（bytes | None）表示证明外部持久化事实的规范字节；无该事实时为空。
            worker_failure（OneShotWorkerFailureV1 | None）表示已验证的执行诊断，不参与数据库终态证明。
        """
        if not isinstance(terminal_state, OutboxTaskStateV1) or terminal_state not in {
            OutboxTaskStateV1.SUCCEEDED,
            OutboxTaskStateV1.FAILED,
            OutboxTaskStateV1.RESULT_UNKNOWN,
        }:
            raise KnowledgeOutboxContractError("任务完成建议不是 succeeded、failed 或 result_unknown")
        result_bytes = canonical_json_bytes_v1(verified_result)
        digest = _require_digest(
            external_result_digest,
            field_name="external_result_digest",
            optional=terminal_state is OutboxTaskStateV1.RESULT_UNKNOWN,
        )
        if terminal_state is OutboxTaskStateV1.RESULT_UNKNOWN and (
            digest is not None or result_bytes != b"{}" or verified_persistence_bytes is not None
        ):
            raise KnowledgeOutboxContractError("result_unknown 不得携带伪验证结果")
        if verified_persistence_bytes is not None and not isinstance(verified_persistence_bytes, bytes):
            raise KnowledgeOutboxContractError("verified_persistence_bytes 必须为 bytes")
        if worker_failure is not None and not isinstance(worker_failure, OneShotWorkerFailureV1):
            raise KnowledgeOutboxContractError("worker failure invalid")
        object.__setattr__(self, "terminal_state", terminal_state)
        object.__setattr__(self, "external_result_digest", digest)
        object.__setattr__(self, "verified_persistence_bytes", verified_persistence_bytes)
        object.__setattr__(self, "worker_failure", worker_failure)
        object.__setattr__(self, "_verified_result_bytes", result_bytes)

    def verified_result_object(self) -> dict[str, object]:
        """返回数据库完成函数使用的全新严格 JSON 对象。

        返回:
            dict[str, object]: 返回与内部规范字节隔离的外部结果字段副本。
        """

        value = json.loads(self._verified_result_bytes)
        if not isinstance(value, dict):
            raise KnowledgeOutboxContractError("verified_result 不是对象")
        return {str(key): nested for key, nested in value.items()}

    @classmethod
    def still_unknown(cls, *, worker_failure: OneShotWorkerFailureV1 | None = None) -> OutboxTaskCompletionV1:
        """构造不声称副作用存在或不存在的未知结果。

        参数:
            worker_failure（OneShotWorkerFailureV1 | None）表示经核验但不证明副作用状态的执行诊断。

        返回:
            OutboxTaskCompletionV1: 返回不携带摘要、结果或持久化证明的结果未知建议。
        """

        return cls(
            terminal_state=OutboxTaskStateV1.RESULT_UNKNOWN,
            external_result_digest=None,
            verified_result={},
            worker_failure=worker_failure,
        )

    @classmethod
    def effect_absent(cls, *, result_digest: bytes) -> OutboxTaskCompletionV1:
        """构造对账已确认副作用从未发生的可重试失败。

        参数:
            result_digest（bytes）表示证明“副作用未发生”观测记录的 SHA-256 摘要。

        返回:
            OutboxTaskCompletionV1: 返回允许后续重试且显式记录副作用不存在的失败建议。
        """

        return cls(
            terminal_state=OutboxTaskStateV1.FAILED,
            external_result_digest=result_digest,
            verified_result={"effect_absent": True, "reconcile_only": True},
        )


def _validate_payload_identity(
    *,
    task_type: OutboxTaskTypeV1,
    task_space_ref: str | None,
    state: OutboxTaskStateV1,
    payload: Mapping[str, object],
    canonical_bytes: bytes | None,
    digest: bytes | None,
) -> None:
    """复核访问变化业务字节，仅排除合法结束状态的服务器追加字段。"""

    requires_persisted_bytes = task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH
    if (
        (canonical_bytes is not None) is not requires_persisted_bytes
        or (digest is not None) is not requires_persisted_bytes
    ):
        raise KnowledgeOutboxContractError("payload 规范字节身份与 task_type 不一致")
    if canonical_bytes is None:
        return
    server_result = payload.get("server_verified_result")
    requires_server_result = state is OutboxTaskStateV1.SUCCEEDED
    if ("server_verified_result" in payload) is not requires_server_result:
        raise KnowledgeOutboxContractError("访问变化 server_verified_result 与任务结束状态不一致")
    excluded = {"reconciliation"}
    if requires_server_result:
        excluded.add("server_verified_result")
    business_payload = {key: value for key, value in payload.items() if key not in excluded}
    if not isinstance(canonical_bytes, bytes) or canonical_bytes != canonical_json_bytes_v1(business_payload):
        raise KnowledgeOutboxContractError("payload_canonical_bytes 与 JSONB 固定字段集不一致")
    checked = _require_digest(digest, field_name="payload_digest", optional=False)
    if checked != sha256(canonical_bytes).digest():
        raise KnowledgeOutboxContractError("payload_digest 与规范字节不一致")
    if requires_server_result:
        if checked is None:
            raise KnowledgeOutboxContractError("访问变化 payload_digest 缺失")
        _validate_access_change_server_result_v1(
            server_result,
            task_space_ref=task_space_ref,
            business_payload=business_payload,
            payload_digest=checked,
        )


def _validate_access_change_server_result_v1(
    value: object,
    *,
    task_space_ref: str | None,
    business_payload: Mapping[str, object],
    payload_digest: bytes,
) -> None:
    """重验成功访问发布后由数据库追加的精确六字段结果。"""

    expected_fields = {
        "access_revision",
        "readback_digest",
        "readback_matches",
        "record_digest",
        "repository_snapshot_ref",
        "space_ref",
    }
    if not isinstance(value, Mapping) or set(value) != expected_fields:
        raise KnowledgeOutboxContractError("访问变化 server_verified_result 字段缺失或包含未登记字段")
    revision = value.get("access_revision")
    if (
        not isinstance(revision, str)
        or _UINT64_DECIMAL_TEXT.fullmatch(revision) is None
        or int(revision) > _MAX_UINT64
        or business_payload.get("access_revision") != int(revision)
    ):
        raise KnowledgeOutboxContractError("访问变化 access_revision 未绑定业务输入")
    if value.get("space_ref") != task_space_ref:
        raise KnowledgeOutboxContractError("访问变化 space_ref 未绑定任务")
    expected_digest = "sha256:" + payload_digest.hex()
    readback_digest = require_sha256_text_v1(value.get("readback_digest"), field_name="readback_digest")
    if readback_digest != expected_digest:
        raise KnowledgeOutboxContractError("访问变化 readback_digest 未绑定规范业务字节")
    if value.get("readback_matches") is not True:
        raise KnowledgeOutboxContractError("访问变化 readback_matches 必须为 true")
    repository_ref = value.get("repository_snapshot_ref")
    if (
        not isinstance(repository_ref, str)
        or not repository_ref
        or any(ord(character) < 0x20 or 0x7F <= ord(character) <= 0x9F for character in repository_ref)
    ):
        raise KnowledgeOutboxContractError("访问变化 repository_snapshot_ref 无效")
    record_digest = require_sha256_text_v1(value.get("record_digest"), field_name="record_digest")
    if record_digest != expected_digest:
        raise KnowledgeOutboxContractError("访问变化 record_digest 未绑定规范业务字节")


def _validate_reconciliation_identity(
    payload: Mapping[str, object],
    *,
    attempt_count: int,
    state: OutboxTaskStateV1,
) -> datetime | None:
    """验证数据库领取时写入且后续对账不得替换的原始 claimed_at。"""

    reconciliation = payload.get("reconciliation")
    if attempt_count == 0:
        if state is not OutboxTaskStateV1.PENDING or reconciliation is not None:
            raise KnowledgeOutboxContractError("未领取任务的 reconciliation 身份非法")
        return None
    if not isinstance(reconciliation, Mapping) or not all(isinstance(key, str) for key in reconciliation):
        raise KnowledgeOutboxContractError("已领取任务缺少 reconciliation 身份")
    keys = set(reconciliation)
    if keys not in ({"claimed_at"}, {"claimed_at", "reconcile_only"}):
        raise KnowledgeOutboxContractError("reconciliation 字段缺失或包含未登记字段")
    if "reconcile_only" in reconciliation and reconciliation["reconcile_only"] is not True:
        raise KnowledgeOutboxContractError("reconcile_only 只能为严格 true")
    return parse_outbox_utc_timestamp_v1(reconciliation["claimed_at"], field_name="reconciliation.claimed_at")


def parse_outbox_utc_timestamp_v1(value: object, *, field_name: str) -> datetime:
    """统一解析任务中的显式 UTC 时间，接受数据库的 +00:00 和发布记录的 Z。"""

    if not isinstance(value, str) or not value:
        raise KnowledgeOutboxContractError(f"{field_name} 必须为 UTC 时间文本")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise KnowledgeOutboxContractError(f"{field_name} 必须为 UTC 时间文本") from None
    if parsed.utcoffset() != UTC.utcoffset(parsed):
        raise KnowledgeOutboxContractError(f"{field_name} 必须为 UTC 时间文本")
    return parsed.astimezone(UTC)


def _require_uuidv7(value: object, *, field_name: str) -> str:
    """验证规范小写 RFC 9562 UUIDv7。"""

    if not isinstance(value, str):
        raise KnowledgeOutboxContractError(f"{field_name} 必须为 UUIDv7")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise KnowledgeOutboxContractError(f"{field_name} 必须为 UUIDv7") from None
    if parsed.version != 7 or str(parsed) != value:
        raise KnowledgeOutboxContractError(f"{field_name} 必须为规范 UUIDv7")
    return value


def _require_uint64(value: object, *, field_name: str) -> int:
    """拒绝 bool、负数与超过无符号 64 位范围的修订值。"""

    if type(value) is not int or not 0 <= value <= _MAX_UINT64:
        raise KnowledgeOutboxContractError(f"{field_name} 必须为 uint64")
    return value


def _require_utc(value: object, *, field_name: str) -> datetime:
    """拒绝无时区或非 UTC 的 PostgreSQL 时间固定字段集。"""

    if not isinstance(value, datetime) or value.utcoffset() != UTC.utcoffset(value):
        raise KnowledgeOutboxContractError(f"{field_name} 必须为 UTC datetime")
    return value


def _require_digest(value: object, *, field_name: str, optional: bool) -> bytes | None:
    """验证可选或必填的原始 SHA-256。"""

    if value is None and optional:
        return None
    if not isinstance(value, bytes) or len(value) != 32:
        raise KnowledgeOutboxContractError(f"{field_name} 必须为 32 字节 SHA-256")
    return value


def require_sha256_text_v1(value: object, *, field_name: str) -> str:
    """供任务结果验证器复用带算法前缀的小写 SHA-256 约束。

    参数:
        value（object）表示待执行结构、范围或标识格式校验的输入值。
        field_name（str）表示错误信息和记录中使用的固定字段名称。

    返回:
        str: 返回经格式与范围校验后的规范值；无效输入以领域错误拒绝。
    """

    if not isinstance(value, str) or _SHA256_TEXT.fullmatch(value) is None:
        raise KnowledgeOutboxContractError(f"{field_name} 必须为 sha256 文本")
    return value


__all__ = [
    "DueScanTypeV1",
    "KnowledgeOutboxContractError",
    "ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1",
    "OutboxClaimActionV1",
    "OutboxTaskCompletionV1",
    "OutboxTaskStateV1",
    "OutboxTaskTypeV1",
    "OutboxTaskV1",
    "require_sha256_text_v1",
    "task_profile_runtime_seconds_v1",
]
