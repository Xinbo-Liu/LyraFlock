"""锁定删除候选与宿主领取前观察的输入；不制造已领取任务或生产者运行身份。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256

from agent_contracts.knowledge.primitives import (
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.governance.outbox import OutboxTaskStateV1, OutboxTaskTypeV1, OutboxTaskV1

_FIELDS = frozenset(
    {
        "schema_version",
        "outbox_ref",
        "operation_ref",
        "space_ref",
        "task_code",
        "attempt_count",
        "created_at",
        "payload",
    }
)
_CONTEXT_FIELDS = frozenset(
    {
        "schema_version",
        "space_ref",
        "obligation_ref",
        "operation_ref",
        "trigger_object_kind",
        "trigger_object_ref",
        "target_kind",
        "target_ref",
    }
)
_GOVERNED_TRIGGERS = frozenset({"space", "source_version", "source_lineage", "knowledge_version", "operation"})
_SERVER_FIELDS = frozenset(
    {
        "server_claim_context",
        "server_context",
        "server_cas_context",
        "server_governance_context",
        "server_preparation",
        "server_dependency",
        "reconciliation",
    }
)
DELETION_CLAIM_TASK_TYPES_V1 = frozenset(
    {
        OutboxTaskTypeV1.DELETION,
        OutboxTaskTypeV1.QDRANT_CONTROL,
    }
)


@dataclass(frozen=True, slots=True)
class DeletionClaimInspectionV1:
    """保存同行锁候选的完整业务载荷与服务器义务范围，没有旧或新 producer 锚点。"""

    outbox_ref: str
    operation_ref: str
    space_ref: str | None
    task_code: str
    attempt_count: int
    created_at: datetime
    payload_bytes: bytes

    def __post_init__(self) -> None:
        """核对固定任务类型、八字段领取上下文与原业务身份。"""
        require_uuidv7_v1(self.outbox_ref, field_name="outbox_ref")
        require_uuidv7_v1(self.operation_ref, field_name="operation_ref")
        if self.space_ref is not None:
            require_uuidv7_v1(self.space_ref, field_name="space_ref")
        if (
            self.task_code not in {task_type.value for task_type in DELETION_CLAIM_TASK_TYPES_V1}
            or type(self.attempt_count) is not int
            or not 0 <= self.attempt_count < (1 << 32) - 1
            or not isinstance(self.created_at, datetime)
            or self.created_at.utcoffset() != UTC.utcoffset(None)
        ):
            raise ValueError("deletion_claim_identity_invalid")
        payload = self.payload()
        context = payload.get("server_claim_context")
        if context is None:
            if self.task_code != OutboxTaskTypeV1.QDRANT_CONTROL.value or "obligation_ref" in payload:
                raise ValueError("deletion_claim_context_missing")
            return
        if not isinstance(context, Mapping) or set(context) != _CONTEXT_FIELDS:
            raise ValueError("deletion_claim_context_invalid")
        if (
            type(context["schema_version"]) is not int
            or context["schema_version"] != 1
            or context["operation_ref"] != self.operation_ref
            or context["space_ref"] != self.space_ref
            or any(
                context[name] != payload.get(name)
                for name in ("space_ref", "obligation_ref", "target_kind", "target_ref")
            )
            or context["trigger_object_kind"] not in _GOVERNED_TRIGGERS | {"build_attempt", "cas_publication"}
        ):
            raise ValueError("deletion_claim_context_mismatch")
        for name in ("space_ref", "obligation_ref", "trigger_object_ref"):
            require_uuidv7_v1(context[name], field_name=name)
        if not isinstance(context["target_kind"], str) or not isinstance(context["target_ref"], str):
            raise ValueError("deletion_claim_target_invalid")

    @classmethod
    def from_task(cls, task: OutboxTaskV1) -> DeletionClaimInspectionV1:
        """从未改变状态的 inspect_next 行形成原候选，不伪造 claimed_at。

        参数:
            task（OutboxTaskV1）表示当前事务已锁定的 pending 或可重试 failed 行。

        返回:
            DeletionClaimInspectionV1: 当前行的不可变宿主观察输入。
        """
        if task.state not in {OutboxTaskStateV1.PENDING, OutboxTaskStateV1.FAILED}:
            raise ValueError("deletion_claim_candidate_state_invalid")
        return cls(
            task.outbox_ref,
            task.operation_ref,
            task.space_ref,
            task.task_type.value,
            task.attempt_count,
            task.created_at,
            canonical_json_bytes_v1(task.payload_object()),
        )

    @classmethod
    def from_bytes(cls, raw: bytes) -> DeletionClaimInspectionV1:
        """重建 FD 传入的规范候选；拒绝额外路径、时间锚点和 producer 身份。

        参数:
            raw（bytes）表示 broker 有界稳定读取的规范 JSON。

        返回:
            DeletionClaimInspectionV1: 已完成字段闭集和规范字节复核的候选。
        """
        value = decode_canonical_json_object_v1(raw, field_name="deletion claim")
        if set(value) != _FIELDS or type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise ValueError("deletion_claim_fields_invalid")
        attempt, created, code, payload = (
            value["attempt_count"],
            value["created_at"],
            value["task_code"],
            value["payload"],
        )
        if (
            type(attempt) is not int
            or not isinstance(created, str)
            or not isinstance(code, str)
            or not isinstance(payload, Mapping)
        ):
            raise ValueError("deletion_claim_fields_invalid")
        result = cls(
            require_uuidv7_v1(value["outbox_ref"], field_name="outbox_ref"),
            require_uuidv7_v1(value["operation_ref"], field_name="operation_ref"),
            None if value["space_ref"] is None else require_uuidv7_v1(value["space_ref"], field_name="space_ref"),
            code,
            attempt,
            datetime.fromisoformat(created.replace("Z", "+00:00")),
            canonical_json_bytes_v1(payload),
        )
        if raw != result.canonical_bytes:
            raise ValueError("deletion_claim_noncanonical")
        return result

    def payload(self) -> dict[str, object]:
        """恢复私有副本，防止调用方改写行锁下观察的身份。

        返回:
            dict[str, object]: 原候选完整载荷的新对象。
        """
        return dict(decode_canonical_json_object_v1(self.payload_bytes, field_name="deletion candidate payload"))

    @property
    def requires_space_parent_absence(self) -> bool:
        """治理义务必须核对同空间导入、构建及 live CAS 备份消费者。

        返回:
            bool: 服务器明确登记治理触发范围时为真。
        """
        context = self.payload().get("server_claim_context")
        return isinstance(context, Mapping) and context["trigger_object_kind"] in _GOVERNED_TRIGGERS

    @property
    def canonical_bytes(self) -> bytes:
        """编码八字段候选记录，不包含任何领取完成声明。

        返回:
            bytes: 当前候选的 RFC 8785 规范字节。
        """
        return canonical_json_bytes_v1(
            {
                "schema_version": 1,
                "outbox_ref": self.outbox_ref,
                "operation_ref": self.operation_ref,
                "space_ref": self.space_ref,
                "task_code": self.task_code,
                "attempt_count": self.attempt_count,
                "created_at": self.created_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "payload": self.payload(),
            }
        )

    @property
    def input_digest(self) -> str:
        """绑定候选读取；该摘要不能冒充稍后实际 task_input_digest。

        返回:
            str: 候选规范字节的 SHA-256。
        """
        return "sha256:" + sha256(self.canonical_bytes).hexdigest()

    def require_claimed_task(self, task: OutboxTaskV1) -> None:
        """核第二次领取的同一行与原业务载荷，新增服务器能力由其实际消费者另验。

        参数:
            task（OutboxTaskV1）表示同事务 claim_inspected 返回的真实运行行。
        """
        if (
            task.state is not OutboxTaskStateV1.RUNNING
            or task.created_at != self.created_at
            or task.space_ref != self.space_ref
            or task.database_claimed_at is None
            or task.reconcile_only
            or task.external_result_digest is not None
        ):
            raise ValueError("deletion_claim_changed")
        self._require_identity(
            task.outbox_ref, task.operation_ref, task.task_type.value, task.attempt_count, task.payload_object()
        )

    def require_task_input(self, task_input: OneShotTaskInputV1) -> None:
        """在首次 create 前再次核对原候选与实际密封领取输入。

        参数:
            task_input（OneShotTaskInputV1）表示数据库领取后构造的真实 producer 输入。
        """
        self._require_identity(
            task_input.outbox_ref,
            task_input.operation_ref,
            task_input.task_code,
            task_input.attempt_count,
            task_input.task_input_object(),
        )

    def _require_identity(
        self, outbox_ref: str, operation_ref: str, task_code: str, attempt_count: int, payload: Mapping[str, object]
    ) -> None:
        """只有同任务下一次尝试可消费一次观察，任一业务字段变化均拒绝。"""
        if (
            outbox_ref != self.outbox_ref
            or operation_ref != self.operation_ref
            or task_code != self.task_code
            or attempt_count != self.attempt_count + 1
            or _business_bytes(payload, task_code=task_code, outbox_ref=outbox_ref)
               != _business_bytes(self.payload(), task_code=self.task_code, outbox_ref=self.outbox_ref)
            or "server_claim_context" in payload
        ):
            raise ValueError("deletion_claim_changed")


def _business_bytes(payload: Mapping[str, object], *, task_code: str, outbox_ref: str) -> bytes:
    """保留全部业务键；新应用 attempt 只退休 SQL 先前已采用的未完成结果，不将其当删除授权。"""
    excluded = _SERVER_FIELDS
    result = payload.get("server_verified_result")
    if (task_code == OutboxTaskTypeV1.DELETION.value and payload.get("target_kind") in {"cache", "grounded_answer"}
            and isinstance(result, Mapping) and result.get("terminated_incomplete") is True
            and result.get("reconcile_only") is True and result.get("outbox_ref") == outbox_ref
            and result.get("obligation_ref") == payload.get("obligation_ref")):
        excluded = excluded | {"server_verified_result"}
    return canonical_json_bytes_v1({name: value for name, value in payload.items() if name not in excluded})
