"""文档与二进制材料的输入界限，以及版面进程返回的材料和位置。"""

from dataclasses import dataclass, field

from agent_contracts.foundation.strict_json import JsonValue

DOCUMENT_INPUT_MAX_BYTES = 64 * 1024 * 1024
BINARY_INPUT_MAX_BYTES = 10 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class DocumentPassage:
    """记录材料文本及原件位置，标明原文可引用性，并保留可用计算数值及单位。"""

    text: str
    location: dict[str, JsonValue]
    verbatim: bool = True
    numeric_value: str | None = None
    numeric_unit: str = ""


@dataclass(frozen=True, slots=True)
class DocumentPage:
    """汇集页或部件材料、图片和原生文字窗口；续读位置不表示已读完后续材料。"""

    passages: tuple[DocumentPassage, ...]
    units: int
    images: int
    image_type: str | None = None
    image_location: dict[str, JsonValue] = field(default_factory=dict)
    limitations: tuple[str, ...] = ()
    native_passage_count: int | None = None
    next_offset: int | None = None
    start_character: int = 0


DOCUMENT_OUTPUT_MAX = 12 * 1024 * 1024
DOCUMENT_HEADER_MAX = 256 * 1024
