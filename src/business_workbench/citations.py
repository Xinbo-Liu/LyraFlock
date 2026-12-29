"""把已授权引用投影为工作台阅读信息；不修改原引用、摘要或持久答案。"""

from collections.abc import Mapping

from pydantic import Field

from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1
from agent_contracts.tasks.outputs import DocumentReference
from agent_contracts.tasks.sources import DocumentSourceBinding, EvidenceSourceBinding, TaskSourceBinding
from app.application.tasks.exports import OutputEvidenceSelection, select_output_evidence
from app.schemas.citations import SourceCitation
from app.schemas.common import StrictSchema
from app.schemas.conversation import ConversationCitationsData
from app.schemas.tasks import TaskResultData, TaskRoundData


class CitationPresentation(StrictSchema):
    """原引用与其知识构建版本的关联；缺少唯一绑定时不猜测版本。"""

    citation_id: str
    knowledge_version_ref: str | None = None


class WorkbenchTaskResult(TaskResultData):
    """在任务结果旁附加供工作台阅读的引用信息，保留原始结果结构。"""

    citation_presentations: list[CitationPresentation] = Field(default_factory=list)
    output_evidence: dict[str, OutputEvidenceSelection] = Field(default_factory=dict)


class WorkbenchTaskRound(TaskRoundData):
    """历史轮次使用同一引用展示投影。"""

    result: WorkbenchTaskResult


class WorkbenchConversationCitations(ConversationCitationsData):
    """消息来源顺序不变，展示信息按原 citation_id 关联。"""

    citation_presentations: list[CitationPresentation] = Field(default_factory=list)


def present_citations(
    citations: list[SourceCitation] | tuple[SourceCitation, ...],
    bindings: Mapping[str, tuple[TaskSourceBinding, ...]],
) -> list[CitationPresentation]:
    """按原观察的授权绑定关联知识构建版本；不同构建的引用保持各自版本。"""
    versions: dict[str, dict[tuple[str, str, str], set[str]]] = {}
    for step, sources in bindings.items():
        matches: dict[tuple[str, str, str], set[str]] = {}
        for binding in sources:
            if isinstance(binding, EvidenceSourceBinding):
                group = binding.group()
                for target in group.targets:
                    material = target.material_binding
                    key = (group.space_ref, material.source_ref, material.source_version_ref)
                    matches.setdefault(key, set()).add(group.knowledge_version_ref)
            elif isinstance(binding, DocumentSourceBinding):
                authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(
                    binding.authority_json.encode()
                )
                for frozen_material in authority.materials:
                    key = (authority.space_ref, frozen_material.source_ref, frozen_material.source_version_ref)
                    matches.setdefault(key, set()).add(authority.knowledge_version_ref)
        versions[step] = matches
    result = []
    for citation in citations:
        step = citation.citation_id.rsplit(":", 1)[0]
        key = (citation.space_ref or "", citation.source_ref, citation.source_version_ref)
        selected = versions.get(step, {}).get(key, set())
        result.append(CitationPresentation(citation_id=citation.citation_id,
            knowledge_version_ref=next(iter(selected)) if len(selected) == 1 else None))
    return result


def present_task_result(
    result: TaskResultData, bindings: Mapping[str, tuple[TaskSourceBinding, ...]],
) -> WorkbenchTaskResult:
    """只消费已经由任务服务完成实时核权的结果。"""
    citation_ids = tuple(item.citation_id for item in result.citations)
    return WorkbenchTaskResult(**result.model_dump(),
        citation_presentations=present_citations(result.citations, bindings),
        output_evidence={output.output_ref: select_output_evidence(output, outputs=result.outputs,
            citation_ids=citation_ids, limitation_count=len(result.limitations))
            for output in result.outputs if not isinstance(output, DocumentReference)})
