"""绑定缺失生产者的原领取身份，由当前只读诊断核对外部事实。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from agent_contracts.knowledge.primitives import (
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.foundation.collection_identity import RETRIEVAL_COLLECTION
from knowledge_base.domain.governance.access_change import ACCESS_CHANGE_RESULT_FIELDS_V1, AccessChangePublishRecordV1
from knowledge_base.domain.governance.outbox import (
    ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
    QdrantControlActionV1,
    task_profile_runtime_seconds_v1,
)

_FIELDS = frozenset({
    "schema_version", "outbox_ref", "operation_ref", "attempt_count", "database_claimed_at", "task_code", "payload",
})
TASK_DIAGNOSTIC_TYPES_V1 = frozenset({OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, OutboxTaskTypeV1.QDRANT_CONTROL})


def task_diagnostic_profile_v1(task_type: OutboxTaskTypeV1) -> dict[str, object]:
    """从原任务预算生成共用诊断入口，原领取必须经过运行与清理窗口。"""
    if task_type not in TASK_DIAGNOSTIC_TYPES_V1:
        raise ValueError("task_diagnostic_type_unsupported")
    runtime = task_profile_runtime_seconds_v1(task_type)
    return {
        "bind_action": "bind_task_reconcile", "observe_action": "diagnose_task",
        "entrypoint_argument": "--diagnose-task", "owner_kind": "task_diagnostic",
        "minimum_original_claim_age_seconds": runtime + ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1,
        "maximum_runtime_seconds": runtime, "producer_receipt": False,
    }


@dataclass(frozen=True, slots=True)
class TaskDiagnosticRequestV1:
    """保存数据库行锁下原任务的身份；没有旧 boot、container 或 preclaim 字段。"""

    outbox_ref: str
    operation_ref: str
    attempt_count: int
    database_claimed_at: datetime
    payload_bytes: bytes
    task_type: OutboxTaskTypeV1

    def __post_init__(self) -> None:
        """核对一次真实已领取任务的类型、规范载荷及操作身份。"""
        require_uuidv7_v1(self.outbox_ref, field_name="outbox_ref")
        require_uuidv7_v1(self.operation_ref, field_name="operation_ref")
        if type(self.attempt_count) is not int or not 1 <= self.attempt_count <= (1 << 32) - 1:
            raise ValueError("task_diagnostic_attempt_invalid")
        if not isinstance(self.database_claimed_at, datetime) or self.database_claimed_at.utcoffset() != UTC.utcoffset(
            None
        ):
            raise ValueError("task_diagnostic_claim_time_invalid")
        if self.task_type not in TASK_DIAGNOSTIC_TYPES_V1:
            raise ValueError("task_diagnostic_type_unsupported")
        if self.task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH:
            self.record()
        else:
            payload = self.task_input_object()
            if (payload.get("action_code") not in {action.value for action in QdrantControlActionV1}
                    or not isinstance(payload.get("collection_ref"), str)
                    or RETRIEVAL_COLLECTION.fullmatch(str(payload["collection_ref"])) is None):
                raise ValueError("task_diagnostic_qdrant_payload_invalid")

    @classmethod
    def from_task(cls, task: OutboxTaskV1) -> TaskDiagnosticRequestV1:
        """消费受控 inspect 锁定的原行，不重新计算或修改数据库领取时间。

        参数:
            task（OutboxTaskV1）表示数据库已证明经过原 900 秒运行及 300 秒清理窗口的候选。

        返回:
            TaskDiagnosticRequestV1: 包含原身份、原任务类型及规范载荷的诊断输入。
        """
        if (
            task.task_type not in TASK_DIAGNOSTIC_TYPES_V1
            or task.state not in {OutboxTaskStateV1.RUNNING, OutboxTaskStateV1.RESULT_UNKNOWN}
            or task.database_claimed_at is None
        ):
            raise ValueError("task_diagnostic_candidate_invalid")
        payload = {key: value for key, value in task.payload_object().items() if key != "reconciliation"}
        raw = canonical_json_bytes_v1(payload)
        if task.task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH and (
            task.payload_canonical_bytes != raw or task.payload_digest != sha256(raw).digest()
        ):
            raise ValueError("task_diagnostic_candidate_invalid")
        result = cls(
            task.outbox_ref,
            task.operation_ref,
            task.attempt_count,
            task.database_claimed_at,
            raw,
            task.task_type,
        )
        if task.task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH and result.record().space_ref != task.space_ref:
            raise ValueError("task_diagnostic_space_mismatch")
        return result

    @classmethod
    def from_bytes(cls, raw: bytes) -> TaskDiagnosticRequestV1:
        """严格恢复固定诊断输入，拒绝附加路径、旧运行锚点或生产者身份。

        参数:
            raw（bytes）表示经当前 broker 只读 FD 传递的规范字节。

        返回:
            TaskDiagnosticRequestV1: 完成闭集和规范时间校验的原任务身份。
        """
        value = decode_canonical_json_object_v1(raw, field_name="access diagnostic")
        if set(value) != _FIELDS or type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise ValueError("task_diagnostic_fields_invalid")
        claim = value["database_claimed_at"]
        if not isinstance(claim, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z", claim) is None:
            raise ValueError("task_diagnostic_claim_time_invalid")
        if not isinstance(value["payload"], Mapping) or not isinstance(value["task_code"], str):
            raise ValueError("task_diagnostic_record_invalid")
        attempt = value["attempt_count"]
        if type(attempt) is not int:
            raise ValueError("task_diagnostic_attempt_invalid")
        result = cls(
            require_uuidv7_v1(value["outbox_ref"], field_name="outbox_ref"),
            require_uuidv7_v1(value["operation_ref"], field_name="operation_ref"),
            attempt,
            datetime.fromisoformat(claim.replace("Z", "+00:00")),
            canonical_json_bytes_v1(value["payload"]),
            OutboxTaskTypeV1(value["task_code"]),
        )
        if raw != result.canonical_bytes:
            raise ValueError("task_diagnostic_noncanonical")
        return result

    def record(self) -> AccessChangePublishRecordV1:
        """仅为访问发布任务返回已绑定原操作的十字段记录。

        返回:
            AccessChangePublishRecordV1: 不增删业务字段的原不可变记录。
        """
        if self.task_type is not OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH:
            raise ValueError("task_diagnostic_access_record_type_mismatch")
        return AccessChangePublishRecordV1.from_canonical_bytes(self.payload_bytes, operation_ref=self.operation_ref)

    def task_input_object(self) -> dict[str, object]:
        """返回规范原载荷的独立副本，不增加生产者的运行字段。"""
        return dict(decode_canonical_json_object_v1(self.payload_bytes, field_name="task diagnostic payload"))

    @property
    def canonical_bytes(self) -> bytes:
        """编码固定诊断输入，不包含本次诊断或旧生产者的运行身份。

        返回:
            bytes: 包含原任务类型的七字段规范 JSON 字节。
        """
        return canonical_json_bytes_v1(
            {
                "schema_version": 1,
                "outbox_ref": self.outbox_ref,
                "operation_ref": self.operation_ref,
                "attempt_count": self.attempt_count,
                "database_claimed_at": self.database_claimed_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "payload": self.task_input_object(),
                "task_code": self.task_type.value,
            }
        )

    @property
    def input_digest(self) -> str:
        """对原任务诊断输入求摘要，与既有 producer task input 的摘要职责不同。

        返回:
            str: 当前诊断请求的 SHA-256 身份。
        """
        return "sha256:" + sha256(self.canonical_bytes).hexdigest()


def require_task_diagnostic_result_v1(
    value: object, *, request: TaskDiagnosticRequestV1
) -> dict[str, object] | None:
    """严格复核远端原记录不存在或存在且完全匹配的六字段回读。

    参数:
        value（object）表示独立 Restic 实际读取产出的结果；不存在为 None。
        request（TaskDiagnosticRequestV1）表示本次行锁绑定的原任务。

    返回:
        dict[str, object] | None: 已核对原记录身份的结果，不把不可读误当不存在。
    """
    if value is None:
        return None
    if request.task_type is OutboxTaskTypeV1.QDRANT_CONTROL:
        if (not isinstance(value, Mapping) or set(value) != {"effect_absence_verified"}
                or value["effect_absence_verified"] is not False):
            raise ValueError("task_diagnostic_qdrant_result_invalid")
        return {"effect_absence_verified": False}
    record = request.record()
    if (
        not isinstance(value, Mapping)
        or set(value) != set(ACCESS_CHANGE_RESULT_FIELDS_V1)
        or value["space_ref"] != record.space_ref
        or value["access_revision"] != str(record.access_revision)
        or value["record_digest"] != record.record_digest
        or value["readback_digest"] != record.record_digest
        or value["readback_matches"] is not True
        or not isinstance(value["repository_snapshot_ref"], str)
        or re.fullmatch(r"[0-9a-f]{64}", value["repository_snapshot_ref"]) is None
    ):
        raise ValueError("task_diagnostic_readback_mismatch")
    return dict(value)


def require_task_diagnostic_execution_v1(
    value: object, *, request: TaskDiagnosticRequestV1
) -> dict[str, object]:
    """复核本次诊断身份和新截止，不能把这些值解释为原任务运行锚点。

    参数:
        value（object）表示宿主生成的独立诊断身份对象。
        request（TaskDiagnosticRequestV1）表示身份必须绑定的原领取请求。

    返回:
        dict[str, object]: 五字段固定诊断身份的独立副本。
    """
    if not isinstance(value, Mapping) or set(value) != {
        "diagnostic_ref",
        "request_digest",
        "host_boot_id",
        "started_boottime_ns",
        "deadline_boottime_ns",
    }:
        raise ValueError("task_diagnostic_execution_fields_invalid")
    if (
        not isinstance(value["diagnostic_ref"], str)
        or re.fullmatch(r"[0-9a-f]{32}", value["diagnostic_ref"]) is None
        or value["request_digest"] != request.input_digest
        or not isinstance(value["host_boot_id"], str)
        or str(UUID(value["host_boot_id"])) != value["host_boot_id"]
    ):
        raise ValueError("task_diagnostic_execution_identity_invalid")
    start = _boottime_text(value["started_boottime_ns"])
    deadline = _boottime_text(value["deadline_boottime_ns"])
    if deadline - start != task_profile_runtime_seconds_v1(request.task_type) * 1_000_000_000:
        raise ValueError("task_diagnostic_execution_deadline_invalid")
    return dict(value)


def require_task_diagnostic_observation_v1(
    raw: bytes,
    *,
    request: TaskDiagnosticRequestV1,
    identity: Mapping[str, object],
) -> dict[str, object] | None:
    """复核独立只读诊断记录；不存在、匹配存在和错误三种语义严格分开。

    参数:
        raw（bytes）表示独立诊断容器固定结果文件的完整规范字节。
        request（TaskDiagnosticRequestV1）表示原数据库任务与记录。
        identity（Mapping[str, object]）表示 root 为当前诊断生成的固定身份。

    返回:
        dict[str, object] | None: 访问发布的原结果、Qdrant 未能确认缺失的说明，或明确不存在。
    """
    expected = require_task_diagnostic_execution_v1(identity, request=request)
    value = decode_canonical_json_object_v1(raw, field_name="access diagnostic observation")
    if set(value) != {"schema_version", "diagnostic_identity", "result_fields", "observed_at", "observed_boottime_ns"}:
        raise ValueError("task_diagnostic_observation_fields_invalid")
    if (
        type(value["schema_version"]) is not int
        or value["schema_version"] != 1
        or value["diagnostic_identity"] != expected
    ):
        raise ValueError("task_diagnostic_observation_identity_invalid")
    observed = _boottime_text(value["observed_boottime_ns"])
    if (
        not _boottime_text(expected["started_boottime_ns"])
        <= observed
        < _boottime_text(expected["deadline_boottime_ns"])
    ):
        raise ValueError("task_diagnostic_observation_expired")
    utc = value["observed_at"]
    if not isinstance(utc, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z", utc) is None:
        raise ValueError("task_diagnostic_observation_time_invalid")
    datetime.fromisoformat(utc.replace("Z", "+00:00"))
    return require_task_diagnostic_result_v1(value["result_fields"], request=request)


def _boottime_text(value: object) -> int:
    """只接受 uint64 十进制字符串，不允许浮点或超过 JSON 精确整数范围的数字。"""
    if not isinstance(value, str) or re.fullmatch(r"0|[1-9][0-9]{0,19}", value) is None or int(value) > (1 << 64) - 1:
        raise ValueError("task_diagnostic_boottime_invalid")
    return int(value)
