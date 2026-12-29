"""会话任务所选上传的不可变来源身份，以及工作台字节回执的窄读取接口。"""

from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.knowledge.query_request import MAX_SELECTED_SOURCE_REFS_V1
from agent_contracts.knowledge.sources import ActiveSourceSnapshotV1
from agent_contracts.tasks.models import TaskObservation
from agent_contracts.tasks.sources import CatalogSourceBinding, DocumentSourceBinding, EvidenceSourceBinding
from app.schemas.message_knowledge import MessageKnowledgeReference

type UploadQuestionState = Literal[
    "waiting_for_uploads", "waiting_for_manual_publication", "ready", "import_failed", "superseded", "access_revoked",
]
UPLOAD_WAIT_REASONS = frozenset({"waiting_for_uploads", "waiting_for_manual_publication"})


@dataclass(frozen=True, slots=True)
class UploadImportOutcomes:
    """原操作的分析结果，以及已确认须走人工发布的操作。"""

    imported: frozenset[str] = frozenset()
    manual_publication: frozenset[str] = frozenset()
    failed: bool = False


class UploadedVersion(BaseModel):
    """服务端生成的原操作、来源和版本，均不含可访问正文的凭证。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    operation_ref: MessageKnowledgeReference
    source_ref: MessageKnowledgeReference
    source_version_ref: MessageKnowledgeReference
    filename: str = Field(min_length=1, max_length=255)


class UploadQuestionSources(BaseModel):
    """固定一个问题的目标版本；后续发布或重试不能替换其中任一项。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    space_ref: MessageKnowledgeReference
    versions: tuple[UploadedVersion, ...] = Field(min_length=1, max_length=MAX_SELECTED_SOURCE_REFS_V1)

    @model_validator(mode="after")
    def unique_bindings(self) -> Self:
        """原操作及来源版本须为一一对应，同一来源无法在同一活动版本采用两个版本。"""
        for name in ("operation_ref", "source_ref", "source_version_ref"):
            if len({getattr(item, name) for item in self.versions}) != len(self.versions):
                raise ValueError("上传问题的来源绑定重复")
        return self

    @property
    def source_refs(self) -> tuple[str, ...]:
        """活动目录与对话来源范围共用稳定顺序。"""
        return tuple(sorted(item.source_ref for item in self.versions))

    @property
    def digest(self) -> str:
        """任务委托绑定操作、空间、文件名、来源和版本。"""
        return "sha256:" + sha256(canonical_json_bytes_v1(self.model_dump(mode="json"))).hexdigest()

    def status(
        self, snapshot: ActiveSourceSnapshotV1, outcomes: UploadImportOutcomes,
    ) -> UploadQuestionState:
        """只有同一活动版本内的全部指定版本可读且使用条件有效，才允许派发。"""
        if snapshot.space_ref != self.space_ref:
            raise ValueError("上传问题的活动空间与原绑定不符")
        summaries = {item.source_ref: item for item in snapshot.selected_sources}
        members = {(item.source_ref, item.source_version_ref): item for item in snapshot.source_versions}
        ready = 0
        needs_publication = False
        for target in self.versions:
            source = summaries.get(target.source_ref)
            if source is None:
                if target.operation_ref in outcomes.imported:
                    return "access_revoked"
                continue
            if source.state in {"recycled", "revoked"}:
                return "access_revoked"
            if source.current_source_version_ref != target.source_version_ref:
                if target.operation_ref in outcomes.imported:
                    return "superseded"
                continue
            member = members.get((target.source_ref, target.source_version_ref))
            if member is None:
                if target.operation_ref in outcomes.manual_publication:
                    needs_publication = True
                continue
            if (source.state != "readable" or not source.active_rights_valid
                    or member.rights_state != "confirmed" or not member.rights_valid):
                return "access_revoked"
            ready += 1
        if snapshot.knowledge_version_ref and ready == len(self.versions):
            return "ready"
        return "waiting_for_manual_publication" if needs_publication else "waiting_for_uploads"

    def original_citations(self, observations: tuple[TaskObservation, ...]) -> dict[str, tuple[str, str]]:
        """上传回执已锁定版本，不能采用同一来源的后续替换件。"""
        frozen = {item.source_ref: item.source_version_ref for item in self.versions}
        return SelectedKnowledgeSources(self.space_ref, self.source_refs).original_citations(
            observations, frozen_versions=frozen,
        )

    def contains_evidence(self, binding: EvidenceSourceBinding | CatalogSourceBinding | DocumentSourceBinding) -> bool:
        """核对工具刚返回的具体版本，防止两次目录读取之间换版后采用其他内容。"""
        if isinstance(binding, EvidenceSourceBinding):
            group = binding.group()
            space = group.space_ref
            pairs = {(item.material_binding.source_ref, item.material_binding.source_version_ref)
                     for item in group.targets}
        elif isinstance(binding, DocumentSourceBinding):
            document = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(binding.authority_json.encode())
            space = document.space_ref
            pairs = {(item.source_ref, item.source_version_ref) for item in document.materials}
        else:
            space, pairs = binding.space_ref, set(binding.source_versions)
        selected = {(item.source_ref, item.source_version_ref) for item in self.versions}
        return space == self.space_ref and pairs <= selected


def selected_question_context(goal: str, history: JsonValue) -> tuple[str, ...]:
    """相邻的获准上下文只供理解指代。用户换题、重复追问都不产生新的资料授权。"""
    if not isinstance(history, list):
        return (goal,)
    context = [goal]
    for index in range(len(history) - 1, -1, -2):
        reply = history[index]
        if (not isinstance(reply, dict) or reply.get("role") != "assistant"
                or not isinstance(text := reply.get("text"), str) or not text.strip()):
            break
        context.append(text)
        if index == 0:
            break
        # 简答可能只保留代词。仅跨过相同追问，状态占位、换题和不完整记录均截断回溯。
        question = history[index - 1]
        if (not isinstance(question, dict) or question.get("role") != "user"
                or not isinstance(prior := question.get("text"), str) or prior.strip() != goal.strip()):
            break
    return tuple(context)


@dataclass(frozen=True, slots=True)
class SelectedKnowledgeSources:
    """用户选定的空间与文件。仅从获准的检索结果确定版本，不将文件号用作授权。"""

    space_ref: str
    source_refs: tuple[str, ...]

    def original_citations(
        self, observations: tuple[TaskObservation, ...], *, frozen_versions: dict[str, str] | None = None,
    ) -> dict[str, tuple[str, str]]:
        """只收录纯资料问答的真实引文，须覆盖所选全部版本且引用号的归属唯一。"""
        if not observations or any(
            item.status != "success" or item.tool_ref not in {"knowledge.search", "knowledge.read", "task.observe"}
            or item.calculations or item.limitations or item.required_disclosures or item.artifacts
            or item.result_payload is not None for item in observations
        ):
            return {}
        selected = set(self.source_refs)
        versions = dict(frozen_versions or {})
        originals: dict[str, tuple[str, str]] = {}
        for observation in observations:
            for citation in observation.citations:
                key = (citation.source_ref, citation.source_version_ref)
                if (citation.space_ref != self.space_ref or citation.source_ref not in selected
                        or versions.setdefault(*key) != citation.source_version_ref):
                    return {}
                if (citation.quote and not citation.requires_context
                        and originals.setdefault(citation.citation_id, key) != key):
                    return {}
        return originals if {ref for ref, _ in originals.values()} == selected else {}


def only_unmatched_names(observations: tuple[TaskObservation, ...]) -> bool:
    """唯一已取到的资料事实是名称筛选无匹配。工具展开、拒绝回执和声明不补充正文。"""
    found = False
    for item in observations:
        if (item.source_refs or item.citations or item.source_bindings or item.required_disclosures
                or item.calculations or item.reading_coverage or item.artifacts or item.result_payload is not None):
            return False
        if item.tool_ref in {"task.list_tools", "task.prepare_answer", "task.prepare_document", "agent.read_context"}:
            continue
        if item.status == "rejected":
            continue
        selection = item.data.get("selection")
        if (item.tool_ref != "knowledge.catalog" or item.status != "success"
                or item.data.get("documents") != [] or not isinstance(selection, dict)
                or selection.get("match_mode") != "best_name_tier" or not selection.get("name")):
            return False
        found = True
    return found


def _without_evidence(item: TaskObservation) -> bool:
    """无正文、计算、披露义务或其他交付结果。目录仍可携带独立授权的来源指针。"""
    return not (
        item.citations or item.reading_coverage or item.limitations or item.required_disclosures
        or item.artifacts or item.calculations or item.view or item.reread_of or item.result_payload is not None
    )


def empty_answer_confirmation(item: TaskObservation) -> bool:
    """仅识别不承载任何来源、交付约束或计算记录的正文准备成功回执。"""
    return (item.tool_ref == "task.prepare_answer" and item.status == "success"
            and not (item.data or item.source_refs or item.source_bindings) and _without_evidence(item))


def empty_rejection(item: TaskObservation) -> bool:
    """仅识别无来源和其他交付事实的拒绝回执。它仍参与拒绝计数和审计。"""
    return (item.status == "rejected" and not item.source_refs and not item.source_bindings
            and _without_evidence(item))


def lookup_preamble(item: TaskObservation) -> bool:
    """原文重选时跳过读取前的目录导航和空参数错误，保留原回执、编号与授权复核。"""
    if item.tool_ref != "knowledge.catalog":
        return empty_lookup_argument_error(item)
    documents = item.data.get("documents")
    return (item.status == "success" and isinstance(documents, list) and bool(documents)
            and not item.data.get("source_conflict_groups") and not item.data.get("conflict_evidence_complete")
            and _without_evidence(item))


def empty_lookup_argument_error(item: TaskObservation) -> bool:
    """仅参数校验未通过且不含任何证据或披露义务的知识读取，不影响后续取得的原文。"""
    return (item.tool_ref in {"knowledge.search", "knowledge.read"}
            and item.data.get("reason_code") == "invalid_tool_arguments" and empty_rejection(item))


class UploadQuestionReceiptPort(Protocol):
    """只读取原账户已收到的文件和交接结果，不处理问题、发布或模型派发。"""

    async def bind_received_uploads(
        self, account_ref: str, operation_refs: tuple[str, ...],
    ) -> UploadQuestionSources | None:
        """所有原操作须有持久字节回执并属于该账户和同批次，否则整体不可绑定。"""

    async def import_outcomes(
        self, account_ref: str, selection: UploadQuestionSources,
    ) -> UploadImportOutcomes:
        """读取目标原操作的分析结果和已确认的发布路径。"""
