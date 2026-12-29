"""读取当前任务可见的会话附件，按页、部件和材料片段提供可定位证据。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from agent_contracts.foundation.document_media import DocumentPassage
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.runtime.tool_catalog import ToolOperation, ToolSpec, define_tool
from agent_contracts.tasks.models import OBSERVATION_TEXT_MAX_CHARS, ReadingCoverage, SourceCitation, TaskObservation
from agent_contracts.tasks.sources import AttachmentSourceBinding
from app.application.answers.quantities import literal_quantities
from app.schemas.common import WireSafeRef

if TYPE_CHECKING:
    from app.application.conversation.attachments import AttachmentStore
    from app.application.tasks.ports import TaskToolContext
    from app.schemas.attachments import AttachmentData


class AttachmentRead(BaseModel):
    """定位所选会话附件的页或部件，支持材料续读和视觉提问。"""

    model_config = ConfigDict(extra="forbid")
    attachment_ref: WireSafeRef
    page: int = Field(
        default=1, ge=1, le=2000,
        description="从一开始的 PDF 页、DOCX 部件或 XLSX 工作表序号；独立图片为 1",
    )
    image: int = Field(default=1, ge=1, le=2000, description="当前 Office 部件中的嵌入图片序号")
    offset: int = Field(
        default=0, ge=0, le=1000000,
        description="当前页或部件中原生文字与图表材料的零起始片段序号；续读使用返回的 offset",
    )
    question: str | None = Field(
        default=None, min_length=1, max_length=2000, description="需要看图解释趋势、布局或关系时填写具体视觉问题"
    )
    return_visual: Literal["observations", "comparison"] | None = Field(
        default=None,
        description="仅问单张图的可见事实且无需再分析时，与 question 同传。observations 展示识别条目，"
                    "comparison 还要求双物相对位置。需筛选、推理、写作或查其他材料时省略。",
    )


def reused_attachment_page(
    request: AttachmentRead, original: TaskObservation, binding: AttachmentSourceBinding, step_ref: str,
) -> TaskObservation | None:
    """同版、同位置的正文与已确认空页可复用原观察。视觉读取和受限窗口另行解析。"""
    if (request.question or request.image != 1 or original.tool_ref != "attachment.read"
            or original.status != "success" or original.reread_of or not original.observation_ref
            or original.source_bindings != (binding,) or request.attachment_ref != binding.attachment_ref
            or original.data.get("attachment_ref") != binding.attachment_ref
            or original.data.get("page") != request.page or original.data.get("offset") != request.offset
            or original.data.get("images") or original.data.get("visual_attempt") or original.limitations
            or not original.reading_coverage or any(w.unreadable_units for w in original.reading_coverage)
            or any(c.source_ref != binding.attachment_ref
                or c.source_version_ref != binding.content_digest for c in original.citations)):
        return None
    return TaskObservation(tool_ref="attachment.read", status="success", observation_ref=step_ref,
        reread_of=original.observation_ref, source_bindings=(binding,),
        text="此版本的正文窗口已读取。可沿用已读依据，需要原文时用 task.observe 回读。",
        data={"read_arguments": {"observation_ref": original.observation_ref, "component": "complete"}})


@dataclass(frozen=True, slots=True)
class AttachmentReading:
    """一次附件读取的可定位材料及未覆盖范围说明。"""

    passages: tuple[DocumentPassage, ...] = ()
    limitations: tuple[str, ...] = ()
    coverage: ReadingCoverage | None = None
    window_passage_count: int = 0
    next_offset: int | None = None
    image_count: int = 0
    image_read: bool = False
    vision_unavailable: bool = False
    visual_frame_digest: str | None = None


class AttachmentInterpreter(Protocol):
    """将授权原件转换为可定位材料的读取端口。"""

    async def read(
        self,
        file: AttachmentData,
        stream: AsyncIterator[bytes],
        request: AttachmentRead,
        *,
        deadline: datetime,
        authorize: Callable[[], Awaitable[bool]],
    ) -> AttachmentReading:
        """按所选位置与调用期限读取原件，外部识别沿用调用方的授权回调。"""
        ...


@cache
def attachment_tool_spec() -> ToolSpec:
    """返回附件读取工具在登记与执行中共用的参数、操作和用途说明。"""
    parameters = AttachmentRead.model_json_schema()
    # 类职责面向代码维护；原轮参数合同只保留字段说明，不随类文档变更。
    parameters.pop("description", None)
    tool = define_tool(
        tool_ref="attachment.read",
        owner=__name__,
        category="local",
        description="从所列候选中选择需要的文件。读取前由用户确认，完整照录 attachment_ref，"
                    "不使用文件名或历史编号。PDF 按整页读取，PDF 与独立图片的 image 为 1；"
                    "独立图片的 offset 为 0。引用保留位置；只有可核对的原文可逐字引用。",
        parameters=parameters,
        operations=(ToolOperation("read", delegatable=False),),
    )
    return replace(tool, contract_version=2)


class AttachmentTool:
    """将当前任务可见附件的材料投影为带来源绑定的观察和引用。"""

    def __init__(self, store: AttachmentStore, interpreter: AttachmentInterpreter) -> None:
        self._store, self._interpreter = store, interpreter

    @property
    def definition(self) -> ToolSpec:
        """返回附件读取工具的参数合同与操作说明。"""
        return attachment_tool_spec()

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        """读取前后核验附件范围，原文、视觉解读、辅助解析与计算依据分别保留。"""
        from app.application.conversation.errors import ConversationServiceError

        request = AttachmentRead.model_validate(arguments)
        conversation = context.conversation_id
        refs, catalog = context.attachments.approved, context.attachments.catalog
        tool = self.definition.tool_ref
        if conversation is None or request.attachment_ref not in refs:
            choices: list[JsonValue] = [item for item in catalog if item.get("attachment_ref") in refs]
            return TaskObservation(
                tool_ref=tool, status="rejected",
                text="所选编号不在本轮附件范围，请从 available_attachments 选择完整编号；"
                     "历史文件名不能替代本轮可读身份。没有所需文件时说明当前可读范围。",
                data={"reason_code": "attachment_not_selected", "available_attachments": choices},
                observation_ref=context.step_ref,
            )
        if request.return_visual and not (request.question and request.question.strip()):
            return TaskObservation(tool_ref=tool, status="rejected", observation_ref=context.step_ref,
                text="直接展示视觉条目需要填写 question。读取原文时请省略 return_visual。")
        data: dict[str, JsonValue] = {"attachment_ref": request.attachment_ref,
            "attachment_number": refs.index(request.attachment_ref) + 1, "page": request.page, "offset": request.offset}
        if request.question:
            data["visual_attempt"] = request.image
        for item in catalog:
            if item.get("attachment_ref") == request.attachment_ref and isinstance(item.get("filename"), str):
                data["filename"] = item["filename"]
                break

        def unavailable(message: str) -> TaskObservation:
            return TaskObservation(tool_ref=tool, status="unavailable", text=message,
                data={**data, "reason_code": "attachment_unavailable"}, observation_ref=context.step_ref)

        try:
            file = await self._store.get(context.owner, conversation, request.attachment_ref)
        except ConversationServiceError:
            return unavailable("原件当前不可读。")
        versions = dict(context.attachments.versions)
        if (file.state != "attached" or file.sha256 is None
                or versions.get(request.attachment_ref) != file.sha256):
            return unavailable("原件当前不可读。")
        data["filename"] = file.filename

        binding = AttachmentSourceBinding(
            conversation_id=conversation, attachment_ref=file.attachment_ref, content_digest=file.sha256
        )
        if not context.source_scope or file.attachment_ref in context.source_scope:
            for original in reversed(context.observations):
                if receipt := reused_attachment_page(request, original, binding, context.step_ref):
                    return receipt

        async def authorize() -> bool:
            try:
                current = await self._store.get(context.owner, conversation, file.attachment_ref)
            except ConversationServiceError:
                return False
            return current.state == "attached" and current.sha256 == file.sha256

        try:
            result = await self._interpreter.read(
                file,
                self._store.chunks(context.owner, file),
                request,
                deadline=context.deadline_at,
                authorize=authorize,
            )
        except ConversationServiceError:
            return unavailable("附件权限已变化。")
        if not await authorize():
            return unavailable("附件权限已变化。")
        if request.question and result.visual_frame_digest:
            data["visual_frame_digest"] = result.visual_frame_digest
            if request.return_visual and file.media_type in {"image/png", "image/jpeg"}:
                data["return_visual"] = request.return_visual
        citations: list[SourceCitation] = []
        facts: list[JsonValue] = []
        auxiliary_passages: list[JsonValue] = []
        literal_count = 0
        limitations = list(result.limitations)
        summary = "附件材料见 citations；模型解读与可读材料摘录分别保留。"
        remaining = OBSERVATION_TEXT_MAX_CHARS - len(summary)
        for index, passage in enumerate(result.passages, 1):
            citation_id = f"{context.step_ref}_{index}"
            interpretation = not passage.verbatim and passage.location.get("method") == "visual"
            auxiliary = not passage.verbatim and not interpretation
            if len(passage.text) + 1 > remaining:
                if result.coverage is None:
                    limitations.append("当前观察已达容量，尚有材料未纳入本次引用。")
                break
            remaining -= len(passage.text) + 1
            if auxiliary:
                auxiliary_passages.append({"citation_id": citation_id, "text": passage.text})
            if passage.verbatim and passage.numeric_value is not None:
                facts.append({"fact_ref": f"{context.step_ref}:cell_{index}", "value": passage.numeric_value,
                              "citation_id": citation_id, "unit": passage.numeric_unit,
                              "unit_status": "source_declared" if passage.numeric_unit else "unspecified",
                              "source_context": passage.text, "raw_value": passage.location.get("raw_value"),
                              "number_format": passage.location.get("number_format")})
            elif passage.verbatim and "numeric_facts_truncated" not in data:
                for begin, end, number, unit in literal_quantities(passage.text):
                    if literal_count >= 64:
                        data["numeric_facts_truncated"] = True
                        break
                    facts.append({"fact_ref": f"{context.step_ref}:text_{index}_{begin}", "value": number,
                                  "citation_id": citation_id, "unit": unit, "unit_status": "source_declared",
                                  "character_start": begin, "character_end": end})
                    literal_count += 1
            citations.append(
                SourceCitation(
                    citation_id=citation_id,
                    source_ref=file.attachment_ref,
                    source_version_ref=file.sha256,
                    content_digest="sha256:" + file.sha256,
                    source_label=file.filename[:120],
                    locator=dumps_canonical_json({"locator_kind": "attachment", **passage.location}),
                    quote=passage.text if passage.verbatim else None,
                    interpretation=passage.text if interpretation else None,
                )
            )
        coverage = result.coverage
        next_offset = result.next_offset
        included = min(len(citations), result.window_passage_count)
        if coverage is not None and included < result.window_passage_count:
            read_characters = sum(len(p.text) for p in result.passages[:included])
            coverage = replace(coverage, end_unit=coverage.start_unit,
                end_character=coverage.start_character + read_characters, read_characters=read_characters,
                reached_end=False)
            next_offset = request.offset + included
        elif (next_offset is None and result.image_count and included > 0
                and len(citations) < len(result.passages)):
            next_offset = request.offset + included
        if next_offset is not None:
            data["next_read"] = {"attachment_ref": file.attachment_ref, "page": request.page,
                                 "image": request.image, "offset": next_offset, "question": request.question}
        if result.image_count:
            data["images"] = {"total": result.image_count,
                "read": request.image if result.image_read and len(citations) == len(result.passages) else None}
        if (request.question and result.vision_unavailable and file.media_type in {"image/png", "image/jpeg"}
                and result.image_count == 1 and not result.image_read and not result.passages
                and coverage is None and next_offset is None):
            data["reason_code"] = "visual_model_unavailable"
        if facts:
            data["numeric_facts"] = facts
        if auxiliary_passages:
            data["auxiliary_passages"] = auxiliary_passages
            summary += "辅助解析见 data.auxiliary_passages。"
        empty_window = (coverage is not None and coverage.start_character == 0
            and coverage.end_unit == coverage.start_unit + 1
            and result.window_passage_count == 0 and result.image_count == 0
            and not result.limitations and not coverage.unreadable_units)
        absent = "所选窗口没有可读取的文字或图像材料。" if empty_window else "本次没有可读取的附件材料。"
        if result.image_count and not request.question and not citations:
            absent = ("本次仅尝试提取文字，尚未进行图像问答。需要理解图像时，请再次调用 attachment.read，"
                      "保留附件编号和图号，在 question 中填写视觉问题。")
        return TaskObservation(
            tool_ref=tool,
            status="success" if citations or empty_window else "unavailable",
            text=summary if citations else absent,
            source_bindings=(binding,),
            citations=tuple(citations),
            limitations=tuple(limitations),
            required_disclosures=result.limitations if result.visual_frame_digest else (),
            reading_coverage=(coverage,) if coverage is not None else (),
            data=data,
            observation_ref=context.step_ref,
        )
