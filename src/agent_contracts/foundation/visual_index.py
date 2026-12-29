"""文件库单画面的识别回执。只承载有界文本、方法和部署模型身份。

宿主 launcher 和 broker 共用标准库合同；JSON 数组在构造时冻结为 tuple。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Literal

from agent_contracts.foundation.document_media import BINARY_INPUT_MAX_BYTES
from agent_contracts.foundation.strict_json import canonical_json_bytes

VISUAL_FRAME_BYTES = 65536
VISUAL_PIXEL_BYTES = BINARY_INPUT_MAX_BYTES
VISUAL_MAX_BLOCKS = 60
VISUAL_BLOCK_MAX_CHARACTERS = 15_000


def _check_region(box: tuple[int, int, int, int]) -> None:
    """所有视觉取值均使用同一帧的千分比坐标。"""
    if (not isinstance(box, tuple) or len(box) != 4 or any(type(pos) is not int for pos in box)
            or not 0 <= box[0] < box[2] <= 1000 or not 0 <= box[1] < box[3] <= 1000):
        raise ValueError("invalid_visual_box")


def _check_subject(name: str) -> None:
    """名称按原值绑定。允许编号中的符号，拒绝空白歧义及隐藏控制字符。"""
    if (not isinstance(name, str) or not 1 <= len(name) <= 64 or name != name.strip()
            or not name.isprintable() or not any(c.isalnum() for c in name)):
        raise ValueError("invalid_visual_subject")


@dataclass(frozen=True, slots=True)
class VisualAttribute:
    """单物解读。文字转录由 OCR 提供，位置关系只由 VisualPosition 提供。"""

    basis: Literal["外观", "图表", "估读"]
    subject: str
    value: str
    bbox: tuple[int, int, int, int] | None

    def __post_init__(self) -> None:
        if self.basis not in ("外观", "图表", "估读"):
            raise ValueError("invalid_visual_basis")
        _check_subject(self.subject)
        if (not isinstance(self.value, str) or not self.value.strip()
                or len(self.value) > 512 or not self.value.isprintable()):
            raise ValueError("invalid_visual_attribute")
        if self.bbox is not None:
            _check_region(self.bbox)

    @property
    def text(self) -> str:
        """按回执展示单项取值，保留估读与外观的区别。"""
        return f"{self.basis}　{self.subject}：{self.value}"


@dataclass(frozen=True, slots=True)
class VisualPosition:
    """原画面中的单物或双物定位。方向从同帧千分比区域计算，原图身份另由读取回执绑定。"""

    subject: str
    bbox: tuple[int, int, int, int]
    reference: str | None
    reference_bbox: tuple[int, int, int, int] | None
    axis: Literal["horizontal", "vertical"]

    def __post_init__(self) -> None:
        _check_subject(self.subject)
        if self.reference is not None:
            _check_subject(self.reference)
        if (self.axis not in {"horizontal", "vertical"}
                or (self.reference is None) != (self.reference_bbox is None)
                or self.reference is not None and self.subject.casefold() == self.reference.casefold()):
            raise ValueError("invalid_visual_relation")
        boxes = (self.bbox,) if self.reference_bbox is None else (self.bbox, self.reference_bbox)
        for box in boxes:
            _check_region(box)
        if not self.direction:
            raise ValueError("ambiguous_visual_position")

    @property
    def direction(self) -> str:
        """双物须在指定轴严格分离。单物跨中线时只报告跨越，不猜测落在哪一侧。"""
        i, before, after = (0, "左侧", "右侧") if self.axis == "horizontal" else (1, "上方", "下方")
        other = self.reference_bbox
        if other is None:
            if self.bbox[i + 2] <= 500:
                return before
            if self.bbox[i] >= 500:
                return after
            return "跨越画面" + ("竖直" if i == 0 else "水平") + "中线"
        if self.bbox[i + 2] < other[i]:
            return before
        if other[i + 2] < self.bbox[i]:
            return after
        return ""

    @property
    def statement(self) -> str:
        """固定名称与边界的对应关系，外部文本不能指定方向。"""
        if self.reference is not None:
            return f"按识别框，{self.subject}位于{self.reference}的{self.direction}。"
        axis = 0 if self.axis == "horizontal" else 1
        if self.bbox[axis] < 500 < self.bbox[axis + 2]:
            return f"{self.subject}的识别框{self.direction}。"
        return f"{self.subject}的识别框位于画面{self.direction}。"


@dataclass(frozen=True, slots=True)
class VisualText:
    """将一段 OCR 或视觉解读文字绑定到识别方法、部署模型身份和可选画面位置。"""

    method: Literal["ocr", "visual"]
    model_ref: str
    revision: int
    deployment: str
    text: str
    bbox: tuple[int, int, int, int] | None = None

    def __post_init__(self) -> None:
        """核对真实字段类型和模型身份，位置只接受四个整数。"""
        if (
            self.method not in ("ocr", "visual")
            or not isinstance(self.model_ref, str) or not 1 <= len(self.model_ref) <= 128
            or re.fullmatch(r"[a-zA-Z0-9_.:-]+", self.model_ref) is None
            or type(self.revision) is not int or self.revision < 1
            or not isinstance(self.deployment, str) or re.fullmatch(r"[a-f0-9]{64}", self.deployment) is None
            or not isinstance(self.text, str) or not 1 <= len(self.text) <= VISUAL_BLOCK_MAX_CHARACTERS
        ):
            raise ValueError("visual_text_invalid")
        self.text.encode("utf-8", errors="strict")
        if self.bbox is not None:
            if (not isinstance(self.bbox, tuple | list) or len(self.bbox) != 4
                    or any(type(value) is not int for value in self.bbox)):
                raise ValueError("visual_bbox_invalid")
            object.__setattr__(self, "bbox", tuple(self.bbox))


@dataclass(frozen=True, slots=True)
class VisualReading:
    """部分读取也保留可定位材料，覆盖声明只接受完整回执。"""

    complete: bool = False
    blocks: tuple[VisualText, ...] = ()

    def __post_init__(self) -> None:
        """限制块数与 UTF-8 帧预算；完整回执必须含有实际文字。"""
        if (type(self.complete) is not bool or not isinstance(self.blocks, tuple | list)
                or len(self.blocks) > VISUAL_MAX_BLOCKS
                or any(not isinstance(block, VisualText) for block in self.blocks)
                or (self.complete and not self.blocks)):
            raise ValueError("visual_reading_invalid")
        object.__setattr__(self, "blocks", tuple(self.blocks))
        if len(canonical_json_bytes(asdict(self))) > VISUAL_FRAME_BYTES - 4096:
            raise ValueError("visual_reading_invalid")

    @classmethod
    def from_object(cls, value: object) -> VisualReading:
        """恢复已解码回执；字段缺省沿用合同默认值，未知字段与类型转型均拒绝。"""
        if not isinstance(value, Mapping):
            raise ValueError("visual_reading_invalid")
        blocks = value.get("blocks", ())
        if not isinstance(blocks, tuple | list) or len(blocks) > VISUAL_MAX_BLOCKS:
            raise ValueError("visual_reading_invalid")
        try:
            return cls(**{**value, "blocks": tuple(
                VisualText(**dict(block)) if isinstance(block, Mapping) else block for block in blocks
            )})
        except TypeError as error:
            raise ValueError("visual_reading_invalid") from error
