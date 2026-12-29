"""有界读取 OOXML 的 UTF-8 / UTF-16 字节；按解析事件拒绝 DTD 和实体声明。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import IO, Never
from xml.etree import ElementTree
from xml.parsers import expat


class XmlContentError(ValueError):
    """XML 字节、声明或资源边界不符合导入约束。"""


def iter_xml_events_v1(
    source: IO[bytes], *, maximum_bytes: int = 1_073_741_824,
    on_bytes: Callable[[int], None] | None = None,
    chunk_bytes: int = 65_536,
) -> Iterator[tuple[str, ElementTree.Element]]:
    """单次解析产生元素事件；消费者在使用完结束事件后自行释放子树。

    保留原始字节交给 Expat 核对编码声明，注释和 CDATA 不参与声明判断。
    禁止 DTD 的处理器在任何实体展开前触发，不读取外部资源。
    """
    builder = ElementTree.TreeBuilder()
    parser = expat.ParserCreate(namespace_separator="}")
    events: list[tuple[str, ElementTree.Element]] = []
    depth = 0

    def expanded_name(name: str) -> str:
        return "{" + name if "}" in name else name

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal depth
        depth += 1
        if depth > 64:
            raise XmlContentError("xml_depth_limit")
        element = builder.start(expanded_name(name), {expanded_name(key): value for key, value in attributes.items()})
        events.append(("start", element))

    def end(name: str) -> None:
        nonlocal depth
        events.append(("end", builder.end(expanded_name(name))))
        depth -= 1

    def declaration(_version: str, encoding: str | None, _standalone: int) -> None:
        if encoding is not None and encoding.casefold() not in {"utf-8", "utf-16", "utf-16le", "utf-16be"}:
            raise XmlContentError("xml_encoding_invalid")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    parser.XmlDeclHandler = declaration
    parser.StartDoctypeDeclHandler = _reject_declaration
    parser.EntityDeclHandler = _reject_declaration
    parser.ExternalEntityRefHandler = _reject_declaration
    observed = 0
    try:
        while True:
            chunk = source.read(chunk_bytes)
            if not isinstance(chunk, bytes):
                raise XmlContentError("xml_bytes_invalid")
            observed += len(chunk)
            if observed > maximum_bytes:
                raise XmlContentError("xml_size_limit")
            if on_bytes is not None:
                on_bytes(len(chunk))
            parser.Parse(chunk, not chunk)
            yield from events
            events.clear()
            if not chunk:
                builder.close()
                break
    except (expat.ExpatError, UnicodeError, ElementTree.ParseError) as error:
        raise XmlContentError("xml_content_invalid") from error


def read_xml_root_v1(
    source: IO[bytes], *, maximum_bytes: int = 67_108_864, on_bytes: Callable[[int], None] | None = None,
) -> ElementTree.Element:
    """读取有界的小型部件；大型工作表使用同源事件接口逐格释放。"""
    root: ElementTree.Element | None = None
    for event, element in iter_xml_events_v1(source, maximum_bytes=maximum_bytes, on_bytes=on_bytes):
        if event == "start" and root is None:
            root = element
    if root is None:
        raise XmlContentError("xml_root_missing")
    return root


def _reject_declaration(*_arguments: object) -> Never:
    raise XmlContentError("xml_declaration_forbidden")
