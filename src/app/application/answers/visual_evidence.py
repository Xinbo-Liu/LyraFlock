"""视觉解读只选取已读区域。位置从同一原图的结构化回执重算。"""

from collections.abc import Iterable, Mapping

from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.foundation.visual_index import VisualAttribute, VisualPosition
from agent_contracts.tasks.models import (
    SourceCitation,
    TaskAnswerDeclaration,
    TaskFinish,
    TaskObservation,
    TaskValidationIssue,
)
from agent_contracts.tasks.sources import AttachmentSourceBinding
from app.policies.markdown_output import markdown_literal

_POSITION = TypeAdapter(VisualPosition)
_ATTRIBUTE = TypeAdapter(VisualAttribute)


def _reading(item: TaskObservation, source: SourceCitation) -> str | None:
    """回查同一授权附件、版本、实际输入帧、页面和图号。原始文字和视觉识别不可互换。"""
    digest = item.data.get("visual_frame_digest")
    if (not digest or not source.interpretation or source.quote or source.requires_context
            or item.data.get("attachment_ref") != source.source_ref
            or source.content_digest != "sha256:" + source.source_version_ref
            or not any(isinstance(b, AttachmentSourceBinding) and b.attachment_ref == source.source_ref
                       and b.content_digest == source.source_version_ref for b in item.source_bindings)):
        return None
    try:
        location = loads_strict_json(source.locator)
        if (not isinstance(location, dict) or location.get("locator_kind") != "attachment"
                or location.get("method") != "visual" or location.get("frame_digest") != digest
                or any(type(location.get(field)) is not int or location[field] != item.data.get(key)
                       for field, key in (("page", "page"), ("image", "visual_attempt")))):
            return None
        if location.get("visual_kind") == "position":
            if "position" not in location or "attribute" in location:
                return None
            pair = _POSITION.validate_json(dumps_canonical_json(location["position"]), strict=True, extra="forbid")
            if location.get("bbox") != list(pair.bbox) or pair.statement != source.interpretation:
                return None
            return pair.statement
        # 单项视觉属性并非逐字原文或几何证明。保留其出处和识别性质。
        if location.get("visual_kind") != "attribute" or "position" in location:
            return None
        field = _ATTRIBUTE.validate_json(dumps_canonical_json(location.get("attribute")), strict=True, extra="forbid")
        if location.get("bbox") != (list(field.bbox) if field.bbox else None) or field.text != source.interpretation:
            return None
        return "视觉识别　" + field.text
    except ValueError:
        return None


def visual_readings(observations: Iterable[TaskObservation]) -> dict[str, str | None]:
    """只取已实际执行的看图回执，不把检索摘要当成成对定位。"""
    result: dict[str, str | None] = {}
    for item in observations:
        if item.tool_ref != "attachment.read" or item.status != "success" or not item.data.get("visual_attempt"):
            continue
        for source in item.citations:
            if source.interpretation:
                ref = source.citation_id
                value = _reading(item, source)
                if result.setdefault(ref, value) != value:
                    result[ref] = None
    return result


def _bound_lines(decision: TaskAnswerDeclaration, readings: Mapping[str, str | None]) -> tuple[str, ...]:
    """同一答案里的原文也要落在对应引用上，不能借一条有效的图片脚注附加自由推断。"""
    lines: list[str] = []
    for ref in decision.citation_ids:
        if ref in readings:
            if not (reading := readings[ref]):
                return ()
            lines.append(f"- {markdown_literal(reading)} [^{ref}]")
            continue
        quotes = [q.text for q in decision.direct_quotes if q.citation_id == ref]
        if not quotes:
            return ()
        lines.extend(f"- {quote} [^{ref}]" for quote in quotes)
    lines.extend(f"- 计算结果　{c.value}{c.unit}" for c in decision.calculations)
    return tuple(lines)


def visual_body(decision: TaskAnswerDeclaration, readings: Mapping[str, str | None]) -> str:
    """作者选择实际采用的证据。方向及对象不能由后续自由文本改写。"""
    if decision.document or decision.checks or not any(ref in readings for ref in decision.citation_ids):
        return ""
    return "\n".join(_bound_lines(decision, readings))


def visual_issue(
    decision: TaskAnswerDeclaration, readings: Mapping[str, str | None],
) -> TaskValidationIssue | None:
    """所有交付入口核验实际内容，混合稿的图像引用须独立成行。"""
    used = [ref for ref in decision.citation_ids if ref in readings]
    if readings and not decision.citation_ids and not decision.calculations:
        return TaskValidationIssue(code="visual_evidence_required", field="citation_ids",
                                   message="回答图像内容须选用本轮原始条目；未能核实时请补读或明确需要的资料。")
    if not used:
        return None
    if any(not readings[ref] for ref in used):
        return TaskValidationIssue(code="visual_binding_invalid", field="citation_ids",
                                   message="图像解读与所读原件、区域或版本不一致，请补读或说明无法核实。")
    if isinstance(decision, TaskFinish):
        lines = _bound_lines(decision, readings)
        body = decision.answer
        if decision.document:
            headings = {f"{'#' * level} {h}" for h in decision.document.headings for level in range(1, 7)}
            body = "\n".join(ln for ln in body.splitlines() if ln and ln not in headings)
        if not lines or body != "\n".join(lines):
            return TaskValidationIssue(code="visual_statement_unbound", field="answer",
                                       message="请选用图像回执中的原始条目。只回答图像问题时只提交 citation_ids。")
    return None
