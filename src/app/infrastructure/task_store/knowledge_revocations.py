"""按资料范围保存撤权修订，并在任务写事务内阻止旧来源正文重新进入会话库。"""

from collections.abc import Iterable

from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1
from agent_contracts.tasks.sources import (
    AttachmentSourceBinding,
    CatalogSourceBinding,
    DocumentSourceBinding,
    EvidenceSourceBinding,
    PluginResultSourceBinding,
    TaskSourceBinding,
)
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.application.tasks.errors import TaskAuthorizationDenied
from app.infrastructure.postgres import PostgresTransaction


def revocation_scope(binding: ApplicationKnowledgeDeletionBindingV1) -> tuple[str, str, str, int]:
    """同一访问变更的缓存与回答义务使用同一范围；执行身份不成为第二条撤权事实。"""
    kind = binding.trigger_object_kind
    if kind == "operation":
        kind, reference = (binding.change_object_kind, binding.change_object_ref)
    else:
        reference = binding.trigger_object_ref
    return (binding.space_ref, kind, reference, binding.effect_revision)


def binding_is_revoked(value: TaskSourceBinding, scope: tuple[str, str, str, int]) -> bool:
    """来源和材料访问变更按生效修订比较；空间、来源谱系及版本删除按原对象永久阻断。"""
    space, kind, reference, revision = scope
    if isinstance(value, (PluginResultSourceBinding, AttachmentSourceBinding)):
        return False
    if isinstance(value, CatalogSourceBinding):
        if value.space_ref != space:
            return False
        if kind == "knowledge_version":
            return value.material_refs is None or value.knowledge_version_ref == reference
        if kind in {"source", "material"} and value.access_revision is not None and (value.access_revision >= revision):
            return False
        if kind == "space":
            return True
        if kind == "material":
            return value.material_refs is None or reference in value.material_refs
        return any(
            pair[0 if kind in {"source", "source_lineage"} else 1] == reference for pair in value.source_versions
        )
    if isinstance(value, DocumentSourceBinding):
        authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(value.authority_json.encode("utf-8"))
        actual_space, version, actual_revision = (
            authority.space_ref,
            authority.knowledge_version_ref,
            authority.accepted_access_revision,
        )
        identities = [(item.source_ref, item.source_version_ref, item.material_ref) for item in authority.materials]
    elif isinstance(value, EvidenceSourceBinding):
        group = value.group()
        actual_space, version, actual_revision = (group.space_ref, group.knowledge_version_ref, group.access_revision)
        identities = [
            (
                item.material_binding.source_ref,
                item.material_binding.source_version_ref,
                item.material_binding.material_ref,
            )
            for item in group.targets
        ]
    else:
        raise ValueError("任务来源绑定类型未知")
    if actual_space != space:
        return False
    if kind == "knowledge_version":
        return version == reference
    if kind in {"source", "material"} and actual_revision >= revision:
        return False
    if kind == "space":
        return True
    position = {"source": 0, "source_lineage": 0, "source_version": 1, "material": 2}[kind]
    return any(identity[position] == reference for identity in identities)


async def record_knowledge_revocation(
    connection: PostgresTransaction, binding: ApplicationKnowledgeDeletionBindingV1
) -> None:
    """与正文擦除共用写事务；每个资料范围只保留最高修订，重试和两类义务不重复累积。"""
    if not connection.in_transaction:
        raise RuntimeError("资料撤权记录必须属于正文清理事务")
    await connection.execute(
        (
            "INSERT INTO knowledge_revocations(space_ref,object_kind,object_ref,effect_re"
            "vision) VALUES (%s,%s,%s,%s) ON CONFLICT(space_ref,object_kind,object_ref) "
            "DO UPDATE SET effect_revision=GREATEST(knowledge_revocations.effect_revision"
            ",excluded.effect_revision)"
        ),
        revocation_scope(binding),
    )


async def verify_knowledge_revocation(
    connection: PostgresTransaction, binding: ApplicationKnowledgeDeletionBindingV1
) -> None:
    """观察者独立读取同一范围的持久边界，不能以任务已撤销或生产者摘要代替。"""
    scope = revocation_scope(binding)
    row = await connection.fetch_one(
        (
            "SELECT effect_revision FROM knowledge_revocations WHERE space_ref=%s AND "
            "object_kind=%s AND object_ref=%s"
        ),
        scope[:3],
    )
    if row is None or tuple(row.values())[0] < scope[3]:
        raise ValueError("资料撤权边界尚未持久化")


async def require_current_knowledge_bindings(
    connection: PostgresTransaction, bindings: Iterable[TaskSourceBinding]
) -> None:
    """在正文写事务内核对来源；清理提交后开始的旧结果写入也必须失败。"""
    values = tuple(
        value for value in bindings if not isinstance(value, (PluginResultSourceBinding, AttachmentSourceBinding))
    )
    if not values:
        return
    if not connection.in_transaction:
        raise RuntimeError("任务来源核对必须与正文写入共用事务")
    spaces = {
        value.space_ref
        if isinstance(value, CatalogSourceBinding)
        else FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(
            value.authority_json.encode("utf-8")
        ).space_ref
        if isinstance(value, DocumentSourceBinding)
        else value.group().space_ref
        for value in values
    }
    for space in sorted(spaces):
        for row in await connection.fetch_all(
            (
                "SELECT space_ref,object_kind,object_ref,effect_revision FROM "
                "knowledge_revocations WHERE space_ref=%s"
            ),
            (space,),
        ):
            if any(binding_is_revoked(value, tuple(row.values())) for value in values):
                raise TaskAuthorizationDenied("knowledge_source_revoked")
