"""任务来源绑定的完整恢复与历史采用范围；当前 ACL 允许不代表用户选择了全部资料。"""

from dataclasses import dataclass
from datetime import datetime

from pydantic import JsonValue, TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1
from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.tasks.outputs import DocumentReference
from agent_contracts.tasks.sources import (
    AttachmentSourceBinding,
    CatalogSourceBinding,
    DocumentSourceBinding,
    EvidenceSourceBinding,
    PluginResultSourceBinding,
    TaskSourceBinding,
)

SOURCE_BINDING: TypeAdapter[TaskSourceBinding] = TypeAdapter(TaskSourceBinding)
_SOURCE_VALUES = TypeAdapter(tuple[JsonValue, ...])


def decode_task_source_bindings(
    value: object, *, decoded: dict[str, TaskSourceBinding] | None = None,
) -> tuple[TaskSourceBinding, ...]:
    """按完整原字段恢复来源；同一短读可复用已验证对象，不补构造默认值或转换原字段类型。"""
    cache = {} if decoded is None else decoded
    bindings: list[TaskSourceBinding] = []
    try:
        for document in _SOURCE_VALUES.validate_python(value):
            key = dumps_canonical_json(document)
            if key not in cache:
                binding = SOURCE_BINDING.validate_json(key, strict=True)
                if SOURCE_BINDING.dump_python(binding, mode="json") != document:
                    raise ValueError("task_source_binding_incomplete")
                cache[key] = binding
            bindings.append(cache[key])
    except ValueError as error:
        raise RuntimeError("task_source_bindings_invalid") from error
    return tuple(bindings)


@dataclass(frozen=True, slots=True)
class TaskHistoryEntry:
    """同一已授权轮的正式文本或宿主状态，以及更新时间和完整来源依赖。"""

    text: str
    source_bindings: tuple[TaskSourceBinding, ...]
    updated_at: datetime
    documents: tuple[DocumentReference, ...] = ()
    state_only: bool = False


def task_history_within_selection(bindings: tuple[TaskSourceBinding, ...], *,
                                  scope: KnowledgeScopeV1 | None, space_ref: str | None,
                                  source_refs: tuple[str, ...], attachment_refs: frozenset[str] | None = None) -> bool:
    """只采用完全落在当前空间与选件中的历史；不拆摘要或猜测正文中哪些部分来自某个文件。"""
    for binding in bindings:
        if isinstance(binding, AttachmentSourceBinding):
            if attachment_refs is not None and binding.attachment_ref not in attachment_refs:
                return False
            continue
        if isinstance(binding, PluginResultSourceBinding):
            continue
        if scope is None or space_ref is None:
            return False
        if isinstance(binding, CatalogSourceBinding):
            bound_scope = KnowledgeScopeV1.from_canonical_bytes(binding.scope_json.encode("utf-8"))
            bound_space = binding.space_ref
            sources = [source_ref for source_ref, _version_ref in binding.source_versions]
        elif isinstance(binding, DocumentSourceBinding):
            authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(
                binding.authority_json.encode("utf-8")
            )
            bound_scope = KnowledgeScopeV1.from_canonical_bytes(authority.scope_json.encode("utf-8"))
            bound_space = authority.space_ref
            sources = [item.source_ref for item in authority.materials]
        elif isinstance(binding, EvidenceSourceBinding):
            group = binding.group()
            bound_scope, bound_space = group.knowledge_scope, group.space_ref
            sources = [item.material_binding.source_ref for item in group.targets]
        if bound_scope != scope or bound_space != space_ref:
            return False
        if source_refs and not set(sources) <= set(source_refs):
            return False
    return True
