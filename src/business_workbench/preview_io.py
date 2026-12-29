"""已授权资料的读取端口和结果，供预览、导入核对与评测共用。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from knowledge_base.application.evaluation_materials import EvaluationMaterialSegments
from knowledge_base.application.preview import PreviewMaterialV1


class MaterialContentReadError(ValueError):
    """材料读取或内容核验失败。"""


@dataclass(frozen=True, slots=True, repr=False)
class PreviewText:
    """已核对原件的可读预览；截断状态依据可读内容计算。"""

    text: str
    truncated: bool


@dataclass(frozen=True, slots=True)
class OriginalContent:
    """已验证的原件长度和受取消管理的字节流。"""

    size_bytes: int
    chunks: AsyncIterator[bytes]


class MaterialContentReader(Protocol):
    """只读取调用方已按空间、材料版本和摘要核实的内容。"""

    async def previews(self, space_ref: str, materials: tuple[PreviewMaterialV1, ...]) -> list[PreviewText]:
        """按材料顺序读取一页文本预览。"""
        ...

    async def slices(
        self, space_ref: str, material: PreviewMaterialV1, units: list[Mapping[str, object]],
    ) -> list[PreviewText]:
        """读取目录已选定的切片。"""
        ...

    def original(self, space_ref: str, digest: str) -> AbstractAsyncContextManager[OriginalContent]:
        """按摘要打开原件字节流，调用方退出上下文时释放读取资源。"""
        ...

    async def segments(
        self, space_ref: str, materials: tuple[PreviewMaterialV1, ...], *, after: dict[str, int] | None = None,
    ) -> tuple[EvaluationMaterialSegments, ...]:
        """从各材料的游标继续读取分段。"""
        ...
