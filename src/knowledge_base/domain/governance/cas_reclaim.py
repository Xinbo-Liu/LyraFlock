"""CAS 发布回收与已采用删除执行者的精确身份，均不接收路径或任意扫描范围。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import TYPE_CHECKING

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_uuidv7_v1,
)

if TYPE_CHECKING:
    from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
    from knowledge_base.domain.governance.outbox import OutboxTaskV1


def _digest(value: object) -> str:
    """核对固定 SHA-256 引用，拒绝自由目标。"""
    if not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
        raise KnowledgeContractError("cas_reclaim_digest_invalid")
    return value


@dataclass(frozen=True, slots=True)
class CasProducerIdentityV1:
    """发布组永久保存的原操作、包/尝试和 claim/worker 身份。"""

    publication_ref: str
    space_ref: str
    operation_ref: str
    producer_kind: str
    producer_ref: str
    producer_claim_ref: str
    collection_digest: str

    def __post_init__(self) -> None:
        """拒绝生产者身份混用及非规范引用。"""
        for field in ("publication_ref", "space_ref", "operation_ref", "producer_ref", "producer_claim_ref"):
            require_uuidv7_v1(getattr(self, field), field_name=field)
        if self.producer_kind not in {"import", "build"}:
            raise KnowledgeContractError("cas_producer_kind_invalid")
        if self.producer_kind == "import" and self.publication_ref != self.producer_claim_ref:
            raise KnowledgeContractError("cas_import_publication_identity_invalid")
        _digest(self.collection_digest)

    @classmethod
    def from_object(cls, value: object) -> CasProducerIdentityV1:
        """读取 PG 冻结的八字段身份，不接受宿主路径和授权布尔值。"""
        fields = set(cls.__dataclass_fields__)
        if (
            not isinstance(value, Mapping)
            or set(value) != fields | {"schema_version"}
            or type(value["schema_version"]) is not int
            or value["schema_version"] != 1
        ):
            raise KnowledgeContractError("cas_producer_identity_invalid")
        return cls(**{name: value[name] for name in fields})

    def to_object(self) -> dict[str, object]:
        """输出数据库结清与宿主证明共同绑定的原身份。"""
        return {"schema_version": 1, **asdict(self)}

    @property
    def absence_digest(self) -> str:
        """计算原生产者规范身份摘要；缺席授权仍须宿主实际核验，摘要本身不证明退出。"""
        return "sha256:" + sha256(canonical_json_bytes_v1(self.to_object())).hexdigest()


@dataclass(frozen=True, slots=True)
class CasDeletionSlotV1:
    """同一对象槽位的原 outbox、唯一 token 和不可回退代次。"""

    outbox_ref: str
    token: str
    generation: int
    size_bytes: int

    def __post_init__(self) -> None:
        """核对删除身份及大小，不允许零代次冒充已领取槽位。"""
        require_uuidv7_v1(self.outbox_ref, field_name="outbox_ref")
        require_uuidv7_v1(self.token, field_name="token")
        if (
            type(self.generation) is not int
            or self.generation <= 0
            or type(self.size_bytes) is not int
            or self.size_bytes < 0
        ):
            raise KnowledgeContractError("cas_deletion_slot_invalid")

    @classmethod
    def from_object(cls, value: object) -> CasDeletionSlotV1:
        """读取受控函数生成的固定四字段槽位。"""
        if not isinstance(value, Mapping) or set(value) != set(cls.__dataclass_fields__):
            raise KnowledgeContractError("cas_deletion_slot_invalid")
        return cls(**dict(value))

    def to_object(self) -> dict[str, object]:
        """输出密封输入共用的排他身份。"""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class CasPublicationDeletionBindingV1:
    """原发布组的 CAS 回收分支，不构造治理生效或构建撤权证据。"""

    producer: CasProducerIdentityV1
    obligation_ref: str
    target_kind: str
    target_ref: str
    slot: CasDeletionSlotV1

    @property
    def space_ref(self) -> str:
        """返回原发布组所属空间。"""
        return self.producer.space_ref

    @classmethod
    def from_task_input(cls, task: OneShotTaskInputV1) -> CasPublicationDeletionBindingV1:
        """核对服务器 CAS 上下文与密封任务的原 outbox、操作和精确对象。"""
        payload = task.task_input_object()
        context = payload.get("server_cas_context")
        if (
            task.task_code != "kb-deletion-once"
            or set(payload)
            != {
                "space_ref",
                "obligation_ref",
                "target_kind",
                "target_ref",
                "due_at",
                "server_cas_context",
            }
            or not isinstance(context, Mapping)
            or set(context)
            != {
                "schema_version",
                "publication_ref",
                "space_ref",
                "operation_ref",
                "producer_kind",
                "producer_ref",
                "producer_claim_ref",
                "collection_digest",
                "obligation_ref",
                "target_kind",
                "target_ref",
                "outbox_ref",
                "slot",
            }
        ):
            raise KnowledgeContractError("cas_deletion_context_invalid")
        producer = CasProducerIdentityV1.from_object(
            {key: context[key] for key in {"schema_version", *CasProducerIdentityV1.__dataclass_fields__}}
        )
        slot = CasDeletionSlotV1.from_object(context["slot"])
        if (
            producer.operation_ref != task.operation_ref
            or context["outbox_ref"] != task.outbox_ref
            or slot.outbox_ref != task.outbox_ref
            or context["target_kind"] != "publication_cas"
            or any(context[key] != payload[key] for key in ("space_ref", "obligation_ref", "target_kind", "target_ref"))
        ):
            raise KnowledgeContractError("cas_deletion_context_mismatch")
        obligation = require_uuidv7_v1(context["obligation_ref"], field_name="obligation_ref")
        return cls(producer, obligation, "publication_cas", _digest(context["target_ref"]), slot)

    def host_lifecycle(self, host_boot_id: str) -> dict[str, object]:
        """形成工作器与独立观察共用的精确父缺席证明字段。"""
        return {
            "source_code": "cas_publication_parent_absence",
            "host_boot_id": host_boot_id,
            "producer": self.producer.to_object(),
            "slot": self.slot.to_object(),
            "direct_owner_retired": True,
            "all_parent_containers_absent": True,
        }


@dataclass(frozen=True, slots=True)
class CasReclaimTerminalInspectionV1:
    """PG 已采用的原删除身份，冷重启可仅按此记录核验执行者缺席。"""

    outbox_ref: str
    operation_ref: str
    space_ref: str
    attempt_count: int
    target_ref: str
    slot: CasDeletionSlotV1
    payload_digest: str
    result_digest: str

    def __post_init__(self) -> None:
        """拒绝终态身份换绑；不把该观察开放成任意容器诊断。"""
        for field in ("outbox_ref", "operation_ref", "space_ref"):
            require_uuidv7_v1(getattr(self, field), field_name=field)
        if (
            type(self.attempt_count) is not int
            or self.attempt_count <= 0
            or not isinstance(self.slot, CasDeletionSlotV1)
            or self.slot.outbox_ref != self.outbox_ref
        ):
            raise KnowledgeContractError("cas_terminal_inspection_invalid")
        for field in ("target_ref", "payload_digest", "result_digest"):
            _digest(getattr(self, field))

    @classmethod
    def from_task(cls, task: OutboxTaskV1) -> CasReclaimTerminalInspectionV1:
        """核独立读回的 PG 成功终态与完整结果摘要，不接受旧 running 投影。"""
        from knowledge_base.domain.governance.outbox import OutboxTaskStateV1, OutboxTaskTypeV1

        payload = task.payload_object()
        result = payload.get("server_verified_result")
        if (
            task.task_type is not OutboxTaskTypeV1.DELETION
            or task.state is not OutboxTaskStateV1.SUCCEEDED
            or task.completed_at is None
            or task.external_result_digest is None
            or task.space_ref is None
            or not isinstance(result, Mapping)
            or result.get("target_absent") is not True
            or result.get("target_ref") != payload.get("target_ref")
            or result.get("target_kind") != payload.get("target_kind")
            or sha256(canonical_json_bytes_v1(result)).digest() != task.external_result_digest
        ):
            raise KnowledgeContractError("cas_terminal_task_invalid")
        context = payload.get("server_cas_context")
        if isinstance(context, Mapping):
            slot_value = context.get("slot")
        else:
            context = payload.get("server_governance_context")
            slot_value = context.get("cas_slot") if isinstance(context, Mapping) else None
        slot = CasDeletionSlotV1.from_object(slot_value)
        return cls(
            task.outbox_ref,
            task.operation_ref,
            task.space_ref,
            task.attempt_count,
            _digest(payload.get("target_ref")),
            slot,
            "sha256:" + sha256(canonical_json_bytes_v1(payload)).hexdigest(),
            "sha256:" + task.external_result_digest.hex(),
        )

    @classmethod
    def from_object(cls, value: object) -> CasReclaimTerminalInspectionV1:
        """读取精确终态观察闭集，拒绝携带路径或清理动作。"""
        if (
            not isinstance(value, Mapping)
            or set(value) != {"schema_version", *cls.__dataclass_fields__}
            or type(value["schema_version"]) is not int
            or value["schema_version"] != 1
        ):
            raise KnowledgeContractError("cas_terminal_inspection_invalid")
        fields = {name: value[name] for name in cls.__dataclass_fields__}
        fields["slot"] = CasDeletionSlotV1.from_object(fields["slot"])
        return cls(**fields)

    def to_object(self) -> dict[str, object]:
        """输出仅供宿主只读缺席核验的固定身份。"""
        return {"schema_version": 1, **asdict(self)}
