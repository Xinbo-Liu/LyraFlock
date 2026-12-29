"""将授权资料目录、检索证据和原文分页读取转换成任务观察。"""

from __future__ import annotations

import json
from bisect import bisect_right
from dataclasses import asdict, replace
from functools import cache
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, field_validator, model_validator

from agent_contracts.foundation.references import is_wire_safe_reference
from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
    KnowledgeAnalysisRangeV1,
)
from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.documents import DocumentSelectionReason, normalized_document_name
from agent_contracts.knowledge.primitives import (
    UUIDV7_SCHEMA_PATTERN,
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.query_request import MAX_SELECTED_SOURCE_REFS_V1, KnowledgeQueryRequest
from agent_contracts.knowledge.query_result import KnowledgeResultReason, KnowledgeResultStatus
from agent_contracts.knowledge.reauthorization import (
    FinalizationReauthorizationRequestV1,
    KnowledgeReauthorizationStatus,
)
from agent_contracts.knowledge.tooling import (
    KnowledgeToolAccessDenied,
    KnowledgeToolAccessUnavailable,
    KnowledgeToolContext,
    KnowledgeToolRuntime,
)
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind, record_external_dispatch
from agent_contracts.runtime.tool_catalog import ToolOperation, ToolSpec, define_tool
from agent_contracts.tasks.models import ReadingCoverage, SourceCitation, TaskObservation
from agent_contracts.tasks.sources import (
    CatalogSourceBinding,
    DocumentSourceBinding,
    EvidenceSourceBinding,
    TaskSourceBinding,
)
from knowledge_base.application.agent_tools.evidence import (
    conflict_details,
    document_binding,
    search_conflict_observation,
    search_disambiguation_observation,
    search_evidence_observation,
)
from knowledge_base.application.analysis.document_reading import document_material_ranges_v1
from knowledge_base.domain.agent_tools import KNOWLEDGE_TOOL_POLICY
from knowledge_base.domain.analysis.source_numbers import is_derived_document_material_v1, is_visual_interpretation_v1


def _contains_citation(original: KnowledgeAnalysisRangeV1, locator: object) -> bool:
    """按同一原节点及包含关系定位，正文读取时再核引用原字节摘要，不能以页码猜测。"""
    if not isinstance(locator, dict):
        return False
    parent = json.loads(original.locator_json)
    if {key: value for key, value in locator.items() if key != "byte_range"} != {
        key: value for key, value in parent.items() if key != "byte_range"
    }:
        return False
    span, outer = locator.get("byte_range"), parent["byte_range"]
    if not isinstance(span, dict) or set(span) != {"start_byte", "end_byte_exclusive"}:
        return False
    if any(type(value) not in (int, str) for value in span.values()):
        return False
    try:
        start, end = int(span["start_byte"]), int(span["end_byte_exclusive"])
        return int(outer["start_byte"]) <= start < end <= int(outer["end_byte_exclusive"])
    except (TypeError, ValueError):
        return False


class _Arguments(BaseModel):
    """模型只能收窄文件选择；未知字段不能成为身份或授权参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    source_refs: list[Annotated[str, Field(json_schema_extra={"pattern": UUIDV7_SCHEMA_PATTERN})]] = Field(
        default_factory=list, max_length=MAX_SELECTED_SOURCE_REFS_V1,
        description="可省略，默认在当前授权范围内查找。仅当已从知识目录或观察取得 source_ref 时，"
                    "才可照录其 UUID 缩小范围。不能编造编号、使用文件名或外部引用。",
    )

    @field_validator("source_refs")
    @classmethod
    def knowledge_sources(cls, values: list[str]) -> list[str]:
        """在模型参数边界拒绝其他来源身份，内部冻结合同异常仍正常传播。"""
        for value in values:
            require_uuidv7_v1(value, field_name="source_ref")
        return values


class CatalogArguments(_Arguments):
    """按名称最佳匹配定位原授权目录，不扩大文件可读范围。"""

    name: str = Field(
        default="",
        max_length=120,
        description="来源或文件名称；仅匹配名称，不搜索正文。来源 UUID 填入 source_refs，空名称列出来源目录。",
    )


class SearchArguments(_Arguments):
    """独立检索问题可以根据已取得观察调整。"""

    query: str = Field(min_length=1, max_length=16000)
    per_source_limit: int | None = Field(default=None, ge=1, le=20, description="每个来源版本最多展示的原文数。"
                                         "省略时保留全部候选，来源冲突始终保留完整结果。")


class ReadArguments(_Arguments):
    """从文件开头或当前任务已采用的引用读取原单元；续读游标表示原文位置，不表示分析进度。"""

    # 在调用前指出冲突的字段。与其他参数错误共用反馈、重复拒绝和暂停机制。
    model_config = ConfigDict(json_schema_extra={
        "if": {"required": ["citation_id"], "properties": {"citation_id": {"type": "string"}}},
        "then": {"properties": {
            "names": {"maxItems": 0}, "reading_ref": {"type": "null"},
            "unit_index": {"const": 0}, "character_offset": {"const": 0},
        }},
    })
    names: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(
        default_factory=list, max_length=50, description="按原文件名选取。按引用定位时省略此字段。",
    )
    citation_id: str | None = Field(
        default=None, min_length=1, max_length=512,
        description="仅定位知识库引用的原文位置；外部查询引用用task.observe读取原结果。"
        "表格从所属完整行组开始。连续阅读须采用返回的next，避免重复定位。"
        "不能与names、reading_ref或非零游标合用。",
    )
    unit_index: int = Field(
        default=0, ge=0, description="reading_ref内的零基单元游标，不是节点编号或页码；首次读取保持0。"
    )
    unit_limit: int | None = Field(
        default=None, ge=1, description="可选的原单元上限；不填写时按字符预算读取连续原文。"
    )
    character_offset: int = Field(default=0, ge=0)
    character_limit: int = Field(
        default=KNOWLEDGE_TOOL_POLICY.observation_excerpt_characters,
        ge=100,
        le=KNOWLEDGE_TOOL_POLICY.observation_excerpt_characters,
        description="阅读字符目标，按完整数值边界停止；单个数值超过小目标时完整返回，续读采用实际next。",
    )
    reading_ref: str | None = Field(
        default=None, max_length=256, description="沿上次返回的next续读时原样保留；首次读取不传。"
    )

    @model_validator(mode="after")
    def check_position(self) -> Self:
        """引用定位和文件游标只用一种。来源范围仍由调用方与当前授权共同限定。"""
        if self.citation_id is not None and (
            self.names or self.reading_ref is not None or self.unit_index or self.character_offset
        ):
            raise ValueError("document_citation_cursor_conflict")
        return self


class _InvalidCursor(ValueError):
    """模型提出了原读取状态之外的游标；拒绝该动作不伪称外部结果未知。"""


type KnowledgeToolKind = Literal["catalog", "search", "read"]


def _argument_type(kind: KnowledgeToolKind) -> type[_Arguments]:
    """定义及执行共用参数类型映射，避免输入合同分叉。"""
    types: dict[KnowledgeToolKind, type[_Arguments]] = {
        "catalog": CatalogArguments, "search": SearchArguments, "read": ReadArguments,
    }
    return types[kind]


@cache
def knowledge_tool_spec(kind: KnowledgeToolKind) -> ToolSpec:
    """给模型足以组合能力的职责和参数合同，不规定固定调用序列。"""
    cls = _argument_type(kind)
    description = {
        "catalog": "定位当前授权可见的资料版本，最多50个；name为空列出有限目录；"
        "content_status区分本次知识版本已收录的正文与尚未收录的目录资料，目录可见不等于正文可读。"
        "未收录资料须在管理入口发布并启用包含它的版本，调整检索问题或改用原文读取不能补足收录条件。"
        "提供名称时只返回最佳匹配层级（全名、无扩展名、前缀），不表示全部前缀匹配；不读取正文。",
        "search": "检索原资料。首次检索只传 query。返回证据、原始定位、引用号及不足信息，可调整问题补查。",
        "read": "连续读取选定知识库资料的解析材料；外部查询结果和引用使用task.observe的result组件读取；"
        f"每窗以{KNOWLEDGE_TOOL_POLICY.observation_excerpt_characters}字符为目标，"
        "names可按原文件名称选取同一来源中的文件，source_refs限定来源上限；未提供names时读取所选来源。"
        "可用citation_id从当前任务已取得的检索或阅读引用开始读取邻接内容，无需从头扫描；不要把引用节点编号当作unit_index。"
        "可用unit_limit和character_limit收窄。逐段保留已读材料和citation_id，原定位保存在原观察的引用记录中；"
        "全文任务沿next补读，续页保持原文件选择，"
        "next为空表示该阅读范围已到末尾；结合用户目标判断是否需要补查、澄清或回答。",
    }[kind]
    return define_tool(
        tool_ref=f"knowledge.{kind}",
        description=description,
        parameters=cls.model_json_schema(),
        owner=__name__,
        category="knowledge",
        operations=(
            ToolOperation(
                "execute",
                effect="external_read",
                authorization="knowledge",
                recovery="safe_retry",
                delegatable=True,
                resources=("knowledge",),
            ),
        ),
    )


class KnowledgeAgentTool:
    """在本轮时限和当前权限内查询目录、检索资料或分段读取原文。"""


    def __init__(self, kind: KnowledgeToolKind, runtime: KnowledgeToolRuntime) -> None:
        """记录工具类型和运行依赖，等到执行时再读取用户权限。"""
        self.kind, self.runtime = kind, runtime

    @property
    def tool_ref(self) -> str:
        """按知识能力种类生成工具名称。"""
        return f"knowledge.{self.kind}"

    @property
    def definition(self) -> ToolSpec:
        """读取所属领域的唯一不可变定义，参数校验与目录导出共用它。"""
        return knowledge_tool_spec(self.kind)

    async def execute(self, arguments: dict[str, JsonValue], context: KnowledgeToolContext) -> TaskObservation:
        """按本轮截止时间执行工具，区分参数错误、读取失败和权限拒绝。

        参数或游标无效时返回拒绝原因。资料已撤回或无权读取时抛出
        KnowledgeToolAccessDenied，由宿主按权限错误处理。
        """
        try:
            deadline = self.runtime.deadline(context.deadline_at)
            observation = await self._execute(arguments, context, deadline)
            self.runtime.require_deadline(deadline)
            return observation
        except ValidationError:
            return TaskObservation(
                tool_ref=self.tool_ref, status="rejected", text="工具参数不符合已声明的字段、类型或容量。",
                data={"reason": "invalid_arguments"},
            )
        except _InvalidCursor as error:
            return TaskObservation(
                tool_ref=self.tool_ref, status="rejected",
                text="资料选择或读取位置无效。首次读取从0开始，或传入当前任务已采用的真实citation_id定位；"
                "续读采用返回的next和reading_ref，不使用节点编号或页码作为单元游标。",
                data={"reason": str(error)},
            )
        except KnowledgeAnalysisFailure as error:
            if error.code in {KnowledgeAnalysisFailureCode.REVOKED, KnowledgeAnalysisFailureCode.PERMISSION_DENIED}:
                raise KnowledgeToolAccessDenied("document_access_denied") from error
            if error.code is KnowledgeAnalysisFailureCode.INVALID_CURSOR:
                return TaskObservation(tool_ref=self.tool_ref, status="rejected",
                    text="原文字符位置超出当前材料范围，请使用上次返回的next继续读取，或从原引用重新定位。",
                    data={"reason": error.code.value})
            if error.code is KnowledgeAnalysisFailureCode.NOT_PUBLISHED:
                return TaskObservation(
                    tool_ref=self.tool_ref, status="unavailable",
                    text="所选资料尚未发布可读取的正文，需先通过管理入口完成发布。",
                    data={"reason": error.code.value}, limitations=("此调用没有取得原文。",),
                )
            return TaskObservation(
                tool_ref=self.tool_ref,
                status="unavailable",
                text="未取得可采用的资料读取结果，请根据原因调整选择或说明缺口。",
                data={"reason": error.code.value},
                limitations=("此调用没有取得原文。",),
            )

    async def _execute(
        self, arguments: dict[str, JsonValue], context: KnowledgeToolContext, deadline: KnowledgeCallerDeadlineV1,
    ) -> TaskObservation:
        """先核对选材范围和引用位置，再按当前权限、知识范围和空间选择执行相应操作。"""
        cls = _argument_type(self.kind)
        args = cls.model_validate(arguments)
        selected_names = (
            tuple(sorted({normalized_document_name(name) for name in args.names}))
            if isinstance(args, ReadArguments)
            else ()
        )
        if "" in selected_names:
            raise _InvalidCursor("document_name_empty")
        sources = tuple(sorted(set(args.source_refs or context.source_scope)))
        if context.source_scope and not set(sources) <= set(context.source_scope):
            raise _InvalidCursor("source_selection_expands_scope")
        target_citation = None
        if isinstance(args, ReadArguments) and args.citation_id is not None:
            matches = [
                citation for observation in context.observations if observation.status == "success"
                for citation in observation.citations if citation.citation_id == args.citation_id
            ]
            if not matches:
                return TaskObservation(
                    tool_ref=self.tool_ref, status="rejected",
                    text="尚未取得该引用。可按名称读取资料，或先检索并使用返回的 citation_id。",
                    data={"reason": "document_citation_unknown", "reason_code": "invalid_tool_arguments"},
                )
            if any(citation != matches[0] for citation in matches):
                raise _InvalidCursor("document_citation_conflict")
            target_citation = matches[0]
            try:
                locator = json.loads(target_citation.locator)
            except ValueError:
                raise _InvalidCursor("document_citation_locator_invalid") from None
            knowledge_binding = any(
                target_citation in observation.citations
                and any(isinstance(binding, EvidenceSourceBinding | DocumentSourceBinding)
                        for binding in observation.source_bindings)
                for observation in context.observations if observation.status == "success"
            )
            if (
                not knowledge_binding
                or not isinstance(locator, dict)
                or locator.get("locator_kind") != "canonical_node"
            ):
                return TaskObservation(tool_ref=self.tool_ref, status="rejected",
                    text="knowledge.read 只读取知识库来源。此引用不属于知识原文；外部结果请用 task.observe 的"
                    " component=result，采用原观察提供的 read_arguments 或 result_page.next 读取原快照。",
                    data={"reason": "document_citation_source_mismatch", "citation_id": target_citation.citation_id})
            if sources and target_citation.source_ref not in sources:
                raise _InvalidCursor("document_citation_outside_selection")
            sources = (target_citation.source_ref,)
        snapshot = await context.current_access()
        self.runtime.require_deadline(deadline)
        raw_scope = context.metadata.get("knowledge_scope")
        if not isinstance(raw_scope, dict):
            return TaskObservation(
                tool_ref=self.tool_ref, status="unavailable", text="此任务没有启用资料范围。"
            )
        scope = KnowledgeScopeV1.from_canonical_bytes(canonical_json_bytes_v1(raw_scope))
        space_ref = context.metadata.get("space_ref")
        if not isinstance(space_ref, str) or not space_ref:
            return TaskObservation(
                tool_ref=self.tool_ref,
                status="needs_input",
                text="请先选择明确的资料空间，再定位、检索或读取文件。",
            )
        if isinstance(args, SearchArguments):
            return await self._search(args, context, sources, scope, snapshot, deadline, space_ref=space_ref)
        if self.runtime.analysis is None:
            return TaskObservation(
                tool_ref=self.tool_ref, status="unavailable", text="资料目录或原文读取暂不可用。"
            )
        if self.kind == "catalog":
            assert isinstance(args, CatalogArguments)
            choices = await self.runtime.analysis.list_documents(
                scope=scope,
                snapshot=snapshot,
                source_refs=sources,
                deadline_boottime_ns=deadline.deadline_boottime_ns,
                expected_space_ref=space_ref,
                name=args.name,
            )
            normalized_name = normalized_document_name(args.name)
            named = bool(normalized_name)
            groups = (
                (
                    tuple(item for item in choices if item.canonical_document_refs),
                    tuple(item for item in choices if not item.canonical_document_refs),
                )
                if named
                else (choices,)
            )
            bindings: list[TaskSourceBinding] = []
            for group in groups:
                if not group:
                    continue
                if any(item.material_refs is None or item.access_revision is None for item in group):
                    raise KnowledgeToolAccessUnavailable("catalog_binding_identity_unavailable")
                revisions = {item.access_revision for item in group}
                if len(revisions) != 1 or len({item.knowledge_version_ref for item in group}) != 1:
                    raise KnowledgeToolAccessUnavailable("catalog_access_changed")
                versions = tuple(sorted((item.source_ref, item.source_version_ref) for item in group))
                documents: tuple[tuple[str, str, str], ...] = ()
                # 未解析选件只绑定来源元数据，不能使同批已解析选件丢失原文件身份。
                if named and group[0].canonical_document_refs:
                    documents = tuple(
                        sorted(
                            (item.source_ref, item.source_version_ref, reference)
                            for item in group
                            for reference in item.canonical_document_refs
                        )
                    )
                bindings.append(
                    CatalogSourceBinding(
                        scope_json=scope.canonical_bytes().decode("utf-8"),
                        space_ref=space_ref,
                        source_versions=versions,
                        documents=documents,
                        material_refs=tuple(sorted({ref for item in group for ref in item.material_refs or ()})),
                        access_revision=group[0].access_revision,
                        knowledge_version_ref=group[0].knowledge_version_ref,
                    )
                )
            # 目录策略只裁决元数据可见性；published 表示资料版本是否被本次目录绑定的知识版本收录。
            published_count = sum(item.published for item in choices)
            limitations: tuple[str, ...] = (
                ("名称筛选无匹配，不表示本次来源范围内没有资料。",) if named and not choices else ()
            )
            if published_count < len(choices):
                limitations += ("未收录资料只有可见目录；需在管理入口发布并启用包含它的版本后，才能检索或读取正文。",)
            return TaskObservation(
                tool_ref=self.tool_ref,
                status="success",
                text=(
                    "本次来源范围内按来源或文件名称筛选的可见目录；未检索正文。"
                    if named
                    else "本次来源范围内的可见资料目录；未检索正文。"
                ) + ("本次名称筛选无匹配。文件内容可能包含所查信息，需要另行检索正文。"
                     if named and not choices else
                     f"本次返回{len(choices)}个资料版本，其中{published_count}个已收录正文。"),
                data={
                    "documents": json.loads(json.dumps([
                        {key: value for key, value in asdict(item).items()
                         if key not in {
                             "material_refs", "access_revision", "knowledge_version_ref", "readable", "published",
                         }}
                        | {"content_status": "published" if item.published else "not_published"}
                        for item in choices
                    ])),
                    "selection": {
                        "name": normalized_name,
                        "source_refs": list(sources),
                        "match_mode": "best_name_tier" if named else "source_directory",
                    },
                },
                limitations=limitations,
                source_refs=tuple(sorted({item.source_ref for item in choices})),
                source_bindings=tuple(bindings),
            )
        assert isinstance(args, ReadArguments)
        if not sources and not selected_names and args.reading_ref is None:
            return TaskObservation(
                tool_ref=self.tool_ref,
                status="needs_input",
                text="原文读取需要明确资料。请先使用目录定位，再提供文件名称names或source_refs。",
            )
        if args.reading_ref is None:
            if args.unit_index != 0 or args.character_offset != 0:
                raise _InvalidCursor("document_continuation_requires_reading_ref")
            if selected_names:
                selection = await self.runtime.analysis.resolve_documents(
                    scope=scope,
                    snapshot=snapshot,
                    names=selected_names,
                    source_refs=sources,
                    deadline_boottime_ns=deadline.deadline_boottime_ns,
                )
                if selection.reason is DocumentSelectionReason.PERMISSION_DENIED:
                    raise KnowledgeToolAccessDenied("document_access_denied")
                if selection.reason is not DocumentSelectionReason.MATCHED:
                    unavailable = selection.reason in {
                        DocumentSelectionReason.NOT_PUBLISHED,
                        DocumentSelectionReason.VERSION_CHANGED,
                    }
                    return TaskObservation(
                        tool_ref=self.tool_ref,
                        status="unavailable" if unavailable else "needs_input",
                        text=("所选资料未被本次知识版本收录，需在管理入口发布并启用包含它的版本。"
                              if selection.reason is DocumentSelectionReason.NOT_PUBLISHED else
                              "资料名称未能确定可读取文件，请根据原因重新定位或补充选择。"),
                        data={"reason": selection.reason.value},
                        limitations=("此调用没有取得原文。",),
                    )
                assert selection.authority is not None
                authority = selection.authority
                if sources and not {item.source_ref for item in authority.materials} <= set(sources):
                    raise KnowledgeToolAccessUnavailable("document_selection_expands_scope")
            else:
                authority = await self.runtime.analysis.freeze_analysis(
                    scope=scope,
                    snapshot=snapshot,
                    source_refs=sources,
                    deadline_boottime_ns=deadline.deadline_boottime_ns,
                )
            if authority.space_ref != space_ref:
                raise KnowledgeToolAccessUnavailable("document_space_changed")
            reading_ref = context.step_ref
            ranges = list(document_material_ranges_v1(authority.materials))
            # 原范围只在首次读取持久化；正文按窗口核权并逐项核摘要，续读无需重扫整份目录。
            binding = document_binding(authority, tuple(ranges))
        else:
            reading_ref = args.reading_ref
            previous = next(
                (
                    item
                    for item in context.observations
                    if item.tool_ref == "knowledge.read" and item.data.get("reading_ref") == reading_ref
                ),
                None,
            )
            if previous is None:
                raise _InvalidCursor("document_reading_ref_unknown")
            original_names = previous.data.get("selected_names", [])
            if not isinstance(original_names, list) or any(
                not isinstance(name, str) or not name for name in original_names
            ):
                raise KnowledgeToolAccessUnavailable("document_reading_selection_invalid")
            original_selection = tuple(name for name in original_names if isinstance(name, str))
            if selected_names and selected_names != original_selection:
                raise _InvalidCursor("document_reading_file_changed")
            selected_names = original_selection
            saved_binding = next(
                (
                    item
                    for item in previous.source_bindings
                    if isinstance(item, DocumentSourceBinding) and item.range_inventory
                ),
                None,
            )
            if saved_binding is None:
                raise KnowledgeToolAccessUnavailable("document_reading_binding_invalid")
            try:
                authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(
                    saved_binding.authority_json.encode("utf-8")
                )
            except (KnowledgeContractError, KeyError, TypeError, ValueError) as error:
                raise KnowledgeToolAccessUnavailable("document_reading_binding_invalid") from error
            original_sources = tuple(sorted({item.source_ref for item in authority.materials}))
            if not args.source_refs:
                sources = original_sources
            if context.source_scope and not set(sources) <= set(context.source_scope):
                raise _InvalidCursor("document_reading_scope_changed")
            if scope.canonical_bytes().decode() != authority.scope_json:
                raise KnowledgeToolAccessUnavailable("document_reading_scope_changed")
            if sources != original_sources:
                raise _InvalidCursor("document_reading_source_changed")
            ranges = list(saved_binding.range_inventory)
            binding = document_binding(authority)
        content_anchor = None
        if target_citation is not None:
            try:
                target_locator = json.loads(target_citation.locator)
            except ValueError as error:
                raise _InvalidCursor("document_citation_locator_invalid") from error
            materials = {item.material_ref: item for item in authority.materials}
            targets = [
                index for index, original in enumerate(ranges)
                if target_citation.space_ref == authority.space_ref and target_citation.content_digest is not None
                and materials[original.material_ref].source_ref == target_citation.source_ref
                and materials[original.material_ref].source_version_ref == target_citation.source_version_ref
                and _contains_citation(original, target_locator)
                and (json.loads(original.locator_json) != target_locator
                     or original.content_digest == target_citation.content_digest)
            ]
            if len(targets) != 1:
                raise _InvalidCursor("document_citation_version_or_range_changed")
            args = args.model_copy(update={"unit_index": targets[0]})
            target_span = target_locator["byte_range"]
            parent_span = json.loads(ranges[targets[0]].locator_json)["byte_range"]
            assert target_citation.content_digest is not None
            content_anchor = (int(target_span["start_byte"]) - int(parent_span["start_byte"]),
                              int(target_span["end_byte_exclusive"]) - int(parent_span["start_byte"]),
                              target_citation.content_digest)
        async with self.runtime.analysis.guard_analysis_report(
            authority=authority,
            snapshot=snapshot,
            material_refs=tuple(item.material_ref for item in authority.materials),
            deadline_boottime_ns=deadline.deadline_boottime_ns,
        ):
            self.runtime.require_deadline(deadline)
        # 同一版本的原库存提供读取位置，不冻结未来模型要执行的步骤或任务结论。
        if args.unit_index > len(ranges):
            raise _InvalidCursor("document_unit_cursor_out_of_range")
        if args.unit_index == len(ranges):
            if args.character_offset:
                raise _InvalidCursor("document_character_cursor_out_of_range")
            return TaskObservation(
                tool_ref=self.tool_ref,
                status="success",
                text="所选资料已到末尾。",
                data={
                    "next": None,
                    "total_units": len(ranges),
                    "reading_ref": reading_ref,
                    "selected_names": list(selected_names),
                    "units": [],
                    "read_characters": 0,
                },
                source_refs=tuple(dict.fromkeys(item.source_ref for item in authority.materials)),
                reading_coverage=(
                    ReadingCoverage(
                        reading_ref=reading_ref,
                        total_units=len(ranges),
                        start_unit=args.unit_index,
                        start_character=0,
                        end_unit=len(ranges),
                        end_character=0,
                        read_characters=0,
                        reached_end=True,
                    ),
                ),
                source_bindings=(binding,),
            )
        return await self._read_window(
            args, context, authority, ranges, binding, reading_ref, selected_names, deadline,
            content_anchor=content_anchor,
        )

    async def _read_window(
        self,
        args: ReadArguments,
        context: KnowledgeToolContext,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        ranges: list[KnowledgeAnalysisRangeV1],
        binding: DocumentSourceBinding,
        reading_ref: str,
        selected_names: tuple[str, ...],
        deadline: KnowledgeCallerDeadlineV1,
        *, content_anchor: tuple[int, int, str] | None = None,
    ) -> TaskObservation:
        """按单元和字符上限读取连续内容，保留每条引用的位置和续读游标。

        允许跳过的不可读范围会单独标记。若授权失效或读取抛出异常，不返回已拼接的部分正文。
        """
        assert self.runtime.analysis is not None
        index, offset, read_characters = args.unit_index, args.character_offset, 0
        initial_character = offset
        citations: list[SourceCitation] = []
        views: list[JsonValue] = []
        facts: list[JsonValue] = []
        materials = {item.material_ref: item for item in authority.materials}
        unreadable: list[int] = []
        has_derived_material = has_partial_visual = False
        units = await self.runtime.analysis.read_document_windows(
            authority=authority,
            original_ranges=tuple(ranges[index : None if args.unit_limit is None else index + args.unit_limit]),
            character_start=offset, character_limit=args.character_limit,
            deadline_boottime_ns=deadline.deadline_boottime_ns, current_access=context.current_access,
            content_anchor=content_anchor,
        )
        for unit in units:
            original = ranges[index]
            if not unit.text:
                if offset:
                    raise _InvalidCursor("document_unreadable_character_cursor")
                views.append(
                    {
                        "unit_index": index,
                        "unit_ref": original.material_ref,
                        "status": "unreadable",
                        "locator": json.loads(original.locator_json),
                        "read_characters": 0,
                        "reason": "original_range_not_readable",
                    }
                )
                unreadable.append(index)
                index += 1
                continue
            start = unit.character_start
            if not citations:
                initial_character = start
            end = start + len(unit.text)
            if start >= unit.total_characters:
                raise _InvalidCursor("document_character_cursor_out_of_range")
            material = materials[original.material_ref]
            has_derived_material = has_derived_material or is_derived_document_material_v1(original.locator)
            interpretation = is_visual_interpretation_v1(original.locator)
            path = json.loads(original.locator_json)["node_path"]
            has_partial_visual = has_partial_visual or (len(path) >= 12 and path[-9] == "visual-partial")
            # 数值身份仍绑定完整材料与原字节。表格的每条可采用引用仅展示当前已读行的字符。
            row_ends = [row.end_byte for row in unit.rows]
            first_citation = len(citations)
            for row in unit.rows or (None,):
                first = max(row.character_start, start) if row else start
                last = min(row.character_end, end) if row else end
                effective_at = material.business_time.business_effective_at
                content = unit.text[first - start:last - start]
                citation = SourceCitation(
                    citation_id=f"{context.step_ref}:{len(citations) + 1}",
                    source_ref=material.source_ref, source_version_ref=material.source_version_ref,
                    source_label=unit.source_label, space_ref=authority.space_ref, version_label=unit.version_label,
                    locator=original.locator_json, content_digest=original.content_digest,
                    quote=None if interpretation else content,
                    interpretation=content if interpretation else None,
                    sheet=row.sheet if row else None, row=row.row if row else None,
                    business_effective_at=effective_at.isoformat() if effective_at else None,
                    business_timezone=material.business_time.business_timezone,
                )
                citations.append(citation)
                view: dict[str, JsonValue] = {
                    "unit_index": index,
                    "unit_ref": original.material_ref,
                    "status": "read",
                    "citation_id": citation.citation_id,
                    "character_window": {"start": first, "end_exclusive": last},
                    "unit_characters": unit.total_characters,
                    "read_characters": last - first,
                }
                if row and not interpretation:
                    complete = first == row.character_start and last >= min(row.character_end, unit.total_characters)
                    view["row_cells"] = [list(cell) for cell in row.cell_ranges] if complete else []
                    if complete and row.cell_ranges:
                        # 父引用继续绑定整份材料与数值位置。行组字节仅供与检索原单元逐项核对。
                        view["row_frame"] = [row.start_byte, row.end_byte, row.content_digest]
                views.append(view)
            for number in unit.numbers:
                number_citation = citations[first_citation + bisect_right(row_ends, number.start_byte)]
                identity = canonical_json_bytes_v1({"material_ref": material.material_ref,
                    "content_digest": original.content_digest,
                    "start_byte": number.start_byte, "end_byte": number.end_byte})
                facts.append({"fact_ref": f"{context.step_ref}:number.{sha256(identity).hexdigest()}",
                    "value": number.value, "citation_id": number_citation.citation_id,
                    "unit": "", "unit_status": "unspecified",
                    "value_start_byte": number.start_byte, "value_end_byte": number.end_byte,
                    "source_context": number.source_context})
            read_characters += end - start
            index, offset = (index, end) if end < unit.total_characters else (index + 1, 0)
            if offset:
                # 窗口可能为保留完整数值提前结束，不能用剩余额度再次切开同一值。
                break
        next_cursor: JsonValue = (
            {
                "unit_index": index,
                "character_offset": offset,
                "reading_ref": reading_ref,
                "names": list(selected_names),
                "unit_limit": args.unit_limit,
                "character_limit": args.character_limit,
            }
            if index < len(ranges)
            else None
        )
        limitations: tuple[str, ...] = ()
        if has_derived_material:
            limitations += ("本窗包含辅助解析内容（图像、图表或来源说明），这部分内容的数值不作为原文数值候选。",)
        if has_partial_visual:
            limitations += ("本窗包含未完整识别的图像内容。",)
        if unreadable:
            limitations += (f"本窗有{len(unreadable)}个原范围没有可读文字，已明确标记，未作为已分析内容。",)
        return TaskObservation(
            tool_ref=self.tool_ref,
            status="success" if citations else "unavailable",
            text="本窗材料见 citations；读取覆盖仅统计解析材料，不表示原件已完整解析。继续阅读请原样使用 data.next。"
            if citations else "本窗没有可读取的文字。",
            citations=tuple(citations),
            source_bindings=(binding,),
            limitations=limitations,
            source_refs=tuple(dict.fromkeys(item.source_ref for item in authority.materials)),
            required_disclosures=limitations,
            reading_coverage=(
                ReadingCoverage(
                    reading_ref=reading_ref,
                    total_units=len(ranges),
                    start_unit=args.unit_index,
                    start_character=initial_character,
                    end_unit=index,
                    end_character=offset,
                    read_characters=read_characters,
                    unreadable_units=tuple(unreadable),
                    reached_end=next_cursor is None,
                ),
            ),
            data={
                "reading_ref": reading_ref,
                "next": next_cursor,
                "total_units": len(ranges),
                "selected_names": list(selected_names),
                "units": views,
                "read_characters": read_characters,
                "numeric_facts": facts,
            },
        )

    async def _search(
        self,
        args: SearchArguments,
        context: KnowledgeToolContext,
        sources: tuple[str, ...],
        scope: KnowledgeScopeV1,
        snapshot: CurrentUserAccessSnapshotV1,
        deadline: KnowledgeCallerDeadlineV1,
        *, space_ref: str,
    ) -> TaskObservation:
        """检索指定空间内的资料，核对返回结果与请求的对应关系及证据的使用权限。

        进入本方法时，宿主已提供当前访问快照。若缺少有效的会话或用户消息标识，
        返回 invalid_query_correlation，不创建请求，也不登记或派发知识查询。
        有来源依据时，先用本次快照复核权限，再返回证据、消歧选项或冲突信息。
        """
        # 保留两个标识的原始类型，避免把缺失值 None 转成符合 SafeRef 格式的字符串。
        conversation_id = context.metadata.get("conversation_id")
        user_message_id = context.metadata.get("user_message_id")
        if (
            not isinstance(conversation_id, str) or not is_wire_safe_reference(conversation_id)
            or not isinstance(user_message_id, str) or not is_wire_safe_reference(user_message_id)
        ):
            return TaskObservation(
                tool_ref=self.tool_ref, status="rejected",
                text="缺少有效的会话或消息关联，未发起资料检索。",
                data={"reason": "invalid_query_correlation"},
            )
        request = KnowledgeQueryRequest(
            self.runtime.new_uuidv7(),
            conversation_id,
            user_message_id,
            args.query,
            scope,
            snapshot,
            deadline,
            expected_space_ref=space_ref,
            source_refs=sources,
        )
        await record_external_dispatch(
            ExternalCallDispatch(ExternalCallKind.KNOWLEDGE_QUERY, request.request_ref, request.request_digest)
        )
        envelope = await self.runtime.query.query(request)
        envelope.verify_request(request)
        result, basis = envelope.result, envelope.finalization_basis
        bundle = result.evidence_bundle
        if basis is None:
            outcomes: dict[
                KnowledgeResultStatus, tuple[Literal["success", "unavailable", "rejected", "needs_input"], str]
            ] = {
                KnowledgeResultStatus.UNAVAILABLE: ("unavailable", "检索服务暂不可用；此次没有取得可采用证据。"),
                KnowledgeResultStatus.POLICY_BLOCKED: (
                    "rejected",
                    "本次查询受资料使用规则限制；可调整问题或说明限制。",
                ),
                KnowledgeResultStatus.CONFLICTING_EVIDENCE: (
                    "success",
                    "原来源存在未解决冲突；此次检索未提供可采用证据，可定位并读取各来源。",
                ),
                KnowledgeResultStatus.INSUFFICIENT_EVIDENCE: (
                    "success",
                    "未取得足够检索证据；可调整问题、定位文件或读取原文。",
                ),
            }
            status, text = outcomes.get(result.status, ("unavailable", "检索结果缺少可核验的原来源绑定。"))
            unavailable_identity = None
            if result.reason is KnowledgeResultReason.SNAPSHOT_UNAVAILABLE:
                text = "当前身份或知识版本的核验快照不可用，尚未取得可采用证据；原因不能仅由检索问题判断。"
            elif result.missing_active_version is not None:
                text = ("当前所选空间没有已启用的知识版本；此次没有取得可采用证据。"
                        "需要资料依据时，请由管理员完成构建发布并启用；改变检索词不能补足当前发布条件。")
                unavailable_identity = sha256(canonical_json_bytes_v1({
                    "reason": result.reason.value,
                    "scope": json.loads(scope.canonical_bytes()),
                    "space_ref": result.missing_active_version.space_ref,
                    "access_revision": str(result.missing_active_version.access_revision),
                    "subject_and_session": snapshot.subject_and_session_digest,
                })).hexdigest()
            return TaskObservation(
                tool_ref=self.tool_ref,
                status=status,
                text=text,
                data={"reason": result.reason.value, "query_status": result.status.value},
                limitations=("此次没有取得可采用的检索原文。",),
                unavailable_identity=unavailable_identity,
            )
        # 此处核对检索所依据的资料。任务交付答案前还会按当前身份复核实际使用的来源。
        verification = FinalizationReauthorizationRequestV1(scope, snapshot, deadline, basis)
        allowed = await self.runtime.query.reauthorize(verification)
        allowed.verify_for(verification)
        if allowed.status is KnowledgeReauthorizationStatus.UNAVAILABLE:
            return TaskObservation(
                tool_ref=self.tool_ref, status="unavailable",
                text="检索结果的采用核验暂不可用；此次没有取得可采用证据。",
                data={"reason": (allowed.failure_reason or KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE).value},
                limitations=("此次没有取得可采用的检索原文。",),
            )
        if allowed.status is KnowledgeReauthorizationStatus.INTEGRITY_ERROR:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        if allowed.status is not KnowledgeReauthorizationStatus.ALLOWED:
            raise KnowledgeToolAccessDenied("search_source_not_readable")
        if result.status is KnowledgeResultStatus.DISAMBIGUATION_REQUIRED:
            return search_disambiguation_observation(result.authorized_disambiguation_options, allowed, scope)
        if bundle is None and result.source_conflict_groups:
            observation = search_conflict_observation(result.source_conflict_groups, allowed, scope, context.step_ref)
        elif bundle is None:
            raise KnowledgeToolAccessUnavailable("search_evidence_binding_invalid")
        else:
            observation = search_evidence_observation(
                bundle, result.generation_input, allowed, scope, context.step_ref,
                per_source_limit=None if result.source_conflict_groups else args.per_source_limit,
            )
        projected_source_refs = tuple(
            dict.fromkeys(
                (
                    *observation.source_refs,
                    *(item.source_ref for item in observation.citations),
                    *(
                        candidate.source_ref
                        for group in result.source_conflict_groups
                        for candidate in group.candidates
                    ),
                )
            )
        )
        return replace(
            observation,
            source_refs=projected_source_refs,
            data={
                **observation.data,
                "query_status": result.status.value,
                "reason": result.reason.value,
                "source_conflict_groups": conflict_details(result.source_conflict_groups),
                "conflict_evidence_complete": result.conflict_evidence_complete,
            },
        )
