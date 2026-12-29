"""评测取样的完整片段、分页结果和受控读取端口。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from knowledge_base.application.preview import PreviewMaterialV1


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationMaterialSegment:
    """保留原材料字节位置的完整取样；正文按构建分段，表格按完整行组或整表。"""

    start_byte: int
    end_byte_exclusive: int
    text: str


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationMaterialSegments:
    """单份材料的一页片段及未读游标，不把预览前缀当作完整证据。"""

    items: tuple[EvaluationMaterialSegment, ...]
    next_start_byte: int | None
    non_retrievable_count: int


class EvaluationSegmentReader(Protocol):
    """仅接收目录授权后的材料摘要与长度，不接收文件路径或任意命令。"""

    async def __call__(
        self, space_ref: str, materials: tuple[PreviewMaterialV1, ...], *,
        after: dict[str, int] | None = None,
    ) -> tuple[EvaluationMaterialSegments, ...]:
        """按原材料顺序返回有界分段页。"""
        ...
