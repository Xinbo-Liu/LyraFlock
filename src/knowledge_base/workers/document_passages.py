"""将原文切成可引用的片段，保留位置和下一次读取的起点。"""

from collections.abc import Iterator

from agent_contracts.foundation.document_media import DocumentPassage
from agent_contracts.foundation.strict_json import JsonValue


def passage_window(
    passages: Iterator[DocumentPassage], offset: int,
) -> tuple[tuple[DocumentPassage, ...], int, int | None]:
    """保留实际窗口和续读位置，不为统计未读总量扫描后续材料。"""
    selected: list[DocumentPassage] = []
    size = 0
    start_character = 0
    for index, passage in enumerate(passages):
        if index < offset:
            start_character += len(passage.text)
            continue
        if size + len(passage.text) > 24000 or len(selected) == 60:
            return tuple(selected), start_character, index
        selected.append(passage)
        size += len(passage.text)
    return tuple(selected), start_character, None


def text_segments(
    text: str, location: dict[str, JsonValue], *, verbatim: bool = True,
    numeric_value: str | None = None, numeric_unit: str = "",
) -> Iterator[DocumentPassage]:
    """按字符切片，每段沿用原件位置和数值信息，并记录段内起点。"""
    for start in range(0, len(text), 4000):
        value = text[start : start + 4000]
        if value.strip():
            yield DocumentPassage(value, {**location, "character": start}, verbatim=verbatim,
                                  numeric_value=numeric_value, numeric_unit=numeric_unit)
