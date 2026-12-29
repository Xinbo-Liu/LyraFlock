"""任务来源绑定的闭集合同；只保存规范身份，不包含资料正文或凭据。"""

from __future__ import annotations

import re
from copy import copy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from agent_contracts.foundation.references import validate_safe_reference_text
from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    KnowledgeAnalysisRangeV1,
)
from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class EvidenceSourceBinding:
    """一次实际消费的历史依赖组规范字符串。"""

    dependency_json: str
    kind: Literal["dependency"] = "dependency"

    def __post_init__(self) -> None:
        if type(self.kind) is not str or self.kind != "dependency" or type(self.dependency_json) is not str:
            raise KnowledgeContractError("task_dependency_binding_invalid")
        raw = self.dependency_json.encode("utf-8")
        group = KnowledgeDependencyGroupV1.from_object(
            decode_canonical_json_object_v1(raw, field_name="task_knowledge_dependency")
        )
        from agent_contracts.knowledge.primitives import canonical_json_bytes_v1

        if canonical_json_bytes_v1(group.to_object()) != raw:
            raise KnowledgeContractError("task_dependency_binding_noncanonical")

    @classmethod
    def from_group(cls, group: KnowledgeDependencyGroupV1) -> EvidenceSourceBinding:
        """从已校验依赖组创建唯一持久编码。"""
        from agent_contracts.knowledge.primitives import canonical_json_bytes_v1

        if type(group) is not KnowledgeDependencyGroupV1:
            raise KnowledgeContractError("task_dependency_binding_invalid")
        return cls(dependency_json=canonical_json_bytes_v1(group.to_object()).decode("utf-8"))

    def group(self) -> KnowledgeDependencyGroupV1:
        """严格恢复实际合同对象；调用方仍必须重新查询当前授权。"""
        return KnowledgeDependencyGroupV1.from_object(
            decode_canonical_json_object_v1(self.dependency_json.encode("utf-8"),
                                            field_name="task_knowledge_dependency")
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class CatalogSourceBinding:
    """目录实际采用的空间、版本、文件及材料身份；缺少材料事实时保持未知，不推断为空。"""

    scope_json: str
    space_ref: str
    source_versions: tuple[tuple[str, str], ...]
    documents: tuple[tuple[str, str, str], ...] = ()
    material_refs: tuple[str, ...] | None = None
    access_revision: int | None = None
    knowledge_version_ref: str | None = None
    kind: Literal["catalog"] = "catalog"

    def __post_init__(self) -> None:
        if type(self.kind) is not str or self.kind != "catalog":
            raise KnowledgeContractError("task_catalog_binding_invalid")
        if type(self.scope_json) is not str or type(self.space_ref) is not str:
            raise KnowledgeContractError("task_catalog_binding_invalid")
        raw_scope = self.scope_json.encode("utf-8")
        scope = KnowledgeScopeV1.from_canonical_bytes(raw_scope)
        if scope.canonical_bytes() != raw_scope:
            raise KnowledgeContractError("task_catalog_scope_noncanonical")
        require_uuidv7_v1(self.space_ref, field_name="task_catalog_space_ref")
        if type(self.source_versions) is not tuple or not self.source_versions:
            raise KnowledgeContractError("task_catalog_versions_invalid")
        pairs: set[tuple[str, str]] = set()
        for pair in self.source_versions:
            if type(pair) is not tuple or len(pair) != 2 or any(type(item) is not str for item in pair):
                raise KnowledgeContractError("task_catalog_versions_invalid")
            for name, reference in (("source", pair[0]), ("version", pair[1])):
                try:
                    validate_safe_reference_text(reference, f"task_catalog_{name}_ref")
                except ValueError as error:
                    raise KnowledgeContractError("task_catalog_versions_invalid") from error
            pairs.add(pair)
        if type(self.documents) is not tuple:
            raise KnowledgeContractError("task_catalog_documents_invalid")
        for document in self.documents:
            if type(document) is not tuple or len(document) != 3 or any(type(item) is not str for item in document):
                raise KnowledgeContractError("task_catalog_documents_invalid")
            source_ref, version_ref, document_ref = document
            for name, reference in (("source", source_ref), ("version", version_ref), ("document", document_ref)):
                require_uuidv7_v1(reference, field_name=f"task_catalog_{name}_ref")
            if (source_ref, version_ref) not in pairs:
                raise KnowledgeContractError("task_catalog_document_version_missing")
        # None 表示尚未取得材料身份；空集合只表示真实目录当时没有材料，不能混用。
        if self.material_refs is not None:
            if type(self.access_revision) is not int or self.access_revision < 1:
                raise KnowledgeContractError("task_catalog_revision_invalid")
            if type(self.material_refs) is not tuple or self.material_refs != tuple(sorted(set(self.material_refs))):
                raise KnowledgeContractError("task_catalog_materials_invalid")
            for reference in self.material_refs:
                require_uuidv7_v1(reference, field_name="task_catalog_material_ref")
        elif self.access_revision is not None:
            raise KnowledgeContractError("task_catalog_revision_invalid")
        if self.knowledge_version_ref is not None:
            if self.material_refs is None:
                raise KnowledgeContractError("task_catalog_version_invalid")
            require_uuidv7_v1(self.knowledge_version_ref, field_name="task_catalog_knowledge_version_ref")


@dataclass(frozen=True, slots=True, kw_only=True)
class DocumentSourceBinding:
    """冻结授权原身份及可选的完整范围目录，用于后续读取位置。"""

    authority_json: str
    range_inventory: tuple[KnowledgeAnalysisRangeV1, ...] = ()
    kind: Literal["document"] = "document"

    def __post_init__(self) -> None:
        if type(self.kind) is not str or self.kind != "document" or type(self.authority_json) is not str:
            raise KnowledgeContractError("task_document_binding_invalid")
        raw = self.authority_json.encode("utf-8")
        authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(raw)
        if authority.canonical_bytes() != raw:
            raise KnowledgeContractError("task_document_authority_noncanonical")
        if type(self.range_inventory) is not tuple or any(
            type(item) is not KnowledgeAnalysisRangeV1 for item in self.range_inventory
        ):
            raise KnowledgeContractError("task_document_inventory_invalid")
        if self.range_inventory and self.range_inventory != tuple(item.document_range for item in authority.materials):
            raise KnowledgeContractError("task_document_inventory_mismatch")


@dataclass(frozen=True, slots=True, kw_only=True)
class PluginResultSourceBinding:
    """插件结果原身份；结果引用不是权限，读取时必须重核会话归属及原轮合同。"""

    result_ref: str
    task_ref: str
    step_ref: str
    plugin_id: str
    tool_ref: str
    operation_id: str
    contract_ref: str
    binding_identity: str
    content_digest: str
    queried_at: str
    kind: Literal["plugin_result"] = "plugin_result"

    def __post_init__(self) -> None:
        if self.kind != "plugin_result":
            raise ValueError("plugin_result_binding_invalid")
        for value in (self.result_ref, self.task_ref, self.step_ref, self.plugin_id, self.tool_ref,
                      self.operation_id, self.contract_ref, self.binding_identity):
            validate_safe_reference_text(value, "plugin_result_binding")
        if re.fullmatch(r"[0-9a-f]{64}", self.content_digest) is None:
            raise ValueError("plugin_result_digest_invalid")
        timestamp = datetime.fromisoformat(self.queried_at)
        if timestamp.utcoffset() != UTC.utcoffset(timestamp):
            raise ValueError("plugin_result_query_time_invalid")


@dataclass(frozen=True, slots=True, kw_only=True)
class AttachmentSourceBinding:
    """任务采用的会话原件身份；内容在首次上传完成后不可替换。"""

    conversation_id: str
    attachment_ref: str
    content_digest: str
    kind: Literal["attachment"] = "attachment"

    def __post_init__(self) -> None:
        validate_safe_reference_text(self.conversation_id, "conversation_id")
        require_uuidv7_v1(self.attachment_ref, field_name="attachment_ref")
        if self.kind != "attachment" or re.fullmatch(r"[0-9a-f]{64}", self.content_digest) is None:
            raise ValueError("attachment_binding_invalid")


type TaskSourceBinding = (
    EvidenceSourceBinding
    | CatalogSourceBinding
    | DocumentSourceBinding
    | PluginResultSourceBinding
    | AttachmentSourceBinding
)


def task_source_binding_refs(bindings: tuple[TaskSourceBinding, ...]) -> tuple[str, ...]:
    """从闭集原依赖取得来源身份上限；不以空展示字段替代真实依赖，也不授予读取权。"""
    references: list[str] = []
    for binding in bindings:
        if isinstance(binding, CatalogSourceBinding):
            references.extend(source for source, _version in binding.source_versions)
        elif isinstance(binding, EvidenceSourceBinding):
            references.extend(target.material_binding.source_ref for target in binding.group().targets)
        elif isinstance(binding, AttachmentSourceBinding):
            references.append(binding.attachment_ref)
        elif isinstance(binding, PluginResultSourceBinding):
            references.append(binding.result_ref)
        else:
            authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(
                binding.authority_json.encode("utf-8")
            )
            references.extend(material.source_ref for material in authority.materials)
    return tuple(dict.fromkeys(references))


def unique_task_source_bindings(bindings: tuple[TaskSourceBinding, ...]) -> tuple[TaskSourceBinding, ...]:
    """按已校验的授权身份去重；Document 的范围目录不参与身份，Evidence 保留原分组。"""
    if type(bindings) is not tuple:
        raise KnowledgeContractError("task_source_bindings_invalid")
    unique: dict[TaskSourceBinding, None] = {}
    documents: set[str] = set()
    for binding in bindings:
        if type(binding) is DocumentSourceBinding:
            if binding.authority_json in documents:
                continue
            documents.add(binding.authority_json)
            # 原对象已完整校验且不可变；只移除不参与授权身份的定位目录，不重新解析整份文档。
            identity: TaskSourceBinding = binding
            if binding.range_inventory:
                identity = copy(binding)
                object.__setattr__(identity, "range_inventory", ())
        elif type(binding) in {
            EvidenceSourceBinding,
            CatalogSourceBinding,
            PluginResultSourceBinding,
            AttachmentSourceBinding,
        }:
            identity = binding
        else:
            raise KnowledgeContractError("task_source_binding_invalid")
        unique.setdefault(identity, None)
    return tuple(unique)
