"""绑定已领取删除义务、治理修订与完成结果，限定应用维护窗口和内容清理范围。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.governance.cas_reclaim import CasDeletionSlotV1
from knowledge_base.domain.governance.outbox import OutboxTaskStateV1, OutboxTaskTypeV1, OutboxTaskV1

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_CONTENT_KINDS = frozenset({"source_cas", "canonical_content", "evidence_content"})
_TRIGGER_KINDS = frozenset({"space", "source_version", "source_lineage", "knowledge_version"})
_CONTEXT_FIELDS = frozenset(
    {
        "schema_version",
        "space_ref",
        "obligation_ref",
        "governance_operation_ref",
        "trigger_object_kind",
        "trigger_object_ref",
        "target_kind",
        "target_ref",
        "effect_kind",
        "effect_ref",
        "effect_digest",
        "effect_revision",
    }
)
_PAYLOAD_FIELDS = frozenset(
    {
        "space_ref",
        "obligation_ref",
        "target_kind",
        "target_ref",
        "due_at",
        "server_governance_context",
    }
)
_APPLICATION_CONTEXT_FIELDS = _CONTEXT_FIELDS | {
    "effective_at",
    "change_object_kind",
    "change_object_ref",
}


def require_application_terminal_binding_v1(
    task: OutboxTaskV1, original: OneShotTaskInputV1,
) -> Mapping[str, object]:
    """把 PostgreSQL 精确终态重绑到原密封输入；普通失败不授予原任务资源清理权限。

    参数:
        task（OutboxTaskV1）表示控制角色只读取得的原 outbox 完整行。
        original（OneShotTaskInputV1）表示宿主从原任务残留独立恢复的完整任务输入。

    返回:
        Mapping[str, object]: 与原任务及摘要一致的应用结果，宿主身份仍由适配器独立核验。
    """
    binding = GovernedApplicationDeletionBindingV1.from_task_input(original)
    payload = task.payload_object()
    result = payload.pop("server_verified_result", None)
    payload.pop("reconciliation", None)
    if (task.task_type is not OutboxTaskTypeV1.DELETION or task.space_ref != binding.space_ref
            or task.outbox_ref != original.outbox_ref or task.operation_ref != original.operation_ref
            or task.attempt_count != original.attempt_count or task.database_claimed_at != original.database_claimed_at
            or canonical_json_bytes_v1(payload) != canonical_json_bytes_v1(original.task_input_object())
            or task.completed_at is None or task.external_result_digest is None or not isinstance(result, Mapping)):
        raise KnowledgeContractError("application_terminal_task_identity_invalid")
    if sha256(canonical_json_bytes_v1(result)).digest() != task.external_result_digest:
        raise KnowledgeContractError("application_terminal_result_digest_mismatch")
    if task.state is OutboxTaskStateV1.SUCCEEDED:
        verified = ApplicationPostgresDeletionResultV1.from_object(result)
        verified.verify_for(binding, due_at=ApplicationMaintenanceWindowV1.from_task_input(original).expires_at)
    elif task.state is OutboxTaskStateV1.FAILED:
        require_application_interruption_binding_v1(result, original)
    else:
        raise KnowledgeContractError("application_terminal_task_state_invalid")
    return result


def require_application_interruption_binding_v1(value: Mapping[str, object], original: OneShotTaskInputV1) -> None:
    """将宿主中断结果绑定到原义务、原任务及双时钟；不以中断证明内容清退。

    参数:
        value（Mapping[str, object]）表示宿主适配器核验身份与终止状态的完整证明。
        original（OneShotTaskInputV1）表示同一原领取任务及其不可续期的双时钟锚点。
    """
    binding = GovernedApplicationDeletionBindingV1.from_task_input(original)
    if (value.get("terminated_incomplete") is not True or value.get("reconcile_only") is not True
            or value.get("outbox_ref") != original.outbox_ref or value.get("obligation_ref") != binding.obligation_ref
            or value.get("task_input_digest") != original.input_digest
            or value.get("host_boot_id") != original.host_boot_id):
        raise KnowledgeContractError("application_termination_identity_invalid")
    observed = value.get("observed_at")
    if (not isinstance(observed, str)
            or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]{6}Z", observed) is None):
        raise KnowledgeContractError("application_termination_time_invalid")
    observed_at = datetime.fromisoformat(observed.replace("Z", "+00:00"))
    if observed_at < original.database_claimed_at:
        raise KnowledgeContractError("application_termination_time_invalid")
    elapsed = value.get("elapsed_boottime_ns")
    if (not isinstance(elapsed, str) or re.fullmatch(r"0|[1-9][0-9]{0,19}", elapsed) is None
            or int(elapsed) > (1 << 64) - 1):
        raise KnowledgeContractError("application_termination_boottime_invalid")
    if value.get("termination_kind") == "deadline_exhausted":
        if (observed_at < ApplicationMaintenanceWindowV1.from_task_input(original).expires_at
                and int(elapsed) < 300_000_000_000):
            raise KnowledgeContractError("application_termination_before_original_deadline")
    elif value.get("termination_kind") != "producer_failed":
        raise KnowledgeContractError("application_termination_kind_invalid")


@dataclass(frozen=True, slots=True)
class ApplicationMaintenanceWindowV1:
    """从原密封领取派生应用五分钟窗口，不修改父任务的 7200 秒身份。"""

    started_at: datetime
    expires_at: datetime
    host_boot_id: str
    started_boottime_ns: int
    expires_boottime_ns: int

    @classmethod
    def from_task_input(cls, task_input: OneShotTaskInputV1) -> ApplicationMaintenanceWindowV1:
        """核对原义务截止，但仅以本次原领取双时钟形成不可续期的执行窗口。

        参数:
            task_input（OneShotTaskInputV1）表示不可改写的已领取应用删除任务。

        返回:
            ApplicationMaintenanceWindowV1: producer 和独立 observer 共同消费的原窗口。
        """
        GovernedApplicationDeletionBindingV1.from_task_input(task_input)
        raw = task_input.task_input_object().get("due_at")
        if not isinstance(raw, str) or re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", raw,
        ) is None:
            raise KnowledgeContractError("application_maintenance_due_at_invalid")
        try:
            datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            raise KnowledgeContractError("application_maintenance_due_at_invalid") from None
        return cls(
            task_input.database_claimed_at, task_input.database_claimed_at + timedelta(seconds=300),
            task_input.host_boot_id, task_input.preclaim_boottime_ns,
            min(task_input.profile_deadline_boottime_ns, task_input.preclaim_boottime_ns + 300_000_000_000),
        )

    def remaining_seconds_at(self, now: datetime, boottime_ns: int, host_boot_id: str) -> float:
        """复核同宿主双时钟，返回原窗口余量；时钟倒退、跨启动或任一截止到达均拒绝。

        参数:
            now（datetime）表示当前实际 UTC 时间。
            boottime_ns（int）表示当前实际 CLOCK_BOOTTIME 纳秒。
            host_boot_id（str）表示当前内核启动身份。

        返回:
            float: UTC 与 BOOTTIME 中较小的正剩余秒数，不为新进程续窗。
        """
        if (not isinstance(now, datetime) or now.utcoffset() != timedelta(0)
                or type(boottime_ns) is not int or host_boot_id != self.host_boot_id
                or not self.started_at <= now < self.expires_at
                or not self.started_boottime_ns <= boottime_ns < self.expires_boottime_ns):
            raise KnowledgeContractError("application_maintenance_original_deadline_exhausted")
        return min((self.expires_at - now).total_seconds(), (self.expires_boottime_ns - boottime_ns) / 1e9)


@dataclass(frozen=True, slots=True)
class GovernedApplicationDeletionBindingV1:
    """保存应用清理的原访问变更或版本删除受理依据，不接收旧正文或授权开关。"""

    space_ref: str
    obligation_ref: str
    governance_operation_ref: str
    trigger_object_kind: str
    trigger_object_ref: str
    target_kind: str
    target_ref: str
    effect_kind: str
    effect_ref: str
    effect_digest: str
    effect_revision: int
    effective_at: datetime
    change_object_kind: str
    change_object_ref: str

    def __post_init__(self) -> None:
        """按访问变更或原版本删除核对窄范围；两种修订各归原控制对象。"""
        for field in (
            "space_ref", "obligation_ref", "governance_operation_ref", "trigger_object_ref",
            "effect_ref", "change_object_ref",
        ):
            require_uuidv7_v1(getattr(self, field), field_name=field)
        if (
            not isinstance(self.target_kind, str) or self.target_kind not in {"cache", "grounded_answer"}
            or self.effect_kind != (
                "version_delete_accepted" if self.trigger_object_kind == "knowledge_version"
                else "committed_access_change"
            )
            or self.target_ref != self.trigger_object_ref
            or not isinstance(self.effect_digest, str) or _DIGEST.fullmatch(self.effect_digest) is None
            or type(self.effect_revision) is not int or not 1 <= self.effect_revision <= 9_007_199_254_740_991
            or not isinstance(self.effective_at, datetime) or self.effective_at.utcoffset() != UTC.utcoffset(None)
        ):
            raise KnowledgeContractError("governed_application_deletion_context_invalid")
        if self.trigger_object_kind == "space":
            valid = (
                self.trigger_object_ref == self.space_ref == self.change_object_ref
                and self.change_object_kind == "space"
            )
        elif self.trigger_object_kind == "source_lineage":
            valid = self.change_object_kind == "source" and self.change_object_ref == self.trigger_object_ref
        elif self.trigger_object_kind == "source_version":
            valid = self.change_object_kind == "source"
        elif self.trigger_object_kind == "operation":
            valid = (
                self.trigger_object_ref == self.governance_operation_ref
                and self.change_object_kind in {"material", "source"}
            )
        elif self.trigger_object_kind == "knowledge_version":
            valid = (
                self.target_kind == "grounded_answer" and self.effect_ref == self.governance_operation_ref
                and self.change_object_kind == "knowledge_version" and self.change_object_ref == self.trigger_object_ref
            )
        else:
            valid = False
        if not valid:
            raise KnowledgeContractError("governed_application_deletion_scope_invalid")

    @classmethod
    def from_task_input(cls, task_input: OneShotTaskInputV1) -> GovernedApplicationDeletionBindingV1:
        """只解析已领取应用义务的十五字段服务器上下文，拒绝与另一个任务拼接。

        参数:
            task_input（OneShotTaskInputV1）表示原领取和宿主完整身份已经密封的任务。

        返回:
            GovernedApplicationDeletionBindingV1: 可由私有适配器转换为应用中立绑定的元数据。
        """
        if task_input.task_code != "kb-deletion-once":
            raise KnowledgeContractError("governed_application_deletion_context_mismatch")
        return cls._from_payload(task_input.task_input_object(), operation_ref=task_input.operation_ref)

    @classmethod
    def from_task(cls, task: OutboxTaskV1) -> GovernedApplicationDeletionBindingV1:
        """从原数据库任务解析同一应用生效事实，只移除既有对账元数据。

        参数:
            task（OutboxTaskV1）表示控制面实际持有的原任务，不构造宿主启动锚点。

        返回:
            GovernedApplicationDeletionBindingV1: 与应用工作器使用同一解析器得到的原义务绑定。
        """
        if task.task_type is not OutboxTaskTypeV1.DELETION:
            raise KnowledgeContractError("governed_application_deletion_context_mismatch")
        binding = cls._from_payload(
            {key: value for key, value in task.payload_object().items() if key != "reconciliation"},
            operation_ref=task.operation_ref,
        )
        if binding.space_ref != task.space_ref:
            raise KnowledgeContractError("governed_application_deletion_context_mismatch")
        return binding

    @classmethod
    def _from_payload(
        cls, payload: Mapping[str, object], *, operation_ref: str,
    ) -> GovernedApplicationDeletionBindingV1:
        """唯一解析十五字段上下文及其原顶层义务，不补缺失治理事实。"""
        context = payload.get("server_governance_context")
        if (
            set(payload) != _PAYLOAD_FIELDS
            or not isinstance(context, Mapping) or set(context) != _APPLICATION_CONTEXT_FIELDS
            or type(context["schema_version"]) is not int or context["schema_version"] != 1
            or context["governance_operation_ref"] != operation_ref
            or any(
                context[field] != payload[field]
                for field in ("space_ref", "obligation_ref", "target_kind", "target_ref")
            )
        ):
            raise KnowledgeContractError("governed_application_deletion_context_mismatch")
        fields = {field: value for field, value in context.items() if field != "schema_version"}
        timestamp = fields["effective_at"]
        if not isinstance(timestamp, str):
            raise KnowledgeContractError("governed_application_deletion_time_invalid")
        try:
            fields["effective_at"] = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            raise KnowledgeContractError("governed_application_deletion_time_invalid") from None
        return cls(**fields)


@dataclass(frozen=True, slots=True)
class GovernedContentDeletionBindingV1:
    """保留同一治理生效事实与精确物理对象身份，不接收路径或授权布尔值。"""

    space_ref: str
    obligation_ref: str
    governance_operation_ref: str
    trigger_object_kind: str
    trigger_object_ref: str
    target_kind: str
    target_ref: str
    effect_kind: str
    effect_ref: str
    effect_digest: str
    effect_revision: int

    cas_slot: CasDeletionSlotV1 | None = None

    def __post_init__(self) -> None:
        """拒绝非规范引用、治理范围交换及把版本删除伪装为发布生效事实。"""
        for field in (
            "space_ref", "obligation_ref", "governance_operation_ref", "trigger_object_ref", "effect_ref",
        ):
            require_uuidv7_v1(getattr(self, field), field_name=field)
        if (
            not isinstance(self.trigger_object_kind, str)
            or self.trigger_object_kind not in _TRIGGER_KINDS
            or not isinstance(self.target_kind, str)
            or self.target_kind not in _CONTENT_KINDS
        ):
            raise KnowledgeContractError("governed_deletion_target_unregistered")
        if self.trigger_object_kind == "space" and self.trigger_object_ref != self.space_ref:
            raise KnowledgeContractError("governed_deletion_space_mismatch")
        if not isinstance(self.effect_digest, str) or _DIGEST.fullmatch(self.effect_digest) is None:
            raise KnowledgeContractError("governed_deletion_effect_digest_invalid")
        if type(self.effect_revision) is not int or not 1 <= self.effect_revision <= 9_007_199_254_740_991:
            raise KnowledgeContractError("governed_deletion_effect_revision_invalid")
        if self.trigger_object_kind == "knowledge_version":
            if (
                self.effect_kind != "version_delete_accepted"
                or self.effect_ref != self.governance_operation_ref
                or self.target_kind not in {"evidence_content", "canonical_content"}
            ):
                raise KnowledgeContractError("governed_deletion_version_effect_invalid")
        elif self.effect_kind != "committed_access_change":
            raise KnowledgeContractError("governed_deletion_access_effect_invalid")
        if self.target_kind == "evidence_content":
            version_ref, _attempt_ref, _digest = parse_governed_evidence_target_ref_v1(self.target_ref)
            if self.trigger_object_kind == "knowledge_version" and version_ref != self.trigger_object_ref:
                raise KnowledgeContractError("governed_deletion_version_mismatch")
        elif not isinstance(self.target_ref, str) or _DIGEST.fullmatch(self.target_ref) is None:
            raise KnowledgeContractError("governed_deletion_cas_target_invalid")

    @classmethod
    def from_task_input(cls, task_input: OneShotTaskInputV1) -> GovernedContentDeletionBindingV1:
        """核对领取事务返回的十二字段治理上下文与同一密封任务。

        参数:
            task_input（OneShotTaskInputV1）表示已领取且摘要固定的唯一删除任务。

        返回:
            GovernedContentDeletionBindingV1: 通过范围和生效事实形状校验的单对象绑定。
        """
        payload = task_input.task_input_object()
        context = payload.get("server_governance_context")
        if (
            task_input.task_code != "kb-deletion-once"
            or set(payload) != _PAYLOAD_FIELDS
            or not isinstance(context, Mapping)
            or set(context)
            != (
                _CONTEXT_FIELDS | {"cas_slot"}
                if payload.get("target_kind") in {"source_cas", "canonical_content"}
                else _CONTEXT_FIELDS
            )
            or type(context["schema_version"]) is not int
            or context["schema_version"] != 1
        ):
            raise KnowledgeContractError("governed_deletion_context_invalid")
        if (
            any(
                context[field] != payload[field]
                for field in ("space_ref", "obligation_ref", "target_kind", "target_ref")
            )
            or context["governance_operation_ref"] != task_input.operation_ref
        ):
            raise KnowledgeContractError("governed_deletion_context_mismatch")
        fields = {field: value for field, value in context.items() if field != "schema_version"}
        if "cas_slot" in fields:
            slot = CasDeletionSlotV1.from_object(fields["cas_slot"])
            if slot.outbox_ref != task_input.outbox_ref:
                raise KnowledgeContractError("governed_deletion_cas_slot_mismatch")
            fields["cas_slot"] = slot
        return cls(**fields)

    @property
    def is_space_cas(self) -> bool:
        """仅原始与规范正文类别使用现有工作器所有的空间 CAS。

        返回:
            bool: 目标属于空间 CAS 时为真；已发布的版本证据副本为假。
        """
        return self.target_kind in {"source_cas", "canonical_content"}


def parse_governed_evidence_target_ref_v1(value: object) -> tuple[str, str, str]:
    """只解析版本、尝试和内容摘要三项内部引用，禁止任意相对或绝对路径。

    参数:
        value（object）表示未经信任的治理证据副本引用。

    返回:
        tuple[str, str, str]: 规范版本 UUID、尝试 UUID 与带算法前缀的 SHA-256。
    """
    if not isinstance(value, str):
        raise KnowledgeContractError("governed_evidence_target_invalid")
    parts = value.split("|")
    if len(parts) != 3 or _DIGEST.fullmatch(parts[2]) is None:
        raise KnowledgeContractError("governed_evidence_target_invalid")
    version = require_uuidv7_v1(parts[0], field_name="knowledge_version_ref")
    attempt = require_uuidv7_v1(parts[1], field_name="attempt_ref")
    return version, attempt, parts[2]


def require_governed_postgres_deletion_context_v1(task_input: OneShotTaskInputV1) -> None:
    """核对 PostgreSQL 原准备或依赖载荷附带的十二字段治理生效事实。

    参数:
        task_input（OneShotTaskInputV1）表示同一领取事务形成的 PostgreSQL 删除任务。
    """
    payload = task_input.task_input_object()
    context = payload.get("server_governance_context")
    if (
        task_input.task_code != "kb-deletion-once" or not isinstance(context, Mapping)
        or set(context) != _CONTEXT_FIELDS or type(context["schema_version"]) is not int
        or context["schema_version"] != 1
        or context["governance_operation_ref"] != task_input.operation_ref
        or any(context[key] != payload.get(key) for key in ("space_ref", "obligation_ref", "target_kind", "target_ref"))
    ):
        raise KnowledgeContractError("governed_postgres_deletion_context_mismatch")
    for key in ("space_ref", "obligation_ref", "governance_operation_ref", "trigger_object_ref", "effect_ref"):
        require_uuidv7_v1(context[key], field_name=key)
    kind, trigger, target = context["target_kind"], context["trigger_object_kind"], context["target_ref"]
    if (
        kind not in {"postgres_relation", "postgres_wal", "identifier_alias"}
        or trigger not in _TRIGGER_KINDS
        or (trigger == "space" and context["trigger_object_ref"] != context["space_ref"])
        or not isinstance(context["effect_digest"], str) or _DIGEST.fullmatch(context["effect_digest"]) is None
        or type(context["effect_revision"]) is not int or not 1 <= context["effect_revision"] <= 9_007_199_254_740_991
    ):
        raise KnowledgeContractError("governed_postgres_deletion_context_invalid")
    if trigger == "knowledge_version":
        if context["effect_kind"] != "version_delete_accepted" or context["effect_ref"] != task_input.operation_ref:
            raise KnowledgeContractError("governed_postgres_deletion_version_effect_invalid")
    elif context["effect_kind"] != "committed_access_change":
        raise KnowledgeContractError("governed_postgres_deletion_access_effect_invalid")
    if kind == "identifier_alias":
        require_uuidv7_v1(target, field_name="alias_ref")
    elif target != f"{kind}|{trigger}|{context['trigger_object_ref']}":
        raise KnowledgeContractError("governed_postgres_deletion_target_invalid")
