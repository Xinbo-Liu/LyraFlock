"""投影已授权材料的读取请求，并核对预览、切片与评测分段的响应。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from business_workbench.preview_io import MaterialContentReadError, OriginalContent, PreviewText
from knowledge_base.application.evaluation_materials import EvaluationMaterialSegment, EvaluationMaterialSegments
from knowledge_base.application.preview import PREVIEW_PAGE_SIZE, PREVIEW_TEXT_BYTES, PreviewMaterialV1


def _preview_texts(result: object, count: int) -> list[PreviewText]:
    """正文读取和真实切片共用响应边界，核对返回顺序、数量与文本长度。"""
    if (
        not isinstance(result, list)
        or len(result) != count
        or any(
            not isinstance(item, dict)
            or set(item) != {"text", "truncated"}
            or not isinstance(item["text"], str)
            or len(item["text"].encode()) > PREVIEW_TEXT_BYTES
            or type(item["truncated"]) is not bool
            for item in result
        )
    ):
        raise MaterialContentReadError("source_preview_content_invalid")
    return [PreviewText(**item) for item in result]


@dataclass(frozen=True, slots=True)
class PlatformMaterialReader:
    """绑定同一实例的批量读取与原件流，所有传输共用字段和游标校验。"""

    batch: Callable[[str, dict[str, object]], Awaitable[object]]
    original: Callable[[str, str], AbstractAsyncContextManager[OriginalContent]]

    async def previews(
        self, space_ref: str, materials: tuple[PreviewMaterialV1, ...]
    ) -> list[PreviewText]:
        """按已授权的材料顺序批量取回本页预览。"""
        if not materials:
            return []
        payload: dict[str, object] = {
            "purpose": "preview",
            "items": [
                {"digest": item.content_object_ref, "size_bytes": item.size_bytes, "material_kind": item.material_kind}
                for item in materials
            ],
        }
        result = await self.batch(space_ref, payload)
        return _preview_texts(result, len(materials))

    async def slices(
        self, space_ref: str, material: PreviewMaterialV1, units: list[Mapping[str, object]]
    ) -> list[PreviewText]:
        """只发送目录已声明的原范围和摘要，读取者逐片验证实际构建内容。"""
        ranges: list[dict[str, object]] = []
        for unit in units:
            span = unit.get("content_byte_range")
            if not isinstance(span, Mapping):
                raise MaterialContentReadError("source_preview_content_invalid")
            ranges.append({**span, "digest": unit["content_object_ref"], "unit_kind": unit["unit_kind"]})
        result = await self.batch(
            space_ref,
            {
                "purpose": "stored_slices",
                "items": [
                    {
                        "digest": material.content_object_ref,
                        "size_bytes": material.size_bytes,
                        "ranges": ranges,
                    }
                ],
            },
        )
        return _preview_texts(result, len(units))

    async def segments(
        self, space_ref: str,
        materials: tuple[PreviewMaterialV1, ...],
        *,
        after: dict[str, int] | None = None,
    ) -> tuple[EvaluationMaterialSegments, ...]:
        """按每份已授权材料的原游标读取分段。"""
        if not materials:
            return ()
        cursors = after or {}
        result = await self.batch(
            space_ref,
            {
                "purpose": "evaluation_segments",
                "items": [
                    {
                        "digest": item.content_object_ref,
                        "size_bytes": item.size_bytes,
                        "material_kind": item.material_kind,
                        "after_start_byte": cursors.get(item.material_ref),
                    }
                    for item in materials
                ],
            },
        )
        if not isinstance(result, list) or len(result) != len(materials):
            raise MaterialContentReadError("source_segments_invalid")
        pages: list[EvaluationMaterialSegments] = []
        for material, page in zip(materials, result, strict=True):
            if (
                not isinstance(page, dict)
                or set(page) != {"items", "next_start_byte", "non_retrievable_count"}
                or not isinstance(page["items"], list)
                or len(page["items"]) > PREVIEW_PAGE_SIZE
                or type(page["non_retrievable_count"]) is not int
                or page["non_retrievable_count"] < 0
            ):
                raise MaterialContentReadError("source_segments_invalid")
            items: list[EvaluationMaterialSegment] = []
            previous = -1
            for raw in page["items"]:
                if not isinstance(raw, dict) or set(raw) != {"start_byte", "end_byte_exclusive", "text"}:
                    raise MaterialContentReadError("source_segment_invalid")
                start, end, text = raw["start_byte"], raw["end_byte_exclusive"], raw["text"]
                if (
                    type(start) is not int
                    or type(end) is not int
                    or not isinstance(text, str)
                    or not previous < start < end <= material.size_bytes
                    or len(text.encode()) != end - start
                ):
                    raise MaterialContentReadError("source_segment_invalid")
                items.append(EvaluationMaterialSegment(start, end, text))
                previous = start
            cursor = page["next_start_byte"]
            if cursor is not None and (type(cursor) is not int or not previous < cursor < material.size_bytes):
                raise MaterialContentReadError("source_segment_cursor_invalid")
            pages.append(EvaluationMaterialSegments(tuple(items), cursor, page["non_retrievable_count"]))
        return tuple(pages)
