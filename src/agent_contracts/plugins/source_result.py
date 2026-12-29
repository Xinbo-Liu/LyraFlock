"""带来源的插件结果合同；正文只保存在 data，来源描述只保存路径和字符范围。"""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

from agent_contracts.foundation.strict_json import dumps_canonical_json, validate_json_path

MCP_RESULT_CONTRACT = "mcp.tool_result.v2"
SOURCE_RESULT_CONTRACT = "plugin.source_result.v1"
SNAPSHOT_RESULT_CONTRACTS = frozenset((SOURCE_RESULT_CONTRACT, MCP_RESULT_CONTRACT))
SOURCE_RESULT_SCHEMA = dumps_canonical_json(
    {
        "type": "object",
        "additionalProperties": False,
        "required": ["data", "sources"],
        "properties": {"data": {"type": "object"}, "sources": {"type": "array", "items": {"type": "object"}}},
    }
)


@dataclass(frozen=True, slots=True)
class ResultTextSource:
    """单份业务文本的来源定位；字符范围包含原文或供应商摘要，不包含正文副本。"""

    path: tuple[str | int, ...]
    title: str
    source_url: str | None
    segments: tuple[tuple[int, int, Literal["original", "summary", "table"]], ...]

    def __post_init__(self) -> None:
        validate_json_path(self.path)
        if not self.path or len(self.path) > 32 or not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("plugin_result_source_invalid")
        if self.source_url is not None and not isinstance(self.source_url, str):
            raise ValueError("plugin_result_source_invalid")
        if len(self.title) > 512 or self.source_url is not None and len(self.source_url) > 8192:
            raise ValueError("plugin_result_source_capacity")
        previous = 0
        for start, end, kind in self.segments:
            if type(start) is not int or type(end) is not int or not previous <= start < end:
                raise ValueError("plugin_result_segment_invalid")
            if kind not in {"original", "summary", "table"}:
                raise ValueError("plugin_result_segment_invalid")
            previous = end


def mcp_text_sources(value: object) -> Iterator[ResultTextSource]:
    """仅引用接收并保存的 MCP 正文，路径和标题由宿主生成，不采用远端声明的来源或链接。"""
    if not isinstance(value, dict) or not isinstance(content := value.get("content"), list):
        raise ValueError("mcp_result_content_invalid")
    for index, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        path: tuple[str | int, ...] = ("content", index)
        if block.get("type") == "text":
            path += ("text",)
            text = block.get("text")
        elif block.get("type") == "resource" and isinstance(resource := block.get("resource"), dict):
            path += ("resource", "text")
            text = resource.get("text")
        else:
            continue
        if isinstance(text, str) and text.strip():
            yield ResultTextSource(path=path, title=f"MCP 返回内容 {index + 1}",
                                   source_url=None, segments=((0, len(text), "original"),))


def read_result_sources(value: object) -> tuple[ResultTextSource, ...]:
    """严格恢复描述，不猜测供应商字段；调用方按路径核对实际正文长度。"""
    if not isinstance(value, dict) or set(value) != {"data", "sources"} or not isinstance(value["data"], dict):
        raise ValueError("plugin_source_result_invalid")
    sources = value["sources"]
    if not isinstance(sources, list) or len(sources) > 1024:
        raise ValueError("plugin_source_result_invalid")
    parsed: list[ResultTextSource] = []
    for source in sources:
        if not isinstance(source, dict) or set(source) != {"path", "title", "source_url", "segments"}:
            raise ValueError("plugin_result_source_invalid")
        if (
            not isinstance(source["path"], list)
            or not isinstance(source["segments"], list)
            or any(not isinstance(segment, list) or len(segment) != 3 for segment in source["segments"])
        ):
            raise ValueError("plugin_result_source_invalid")
        parsed.append(
            ResultTextSource(
                tuple(source["path"]),
                source["title"],
                source["source_url"],
                tuple(tuple(segment) for segment in source["segments"]),
            )
        )
    if len({source.path for source in parsed}) != len(parsed):
        raise ValueError("plugin_result_source_duplicate")
    return tuple(parsed)
