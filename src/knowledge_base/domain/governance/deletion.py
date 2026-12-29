"""按固定目标类型选择本地、PostgreSQL 或应用权限，再核完整删除上下文；不接收文件路径。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from hashlib import sha256

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.foundation.canonical import require_sha256_v1
from knowledge_base.domain.governance.cas_reclaim import CasPublicationDeletionBindingV1
from knowledge_base.domain.governance.governed_deletion import (
    GovernedApplicationDeletionBindingV1,
    GovernedContentDeletionBindingV1,
    require_governed_postgres_deletion_context_v1,
)

DELETION_RESULT_FIELDS_V1 = (
    "absence_probe_digest",
    "obligation_ref",
    "target_absent",
    "target_kind",
    "target_ref",
)

POSTGRES_DELETION_TARGET_KINDS_V1 = frozenset({"postgres_relation", "postgres_wal", "identifier_alias"})

# 仅包含实际可能留下受治理正文或解析内容的关系；同时供权限校验和固定维护语句使用。
POSTGRES_DELETION_RELATIONS_V1 = (
    "kb_catalog.identifier_alias",
    "kb_catalog.evidence_unit",
    "kb_catalog.file_evidence_member",
    "kb_catalog.file_point_receipt",
    "kb_catalog.material_acl_binding",
    "kb_catalog.material",
    "kb_catalog.canonical_document",
    "kb_catalog.malware_scan_result",
    "kb_catalog.document_parse_result",
    "kb_catalog.source_object",
    "kb_catalog.source",
    "kb_catalog.source_version",
    "kb_catalog.import_package",
    "kb_control.outbox",
    "kb_control.evaluation_content",
)


def deletion_profile_leaf_v1(task_input: OneShotTaskInputV1) -> str:
    """仅由密封任务的固定目标类型和服务器上下文选择权限叶，不接收网络或路径。

    参数:
        task_input（OneShotTaskInputV1）表示领取后与父配置摘要共同绑定的完整任务。

    返回:
        str: 固定 local、postgres 或 application 配置标识。
    """
    if task_input.task_code != "kb-deletion-once":
        raise KnowledgeContractError("deletion_task_code_invalid")
    payload = task_input.task_input_object()
    kind = payload.get("target_kind")
    leaf = deletion_target_profile_leaf_v1(kind, governed="server_governance_context" in payload)
    if "server_cas_context" in payload:
        CasPublicationDeletionBindingV1.from_task_input(task_input)
        return leaf
    governed = "server_governance_context" in payload
    if governed:
        if kind in {"cache", "grounded_answer"}:
            GovernedApplicationDeletionBindingV1.from_task_input(task_input)
            return leaf
        if kind not in POSTGRES_DELETION_TARGET_KINDS_V1:
            GovernedContentDeletionBindingV1.from_task_input(task_input)
            return leaf
        require_governed_postgres_deletion_context_v1(task_input)
    if kind not in LOCAL_DELETION_TARGET_KINDS_V1 and kind not in POSTGRES_DELETION_TARGET_KINDS_V1:
        raise KnowledgeContractError("deletion_target_kind_unregistered")
    server_field = ("server_context" if leaf == "local" else
                    "server_preparation" if kind == "postgres_relation" else "server_dependency")
    # 领取事务保留原义务载荷：普通治理为五字段，构建终结另带三项既有来源信息。
    # 各类服务器补充对象不能相互替换；其内容由对应消费者按同一任务独立核对。
    required = {"space_ref", "obligation_ref", "target_kind", "target_ref", "due_at", server_field}
    if governed:
        required.add("server_governance_context")
    origin_fields = {"action_code", "attempt_ref", "terminal_reason_code"}
    if not required <= set(payload) <= required | origin_fields or not isinstance(payload[server_field], Mapping):
        raise KnowledgeContractError("deletion_payload_fields_invalid")
    if "action_code" in payload and payload["action_code"] != "delete_target":
        raise KnowledgeContractError("deletion_action_code_invalid")
    if "attempt_ref" in payload:
        require_uuidv7_v1(payload["attempt_ref"], field_name="attempt_ref")
    if "terminal_reason_code" in payload and (
        not isinstance(payload["terminal_reason_code"], str)
        or re.fullmatch(r"[a-z][a-z0-9_]{0,127}", payload["terminal_reason_code"]) is None
    ):
        raise KnowledgeContractError("deletion_terminal_reason_invalid")
    return leaf


def deletion_target_profile_leaf_v1(kind: object, *, governed: bool) -> str:
    """领取前只选择目标所需的权限叶；不授予删除许可，领取后仍须核完整密封上下文。"""
    if not isinstance(kind, str):
        raise KnowledgeContractError("deletion_target_kind_unregistered")
    if kind in {"cache", "grounded_answer"} and governed:
        return "application"
    if kind in LOCAL_DELETION_TARGET_KINDS_V1 or kind in {"source_cas", "publication_cas"}:
        return "local"
    if kind in POSTGRES_DELETION_TARGET_KINDS_V1:
        return "postgres"
    raise KnowledgeContractError("deletion_target_kind_unregistered")


def local_deletion_binding_v1(
    task_input: OneShotTaskInputV1,
) -> LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1:
    """按领取事务的独立上下文读取构建、治理或未采用发布清理。

    参数:
        task_input（OneShotTaskInputV1）表示已密封的删除任务，不能含两套服务器上下文。

    返回:
        LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1:
            对应实际生命周期的精确对象绑定。
    """
    if deletion_profile_leaf_v1(task_input) != "local":
        raise KnowledgeContractError("local_deletion_target_unregistered")
    if "server_cas_context" in task_input.task_input_object():
        return CasPublicationDeletionBindingV1.from_task_input(task_input)
    if "server_governance_context" in task_input.task_input_object():
        return GovernedContentDeletionBindingV1.from_task_input(task_input)
    return LocalDeletionBindingV1.from_task_input(task_input)


LOCAL_DELETION_TARGET_KINDS_V1 = frozenset(
    {
        "build_workspace",
        "snapshot_staging",
        "evidence_content",
        "writer_credential",
        "cache",
        "task_workspace",
        "canonical_content",
    }
)
_CONTEXT_FIELDS = frozenset(
    {
        "schema_version",
        "space_ref",
        "obligation_ref",
        "build_operation_ref",
        "knowledge_version_ref",
        "attempt_ref",
        "accepted_attempt_ref",
        "version_state",
        "attempt_state",
        "target_kind",
        "target_ref",
        "writer_credential_ref",
        "writer_revoke_outbox_ref",
        "writer_revoke_result_digest",
    }
)


@dataclass(frozen=True, slots=True)
class BuildRetirementObservationV1:
    """宿主在撤权采用后独立观察到的两个物理缺席。返回的摘要不含凭据、正文或自由路径。"""

    operation_ref: str
    attempt_ref: str
    revoke_ref: str
    writer_ref: str
    workspace_absence: str
    writer_absence: str

    def __post_init__(self) -> None:
        for key in ("operation_ref", "attempt_ref", "revoke_ref", "writer_ref"):
            require_uuidv7_v1(getattr(self, key), field_name=key)
        for key in ("workspace_absence", "writer_absence"):
            require_sha256_v1(getattr(self, key), field_name=key)

    def to_object(self) -> dict[str, str]:
        """导出宿主独立观察的固定身份与物理缺席摘要。"""
        return asdict(self)

    @classmethod
    def from_object(cls, value: object) -> BuildRetirementObservationV1:
        """核对字段闭集并还原宿主观察，同时校验身份引用与缺席摘要。"""
        if not isinstance(value, dict) or value.keys() != cls.__dataclass_fields__.keys():
            raise KnowledgeContractError("build_retirement_identity_invalid")
        return cls(**value)

    def result_for(self, binding: LocalDeletionBindingV1, revoke_digest: bytes) -> dict[str, object]:
        """将实际宿主观察绑定到同行锁内领取的原义务与独立撤权结果。"""
        if (binding.build_operation_ref != self.operation_ref or binding.attempt_ref != self.attempt_ref
                or binding.writer_revoke_outbox_ref != self.revoke_ref
                or binding.writer_credential_ref != self.writer_ref
                or binding.writer_revoke_result_digest != "sha256:" + revoke_digest.hex()
                or binding.target_kind not in {"writer_credential", "build_workspace"}):
            raise KnowledgeContractError("build_retirement_obligation_mismatch")
        observed = self.workspace_absence if binding.target_kind == "build_workspace" else self.writer_absence
        digest = sha256(canonical_json_bytes_v1({"binding": asdict(binding), "host_absence": observed})).hexdigest()
        return {"obligation_ref": binding.obligation_ref, "target_kind": binding.target_kind,
                "target_ref": binding.target_ref, "target_absent": True, "absence_probe_digest": "sha256:" + digest}


@dataclass(frozen=True, slots=True)
class LocalDeletionBindingV1:
    """只保存领取事务从唯一义务和构建目录重新取得的固定身份。"""

    space_ref: str
    obligation_ref: str
    build_operation_ref: str
    knowledge_version_ref: str
    attempt_ref: str
    target_kind: str
    target_ref: str
    writer_credential_ref: str
    writer_revoke_outbox_ref: str
    writer_revoke_result_digest: str

    @classmethod
    def from_task_input(cls, task_input: OneShotTaskInputV1) -> LocalDeletionBindingV1:
        """核对服务器上下文与密封任务的每项对象身份，并拒绝仍可能写入或已被其他尝试采用的目标。

        参数:
            task_input（OneShotTaskInputV1）表示领取事务生成的本地义务和独立撤权证明。

        返回:
            LocalDeletionBindingV1: 通过固定类型及所属尝试核对的对象身份。
        """

        if task_input.task_code != "kb-deletion-once":
            raise KnowledgeContractError("local_deletion_binding_missing")
        return cls.from_claimed_payload(task_input.task_input_object())

    @classmethod
    def from_claimed_payload(cls, payload: Mapping[str, object]) -> LocalDeletionBindingV1:
        """从实际领取生成的服务器上下文核对唯一义务、采用状态及写凭据撤销。"""
        context = payload.get("server_context")
        if not isinstance(context, Mapping):
            raise KnowledgeContractError("local_deletion_binding_missing")
        if (
            set(context) != _CONTEXT_FIELDS
            or type(context.get("schema_version")) is not int
            or context["schema_version"] != 1
        ):
            raise KnowledgeContractError("local_deletion_binding_invalid")
        refs = {
            name: require_uuidv7_v1(context[name], field_name=name)
            for name in (
                "space_ref",
                "obligation_ref",
                "build_operation_ref",
                "knowledge_version_ref",
                "attempt_ref",
                "writer_credential_ref",
                "writer_revoke_outbox_ref",
            )
        }
        for name in ("space_ref", "obligation_ref", "target_kind", "target_ref"):
            if payload.get(name) != context[name]:
                raise KnowledgeContractError("local_deletion_binding_mismatch")
        if "attempt_ref" in payload and payload["attempt_ref"] != refs["attempt_ref"]:
            raise KnowledgeContractError("local_deletion_binding_mismatch")
        kind, target = context["target_kind"], context["target_ref"]
        if not isinstance(kind, str) or kind not in LOCAL_DELETION_TARGET_KINDS_V1 or not isinstance(target, str):
            raise KnowledgeContractError("local_deletion_target_unregistered")
        if context["attempt_state"] not in {"revoking", "succeeded", "failed", "canceled", "orphaned"}:
            raise KnowledgeContractError("local_deletion_attempt_not_terminal")
        accepted = context["accepted_attempt_ref"]
        if accepted is not None:
            require_uuidv7_v1(accepted, field_name="accepted_attempt_ref")
        if kind in {"build_workspace", "snapshot_staging", "cache", "task_workspace"}:
            if target != refs["attempt_ref"]:
                raise KnowledgeContractError("local_deletion_attempt_mismatch")
        elif kind == "canonical_content":
            if (
                target != refs["knowledge_version_ref"]
                or accepted is not None
                or context["attempt_state"] not in {"revoking", "failed", "orphaned"}
                or context["version_state"] not in {"building", "failed"}
            ):
                raise KnowledgeContractError("local_deletion_adopted_attempt_protected")
        elif kind == "writer_credential":
            if target != refs["writer_credential_ref"]:
                raise KnowledgeContractError("local_deletion_writer_identity_invalid")
        else:
            if re.fullmatch(r"sha256:[0-9a-f]{64}", target) is None:
                raise KnowledgeContractError("local_deletion_content_identity_invalid")
            if accepted is not None and (
                accepted != refs["attempt_ref"] or context["version_state"] not in {"deleting", "deleted"}
            ):
                raise KnowledgeContractError("local_deletion_adopted_attempt_protected")
        revoke_digest = context["writer_revoke_result_digest"]
        if not isinstance(revoke_digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", revoke_digest) is None:
            raise KnowledgeContractError("local_deletion_writer_proof_invalid")
        return cls(**refs, target_kind=kind, target_ref=target, writer_revoke_result_digest=revoke_digest)
